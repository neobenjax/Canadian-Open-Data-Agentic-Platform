# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownVariableType=false
"""LangGraph 0.2+ Data Analyst Node implementation.

Executes exact DuckDB SQL math over in-memory Arrow tables without LLM mental math.
Produces typed SQLArtifacts with Two-Tier Citation Envelopes and data quality warnings,
appends verified AgentMessages, and advances QueryPlan steps.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import pyarrow as pa

from candata_agent.analyst import recipes
from candata_agent.analyst.sandbox import ExecutionTimeoutError, SandboxedDuckDB
from candata_agent.state import (
    AgentMessage,
    AgentState,
    MessageRole,
    PlanStep,
    SQLArtifact,
    StepStatus,
)
from candata_mcp.citation import CitationEnvelope

DEFAULT_ANALYST_TIMEOUT_SECONDS: float = 5.0
MAX_ANALYST_TIMEOUT_SECONDS: float = 30.0

KNOWN_RECIPES = {
    "annual_inflation_rate",
    "yoy_point_to_point",
    "percentage_point_spread",
    "real_wage_change",
    "change_vs_standard_error",
    "affordability_burden_ratio",
    "multi_year_cagr",
    "cross_geography_ranking",
    "calendar_year_aggregation",
    "discrete_regime_change_counter",
}


def _convert_to_arrow_table(data: Any) -> pa.Table:
    """Convert input data (pa.Table, list of dicts, or dict of lists) into a PyArrow Table."""
    if isinstance(data, pa.Table):
        return data
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return pa.Table.from_pylist(data)
    if isinstance(data, dict):
        return pa.Table.from_pydict(data)
    raise TypeError(f"Cannot convert data of type {type(data)} to PyArrow Table.")


def _resolve_table(
    tool_args: dict[str, Any],
    scratchpad: dict[str, Any],
    key: str = "table",
    fallback_key: str = "series_table",
) -> pa.Table:
    """Resolve and convert table argument with explicit None checks."""
    raw = tool_args.get(key)
    slot_used = fallback_key
    if raw is None:
        raw = scratchpad.get(fallback_key)
    else:
        slot_used = key
    if raw is None:
        raise ValueError(f"Required data table '{key}' (or fallback '{fallback_key}') not found.")
    tbl = _convert_to_arrow_table(raw)
    # Enrich table metadata with slot source and unit if present in scratchpad
    unit = scratchpad.get(f"{slot_used}_unit")
    source = scratchpad.get(f"{slot_used}_source")
    meta = dict(tbl.schema.metadata or {})
    changed = False
    if unit is not None and b"unit" not in meta:
        meta[b"unit"] = str(unit).encode("utf-8")
        changed = True
    if source is not None and b"vector_id" not in meta and b"series_id" not in meta:
        meta[b"vector_id"] = str(source).encode("utf-8")
        changed = True
    if changed:
        tbl = tbl.replace_schema_metadata(meta)
    return tbl


def _slot(tool_args: dict[str, Any]) -> str:
    """The scratchpad slot a single-series recipe reads (set by the Supervisor's plan)."""
    return str(tool_args.get("slot", "series_table"))


def _changes(
    table: pa.Table, tool_args: dict[str, Any], date_col: str, value_col: str
) -> tuple[pa.Table, str]:
    """Each period's % change in ``table``, as yoy_point_to_point computes it (#112).

    Periods without a prior value are left out, so the spread is only taken where both series
    have a change. The result is marked as a percentage for the spread's rate check.
    """
    interval = tool_args.get("interval_years")
    rows, sql = recipes.yoy_point_to_point(
        table,
        date_col=date_col,
        value_col=value_col,
        lag=int(tool_args.get("lag") or 12),
        interval_years=int(interval) if interval is not None else None,
    )
    kept = [
        {"obs_date": str(r["obs_date"]), "change_pct": float(r["change_pct"])}
        for r in rows
        if r.get("change_pct") is not None
    ]
    schema = pa.schema(
        [("obs_date", pa.string()), ("change_pct", pa.float64())], metadata={b"unit": b"percent"}
    )
    return pa.Table.from_pylist(kept, schema=schema), sql


def _inspect_data_quality(table: pa.Table | None) -> list[str]:
    """Inspect Arrow table columns for data quality/suppression flags."""
    warnings: list[str] = []
    if table is None:
        return warnings

    if "status_code" in table.column_names:
        col = table["status_code"]
        suppressed = False
        for val in col:
            v_str = str(val.as_py()) if val.is_valid else ""
            if v_str in ("1", "suppressed", "x", "X"):
                suppressed = True
                break
        if suppressed:
            warnings.append(
                "StatCan data suppression flag: status_code=1 (suppressed data encountered)"
            )

    if "symbol_code" in table.column_names:
        col = table["symbol_code"]
        caution = False
        for val in col:
            v_str = str(val.as_py()) if val.is_valid else ""
            if v_str in ("2", "B", "E", "use with caution"):
                caution = True
                break
        if caution:
            warnings.append(
                "StatCan data quality flag: symbol_code=2 "
                "(use with caution: high sampling variability)"
            )

    return warnings


def _extract_series_id(
    tool_args: dict[str, Any],
    table: pa.Table | None,
    citation: CitationEnvelope | None,
) -> str:
    """Extract and strictly validate series or vector ID adhering to Guardrail 6."""
    candidate = tool_args.get("series_id") or tool_args.get("vector_id")
    if not candidate and table is not None and table.schema.metadata:
        meta = table.schema.metadata
        for key in (b"vector_id", b"series_id", b"seriesId", b"vectorId"):
            if key in meta:
                candidate = meta[key].decode("utf-8")
                break
    if not candidate and citation is not None:
        candidate = citation.core.vector_id

    candidate_str = str(candidate).strip() if candidate else ""
    if not candidate_str or candidate_str in ("series_primary", "v0", "0", "None"):
        raise ValueError(
            "Missing or invalid series/vector identifier. Strict identifier validation is "
            "mandatory per Guardrail 6 (bogus defaults like 'series_primary' or 'v0' are rejected)."
        )
    return candidate_str


def _optional_table_series_id(table: pa.Table | None) -> str | None:
    """Extract optional series/vector/table identifier from PyArrow schema metadata."""
    if table is not None and table.schema.metadata:
        meta = table.schema.metadata
        for key in (b"vector_id", b"series_id", b"seriesId", b"vectorId", b"table_id"):
            if key in meta:
                val = meta[key].decode("utf-8").strip()
                if val and val not in ("series_primary", "v0", "0", "None"):
                    return val
    return None


def _match_citation_by_id(
    pool: Sequence[CitationEnvelope],
    candidate_id: str | None,
) -> CitationEnvelope | None:
    """Find a citation envelope matching candidate_id by vector_id or table_id."""
    if not candidate_id:
        return None
    for c in pool:
        if c.core.vector_id == candidate_id or c.core.table_id == candidate_id:
            return c
    return None


def _resolve_citation(
    tool_args: dict[str, Any],
    state: AgentState,
    candidate_id: str | None = None,
) -> CitationEnvelope | None:
    """Resolve Two-Tier Citation Envelope from arguments or state by ID."""
    raw_cit = tool_args.get("citation") or state.scratchpad.get("citation")
    if isinstance(raw_cit, CitationEnvelope):
        return raw_cit
    if candidate_id:
        return _match_citation_by_id(state.citations, candidate_id)
    if len(state.citations) == 1:
        return state.citations[0]
    return None


def _resolve_dual_citations(
    tool_args: dict[str, Any],
    state: AgentState,
    key_a: str,
    key_b: str,
    id_a: str | None = None,
    id_b: str | None = None,
    *,
    label_a: str = "series_a",
    label_b: str = "series_b",
    recipe_name: str = "dual_series",
) -> tuple[CitationEnvelope, CitationEnvelope]:
    """Resolve both citation envelopes for multi-series recipes or fail loud."""
    cit_a = tool_args.get(key_a) or state.scratchpad.get(key_a)
    cit_b = tool_args.get(key_b) or state.scratchpad.get(key_b)

    resolved_a = cit_a if isinstance(cit_a, CitationEnvelope) else None
    resolved_b = cit_b if isinstance(cit_b, CitationEnvelope) else None

    candidate_pool: list[CitationEnvelope] = []
    for raw_citations in (tool_args.get("citations"), state.scratchpad.get("citations")):
        if raw_citations and isinstance(raw_citations, (list, tuple)):
            candidate_pool.extend(c for c in raw_citations if isinstance(c, CitationEnvelope))
    candidate_pool.extend(state.citations)

    if resolved_a is None:
        resolved_a = _match_citation_by_id(candidate_pool, id_a)

    if resolved_b is None:
        resolved_b = _match_citation_by_id(candidate_pool, id_b)

    missing: list[str] = []
    if resolved_a is None:
        missing.append(f"{label_a} ({id_a or 'no series ID provided'})")
    if resolved_b is None:
        missing.append(f"{label_b} ({id_b or 'no series ID provided'})")
    if missing:
        raise ValueError(
            f"Missing Tier 1 citation(s) for '{recipe_name}': {', '.join(missing)}. "
            "Dual-series recipes require verified provenance for both input series."
        )

    assert resolved_a is not None and resolved_b is not None
    return (resolved_a, resolved_b)


def _format_analyst_message(
    recipe_name: str,
    source_series_id: str,
    rows: list[dict[str, Any]],
    query: str,
    warnings: Sequence[str] = (),
) -> str:
    """Format a truthful, markdown-structured assistant summary of the analytical output."""
    header = (
        f"### 🧮 Data Analyst Execution: `{recipe_name}`\n"
        f"**Source Series / Identifier:** `{source_series_id}`\n\n"
    )

    warn_block = ""
    if warnings:
        warn_lines = "\n".join(f"> - {w}" for w in warnings)
        warn_block = f"> [!WARNING]\n{warn_lines}\n\n"

    if not rows:
        return header + warn_block + "_Calculation returned zero rows._\n"

    # Display preview table (up to 5 rows)
    preview = rows[:5]
    columns = list(preview[0].keys())
    col_headers = " | ".join(columns)
    col_divider = " | ".join(["---"] * len(columns))

    table_lines = [f"| {col_headers} |", f"| {col_divider} |"]
    for r in preview:
        vals = [str(r.get(c, "")) for c in columns]
        table_lines.append(f"| {' | '.join(vals)} |")

    table_md = "\n".join(table_lines)
    footer = f"\n\n_Computed via exact DuckDB SQL math ({len(rows)} total rows). Zero mental math._"
    return header + warn_block + table_md + footer


async def data_analyst_node(state: AgentState) -> dict[str, Any]:
    """LangGraph node executing deterministic DuckDB analytical recipes.

    Inspects active step in state.plan, retrieves target data from scratchpad,
    executes mathematical calculations without LLM mental math, emits SQLArtifact,
    and returns state update dictionary.
    """
    # 1. Resolve active step or fallback to scratchpad instruction
    active_step: PlanStep | None = None
    if state.plan and state.plan.active_step_id is not None:
        for s in state.plan.steps:
            if s.step_id == state.plan.active_step_id:
                active_step = s
                break

    tool_name = (
        active_step.tool_name
        if active_step and active_step.tool_name
        else state.scratchpad.get("tool_name", "custom_sql")
    )
    tool_args: dict[str, Any] = (
        active_step.tool_args
        if active_step and active_step.tool_args
        else state.scratchpad.get("tool_args", {})
    )

    # 2. Execute calculation based on recipe or raw sandboxed SQL
    rows: list[dict[str, Any]] = []
    executed_sql: str = ""
    warnings: list[str] = []
    metadata: dict[str, Any] = {}
    source_series_id: str = ""
    input_citation: CitationEnvelope | None = None
    input_citations: tuple[CitationEnvelope, ...] = ()

    timeout_seconds: float = DEFAULT_ANALYST_TIMEOUT_SECONDS

    try:
        raw_timeout = tool_args.get("timeout_seconds")
        if raw_timeout is None:
            raw_timeout = tool_args.get("timeout")
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool):
                raise ValueError(
                    f"timeout_seconds must be a positive finite number, got {raw_timeout!r}"
                )
            parsed_timeout = float(raw_timeout)
            if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
                raise ValueError(
                    f"timeout_seconds must be a positive finite number, got {raw_timeout!r}"
                )
            timeout_seconds = min(parsed_timeout, MAX_ANALYST_TIMEOUT_SECONDS)

        if tool_name not in KNOWN_RECIPES and tool_name not in ("custom_sql", "sql_query"):
            raise ValueError(
                f"Unknown data analyst recipe or tool '{tool_name}'. "
                f"Must be one of {sorted(KNOWN_RECIPES)} or 'custom_sql'."
            )

        # Pre-resolve citation if available
        raw_id = tool_args.get("series_id") or tool_args.get("vector_id")
        input_citation = _resolve_citation(tool_args, state, str(raw_id) if raw_id else None)
        if input_citation is not None:
            input_citations = (input_citation,)

        if tool_name == "annual_inflation_rate":
            table_data = _resolve_table(tool_args, state.scratchpad, fallback_key=_slot(tool_args))
            warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            expected = int(tool_args.get("expected_periods", 12))
            allow_part = bool(tool_args.get("allow_partial", False))
            rows, executed_sql = recipes.annual_inflation_rate(
                table_data,
                date_col=str(tool_args.get("date_col", "date")),
                value_col=str(tool_args.get("value_col", "value")),
                expected_periods=expected,
                allow_partial=allow_part,
            )
            metadata["derived_from_monthly"] = True

        elif tool_name == "yoy_point_to_point":
            table_data = _resolve_table(tool_args, state.scratchpad, fallback_key=_slot(tool_args))
            warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            int_years = tool_args.get("interval_years")
            rows, executed_sql = recipes.yoy_point_to_point(
                table_data,
                date_col=str(tool_args.get("date_col", "date")),
                value_col=str(tool_args.get("value_col", "value")),
                lag=int(tool_args.get("lag", 12)),
                interval_years=int(int_years) if int_years is not None else None,
            )

        elif tool_name == "percentage_point_spread":
            table_a = _resolve_table(
                tool_args, state.scratchpad, key="table_a", fallback_key="table_a"
            )
            table_b = _resolve_table(
                tool_args, state.scratchpad, key="table_b", fallback_key="table_b"
            )
            warnings.extend(_inspect_data_quality(table_a))
            warnings.extend(_inspect_data_quality(table_b))
            source_series_id = _extract_series_id(tool_args, table_a, input_citation)
            id_b = (
                str(tool_args.get("series_b_id") or tool_args.get("vector_id_b") or "").strip()
                or _optional_table_series_id(table_b)
                or str(state.scratchpad.get("table_b_source") or "").strip()
                or None
            )
            dual_cits = _resolve_dual_citations(
                tool_args,
                state,
                key_a="citation_a",
                key_b="citation_b",
                id_a=source_series_id,
                id_b=id_b,
                label_a=str(tool_args.get("series_a_name", "series_a")),
                label_b=str(tool_args.get("series_b_name", "series_b")),
                recipe_name="percentage_point_spread",
            )
            input_citations = dual_cits
            input_citation = dual_cits[0]
            date_col = str(tool_args.get("date_col", "date"))
            value_col = str(tool_args.get("value_col", "value"))
            change_sql = ""
            if tool_args.get("compare") == "change":
                # #112: a spread of two levels (CPI index points, dollars) is meaningless; take
                # each series' change first, then the spread between the two changes.
                table_a, sql_a = _changes(table_a, tool_args, date_col, value_col)
                table_b, sql_b = _changes(table_b, tool_args, date_col, value_col)
                if not set(table_a["obs_date"].to_pylist()) & set(table_b["obs_date"].to_pylist()):
                    raise ValueError(
                        "percentage_point_spread with compare='change': no period has a change "
                        "for both series; fetch the comparison period for both slots"
                    )
                date_col, value_col = "obs_date", "change_pct"
                change_sql = f"-- change of table_a\n{sql_a}\n-- change of table_b\n{sql_b}\n"
                metadata["compare"] = "change"
            recipe_art = recipes.percentage_point_spread(
                table_a,
                table_b,
                date_col=date_col,
                value_col=value_col,
                series_a_name=str(tool_args.get("series_a_name", "series_a")),
                series_b_name=str(tool_args.get("series_b_name", "series_b")),
                citations=input_citations,
                source_series_id=source_series_id,
            )
            rows = list(recipe_art.rows)
            executed_sql = change_sql + recipe_art.sql_query
            input_citations = recipe_art.citations
            input_citation = recipe_art.citation
            metadata.update(recipe_art.metadata)

        elif tool_name == "real_wage_change":
            wage_tbl = _resolve_table(
                tool_args, state.scratchpad, key="wage_table", fallback_key="table_a"
            )
            cpi_tbl = _resolve_table(
                tool_args, state.scratchpad, key="cpi_table", fallback_key="table_b"
            )
            warnings.extend(_inspect_data_quality(wage_tbl))
            warnings.extend(_inspect_data_quality(cpi_tbl))
            source_series_id = _extract_series_id(tool_args, wage_tbl, input_citation)
            cpi_id = (
                str(
                    tool_args.get("cpi_series_id")
                    or tool_args.get("series_b_id")
                    or tool_args.get("vector_id_b")
                    or ""
                ).strip()
                or _optional_table_series_id(cpi_tbl)
                or str(state.scratchpad.get("table_b_source") or "").strip()
                or None
            )
            dual_cits = _resolve_dual_citations(
                tool_args,
                state,
                key_a="citation_a",
                key_b="citation_b",
                id_a=source_series_id,
                id_b=cpi_id,
                label_a="wage",
                label_b="cpi",
                recipe_name="real_wage_change",
            )
            input_citations = dual_cits
            input_citation = dual_cits[0]
            recipe_art = recipes.real_wage_change(
                wage_tbl,
                cpi_tbl,
                date_col=str(tool_args.get("date_col", "date")),
                wage_val_col=str(tool_args.get("wage_val_col", "value")),
                cpi_val_col=str(tool_args.get("cpi_val_col", "value")),
                base_date=tool_args.get("base_date"),
                citations=input_citations,
                source_series_id=source_series_id,
            )
            rows = list(recipe_art.rows)
            executed_sql = recipe_art.sql_query
            input_citations = recipe_art.citations
            input_citation = recipe_art.citation

        elif tool_name == "change_vs_standard_error":
            est_slot = str(tool_args.get("estimate_slot", "table_a"))
            se_slot = str(tool_args.get("standard_error_slot", "table_b"))
            est_tbl = _resolve_table(
                tool_args, state.scratchpad, key=est_slot, fallback_key=est_slot
            )
            se_tbl = _resolve_table(tool_args, state.scratchpad, key=se_slot, fallback_key=se_slot)
            warnings.extend(_inspect_data_quality(est_tbl))
            warnings.extend(_inspect_data_quality(se_tbl))
            source_series_id = _extract_series_id(tool_args, est_tbl, input_citation)
            se_id = (
                str(tool_args.get("standard_error_series_id") or "").strip()
                or _optional_table_series_id(se_tbl)
                or None
            )
            dual_cits = _resolve_dual_citations(
                tool_args,
                state,
                key_a="citation_a",
                key_b="citation_b",
                id_a=source_series_id,
                id_b=se_id,
                label_a="estimate",
                label_b="standard_error",
                recipe_name="change_vs_standard_error",
            )
            recipe_art = recipes.change_vs_standard_error(
                est_tbl,
                se_tbl,
                change_period=str(tool_args.get("change_period", "year_over_year")),
                date_col=str(tool_args.get("date_col", "date")),
                value_col=str(tool_args.get("value_col", "value")),
                citations=dual_cits,
                source_series_id=source_series_id,
            )
            rows = list(recipe_art.rows)
            executed_sql = recipe_art.sql_query
            input_citations = recipe_art.citations
            input_citation = recipe_art.citation

        elif tool_name == "affordability_burden_ratio":
            rent_tbl = _resolve_table(
                tool_args, state.scratchpad, key="rent_table", fallback_key="rent_table"
            )
            inc_tbl = _resolve_table(
                tool_args, state.scratchpad, key="income_table", fallback_key="income_table"
            )
            warnings.extend(_inspect_data_quality(rent_tbl))
            warnings.extend(_inspect_data_quality(inc_tbl))
            source_series_id = _extract_series_id(tool_args, rent_tbl, input_citation)
            income_id = (
                str(
                    tool_args.get("income_series_id") or tool_args.get("income_vector_id") or ""
                ).strip()
                or _optional_table_series_id(inc_tbl)
                or str(state.scratchpad.get("income_table_source") or "").strip()
                or None
            )
            dual_cits = _resolve_dual_citations(
                tool_args,
                state,
                key_a="rent_citation",
                key_b="income_citation",
                id_a=source_series_id,
                id_b=income_id,
                label_a="rent",
                label_b="income",
                recipe_name="affordability_burden_ratio",
            )
            input_citations = dual_cits
            input_citation = dual_cits[0]
            recipe_art = recipes.affordability_burden_ratio(
                rent_tbl,
                inc_tbl,
                rent_date_col=str(tool_args.get("rent_date_col", "date")),
                rent_val_col=str(tool_args.get("rent_val_col", "value")),
                income_date_col=str(tool_args.get("income_date_col", "date")),
                income_val_col=str(tool_args.get("income_val_col", "value")),
                citations=input_citations,
                source_series_id=source_series_id,
            )
            rows = list(recipe_art.rows)
            executed_sql = recipe_art.sql_query
            input_citations = recipe_art.citations
            input_citation = recipe_art.citation

        elif tool_name == "multi_year_cagr":
            source_series_id = _extract_series_id(tool_args, None, input_citation)
            cagr_res, executed_sql = recipes.multi_year_cagr(
                start_val=float(tool_args["start_val"]),
                end_val=float(tool_args["end_val"]),
                num_years=float(tool_args["num_years"]),
                start_date=tool_args.get("start_date"),
                end_date=tool_args.get("end_date"),
            )
            rows = [cagr_res]

        elif tool_name == "cross_geography_ranking":
            table_data = _resolve_table(tool_args, state.scratchpad)
            warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            rows, executed_sql = recipes.cross_geography_ranking(
                table_data,
                geo_col=str(tool_args.get("geo_col", "geography")),
                value_col=str(tool_args.get("value_col", "value")),
                date_filter=tool_args.get("date_filter"),
            )

        elif tool_name == "calendar_year_aggregation":
            table_data = _resolve_table(tool_args, state.scratchpad, fallback_key=_slot(tool_args))
            warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            expected = int(tool_args.get("expected_periods", 12))
            allow_part = bool(tool_args.get("allow_partial", False))
            rows, executed_sql = recipes.calendar_year_aggregation(
                table_data,
                date_col=str(tool_args.get("date_col", "date")),
                value_col=str(tool_args.get("value_col", "value")),
                agg_func=str(tool_args.get("agg_func", "SUM")),
                expected_periods=expected,
                allow_partial=allow_part,
            )

        elif tool_name == "discrete_regime_change_counter":
            table_data = _resolve_table(tool_args, state.scratchpad, fallback_key=_slot(tool_args))
            warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            regime_res, executed_sql = recipes.discrete_regime_change_counter(
                table_data,
                date_col=str(tool_args.get("date_col", "date")),
                value_col=str(tool_args.get("value_col", "value")),
                year=tool_args["year"],
            )
            rows = [regime_res]

        else:
            # Custom / Free-form SQL query executed in sandbox
            custom_query = str(tool_args.get("query") or state.scratchpad.get("query", ""))
            raw_table = (
                tool_args.get("table")
                if tool_args.get("table") is not None
                else state.scratchpad.get("series_table")
            )
            table_name = str(tool_args.get("table_name", "series_table"))
            table_data = None
            if raw_table is not None:
                table_data = _convert_to_arrow_table(raw_table)
                warnings.extend(_inspect_data_quality(table_data))
            source_series_id = _extract_series_id(tool_args, table_data, input_citation)
            with SandboxedDuckDB() as db:
                if table_data is not None:
                    db.register_table(table_name, table_data)
                rows = await db.execute_async(
                    query=custom_query,
                    timeout_seconds=timeout_seconds,
                )
            executed_sql = custom_query

        # If calculation contains warnings, bubble them up
        # For comparison recipes (e.g. yoy_point_to_point), rows are ordered DESC by date.
        # The primary comparison is the latest/target row (rows[0]). If rows[0] lacks lag_value,
        # the comparison prior period is missing and change cannot be calculated.
        if tool_name in ("yoy_point_to_point", "change_vs_standard_error"):
            if rows and rows[0].get("warning"):
                w = rows[0].get("warning")
                if w and str(w) not in warnings:
                    warnings.append(str(w))
        else:
            for r in rows:
                w = r.get("warning")
                if w and str(w) not in warnings:
                    warnings.append(str(w))

    except ExecutionTimeoutError as exc:
        timeout_msg = f"SQL execution timed out after {timeout_seconds}s: {exc}"
        failed_message = AgentMessage(
            role=MessageRole.ASSISTANT,
            content=f"❌ {timeout_msg}",
            name="data_analyst",
        )

        updated_plan = state.plan
        warning_msg = (
            f"Step {active_step.step_id} timed out"
            if active_step is not None
            else "SQL execution timed out"
        )
        if state.plan and active_step:
            new_steps: list[PlanStep] = []
            for s in state.plan.steps:
                if s.step_id == active_step.step_id:
                    new_steps.append(
                        s.model_copy(
                            update={
                                "status": StepStatus.FAILED,
                                "result_summary": timeout_msg,
                                "error": timeout_msg,
                            }
                        )
                    )
                else:
                    new_steps.append(s)
            updated_plan = state.plan.model_copy(update={"steps": tuple(new_steps)})

        return {
            "messages": (*state.messages, failed_message),
            "plan": updated_plan,
            "warnings": (*state.warnings, warning_msg),
            "scratchpad": {**state.scratchpad, "last_analyst_error": timeout_msg},
        }

    except Exception as exc:
        error_msg = f"Data Analyst Execution Failed on '{tool_name}': {exc}"
        failed_message = AgentMessage(
            role=MessageRole.ASSISTANT,
            content=f"❌ {error_msg}",
            name="data_analyst",
        )

        updated_plan = state.plan
        if state.plan and active_step:
            new_steps: list[PlanStep] = []
            for s in state.plan.steps:
                if s.step_id == active_step.step_id:
                    new_steps.append(
                        s.model_copy(
                            update={
                                "status": StepStatus.FAILED,
                                "result_summary": error_msg,
                                "error": error_msg,
                            }
                        )
                    )
                else:
                    new_steps.append(s)
            updated_plan = state.plan.model_copy(update={"steps": tuple(new_steps)})

        return {
            "messages": (*state.messages, failed_message),
            "plan": updated_plan,
            "scratchpad": {**state.scratchpad, "last_analyst_error": error_msg},
        }

    # 3. Build immutable SQLArtifact with citation lineage & quality warnings
    artifact = SQLArtifact(
        source_series_id=source_series_id,
        sql_query=executed_sql,
        row_count=len(rows),
        rows=tuple(rows),
        citation=input_citation,
        citations=input_citations,
        warnings=tuple(warnings),
        metadata=metadata,
    )

    # 4. Synthesize structured message
    summary_text = _format_analyst_message(
        tool_name, source_series_id, rows, executed_sql, warnings
    )
    analyst_message = AgentMessage(
        role=MessageRole.ASSISTANT,
        content=summary_text,
        name="data_analyst",
    )

    # 5. Advance Plan if present
    updated_plan = state.plan
    if state.plan and active_step:
        new_steps: list[PlanStep] = []
        next_step_id: int | None = None
        current_idx = -1

        for i, s in enumerate(state.plan.steps):
            if s.step_id == active_step.step_id:
                current_idx = i
                new_steps.append(
                    s.model_copy(
                        update={
                            "status": StepStatus.COMPLETED,
                            "result_summary": f"Calculated {len(rows)} records via {tool_name}",
                        }
                    )
                )
            else:
                new_steps.append(s)

        if current_idx != -1 and current_idx + 1 < len(state.plan.steps):
            next_step_id = state.plan.steps[current_idx + 1].step_id

        all_completed = all(s.status == StepStatus.COMPLETED for s in new_steps)
        updated_plan = state.plan.model_copy(
            update={
                "steps": tuple(new_steps),
                "active_step_id": next_step_id,
                "completed": all_completed,
            }
        )

    # 6. Return state delta
    return {
        "sql_artifacts": (*state.sql_artifacts, artifact),
        "messages": (*state.messages, analyst_message),
        "plan": updated_plan,
        "scratchpad": {
            **state.scratchpad,
            "last_analysis_rows": rows,
            "last_analysis_recipe": tool_name,
        },
    }
