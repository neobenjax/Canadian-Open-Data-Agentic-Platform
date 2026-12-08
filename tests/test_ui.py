"""Tests for the CAN-32 UI support: graph event streaming, the demo planner and the charts.

The streaming tests run the real graph (checkpointer, Data Analyst, Citation Verifier) through
``astream_events`` v2 with the fake sources and real WDS values from ``test_supervisor``.
"""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
import pytest_asyncio
from streamlit.testing.v1 import AppTest

from candata_agent.analyst.recipes import percentage_point_spread
from candata_agent.checkpoint import AsyncSqliteSaver
from candata_agent.state import PlanStep, QueryPlan, SQLArtifact, StepStatus
from candata_agent.supervisor import build_agent_graph
from candata_agent.ui import (
    AnalysisResult,
    FetchedSeries,
    NodeFinished,
    NodeStarted,
    RunEvent,
    RunFinished,
    RunResult,
    asks_for_significance,
    display_analyses,
    display_series,
    question_language,
    stream_question,
)
from candata_agent.ui.charts import (
    CUT_NOTE,
    flag_text,
    result_figure,
    series_figure,
    spread_axis_title,
)
from candata_agent.ui.session import DEMO_QUESTIONS, DemoPlanner
from candata_mcp.citation import (
    BilingualTitle,
    CitationEnvelope,
    CoreVerificationTuple,
    MetadataEnrichment,
)
from tests.test_supervisor import (
    ALL_ITEMS,
    GT05_QUESTION,
    GT12_DRAFT,
    GT12_QUESTION,
    GT13_QUESTION,
    SHELTER,
    FakeStatCan,
    FakeValet,
    ScriptedPlanner,
    cpi_series,
    draft,
    planned,
)


@pytest.fixture(autouse=True)
def isolate_app_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty_env = tmp_path / ".empty.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("CANDATA_ENV_FILE", str(empty_env))


@pytest_asyncio.fixture
async def saver(tmp_path: Path) -> AsyncGenerator[AsyncSqliteSaver, None]:
    async with AsyncSqliteSaver(tmp_path / "ui.db") as checkpointer:
        yield checkpointer


def gt12_statcan() -> FakeStatCan:
    return FakeStatCan(
        cpi_series(41692889, "16.79.0.0.0.0.0.0.0.0", SHELTER),
        cpi_series(41692888, "16.2.0.0.0.0.0.0.0.0", ALL_ITEMS),
    )


async def collect(app: Any, question: str, thread: str) -> list[RunEvent]:
    return [e async for e in stream_question(app, question, thread_id=thread, session_id="s")]


# ---------------------------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------------------------


async def test_stream_reports_each_node_and_gathers_only_this_runs_results(
    saver: AsyncSqliteSaver,
) -> None:
    planner = ScriptedPlanner(planned(GT12_DRAFT), planned(GT12_DRAFT))
    app = build_agent_graph(
        planner=planner, statcan=gt12_statcan(), valet=FakeValet(), checkpointer=saver
    )

    for turn in (1, 2):  # same thread: the second run must not repeat the first run's series
        events = await collect(app, GT12_QUESTION, "gt12")
        started = [e.node for e in events if isinstance(e, NodeStarted)]
        assert started[0] == "supervisor" and started[-1] == "citation_verifier"
        assert started.count("data_fetcher") == 2 and started.count("data_analyst") == 2
        assert isinstance(events[-1], RunFinished)

        result = events[-1].result
        assert [(s.slot, s.source, s.unit) for s in result.series] == [
            ("table_a", "v41692889", "2002=100"),
            ("table_b", "v41692888", "2002=100"),
        ]
        assert [len(s.rows) for s in result.series] == [13, 13]
        assert [(a.recipe, a.artifact.source_series_id) for a in result.analyses] == [
            ("yoy_point_to_point", "v41692889"),
            ("yoy_point_to_point", "v41692888"),
        ]
        assert sorted(c.core.vector_id for c in result.citations) == ["v41692888", "v41692889"]
        assert result.verified and result.failed_step is None
        assert len(planner.questions) == turn

        shown = [m.id for e in events if isinstance(e, NodeFinished) for m in e.messages]
        assert len(shown) == len(set(shown)) == len(result.messages)  # each message once
        assert all(m.role != "user" for m in result.messages)


async def test_stream_surfaces_a_failed_fetch(saver: AsyncSqliteSaver) -> None:
    unknown = draft(("fetch_statcan_vector", {"vector_id": "v999", "start": "2024", "end": "2025"}))
    app = build_agent_graph(
        planner=ScriptedPlanner(planned(unknown)),
        statcan=FakeStatCan(),
        valet=FakeValet(),
        checkpointer=saver,
    )
    events = await collect(app, GT05_QUESTION, "fail")
    result = events[-1].result if isinstance(events[-1], RunFinished) else None
    assert result is not None
    assert result.failed_step is not None and "v999" in result.failed_step
    assert result.series == [] and result.analyses == [] and result.verification is None


# ---------------------------------------------------------------------------------------------
# Demo planner
# ---------------------------------------------------------------------------------------------


def test_demo_questions_are_the_benchmark_questions() -> None:
    assert [q.question for q in DEMO_QUESTIONS] == [GT12_QUESTION, GT05_QUESTION, GT13_QUESTION]


async def test_demo_planner_plans_the_examples_and_declines_the_rest() -> None:
    planner = DemoPlanner()
    for item in DEMO_QUESTIONS:
        result = await planner.plan(f"  {item.question.upper()} ")  # case and spacing ignored
        assert result.plan is not None and result.declined_reason is None
    gt12 = await planner.plan(GT12_QUESTION)
    assert gt12.plan is not None
    vectors = [s.tool_args.get("vector_id") for s in gt12.plan.steps[:2]]
    assert vectors == ["v41692889", "v41692888"]
    shelter, all_items = "Toronto shelter CPI", "Toronto all-items CPI"
    assert [s.description for s in gt12.plan.steps] == [shelter, all_items, shelter, all_items]

    other = await planner.plan("What was Ottawa's unemployment rate in 2024?")
    assert other.plan is None
    assert other.declined_reason is not None and "ANTHROPIC_API_KEY" in other.declined_reason


# ---------------------------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------------------------


def series(source: str, unit: str | None, *rows: dict[str, Any]) -> FetchedSeries:
    return FetchedSeries(slot=source, source=source, unit=unit, rows=rows)


def row(date: str, value: float | None, status: int = 0, symbol: int = 0) -> dict[str, Any]:
    return {"date": date, "value": value, "status_code": status, "symbol_code": symbol}


def test_series_sharing_a_unit_share_one_axis() -> None:
    fig = series_figure(
        [
            series("v1", "2002=100", row("2026-07", 170.9), row("2026-08", 171.7)),
            series("v2", "2002=100", row("2026-07", 189.3), row("2026-08", 190.5)),
        ]
    )
    assert fig is not None
    assert [t.name for t in fig.data] == ["v1", "v2"]
    assert fig.layout.yaxis.title.text == "2002=100"
    assert "yaxis2" not in fig.to_plotly_json()["layout"]  # one axis, no second scale
    assert fig.data[0].line.color != fig.data[1].line.color


def test_series_with_different_units_become_small_multiples_not_a_second_axis() -> None:
    fig = series_figure(
        [
            series("v42127475", "Units", row("2025-01", 2368.0)),
            series("V39079", "%", row("2025-01-30", 3.0)),
        ]
    )
    assert fig is not None
    assert [a.text for a in fig.layout.annotations] == ["Units", "%"]  # one panel per unit
    assert fig.data[1].yaxis == "y2" and fig.layout.yaxis2.overlaying is None
    assert fig.layout.xaxis.matches == "x2" or fig.layout.xaxis2.matches == "x"


def test_flagged_and_missing_observations_are_marked() -> None:
    fig = series_figure(
        [
            series(
                "v1", "%", row("2025-01", 1.0), row("2025-02", 2.0, symbol=5), row("2025-03", None)
            )
        ]
    )
    assert fig is not None
    line, flagged = fig.data
    assert flagged.name == "v1: flagged"
    assert list(flagged.x) == ["2025-02"]
    assert flagged.text == ("StatCan symbol code 5",)
    assert flag_text(row("2025-03", None)) == "value not available"
    assert flag_text(row("2025-01", 1.0)) is None
    assert series_figure([]) is None and series_figure([series("v1", "%")]) is None


def artifact(source: str, *rows: dict[str, Any]) -> SQLArtifact:
    return SQLArtifact(
        source_series_id=source, sql_query="SELECT 1", row_count=len(rows), rows=rows
    )


def test_a_two_series_comparison_becomes_grouped_bars() -> None:
    analyses = [
        AnalysisResult("yoy_point_to_point", artifact("v41692889", {"obs_date": "2026-08-01",
                                                                    "change_pct": -0.47})),
        AnalysisResult("yoy_point_to_point", artifact("v41692888", {"obs_date": "2026-08-01",
                                                                    "change_pct": 2.14})),
    ]  # fmt: skip
    fig = result_figure(analyses)
    assert fig is not None
    assert [(t.type, t.name, tuple(t.y)) for t in fig.data] == [
        ("bar", "v41692889", (-0.47,)),
        ("bar", "v41692888", (2.14,)),
    ]
    assert fig.layout.barmode == "group"
    assert fig.data[0].x == ("2026-08",) and fig.layout.xaxis.type == "category"
    assert fig.layout.yaxis.title.text == "Year-over-year change (%)"


def test_result_periods_run_oldest_first() -> None:
    totals = artifact(
        "v42127475",
        {"cal_year": "2025", "aggregated_total": 26087.0},
        {"cal_year": "2024", "aggregated_total": 37718.0},
    )
    fig = result_figure([AnalysisResult("calendar_year_aggregation", totals)])
    assert fig is not None
    assert (fig.data[0].x, fig.data[0].y) == (("2024", "2025"), (37718.0, 26087.0))


def test_results_without_a_time_series_metric_are_left_to_the_table() -> None:
    yoy = AnalysisResult("yoy_point_to_point", artifact("v1", {"obs_date": "x", "change_pct": 1}))
    count = AnalysisResult("discrete_regime_change_counter", artifact("V39079", {"changes": 4}))
    assert result_figure([yoy, count]) is None  # mixed recipes
    assert result_figure([count]) is None  # not a time series
    assert result_figure([]) is None


def test_series_and_results_are_named_by_their_plan_step() -> None:
    labelled = FetchedSeries("table_a", "v41692889", "2002=100", (), label="Toronto shelter CPI")
    assert labelled.name == "Toronto shelter CPI (v41692889)"
    assert series("v1", None).name == "v1"
    result = AnalysisResult("yoy_point_to_point", artifact("v41692888"), "Toronto all-items CPI")
    assert result.name == "Toronto all-items CPI (v41692888)"


def test_run_result_defaults_are_independent() -> None:
    first, second = RunResult("a"), RunResult("b")
    first.series.append(series("v1", None))
    assert second.series == [] and not second.verified


def test_planner_written_names_are_shown_as_text_not_evaluated_or_rendered() -> None:
    hostile = 'Shelter %{y:$.2f} <a href="https://evil.example">click</a> & co'
    named = FetchedSeries("table_a", "v1", "<b>%</b>", (row("2025-01", 1.0, symbol=5),), hostile)
    fig = series_figure([named])
    assert fig is not None
    line, flagged = fig.data
    escaped = 'Shelter %{y:$.2f} &lt;a href="https://evil.example"&gt;click&lt;/a&gt; &amp; co (v1)'
    assert line.name == escaped and flagged.name == f"{escaped}: flagged"
    assert line.meta is None  # with meta set, Plotly would evaluate templates in the name
    assert set(line.customdata) == {"&lt;b&gt;%&lt;/b&gt;"}
    assert fig.layout.yaxis.title.text == "&lt;b&gt;%&lt;/b&gt;"
    for trace in fig.data:  # names reach the hover box as data, never inside the template
        assert "evil" not in trace.hovertemplate and "Shelter" not in trace.hovertemplate
    assert "%{fullData.name}" in line.hovertemplate and "%{customdata}" in line.hovertemplate

    yoy = artifact("v1", {"obs_date": "x", "change_pct": 1})
    result = AnalysisResult("yoy_point_to_point", yoy, hostile)
    bars = result_figure([result])
    assert bars is not None
    assert bars.data[0].name.startswith("Shelter %{y:$.2f} &lt;a")
    assert "evil" not in bars.data[0].hovertemplate


def test_charts_say_when_they_leave_series_out() -> None:
    many = [series(f"v{i}", "%", row("2025-01", float(i))) for i in range(9)]
    fig = series_figure(many)
    assert fig is not None and len(fig.data) == 7
    assert [a.text for a in fig.layout.annotations if a.name == CUT_NOTE] == [
        "Showing the first 7 of 9 series; the tables list all of them."
    ]

    analyses = [
        AnalysisResult("yoy_point_to_point", artifact(f"v{i}", {"obs_date": "x", "change_pct": i}))
        for i in range(8)
    ]
    bars = result_figure(analyses)
    assert bars is not None and len(bars.data) == 7
    assert "first 7 of 8 results" in bars.layout.annotations[0].text

    few = series_figure(many[:7])
    assert few is not None and not few.layout.annotations  # nothing left out, no note


# ---------------------------------------------------------------------------------------------
# The two-pane page (apps/agent-ui/app.py)
# ---------------------------------------------------------------------------------------------

APP = Path(__file__).resolve().parents[1] / "apps" / "agent-ui" / "app.py"


def verdict(vector: str, passed: bool, code: str = "verified") -> dict[str, Any]:
    core = {"table_id": "18-10-0004-01", "vector_id": vector, "reference_period": "2026-08"}
    return {"claim": {"citation": {"core": core}}, "code": code, "passed": passed}


def page_with(turn: RunResult, took: dict[str, float] | None = None) -> AppTest:
    at = AppTest.from_file(str(APP), default_timeout=60)
    at.session_state["thread_id"] = "ui_test"
    at.session_state["session_id"] = "session_test"
    at.session_state["turns"] = [turn]
    at.session_state["timings"] = [took or {}]
    return at.run()


def test_empty_page_has_one_question_box_and_no_evidence_tabs() -> None:
    at = AppTest.from_file(str(APP), default_timeout=60).run()
    assert not at.exception
    assert [s.value for s in at.subheader][:2] == ["Conversation", "Evidence"]
    assert len(at.tabs) == 0
    assert at.chat_input[0].placeholder == "Ask about StatCan or Bank of Canada data"


def test_page_shows_evidence_tabs_a_badge_per_result_and_the_flag_count() -> None:
    turn = RunResult("How did shelter prices change?")
    turn.series.append(series("v1", "%", row("2026-07", 1.0), row("2026-08", 2.0, symbol=5)))
    turn.analyses.append(AnalysisResult("yoy_point_to_point", artifact("v1"), "Shelter"))
    turn.analyses.append(AnalysisResult("yoy_point_to_point", artifact("v2"), "All items"))
    turn.analyses.append(AnalysisResult("yoy_point_to_point", artifact("v3"), "Unchecked"))
    turn.verification = {
        "passed": False,
        "verdicts": [verdict("v1", True), verdict("v2", False, "value_mismatch")],
    }
    at = page_with(turn, {"supervisor": 0.4, "data_fetcher": 1.8})

    assert not at.exception
    assert [t.label for t in at.tabs] == [
        "Result", "Official series", "SQL", "Sources", "Quality flags (1)",
    ]  # fmt: skip
    text = " ".join(m.value for m in at.markdown)
    assert "Shelter (v1)**: `yoy_point_to_point` · ✅ verified" in text
    assert "⚠️ not verified (value_mismatch)" in text
    assert "⚪ not checked" in text
    assert "Supervisor** · 0.4 s" in text and "Data Fetcher** · 1.8 s" in text
    assert "StatCan symbol code 5" in text
    assert any("1 of 2" in e.value for e in at.error)  # banner counts the verdicts that passed
    assert at.chat_input[0].placeholder == "Ask a follow-up…"


def test_page_says_when_a_result_differs_from_its_verified_inputs() -> None:
    """#116: the series verified, but a result does not match the step computed again."""
    turn = RunResult("How many housing units started in 2025 vs 2024?")
    turn.series.append(series("v42127955", "Units", row("2025", 26087.0)))
    changed = artifact("v42127955")
    turn.analyses.append(AnalysisResult("calendar_year_aggregation", changed, "Housing starts"))
    turn.verification = {
        "passed": False,
        "verdicts": [verdict("v42127955", True)],
        "results": [
            {
                "step_id": 2,
                "recipe": "calendar_year_aggregation",
                "artifact_id": changed.artifact_id,
                "source_series_id": "v42127955",
                "passed": False,
                "message": "row 1 aggregated_total: recorded 27000.0, computed again 26087.0",
            }
        ],
    }
    at = page_with(turn)

    assert not at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "⚠️ not verified (result differs when computed again)" in text
    errors = [e.value for e in at.error]
    assert any("All cited series verified (1 of 1), but 1 computed result(s)" in e for e in errors)
    assert any("recorded 27000.0, computed again 26087.0" in e for e in errors)
    assert not at.success


def test_page_flags_comparison_missing_prior_period() -> None:
    """When a comparison recipe has no prior value (lag_value is None), the UI flags it."""
    turn = RunResult("How many housing units started in 2025 vs 2024?")
    turn.series.append(series("v42127955", "Units", row("2025", 26087.0)))
    # Artifact with lag_value = None
    yoy_single = artifact(
        "v42127955",
        {
            "obs_date": "2025",
            "current_value": 26087.0,
            "lag_value": None,
            "change_pct": None,
            "warning": "Missing prior period value for comparison (lag_value is NULL)",
        },
    )
    turn.analyses.append(
        AnalysisResult("yoy_point_to_point", yoy_single, "Housing starts 2025 vs 2024")
    )
    turn.verification = {
        "passed": True,
        "verdicts": [verdict("v42127955", True)],
    }
    at = page_with(turn)

    assert not at.exception
    text = " ".join(m.value for m in at.markdown)
    # The badge should not be "verified"
    assert "⚠️ comparison missing prior period" in text
    # The banner should show warning instead of success
    assert not at.success
    assert any("comparison prior period is missing" in w.value for w in at.warning)


def test_page_valid_comparison_shows_verified_banner() -> None:
    """When a 2-year comparison has a valid prior for the target period, it shows verified."""
    turn = RunResult("How many housing units started in 2025 vs 2024?")
    turn.series.append(series("v42127955", "Units", row("2025", 26087.0)))
    yoy_valid = artifact(
        "v42127955",
        {
            "obs_date": "2025",
            "current_value": 26087.0,
            "lag_value": 27800.0,
            "change_pct": -6.16,
        },
        {
            "obs_date": "2024",
            "current_value": 27800.0,
            "lag_value": None,
            "change_pct": None,
        },
    )
    turn.analyses.append(
        AnalysisResult("yoy_point_to_point", yoy_valid, "Housing starts 2025 vs 2024")
    )
    turn.verification = {
        "passed": True,
        "verdicts": [verdict("v42127955", True)],
    }
    at = page_with(turn)

    assert not at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "✅ verified" in text
    assert "⚠️ comparison missing prior period" not in text
    assert at.success
    assert not at.warning


# Issue #112: a run whose last step failed still verifies the series the finished steps used.
def test_page_warns_that_the_answer_is_incomplete_when_a_step_failed() -> None:
    failure = (
        "Data Analyst Execution Failed on 'percentage_point_spread': percentage_point_spread "
        "requires rate or percentage inputs"
    )
    steps = [
        PlanStep(step_id=i, description="", assigned_agent="data_analyst", tool_name="x",
                 status=StepStatus.COMPLETED)
        for i in (1, 2)
    ] + [
        PlanStep(step_id=3, description="", assigned_agent="data_analyst",
                 tool_name="percentage_point_spread", status=StepStatus.FAILED,
                 result_summary=failure)
    ]  # fmt: skip
    turn = RunResult("How did Toronto shelter prices change, compared with all items?")
    turn.plan = QueryPlan(objective="GT-12", steps=tuple(steps), active_step_id=3)
    for vector, change in (("v41692889", -0.47), ("v41692888", 2.14)):
        rows = {"obs_date": "2026-08-01", "lag_value": 1.0, "change_pct": change}
        turn.analyses.append(AnalysisResult("yoy_point_to_point", artifact(vector, rows)))
    turn.verification = {
        "passed": True,
        "verdicts": [verdict("v41692889", True), verdict("v41692888", True)],
    }
    at = page_with(turn)

    assert not at.exception
    assert [e.value for e in at.error] == [failure]
    assert not at.success
    (banner,) = at.warning
    assert banner.value.startswith("All cited series verified (2 of 2), but a step failed")
    assert "the answer is incomplete" in banner.value
    assert " ".join(m.value for m in at.markdown).count("✅ verified") == 2


# Issue #109: a significance question that no step answered must not show a plain green banner.
def _m2_turn(*analyses: AnalysisResult) -> RunResult:
    turn = RunResult(
        "Were the 12-month changes in the unemployment rate in Ontario and Alberta "
        "statistically meaningful?"
    )
    turn.analyses.extend(analyses)
    turn.verification = {
        "passed": True,
        "verdicts": [
            verdict(v, True) for v in ("v2063949", "v2064516", "v101887840", "v101889100")
        ],
    }
    return turn


def test_page_says_significance_was_not_assessed_when_no_step_tested_it() -> None:
    """The M2 follow-up as it ran on 2026-11-17: two year-over-year changes, no SE step."""
    change = {"obs_date": "2026-10-01", "current_value": 7.3, "lag_value": 7.6}
    turn = _m2_turn(
        AnalysisResult("yoy_point_to_point", artifact("v2063949", change), "Ontario"),
        AnalysisResult("yoy_point_to_point", artifact("v2064516", change), "Alberta"),
    )
    assert turn.significance_not_assessed
    at = page_with(turn)

    assert not at.exception
    assert not at.success
    (banner,) = at.warning
    assert banner.value.startswith("All cited series verified (4 of 4), but the question asks")
    assert "Significance was not assessed." in banner.value


def test_page_shows_verified_when_a_step_tested_significance() -> None:
    tested = {
        "obs_date": "2026-10-01",
        "lag_value": 7.6,
        "change_absolute": -0.3,
        "standard_error": 0.3,
        "change_in_se": -1.0,
        "significant_68": False,
    }
    turn = _m2_turn(
        AnalysisResult("change_vs_standard_error", artifact("v2063949", tested), "Ontario"),
        AnalysisResult("change_vs_standard_error", artifact("v2064516", tested), "Alberta"),
    )
    assert not turn.significance_not_assessed
    at = page_with(turn)

    assert not at.exception
    assert at.success and not at.warning
    assert result_figure(turn.analyses) is not None  # charted as change in standard errors


def test_page_lists_a_missing_prior_and_unassessed_significance_together() -> None:
    no_prior = {"obs_date": "2026-10-01", "current_value": 7.3, "lag_value": None}
    turn = _m2_turn(AnalysisResult("yoy_point_to_point", artifact("v2063949", no_prior), "Ontario"))
    at = page_with(turn)
    (banner,) = at.warning
    assert "comparison prior period is missing for: Ontario (v2063949)" in banner.value
    assert "Significance was not assessed." in banner.value


def test_page_shows_unassessed_significance_under_a_failed_verification() -> None:
    turn = _m2_turn()
    turn.verification = {"passed": False, "verdicts": [verdict("v2063949", False, "mismatch")]}
    at = page_with(turn)
    assert at.error
    assert any("Significance was not assessed." in w.value for w in at.warning)


@pytest.mark.parametrize(
    ("question", "asks"),
    [
        ("Were those changes statistically meaningful?", True),
        ("Is the drop in Ontario's unemployment rate significant?", True),
        ("What is the margin of error on that estimate?", True),
        ("Ces variations sont-elles statistiquement significatives?", True),
        ("Quelle est la marge d’erreur?", True),
        ("What was Ontario's unemployment rate in October 2026?", False),
        ("Was that a meaningful drop in housing starts?", False),
    ],
)
def test_significance_questions_are_recognised(question: str, asks: bool) -> None:
    assert asks_for_significance(question) is asks


# ---------------------------------------------------------------------------------------------
# Issue #102: French question language note, French series titles, and spread unit axis labels
# ---------------------------------------------------------------------------------------------


def _citation(
    vector_id: str,
    title_en: str,
    title_fr: str | None = None,
    *,
    table_id: str = "13-10-0837-01",
    period: str = "2024",
) -> CitationEnvelope:
    return CitationEnvelope(
        publisher="Statistics Canada",
        core=CoreVerificationTuple(table_id=table_id, vector_id=vector_id, reference_period=period),
        enrichment=MetadataEnrichment(
            coordinate=None,
            release_or_revision_date=None,
            bilingual_title=BilingualTitle(en=title_en, fr=title_fr),
            canonical_url=f"https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid={table_id}",
        ),
    )


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        (
            "Quelle est l'espérance de vie à la naissance des femmes et des hommes au Canada, "
            "et comment l'écart a-t-il évolué depuis 2010?",
            "fr",
        ),
        ("Ces variations sont-elles statistiquement significatives?", "fr"),
        ("Quelle est la marge d’erreur?", "fr"),
        ("Quel est le taux de chomage au Quebec?", "fr"),
        ("Combien de logements ont ete mis en chantier en 2025?", "fr"),
        ("Taux de chômage au Canada?", "fr"),
        ("What was the unemployment rate in Montréal and Québec in 2025?", "en"),
        ("What is the CPI in Côte-Saint-Luc?", "en"),
        ("What is the de facto unemployment rate in La Tuque?", "en"),
        ("How did shelter prices in Toronto change year over year?", "en"),
    ],
)
def test_question_language_detects_french_and_keeps_english(question: str, expected: str) -> None:
    assert question_language(question) == expected


def test_page_shows_english_reply_note_and_french_titles_for_french_question() -> None:
    """Issue #102 (H1): French questions show an English-reply note and prefer French titles."""
    h1_question = (
        "Quelle est l'espérance de vie à la naissance des femmes et des hommes au Canada, "
        "et comment l'écart a-t-il évolué depuis 2010?"
    )
    cit_f = _citation(
        "v1300144496",
        "Life expectancy at birth, females",
        "Espérance de vie à la naissance, femmes",
    )
    cit_m = _citation(
        "v1300144487",
        "Life expectancy at birth, males",
        None,  # missing French title -> falls back cleanly to English
    )
    turn = RunResult(h1_question)
    turn.series.extend(
        [
            FetchedSeries(
                "table_a",
                "v1300144496",
                "Years",
                (row("2024", 84.29),),
                label="Female life expectancy",
            ),
            FetchedSeries(
                "table_b",
                "v1300144487",
                "Years",
                (row("2024", 80.03),),
                label="Male life expectancy",
            ),
        ]
    )
    turn.citations.extend([cit_f, cit_m])
    spread_art = SQLArtifact(
        source_series_id="v1300144496",
        sql_query="SELECT 1",
        row_count=1,
        rows=({"obs_date": "2024", "spread_pp": 4.26},),
        citations=(cit_f, cit_m),
    )
    yoy_art = SQLArtifact(
        source_series_id="v1300144496",
        sql_query="SELECT 1",
        row_count=1,
        rows=({"obs_date": "2024", "change_pct": 0.5},),
        citations=(cit_f,),
    )
    turn.analyses.append(AnalysisResult("percentage_point_spread", spread_art, "Female-male gap"))
    turn.verification = {
        "passed": True,
        "verdicts": [verdict("v1300144496", True), verdict("v1300144487", True)],
    }

    # Unit checks on display helpers
    shown_series = display_series(turn)
    assert shown_series[0].name == "Espérance de vie à la naissance, femmes (v1300144496)"
    assert shown_series[1].name == "Male life expectancy (v1300144487)"
    assert display_analyses(turn)[0].label == "Female-male gap"  # multi-series label preserved

    single_turn = RunResult(h1_question)
    single_turn.citations.append(cit_f)
    single_turn.analyses.append(AnalysisResult("yoy_point_to_point", yoy_art, "Female LE"))
    assert display_analyses(single_turn)[0].label == "Espérance de vie à la naissance, femmes"

    # Rendered Streamlit page checks
    at = page_with(turn)
    assert not at.exception
    info_texts = [info.value for info in at.info]
    assert any("Réponse en anglais" in t and "Reply is in English" in t for t in info_texts)
    md_text = " ".join(m.value for m in at.markdown)
    assert "Espérance de vie à la naissance, femmes" in md_text
    assert "Life expectancy at birth, males" in md_text  # fallback when fr is None


def test_page_english_question_has_no_english_reply_note_and_keeps_english_titles() -> None:
    """Issue #102: English questions stay unchanged even when French titles exist."""
    cit = _citation(
        "v1300144496",
        "Life expectancy at birth, females",
        "Espérance de vie à la naissance, femmes",
    )
    turn = RunResult("What is female life expectancy at birth in Canada?")
    turn.series.append(
        FetchedSeries(
            "table_a",
            "v1300144496",
            "Years",
            (row("2024", 84.29),),
            label="Female life expectancy",
        )
    )
    turn.citations.append(cit)
    turn.verification = {"passed": True, "verdicts": [verdict("v1300144496", True)]}

    assert display_series(turn)[0].name == "Female life expectancy (v1300144496)"

    at = page_with(turn)
    assert not at.exception
    info_texts = [info.value for info in at.info]
    assert not any("Réponse en anglais" in t or "Reply is in English" in t for t in info_texts)
    md_text = " ".join(m.value for m in at.markdown)
    assert "Life expectancy at birth, females" in md_text
    assert "Espérance de vie à la naissance, femmes" not in md_text


@pytest.mark.parametrize(
    ("unit", "expected"),
    [
        ("%", "Spread (percentage points)"),
        ("Percent", "Spread (percentage points)"),
        ("percentage", "Spread (percentage points)"),
        ("Years", "Spread (years)"),
        ("years", "Spread (years)"),
        ("Canadian dollars", "Spread (Canadian dollars)"),
        ("<b>years</b>", "Spread (&lt;b&gt;years&lt;/b&gt;)"),
        (None, "Spread"),
        ("", "Spread"),
        ("   ", "Spread"),
    ],
)
def test_spread_axis_title_maps_units(unit: str | None, expected: str) -> None:
    assert spread_axis_title(unit) == expected


def test_result_figure_derives_spread_axis_label_from_unit() -> None:
    """Issue #102: percentage_point_spread axis follows the input unit instead of hardcoding pp."""
    spread_row = {"obs_date": "2024", "spread_pp": 4.26}

    # 1. Percent inputs -> "Spread (percentage points)"
    pct_art = SQLArtifact(
        source_series_id="v1",
        sql_query="SELECT 1",
        row_count=1,
        rows=(spread_row,),
        metadata={"unit": "Percent"},
    )
    pct_fig = result_figure([AnalysisResult("percentage_point_spread", pct_art, "Rate gap")])
    assert pct_fig is not None
    assert pct_fig.layout.yaxis.title.text == "Spread (percentage points)"

    # 1b. compare="change" metadata -> "Spread (percentage points)"
    chg_art = SQLArtifact(
        source_series_id="v1",
        sql_query="SELECT 1",
        row_count=1,
        rows=(spread_row,),
        metadata={"compare": "change"},
    )
    chg_fig = result_figure([AnalysisResult("percentage_point_spread", chg_art, "Change gap")])
    assert chg_fig is not None
    assert chg_fig.layout.yaxis.title.text == "Spread (percentage points)"

    # 2. Year inputs via fetched series -> "Spread (years)" (H1 case)
    years_art = artifact("v1300144496", spread_row)
    years_series = [
        series("v1300144496", "Years", row("2024", 84.29)),
        series("v1300144487", "Years", row("2024", 80.03)),
    ]
    years_fig = result_figure(
        [AnalysisResult("percentage_point_spread", years_art, "Female-male gap")],
        series=years_series,
    )
    assert years_fig is not None
    assert years_fig.layout.yaxis.title.text == "Spread (years)"

    # 3. Unknown unit (no metadata, no series) -> neutral "Spread"
    unknown_fig = result_figure([AnalysisResult("percentage_point_spread", years_art, "Gap")])
    assert unknown_fig is not None
    assert unknown_fig.layout.yaxis.title.text == "Spread"

    # 4. Mixed units across inputs -> neutral "Spread"
    mixed_series = [
        series("v1300144496", "Years", row("2024", 84.29)),
        series("v1300144487", "%", row("2024", 5.0)),
    ]
    mixed_art = SQLArtifact(
        source_series_id="v1300144496",
        sql_query="SELECT 1",
        row_count=1,
        rows=(spread_row,),
        citations=(
            _citation("v1300144496", "A"),
            _citation("v1300144487", "B"),
        ),
    )
    mixed_fig = result_figure(
        [AnalysisResult("percentage_point_spread", mixed_art, "Mixed gap")],
        series=mixed_series,
    )
    assert mixed_fig is not None
    assert mixed_fig.layout.yaxis.title.text == "Spread"

    # 5. One of two series lacks a unit -> neutral "Spread"
    partial_series = [
        series("v1300144496", "Years", row("2024", 84.29)),
        series("v1300144487", None, row("2024", 80.03)),
    ]
    partial_fig = result_figure(
        [AnalysisResult("percentage_point_spread", mixed_art, "Partial unit gap")],
        series=partial_series,
    )
    assert partial_fig is not None
    assert partial_fig.layout.yaxis.title.text == "Spread"

    # 6. Recipe output when one input has "Years" and the other has no unit -> no metadata unit,
    #    and axis label is plain "Spread"
    years_tbl = pa.Table.from_pydict(
        {"date": ["2024"], "value": [84.29]},
        metadata={b"unit": b"Years"},
    )
    unitless_tbl = pa.Table.from_pydict({"date": ["2024"], "value": [80.03]})
    one_known_art = percentage_point_spread(years_tbl, unitless_tbl, validate_units=False)
    assert "unit" not in one_known_art.metadata
    one_known_fig = result_figure(
        [AnalysisResult("percentage_point_spread", one_known_art, "One-unit gap")],
        series=partial_series,
    )
    assert one_known_fig is not None
    assert one_known_fig.layout.yaxis.title.text == "Spread"
