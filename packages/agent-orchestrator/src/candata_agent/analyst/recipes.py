"""Deterministic Mathematical and Economic Recipe Library for CanData-MCP Data Analyst.

Implements the 8 core Canadian macroeconomic and housing recipes verified against
the GTA Housing Ground-Truth Benchmark (gta_ground_truth_v1.md):
1. annual_inflation_rate (calendar-year average of monthly index values)
2. yoy_point_to_point (calendar temporal self-join for single months, annual or Dec-to-Dec)
3. percentage_point_spread (rate difference in 'pp' and 'bps')
4. affordability_burden_ratio (annual shelter rent vs annual median income)
5. multi_year_cagr (compound annual growth rate)
6. cross_geography_ranking (ranking and gap analysis across CMAs/provinces)
7. calendar_year_aggregation (calendar-year flow sum from monthly series)
8. discrete_regime_change_counter (discrete policy rate change count and range)

Also: real_wage_change (#101) and change_vs_standard_error (#109, significance of a change).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pyarrow as pa

from candata_agent.analyst.sandbox import SandboxedDuckDB
from candata_agent.state import SQLArtifact
from candata_mcp.citation import CitationEnvelope


def annual_inflation_rate(
    table: pa.Table,
    *,
    date_col: str = "date",
    value_col: str = "value",
    expected_periods: int = 12,
    allow_partial: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Calculate annual inflation rate from monthly CPI by averaging 12 monthly index values.

    Directly powers GTA Ground-Truth GT-10 and GT-11.
    Handles data suppression (e.g. 9/12 observed months) by flagging incomplete years
    and omitting partial rates unless allow_partial is True.
    """
    view_name = "monthly_series"
    clean_date = date_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')

    query = f"""
    WITH annual_agg AS (
        SELECT
            strftime(TRY_CAST(substr("{clean_date}" || '-01-01', 1, 10) AS DATE), '%Y') AS cal_year,
            AVG("{clean_val}") AS raw_avg_index,
            COUNT("{clean_val}") AS observed_months
        FROM {view_name}
        WHERE "{clean_val}" IS NOT NULL
        GROUP BY cal_year
        HAVING COUNT("{clean_val}") >= 1
    ),
    annual_valid AS (
        SELECT
            cal_year,
            observed_months,
            CASE
                WHEN observed_months >= ? OR ? THEN ROUND(raw_avg_index, 4)
                ELSE NULL
            END AS avg_index,
            CASE
                WHEN observed_months >= ? OR ? THEN TRUE
                ELSE FALSE
            END AS complete,
            CASE
                WHEN observed_months < ? AND NOT ? THEN
                    'Incomplete year (' || observed_months::VARCHAR || '/' || ?::VARCHAR
                    || ' periods observed); suppressed or partial data '
                    || 'declined to avoid hallucination'
                ELSE NULL
            END AS warning
        FROM annual_agg
    ),
    yoy_calc AS (
        SELECT
            cal_year,
            avg_index,
            observed_months,
            complete,
            warning,
            LAG(avg_index, 1) OVER (ORDER BY cal_year ASC) AS prev_year_avg,
            CASE
                WHEN avg_index IS NULL
                     OR LAG(avg_index, 1) OVER (ORDER BY cal_year ASC) IS NULL
                THEN NULL
                ELSE ROUND(
                    ((avg_index - LAG(avg_index, 1) OVER (ORDER BY cal_year ASC)) /
                     NULLIF(LAG(avg_index, 1) OVER (ORDER BY cal_year ASC), 0)) * 100.0,
                    4
                )
            END AS annual_inflation_pct
        FROM annual_valid
    )
    SELECT
        cal_year,
        avg_index,
        observed_months,
        complete,
        warning,
        ROUND(prev_year_avg, 4) AS prev_year_avg,
        annual_inflation_pct,
        TRUE AS derived_from_monthly
    FROM yoy_calc
    ORDER BY cal_year DESC
    """
    params = [
        expected_periods,
        allow_partial,
        expected_periods,
        allow_partial,
        expected_periods,
        allow_partial,
        expected_periods,
    ]
    with SandboxedDuckDB() as db:
        db.register_table(view_name, table)
        rows = db.execute_sync(query, params)
    return rows, query.strip()


def yoy_point_to_point(
    table: pa.Table,
    *,
    date_col: str = "date",
    value_col: str = "value",
    lag: int = 12,
    interval_years: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Calculate point-to-point change using calendar temporal self-join.

    Directly powers GTA Ground-Truth GT-01, GT-06, and GT-12.
    Uses calendar temporal matching (INTERVAL) rather than physical row offset,
    preventing severe rate distortion when intermediate months are suppressed.
    Missing earlier periods evaluate to NULL rather than jumping across gaps.
    """
    view_name = "series_data"
    clean_date = date_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')

    if interval_years is not None:
        interval_expr = f"{int(interval_years)} YEAR"
    elif lag >= 12 and lag % 12 == 0:
        interval_expr = f"{int(lag // 12)} YEAR"
    else:
        interval_expr = f"{int(lag)} MONTH"

    query = f"""
    WITH normalized_series AS (
        SELECT
            "{clean_date}" AS obs_date,
            TRY_CAST(CASE
                WHEN LENGTH("{clean_date}") = 4 THEN "{clean_date}" || '-01-01'
                WHEN LENGTH("{clean_date}") = 7 THEN "{clean_date}" || '-01'
                ELSE "{clean_date}"
            END AS DATE) AS date_norm,
            "{clean_val}" AS val
        FROM {view_name}
        WHERE "{clean_val}" IS NOT NULL
    )
    SELECT
        curr.obs_date AS obs_date,
        ROUND(curr.val, 4) AS current_value,
        ROUND(prior.val, 4) AS lag_value,
        ROUND(curr.val - prior.val, 4) AS change_absolute,
        CASE
            WHEN prior.val IS NULL OR prior.val = 0 THEN NULL
            ELSE ROUND(((curr.val - prior.val) / prior.val) * 100.0, 4)
        END AS change_pct,
        CASE
            WHEN prior.val IS NULL THEN
                'Missing prior period value for comparison (lag_value is NULL)'
            ELSE NULL
        END AS warning
    FROM normalized_series curr
    LEFT JOIN normalized_series prior
        ON prior.date_norm = (
            CASE
                WHEN LENGTH(curr.obs_date) = 4 THEN (curr.date_norm - INTERVAL 1 YEAR)::DATE
                ELSE (curr.date_norm - INTERVAL {interval_expr})::DATE
            END
        )
    ORDER BY curr.date_norm DESC
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_name, table)
        rows = db.execute_sync(query)
    return rows, query.strip()


NON_RATE_UNITS = {
    "dollars",
    "canadian dollars",
    "constant dollars",
    "units",
    "persons",
    "tonnes",
    "index",
}


def _get_table_unit(table: pa.Table) -> str:
    """Extract unit string from table metadata if available."""
    if table.schema.metadata:
        for k, v in table.schema.metadata.items():
            k_str = k.decode("utf-8")
            if k_str.lower() in ("unit", "unit_name", "uom", "uom_name"):
                return v.decode("utf-8").strip()
    return ""


def _is_rate_or_percentage(unit_str: str, col_name: str) -> bool:
    """Determine whether a column or unit represents a rate or percentage."""
    col_lower = col_name.lower()
    if col_lower in ("change_pct", "spread_pp", "rate", "annual_inflation_pct", "cagr_pct"):
        return True
    if col_lower.endswith(("_pct", "_rate", "_pp", "_bps")):
        return True

    unit_clean = unit_str.strip().lower()
    if not unit_clean:
        return False

    if any(r in unit_clean for r in ("%", "percent", "percentage", "rate", "basis point", "bps")):
        return True

    return False


def _is_explicitly_incompatible(unit_str: str, col_name: str) -> bool:
    """Check if the unit explicitly indicates a raw level (dollar, index, count, unit)."""
    col_lower = col_name.lower()
    # A column computed as a percentage or spread is never incompatible
    if col_lower in (
        "change_pct",
        "spread_pp",
        "rate",
        "annual_inflation_pct",
        "cagr_pct",
    ) or col_lower.endswith(("_pct", "_rate", "_pp", "_bps")):
        return False

    unit_clean = unit_str.strip().lower()
    if not unit_clean:
        return False

    # Check for index (e.g. '2002=100', '1986=100', 'canada=100', 'index')
    if "=100" in unit_clean or "index" in unit_clean:
        return True

    # Check for dollars, currency, counts (careful: 'cent' is a substring of 'percent'!)
    if any(
        w in unit_clean
        for w in ("dollar", "cents", "units", "persons", "tonnes", "metres", "litres", "barrels")
    ):
        return True

    return False


def percentage_point_spread(
    table_a: pa.Table,
    table_b: pa.Table,
    *,
    date_col: str = "date",
    value_col: str = "value",
    series_a_name: str = "series_a",
    series_b_name: str = "series_b",
    citation_a: CitationEnvelope | None = None,
    citation_b: CitationEnvelope | None = None,
    citations: tuple[CitationEnvelope, ...] | Sequence[CitationEnvelope] | None = None,
    source_series_id: str = "rate_spread",
    validate_units: bool = True,
) -> SQLArtifact:
    """Calculate rate spread in percentage points (pp) and basis points (bps).

    Directly powers GTA Ground-Truth GT-02 and BoC policy rate spreads.
    Fails loud if inputs are not rates or percentages (e.g. raw levels like wage $ or CPI index).
    Supports computing the spread from rate levels or from 'change_pct' change values.
    """
    col_a = (
        value_col
        if value_col in table_a.column_names
        else ("change_pct" if "change_pct" in table_a.column_names else value_col)
    )
    col_b = (
        value_col
        if value_col in table_b.column_names
        else ("change_pct" if "change_pct" in table_b.column_names else value_col)
    )

    unit_a = _get_table_unit(table_a)
    unit_b = _get_table_unit(table_b)

    if validate_units:
        # 1. Fail loud if either input is explicitly incompatible (e.g. wage dollars or CPI index)
        if _is_explicitly_incompatible(unit_a, col_a):
            raise ValueError(
                f"percentage_point_spread requires rate or percentage inputs; table_a has "
                f"incompatible unit '{unit_a}' (column '{col_a}'). "
                "Do not subtract raw levels (e.g. wage level minus CPI index)."
            )
        if _is_explicitly_incompatible(unit_b, col_b):
            raise ValueError(
                f"percentage_point_spread requires rate or percentage inputs; table_b has "
                f"incompatible unit '{unit_b}' (column '{col_b}'). "
                "Do not subtract raw levels (e.g. wage level minus CPI index)."
            )

        # 2. Both inputs must be valid rates or percentages.
        # If either input is not a rate/percentage (unit given or raw level column), fail loud.
        is_rate_a = _is_rate_or_percentage(unit_a, col_a)
        is_rate_b = _is_rate_or_percentage(unit_b, col_b)

        if not is_rate_a or not is_rate_b:
            unit_a_desc = f"'{unit_a}'" if unit_a else f"column '{col_a}'"
            unit_b_desc = f"'{unit_b}'" if unit_b else f"column '{col_b}'"
            raise ValueError(
                f"percentage_point_spread requires rate or percentage inputs; got {unit_a_desc} "
                f"and {unit_b_desc}. "
                "Do not subtract raw levels (e.g. wage level minus CPI index)."
            )

    name_a = "tab_a"
    name_b = "tab_b"
    clean_date = date_col.replace('"', '""')
    clean_val_a = col_a.replace('"', '""')
    clean_val_b = col_b.replace('"', '""')
    clean_a_name = series_a_name.replace('"', '""')
    clean_b_name = series_b_name.replace('"', '""')

    query = f"""
    SELECT
        a."{clean_date}" AS obs_date,
        ROUND(a."{clean_val_a}", 4) AS "{clean_a_name}",
        ROUND(b."{clean_val_b}", 4) AS "{clean_b_name}",
        ROUND(a."{clean_val_a}" - b."{clean_val_b}", 4) AS spread_pp,
        ROUND((a."{clean_val_a}" - b."{clean_val_b}") * 100.0, 1) AS spread_bps
    FROM {name_a} a
    JOIN {name_b} b ON a."{clean_date}" = b."{clean_date}"
    ORDER BY obs_date DESC
    """
    with SandboxedDuckDB() as db:
        db.register_table(name_a, table_a)
        db.register_table(name_b, table_b)
        rows = db.execute_sync(query)

    cits_list: list[CitationEnvelope] = []
    if citations:
        cits_list.extend(citations)
    else:
        if citation_a is not None:
            cits_list.append(citation_a)
        if citation_b is not None:
            cits_list.append(citation_b)
    resolved_citations = tuple(cits_list)

    pct_cols = ("change_pct", "annual_inflation_pct", "cagr_pct")
    is_pct_col_a = col_a.lower() in pct_cols or col_a.lower().endswith("_pct")
    is_pct_col_b = col_b.lower() in pct_cols or col_b.lower().endswith("_pct")
    spread_unit = ""
    if is_pct_col_a and is_pct_col_b:
        spread_unit = "percent"
    elif unit_a and unit_b and unit_a.lower() == unit_b.lower():
        spread_unit = unit_a
    elif unit_a and not unit_b:
        spread_unit = unit_a
    elif unit_b and not unit_a:
        spread_unit = unit_b

    return SQLArtifact(
        source_series_id=source_series_id,
        sql_query=query.strip(),
        row_count=len(rows),
        rows=tuple(rows),
        citation=resolved_citations[0] if resolved_citations else None,
        citations=resolved_citations,
        metadata={"unit": spread_unit} if spread_unit else {},
    )


def real_wage_change(
    wage_table: pa.Table,
    cpi_table: pa.Table,
    *,
    date_col: str = "date",
    wage_val_col: str = "value",
    cpi_val_col: str = "value",
    base_date: str | None = None,
    citation_a: CitationEnvelope | None = None,
    citation_b: CitationEnvelope | None = None,
    citations: tuple[CitationEnvelope, ...] | Sequence[CitationEnvelope] | None = None,
    source_series_id: str = "real_wage_change",
) -> SQLArtifact:
    """Calculate cumulative real (inflation-adjusted) wage change and spread against CPI inflation.

    Directly addresses user testing M3 (Alberta youth wages vs CPI).
    Anchors every period against the base period (explicit ``base_date`` if provided,
    otherwise the earliest overlapping period in the fetched range) so multi-year
    queries like "since 2019" compute the cumulative change rather than a 1-period lag.
    Calculates:
      - nominal_wage_change_pct: cumulative percentage change in nominal wages from base
      - cpi_inflation_pct: cumulative percentage change in CPI index from base
      - spread_pp: nominal_wage_change_pct - cpi_inflation_pct
      - real_wage_change_pct: ((wage/cpi) - (base_wage/base_cpi)) / (base_wage/base_cpi) * 100
    """
    view_wage = "wage_series"
    view_cpi = "cpi_series"
    clean_date = date_col.replace('"', '""')
    clean_w_val = wage_val_col.replace('"', '""')
    clean_c_val = cpi_val_col.replace('"', '""')

    base_norm_str: str | None = None
    if base_date is not None:
        raw_base = str(base_date).strip()
        if len(raw_base) == 4:
            base_norm_str = f"{raw_base}-01-01"
        elif len(raw_base) == 7:
            base_norm_str = f"{raw_base}-01"
        else:
            base_norm_str = raw_base

    if base_norm_str is not None:
        anchor_cte = """
    base_row AS (
        SELECT
            obs_date AS base_obs_date,
            date_norm AS base_date_norm,
            wage AS base_wage,
            cpi AS base_cpi
        FROM combined
        WHERE date_norm = TRY_CAST(? AS DATE)
        LIMIT 1
    ),
    ordered AS (
        SELECT
            c.obs_date,
            c.date_norm,
            ROUND(c.wage, 4) AS wage,
            ROUND(c.cpi, 4) AS cpi,
            b.base_obs_date,
            ROUND(b.base_wage, 4) AS base_wage,
            ROUND(b.base_cpi, 4) AS base_cpi
        FROM combined c
        CROSS JOIN base_row b
        WHERE c.date_norm >= b.base_date_norm
    )"""
        params: list[Any] | None = [base_norm_str]
    else:
        anchor_cte = """
    ordered AS (
        SELECT
            obs_date,
            date_norm,
            ROUND(wage, 4) AS wage,
            ROUND(cpi, 4) AS cpi,
            FIRST_VALUE(obs_date) OVER (ORDER BY date_norm ASC) AS base_obs_date,
            ROUND(FIRST_VALUE(wage) OVER (ORDER BY date_norm ASC), 4) AS base_wage,
            ROUND(FIRST_VALUE(cpi) OVER (ORDER BY date_norm ASC), 4) AS base_cpi
        FROM combined
    )"""
        params = None

    query = f"""
    WITH wage_norm AS (
        SELECT
            "{clean_date}" AS obs_date,
            TRY_CAST(CASE
                WHEN LENGTH("{clean_date}") = 4 THEN "{clean_date}" || '-01-01'
                WHEN LENGTH("{clean_date}") = 7 THEN "{clean_date}" || '-01'
                ELSE "{clean_date}"
            END AS DATE) AS date_norm,
            "{clean_w_val}" AS wage
        FROM {view_wage}
        WHERE "{clean_w_val}" IS NOT NULL
    ),
    cpi_norm AS (
        SELECT
            "{clean_date}" AS obs_date,
            TRY_CAST(CASE
                WHEN LENGTH("{clean_date}") = 4 THEN "{clean_date}" || '-01-01'
                WHEN LENGTH("{clean_date}") = 7 THEN "{clean_date}" || '-01'
                ELSE "{clean_date}"
            END AS DATE) AS date_norm,
            "{clean_c_val}" AS cpi
        FROM {view_cpi}
        WHERE "{clean_c_val}" IS NOT NULL
    ),
    combined AS (
        SELECT
            w.obs_date AS obs_date,
            w.date_norm AS date_norm,
            w.wage AS wage,
            c.cpi AS cpi
        FROM wage_norm w
        JOIN cpi_norm c ON w.date_norm = c.date_norm
        WHERE w.date_norm IS NOT NULL
    ),{anchor_cte}
    SELECT
        obs_date,
        base_obs_date,
        wage,
        cpi,
        base_wage,
        base_cpi,
        CASE
            WHEN base_wage IS NULL OR base_wage <= 0 THEN NULL
            ELSE ROUND(((wage - base_wage) / base_wage) * 100.0, 4)
        END AS nominal_wage_change_pct,
        CASE
            WHEN base_cpi IS NULL OR base_cpi <= 0 THEN NULL
            ELSE ROUND(((cpi - base_cpi) / base_cpi) * 100.0, 4)
        END AS cpi_inflation_pct,
        CASE
            WHEN base_wage IS NULL OR base_wage <= 0 OR base_cpi IS NULL OR base_cpi <= 0
            THEN NULL
            ELSE ROUND(
                (((wage - base_wage) / base_wage) * 100.0)
                - (((cpi - base_cpi) / base_cpi) * 100.0),
                4
            )
        END AS spread_pp,
        CASE
            WHEN base_wage IS NULL OR base_wage <= 0 OR base_cpi IS NULL OR base_cpi <= 0
                 OR cpi <= 0
            THEN NULL
            ELSE ROUND(
                (((wage / cpi) - (base_wage / base_cpi)) / (base_wage / base_cpi)) * 100.0,
                4
            )
        END AS real_wage_change_pct
    FROM ordered
    ORDER BY date_norm DESC
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_wage, wage_table)
        db.register_table(view_cpi, cpi_table)
        rows = db.execute_sync(query, params)

    if base_norm_str is not None and not rows:
        raise ValueError(
            f"Base period '{base_date}' not found in overlapping wage and CPI observations."
        )

    cits_list: list[CitationEnvelope] = []
    if citations:
        cits_list.extend(citations)
    else:
        if citation_a is not None:
            cits_list.append(citation_a)
        if citation_b is not None:
            cits_list.append(citation_b)
    resolved_citations = tuple(cits_list)

    return SQLArtifact(
        source_series_id=source_series_id,
        sql_query=query.strip(),
        row_count=len(rows),
        rows=tuple(rows),
        citation=resolved_citations[0] if resolved_citations else None,
        citations=resolved_citations,
    )


CHANGE_PERIOD_MONTHS: dict[str, int] = {"year_over_year": 12, "month_to_month": 1}


def change_vs_standard_error(
    estimate_table: pa.Table,
    standard_error_table: pa.Table,
    *,
    change_period: str = "year_over_year",
    date_col: str = "date",
    value_col: str = "value",
    citations: tuple[CitationEnvelope, ...] | Sequence[CitationEnvelope] | None = None,
    source_series_id: str = "change_vs_standard_error",
) -> SQLArtifact:
    """Test whether a change in an estimate is statistically significant (issue #109).

    StatCan publishes the change's standard error as its own series (LFS table 14-10-0287-01,
    Statistics = "Standard error of year-over-year change" or "... of month-to-month change"),
    but not the change itself. Following the table's footnote, the change is
    ``estimate - estimate a period earlier``, and it is significant at the 68% level when
    ``change +/- 1 SE`` excludes zero and at about the 95% level when ``change +/- 2 SE`` does.

    Each period is matched with the standard error published for that same period. Fails loud
    when the two series carry different units or no period has both an estimate and a standard
    error; a non-positive standard error gives null results with a warning.
    """
    if change_period not in CHANGE_PERIOD_MONTHS:
        raise ValueError(
            f"change_period must be one of {sorted(CHANGE_PERIOD_MONTHS)}, got '{change_period}'"
        )
    unit_est = _get_table_unit(estimate_table)
    unit_se = _get_table_unit(standard_error_table)
    if unit_est and unit_se and unit_est.strip().lower() != unit_se.strip().lower():
        raise ValueError(
            f"change_vs_standard_error needs the estimate and its standard error in the same "
            f"unit; got '{unit_est}' and '{unit_se}'."
        )

    months = CHANGE_PERIOD_MONTHS[change_period]
    view_est = "estimate_series"
    view_se = "standard_error_series"
    clean_date = date_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')
    normalized_date = f"""TRY_CAST(CASE
                WHEN LENGTH("{clean_date}") = 4 THEN "{clean_date}" || '-01-01'
                WHEN LENGTH("{clean_date}") = 7 THEN "{clean_date}" || '-01'
                ELSE "{clean_date}"
            END AS DATE)"""

    query = f"""
    WITH est AS (
        SELECT "{clean_date}" AS obs_date, {normalized_date} AS date_norm, "{clean_val}" AS val
        FROM {view_est}
        WHERE "{clean_val}" IS NOT NULL
    ),
    se AS (
        SELECT {normalized_date} AS date_norm, "{clean_val}" AS se
        FROM {view_se}
        WHERE "{clean_val}" IS NOT NULL
    ),
    paired AS (
        SELECT
            curr.obs_date,
            curr.date_norm,
            curr.val AS current_value,
            prior.val AS lag_value,
            -- Rounded so float noise (7.9 - 7.6 = 0.30000000000000071) can't flip a change
            -- that equals its standard error into a significant one.
            ROUND(curr.val - prior.val, 6) AS change,
            ROUND(se.se, 6) AS standard_error
        FROM est curr
        JOIN se ON se.date_norm = curr.date_norm
        LEFT JOIN est prior
            ON prior.date_norm = (curr.date_norm - INTERVAL {months} MONTH)::DATE
    )
    SELECT
        obs_date,
        ROUND(current_value, 4) AS current_value,
        ROUND(lag_value, 4) AS lag_value,
        ROUND(change, 4) AS change_absolute,
        ROUND(standard_error, 4) AS standard_error,
        CASE WHEN standard_error > 0 THEN ROUND(change / standard_error, 2) END AS change_in_se,
        CASE WHEN standard_error > 0 THEN ROUND(change - standard_error, 4) END AS ci68_low,
        CASE WHEN standard_error > 0 THEN ROUND(change + standard_error, 4) END AS ci68_high,
        CASE WHEN standard_error > 0 THEN ROUND(change - 2 * standard_error, 4) END AS ci95_low,
        CASE WHEN standard_error > 0 THEN ROUND(change + 2 * standard_error, 4) END AS ci95_high,
        CASE WHEN standard_error > 0 THEN ABS(change) > standard_error END AS significant_68,
        CASE WHEN standard_error > 0 THEN ABS(change) > 2 * standard_error END AS significant_95,
        CASE
            WHEN lag_value IS NULL THEN
                'Missing prior period value for comparison (lag_value is NULL)'
            WHEN standard_error <= 0 THEN
                'Standard error is not positive; significance cannot be assessed'
            ELSE NULL
        END AS warning
    FROM paired
    ORDER BY date_norm DESC
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_est, estimate_table)
        db.register_table(view_se, standard_error_table)
        rows = db.execute_sync(query)

    if not rows:
        raise ValueError(
            "change_vs_standard_error found no period with both an estimate and a standard "
            "error; fetch both series over the same periods."
        )
    # Periods without an estimate a change_period earlier can't be assessed; keep them out of
    # the result unless none can be, then keep the latest so its warning is shown.
    rows = [r for r in rows if r["lag_value"] is not None] or rows[:1]

    resolved_citations = tuple(citations or ())
    return SQLArtifact(
        source_series_id=source_series_id,
        sql_query=query.strip(),
        row_count=len(rows),
        rows=tuple(rows),
        citation=resolved_citations[0] if resolved_citations else None,
        citations=resolved_citations,
    )


def affordability_burden_ratio(
    rent_table: pa.Table,
    income_table: pa.Table,
    *,
    rent_date_col: str = "date",
    rent_val_col: str = "value",
    income_date_col: str = "date",
    income_val_col: str = "value",
    rent_citation: CitationEnvelope | None = None,
    income_citation: CitationEnvelope | None = None,
    citations: tuple[CitationEnvelope, ...] | Sequence[CitationEnvelope] | None = None,
    source_series_id: str = "rent_to_income_ratio",
) -> SQLArtifact:
    """Calculate shelter cost as percentage of median after-tax income.

    Directly powers GTA Ground-Truth GT-07.
    """
    view_rent = "rent_series"
    view_income = "income_series"
    clean_r_date = rent_date_col.replace('"', '""')
    clean_r_val = rent_val_col.replace('"', '""')
    clean_i_date = income_date_col.replace('"', '""')
    clean_i_val = income_val_col.replace('"', '""')

    query = f"""
    SELECT
        r."{clean_r_date}" AS ref_period,
        ROUND(r."{clean_r_val}", 2) AS monthly_rent,
        ROUND(r."{clean_r_val}" * 12.0, 2) AS annual_rent,
        ROUND(i."{clean_i_val}", 2) AS annual_income,
        ROUND(
            ((r."{clean_r_val}" * 12.0) / NULLIF(i."{clean_i_val}", 0)) * 100.0,
            2
        ) AS rent_to_income_pct
    FROM {view_rent} r
    JOIN {view_income} i ON substr(r."{clean_r_date}", 1, 4) = substr(i."{clean_i_date}", 1, 4)
    ORDER BY ref_period DESC
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_rent, rent_table)
        db.register_table(view_income, income_table)
        rows = db.execute_sync(query)

    cits_list: list[CitationEnvelope] = []
    if citations:
        cits_list.extend(citations)
    else:
        if rent_citation is not None:
            cits_list.append(rent_citation)
        if income_citation is not None:
            cits_list.append(income_citation)
    resolved_citations = tuple(cits_list)

    return SQLArtifact(
        source_series_id=source_series_id,
        sql_query=query.strip(),
        row_count=len(rows),
        rows=tuple(rows),
        citation=resolved_citations[0] if resolved_citations else None,
        citations=resolved_citations,
    )


def multi_year_cagr(
    start_val: float,
    end_val: float,
    num_years: float,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Calculate Compound Annual Growth Rate (CAGR) and total cumulative percentage change.

    Directly powers GTA Ground-Truth GT-08.
    """
    if num_years <= 0:
        raise ValueError(f"num_years must be strictly positive, got {num_years}")

    query = """
    SELECT
        ? AS start_date,
        ? AS end_date,
        ROUND(?::DOUBLE, 4) AS start_val,
        ROUND(?::DOUBLE, 4) AS end_val,
        ROUND(?::DOUBLE, 2) AS num_years,
        ROUND(
            ((POW(?::DOUBLE / NULLIF(?::DOUBLE, 0), 1.0 / ?::DOUBLE)) - 1.0) * 100.0,
            4
        ) AS cagr_pct,
        ROUND(
            ((?::DOUBLE - ?::DOUBLE) / NULLIF(?::DOUBLE, 0)) * 100.0,
            4
        ) AS cumulative_growth_pct
    """
    params = [
        start_date or "start",
        end_date or "end",
        start_val,
        end_val,
        num_years,
        end_val,
        start_val,
        num_years,
        end_val,
        start_val,
        start_val,
    ]
    with SandboxedDuckDB() as db:
        rows = db.execute_sync(query, params)
    return (rows[0] if rows else {}), query.strip()


def cross_geography_ranking(
    table: pa.Table,
    *,
    geo_col: str = "geography",
    value_col: str = "value",
    date_filter: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Rank regions and compute gap to highest region.

    Directly powers GTA Ground-Truth GT-03 and GT-04.
    Uses parameterized date binding and quoted identifier columns.
    """
    view_name = "cross_geo"
    clean_geo = geo_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')

    where_sql = 'WHERE "date" = ?' if date_filter else ""
    params = [date_filter] if date_filter else None

    query = f"""
    WITH ranked AS (
        SELECT
            "{clean_geo}" AS geography,
            ROUND("{clean_val}", 4) AS value,
            RANK() OVER (ORDER BY "{clean_val}" DESC) AS ranking,
            FIRST_VALUE(ROUND("{clean_val}", 4)) OVER (ORDER BY "{clean_val}" DESC) AS leader_value
        FROM {view_name}
        {where_sql}
    )
    SELECT
        geography,
        value,
        ranking,
        ROUND(leader_value - value, 4) AS gap_to_leader_pp
    FROM ranked
    ORDER BY ranking ASC
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_name, table)
        rows = db.execute_sync(query, params)
    return rows, query.strip()


def calendar_year_aggregation(
    table: pa.Table,
    *,
    date_col: str = "date",
    value_col: str = "value",
    agg_func: str = "SUM",
    expected_periods: int = 12,
    allow_partial: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """Aggregate monthly flows (e.g. housing starts) into calendar-year totals.

    Directly powers GTA Ground-Truth GT-05.
    If observed periods are less than expected_periods (e.g. 9/12 due to StatCan suppression)
    and allow_partial is False, aggregated_total is set to None and an informative warning
    is attached, preventing miscalculated annual totals.
    """
    allowed_aggs = {"SUM", "AVG", "MIN", "MAX"}
    func = agg_func.upper()
    if func not in allowed_aggs:
        raise ValueError(f"agg_func must be one of {allowed_aggs}, got '{agg_func}'")

    view_name = "flow_data"
    clean_date = date_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')

    query = f"""
    WITH raw_agg AS (
        SELECT
            strftime(TRY_CAST(substr("{clean_date}" || '-01-01', 1, 10) AS DATE), '%Y') AS cal_year,
            ROUND({func}("{clean_val}"), 2) AS raw_total,
            COUNT("{clean_val}") AS observed_months
        FROM {view_name}
        WHERE "{clean_val}" IS NOT NULL
        GROUP BY cal_year
    )
    SELECT
        cal_year,
        CASE
            WHEN observed_months >= ? OR ? THEN raw_total
            ELSE NULL
        END AS aggregated_total,
        observed_months,
        CASE
            WHEN observed_months >= ? OR ? THEN TRUE
            ELSE FALSE
        END AS complete,
        CASE
            WHEN observed_months < ? AND NOT ? THEN
                'Incomplete year (' || observed_months::VARCHAR || '/' || ?::VARCHAR
                || ' periods observed); suppressed or partial data '
                || 'declined to avoid hallucination'
            ELSE NULL
        END AS warning
    FROM raw_agg
    ORDER BY cal_year DESC
    """
    params = [
        expected_periods,
        allow_partial,
        expected_periods,
        allow_partial,
        expected_periods,
        allow_partial,
        expected_periods,
    ]
    with SandboxedDuckDB() as db:
        db.register_table(view_name, table)
        rows = db.execute_sync(query, params)
    return rows, query.strip()


def discrete_regime_change_counter(
    table: pa.Table,
    *,
    date_col: str = "date",
    value_col: str = "value",
    year: str | int,
) -> tuple[dict[str, Any], str]:
    """Count rate changes and retrieve starting, ending, min, and max levels in a given year.

    Directly powers GTA Ground-Truth GT-13.
    """
    target_year = str(year)
    view_name = "policy_rate_series"
    clean_date = date_col.replace('"', '""')
    clean_val = value_col.replace('"', '""')

    query = f"""
    WITH year_slice AS (
        SELECT
            "{clean_date}" AS obs_date,
            "{clean_val}" AS rate_val,
            LAG("{clean_val}", 1) OVER (ORDER BY "{clean_date}" ASC) AS prev_val
        FROM {view_name}
        WHERE strftime(TRY_CAST(substr("{clean_date}" || '-01-01', 1, 10) AS DATE), '%Y') = ?
          AND "{clean_val}" IS NOT NULL
    ),
    metrics AS (
        SELECT
            rate_val,
            prev_val,
            FIRST_VALUE(rate_val) OVER (ORDER BY obs_date ASC) AS start_rate,
            LAST_VALUE(rate_val) OVER (
                ORDER BY obs_date ASC
                ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
            ) AS end_rate,
            MIN(rate_val) OVER () AS min_r,
            MAX(rate_val) OVER () AS max_r
        FROM year_slice
    )
    SELECT
        ? AS calendar_year,
        COUNT(*) FILTER (WHERE prev_val IS NOT NULL AND rate_val != prev_val) AS rate_change_count,
        ROUND(ANY_VALUE(start_rate), 4) AS year_start_rate,
        ROUND(ANY_VALUE(end_rate), 4) AS year_end_rate,
        ROUND(ANY_VALUE(min_r), 4) AS min_rate,
        ROUND(ANY_VALUE(max_r), 4) AS max_rate
    FROM metrics
    """
    with SandboxedDuckDB() as db:
        db.register_table(view_name, table)
        rows = db.execute_sync(query, [target_year, target_year])
    return (rows[0] if rows else {}), query.strip()
