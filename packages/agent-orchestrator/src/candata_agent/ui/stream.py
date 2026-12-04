# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false
"""Stream one question through the agent graph as UI events (CAN-32).

``stream_question`` drives ``astream_events(version="v2")`` and turns the node start and end
events into a small, typed sequence the UI can render as it arrives:

    NodeStarted(supervisor) -> NodeFinished(supervisor, plan, messages) -> NodeStarted(...)
    ... -> RunFinished(result)

Everything shown for a run comes from that run's node outputs, never from the thread's final
state, so a second question on the same thread doesn't show the first question's series.

When the planner needs the user to pick between members with the same or similar names
(CAN-33), the run pauses: the stream yields ``ClarificationNeeded`` before ``RunFinished``, and
the caller continues it with ``stream_question(..., resume=<member ID or name>)``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, cast

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from pydantic import ValidationError

from candata_agent.state import (
    AgentMessage,
    MessageRole,
    PlanStep,
    QueryPlan,
    SQLArtifact,
    StepStatus,
)
from candata_agent.supervisor.node import CITATION_VERIFIER, HUMAN_CLARIFICATION, SUPERVISOR
from candata_agent.supervisor.registry import (
    DATA_ANALYST,
    DATA_FETCHER,
    FetchStatCanArgs,
    FetchValetArgs,
)
from candata_mcp.bilingual import Language, localize_title
from candata_mcp.citation import CitationEnvelope

NODES: Final = (SUPERVISOR, DATA_FETCHER, DATA_ANALYST, CITATION_VERIFIER, HUMAN_CLARIFICATION)
NODE_LABELS: Final = {
    SUPERVISOR: "Supervisor",
    HUMAN_CLARIFICATION: "Clarification",
    DATA_FETCHER: "Data Fetcher",
    DATA_ANALYST: "Data Analyst",
    CITATION_VERIFIER: "Citation Verifier",
}
SIGNIFICANCE_RECIPE: Final = "change_vs_standard_error"
# Words that ask whether a change is statistically significant (English and French), matched
# on accent-folded, lower-case text. A bare "meaningful" is left out: it is often not a
# statistical question ("a meaningful drop").
_SIGNIFICANCE_WORDS: Final = re.compile(
    r"\b(statistically|statistical significance|significan|margin of error|margins of error"
    r"|standard error|confidence interval|statistiquement|significati|marge d'erreur"
    r"|erreur type|intervalle de confiance)"
)


def _fold(text: str) -> str:
    """Accent-fold, normalize apostrophes, and casefold ``text`` for lexical checks."""
    folded = unicodedata.normalize("NFKD", text.replace("\u2019", "'").replace("\u2018", "'"))
    return "".join(c for c in folded if not unicodedata.combining(c)).casefold()


def asks_for_significance(question: str) -> bool:
    """Whether a question asks if a change is statistically significant (#109)."""
    return _SIGNIFICANCE_WORDS.search(_fold(question)) is not None


# Unambiguous French interrogatives, inverted verb-pronoun forms, and common query phrases
# matched on accent-folded, lower-case text.
_FRENCH_MARKERS: Final = re.compile(
    r"\b("
    r"quelle|quelles|quel|quels|combien|pourquoi|est-ce|qu'est-ce"
    r"|a-t-il|a-t-elle|sont-ils|sont-elles|ont-ils|ont-elles|y a-t-il|peut-on"
    r"|esperance|chomage|statistiquement"
    r")\b"
)
# French function words and domain terms that do not overlap with common English words.
_FRENCH_WORDS: Final = re.compile(
    r"\b("
    r"le|la|les|des|du|au|aux|un|une|de|et|ou|en|dans|pour|avec|depuis|entre|sur|sous"
    r"|chez|vers|mais|donc|comme|aussi|tres|tous|toutes|cette|ces|ce|cet|qui|que"
    r"|sont|est|etait|etaient|ont|comment|taux|ecart|logements|femmes|hommes|naissance"
    r"|evolue|evolution|prix"
    r")\b"
)
# French elisions (l', d', qu', j', c', n') before a word.
_FRENCH_ELISIONS: Final = re.compile(r"(?<!\w)(?:l|d|qu|j|c|n)'[a-z]")
# Common English function words used to avoid classifying English questions that contain
# French place names or loanwords (e.g. "de facto", "La Tuque") as French.
_ENGLISH_WORDS: Final = re.compile(
    r"\b("
    r"the|what|how|which|where|when|why|who|was|were|is|are|did|does|have|has|had"
    r"|with|from|since|between|about|than|that|this|these|those|and|for|of|in|to|by"
    r")\b"
)

_MULTI_SERIES_RECIPES: Final = frozenset(
    {"percentage_point_spread", "real_wage_change", "change_vs_standard_error"}
)


def question_language(question: str) -> Language:
    """Return ``'fr'`` when ``question`` is written in French, otherwise ``'en'`` (#102).

    Uses a small deterministic lexical check rather than a translation or language model,
    and ignores accents alone so English questions naming Montréal or Québec stay ``'en'``.
    """
    plain = _fold(question)
    if _FRENCH_MARKERS.search(plain) is not None:
        return "fr"
    fr_hits = len(set(_FRENCH_WORDS.findall(plain))) + len(set(_FRENCH_ELISIONS.findall(plain)))
    en_hits = len(set(_ENGLISH_WORDS.findall(plain)))
    return "fr" if fr_hits >= 2 and fr_hits > en_hits else "en"


def french_titles_by_source(citations: Sequence[CitationEnvelope]) -> dict[str, str]:
    """Map vector/series ID -> official French title when one is published."""
    titles: dict[str, str] = {}
    for citation in citations:
        localized = localize_title(citation.enrichment.bilingual_title, "fr")
        if not localized.fallback:
            titles[citation.core.vector_id] = localized.text
    return titles


_FETCH_ARGS: Final = {
    "fetch_statcan_vector": FetchStatCanArgs,
    "fetch_valet_series": FetchValetArgs,
}


@dataclass(frozen=True, slots=True)
class FetchedSeries:
    """One official series a fetch step loaded, with its quality flags kept per observation."""

    slot: str
    source: str
    unit: str | None
    rows: tuple[dict[str, Any], ...]
    label: str = ""

    @property
    def name(self) -> str:
        """The plan step's description with the series ID, or the ID alone."""
        return f"{self.label} ({self.source})" if self.label else self.source


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    recipe: str
    artifact: SQLArtifact
    label: str = ""

    @property
    def name(self) -> str:
        source = self.artifact.source_series_id
        return f"{self.label} ({source})" if self.label else source


@dataclass(slots=True)
class RunResult:
    """What one question produced, gathered from its own node outputs."""

    question: str
    plan: QueryPlan | None = None
    messages: list[AgentMessage] = field(default_factory=list[AgentMessage])
    series: list[FetchedSeries] = field(default_factory=list[FetchedSeries])
    analyses: list[AnalysisResult] = field(default_factory=list[AnalysisResult])
    citations: list[CitationEnvelope] = field(default_factory=list[CitationEnvelope])
    verification: dict[str, Any] | None = None
    clarification: ClarificationNeeded | None = None

    @property
    def failed_step(self) -> str | None:
        """The summary of the step that failed, if one did."""
        if self.plan is None:
            return None
        failed = [s for s in self.plan.steps if s.status is StepStatus.FAILED]
        return failed[0].result_summary if failed else None

    @property
    def verified(self) -> bool:
        return bool(self.verification and self.verification.get("passed"))

    @property
    def significance_not_assessed(self) -> bool:
        """The question asks about significance and no step compared a change with its SE."""
        return asks_for_significance(self.question) and not any(
            a.recipe == SIGNIFICANCE_RECIPE for a in self.analyses
        )

    @property
    def language(self) -> Language:
        """Detected language of the user's question (``'fr'`` or ``'en'``)."""
        return question_language(self.question)


def display_series(result: RunResult) -> list[FetchedSeries]:
    """Return ``result.series`` with official French titles preferred for French questions."""
    if result.language != "fr":
        return list(result.series)
    fr_titles = french_titles_by_source(result.citations)
    if not fr_titles:
        return list(result.series)
    return [
        FetchedSeries(
            slot=item.slot,
            source=item.source,
            unit=item.unit,
            rows=item.rows,
            label=fr_titles.get(item.source, item.label),
        )
        for item in result.series
    ]


def display_analyses(result: RunResult) -> list[AnalysisResult]:
    """Return ``result.analyses`` with French series titles for single-series analyses."""
    if result.language != "fr":
        return list(result.analyses)
    fr_titles = french_titles_by_source(result.citations)
    if not fr_titles:
        return list(result.analyses)
    localized: list[AnalysisResult] = []
    for analysis in result.analyses:
        cited_ids = {c.core.vector_id for c in analysis.artifact.citations}
        if (
            analysis.recipe not in _MULTI_SERIES_RECIPES
            and len(cited_ids) <= 1
            and analysis.artifact.source_series_id in fr_titles
        ):
            label = fr_titles[analysis.artifact.source_series_id]
        else:
            label = analysis.label
        localized.append(AnalysisResult(analysis.recipe, analysis.artifact, label))
    return localized


@dataclass(frozen=True, slots=True)
class NodeStarted:
    node: str


@dataclass(frozen=True, slots=True)
class NodeFinished:
    node: str
    messages: tuple[AgentMessage, ...]
    plan: QueryPlan | None


@dataclass(frozen=True, slots=True)
class ClarificationNeeded:
    """The run is paused until the user picks one of ``options`` (member ID, name)."""

    question: str
    options: tuple[tuple[int, str], ...]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RunFinished:
    result: RunResult


RunEvent = NodeStarted | NodeFinished | ClarificationNeeded | RunFinished
_NO_RESUME: Final = object()


async def stream_question(
    app: CompiledStateGraph[Any, Any, Any, Any],
    question: str,
    *,
    thread_id: str,
    session_id: str,
    resume: object = _NO_RESUME,
) -> AsyncIterator[RunEvent]:
    """Ask ``question`` on ``thread_id`` and yield progress events, ending with ``RunFinished``.

    With ``resume``, continue a paused run with the user's answer instead of asking anew;
    ``question`` is then only the label the result carries.
    """
    config: RunnableConfig = {"configurable": {"thread_id": thread_id}}
    before = await app.aget_state(config)
    earlier = cast(Sequence[AgentMessage], (before.values or {}).get("messages", ()))
    seen: set[str] = {m.id for m in earlier}  # only this run's messages are shown
    graph_input: object
    if resume is _NO_RESUME:
        asked = AgentMessage(role=MessageRole.USER, content=question)
        graph_input = {"session_id": session_id, "thread_id": thread_id, "messages": (asked,)}
        seen.add(asked.id)
    else:
        graph_input = Command(resume=resume)
    result = RunResult(question=question)
    done_steps: set[int] = set()

    async for raw in app.astream_events(graph_input, config, version="v2"):
        event = cast(dict[str, Any], raw)
        node = str(event.get("name"))
        metadata = cast(dict[str, Any], event.get("metadata") or {})
        if node not in NODES or metadata.get("langgraph_node") != node:
            continue  # the graph itself, the router, or anything nested inside a node
        if event["event"] == "on_chain_start":
            yield NodeStarted(node)
        elif event["event"] == "on_chain_end":
            output: object = cast(dict[str, Any], event.get("data") or {}).get("output")
            update = cast(dict[str, Any], output) if isinstance(output, dict) else {}
            new = _new_messages(update.get("messages", ()), seen)
            result.messages.extend(new)
            if "plan" in update:
                result.plan = update["plan"]
            _collect(node, update, result, done_steps)
            yield NodeFinished(node, tuple(new), result.plan)

    after = await app.aget_state(config)
    paused = [i.value for task in after.tasks for i in task.interrupts]
    if paused:
        result.clarification = _clarification(cast(dict[str, Any], paused[0]))
        yield result.clarification
    yield RunFinished(result)


def _clarification(payload: dict[str, Any]) -> ClarificationNeeded:
    options = cast(list[dict[str, Any]], payload.get("options", []))
    return ClarificationNeeded(
        question=str(payload.get("question", "Which one do you mean?")),
        options=tuple((int(o["member_id"]), str(o["name"])) for o in options),
        error=cast(str | None, payload.get("error")),
    )


def _new_messages(messages: Sequence[AgentMessage], seen: set[str]) -> list[AgentMessage]:
    """Messages not shown yet; the Data Analyst returns the whole history, not a delta."""
    new = [m for m in messages if m.id not in seen and m.role is not MessageRole.USER]
    seen.update(m.id for m in messages)
    return new


def _collect(node: str, update: dict[str, Any], result: RunResult, done: set[int]) -> None:
    plan = update.get("plan")
    if node == SUPERVISOR and isinstance(plan, QueryPlan):
        done.clear()  # a new plan for this question
    if node == DATA_FETCHER and isinstance(plan, QueryPlan):
        scratchpad: dict[str, Any] = update.get("scratchpad", {})
        for step in _newly_completed(plan, done):
            spec = _FETCH_ARGS.get(step.tool_name or "")
            if spec is None:
                continue
            try:
                into: str = spec.model_validate(step.tool_args).into
            except ValidationError:
                continue
            rows: object = scratchpad.get(into)
            if isinstance(rows, list):
                result.series.append(
                    FetchedSeries(
                        slot=into,
                        source=str(scratchpad.get(f"{into}_source", into)),
                        unit=scratchpad.get(f"{into}_unit"),
                        rows=tuple(_as_rows(cast(list[object], rows))),
                        label=step.description.strip(),
                    )
                )
        result.citations.extend(update.get("citations", ()))
    elif node == DATA_ANALYST and isinstance(plan, QueryPlan):
        artifacts: Sequence[SQLArtifact] = update.get("sql_artifacts", ())
        finished = _newly_completed(plan, done)
        if finished and artifacts:
            recipe = str(update.get("scratchpad", {}).get("last_analysis_recipe", "custom_sql"))
            label = finished[0].description.strip()
            result.analyses.append(AnalysisResult(recipe, artifacts[-1], label))
    elif node == CITATION_VERIFIER:
        result.verification = update.get("verification")


def _newly_completed(plan: QueryPlan, done: set[int]) -> list[PlanStep]:
    fresh = [s for s in plan.steps if s.status is StepStatus.COMPLETED and s.step_id not in done]
    done.update(s.step_id for s in fresh)
    return fresh


def _as_rows(rows: list[object]) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], r) for r in rows if isinstance(r, dict)]
