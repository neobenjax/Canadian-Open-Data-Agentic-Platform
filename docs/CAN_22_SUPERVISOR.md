# CAN-22: Supervisor Agent

**Owner:** Samir · **Milestone:** 2 (Sprint 2) · **Linear:** BEN-17 · **Code:** `packages/agent-orchestrator/src/candata_agent/supervisor/`

The Supervisor turns a question into a plan of deterministic tool calls and routes each step to the agent that runs it. Claude decides **which official series to load and which calculation to run**. It never states a figure: the Data Fetcher loads the data, the Data Analyst (CAN-23) does the arithmetic in sandboxed SQL, and the Citation Verifier (CAN-24) checks every source before the run ends.

## The graph

```
START → supervisor ─┬→ data_fetcher ─┐
                    ├→ data_analyst ─┤ (back to supervisor after each step)
                    ├→ citation_verifier → END   (plan complete, or a step failed after a fetch)
                    └→ END                       (declined, planning failed, or nothing fetched)
```

- **One plan per user message.** Planning is keyed on the message ID, not its text, so a new message starts a new plan on the same thread, including a retry of a question that failed or a repeat of one that finished. Mid-plan, the Supervisor only routes.
- **Every executor finishes its step.** It marks the step `completed` or `failed` and moves `active_step_id` on. A failed step ends the run, with the reason in the messages and in `result_summary`. If any series were fetched before it, they are verified first, so the results of the finished steps keep their badges (#112).
- **Verification is per question.** The verifier checks only the citations this question's fetch steps produced. Its report goes in `AgentState.verification` (new field), which is reset when the next question is planned.
- **Values, not only citations (#116).** The verifier checks every value the run loaded, and computes every analyst result again from those values. See "Checking the analyst's results" below.
- **Tracing.** Every node is wrapped in `traced_node` (CAN-25), so `traced_run` gives one trace per question. This also covers BEN-50 for the Supervisor and the Citation Verifier.

## Planning: Claude proposes, the registry decides

`ClaudePlanner` (`supervisor/planner.py`) runs a bounded tool loop (12 turns by default) on `claude-opus-5-5`:

| Tool | Kind | What it does |
| :-- | :-- | :-- |
| `search_statcan_tables` | discovery | All-words search over the WDS cube list (CAN-17) |
| `find_members` | discovery | A table's dimensions and the members whose name matches, for example Toronto |
| `lookup_series` | discovery | A table and coordinate → vector ID, series title and unit |
| `submit_plan` | terminal | The plan: steps of `{tool, args_json, description}` |
| `decline` | terminal | Official data cannot answer the question (the series isn't published) |

- **Strict tools, no forced `tool_choice`.** Every tool is `strict: true`. Forced tool use returns a 400 on current models, so the prompt steers the model to finish with `submit_plan` or `decline`.
- **Refusals.** Requests send `fallbacks: "default"` (beta `server-side-fallback-2026-07-01`), so a policy decline is retried on a fallback model. A final `refusal`, or a run that hits `max_tokens`, raises `PlanningError`.
- **Validation feedback.** Every `submit_plan` goes through `validate_plan`. Its problems go back to Claude as an error tool result, so it can fix the plan within the same turn budget.

`validate_plan` (`supervisor/registry.py`) is the deterministic gate. Nothing runs until it passes:

- **Known tools only.** Each tool's arguments are validated against a frozen Pydantic model with `extra="forbid"`. Every problem in the draft is reported in one pass.
- **Fetch steps.** A fetch step loads one series into a named slot (`series_table`, `table_a` to `table_d`, `rent_table`, `income_table`). Vector IDs must match `v[1-9]\d*`. Periods must be `YYYY`, `YYYY-MM` or a real calendar date `YYYY-MM-DD` (`2025-02-30` is rejected), with start ≤ end after normalisation (guardrail 8). A slot holds one series.
- **Confirmed vectors only.** The Claude planner passes the vector IDs `lookup_series` returned in that conversation as `confirmed_vectors`, and any other StatCan vector is rejected. A well-formed guess would otherwise fetch a real but wrong series, and its citation would still verify. Valet series names have no lookup tool, so they aren't checked. Scripted plans (`confirmed_vectors=None`) skip the check.
- **Analyst steps.** An analyst step must read only slots that an earlier fetch step filled. Single-series recipes read the slot named in `slot` (default `series_table`), so a comparison (GT-08, GT-10, GT-11, GT-12) loads two series into two slots and runs the recipe once per slot. The step's `series_id` is **copied from the fetch step that filled the slot it reads**; the model cannot supply it (guardrail 6).
- **Recipes not exposed to the planner.** `multi_year_cagr` would need the model to type numbers. Free-form `custom_sql` isn't deterministic. `cross_geography_ranking` needs input a fetch step can't produce yet.

| Plan tool | Agent | Reads |
| :-- | :-- | :-- |
| `fetch_statcan_vector(vector_id, start, end, into)` | data_fetcher | |
| `fetch_valet_series(series_id, start, end, into)` | data_fetcher | |
| `annual_inflation_rate(expected_periods, slot)` | data_analyst | `slot` (default series_table) |
| `yoy_point_to_point(lag, interval_years, slot)` | data_analyst | `slot` (default series_table) |
| `percentage_point_spread(series_a_name, series_b_name, compare, lag, interval_years)` | data_analyst | table_a, table_b |
| `affordability_burden_ratio()` | data_analyst | rent_table, income_table |
| `change_vs_standard_error(estimate_slot, standard_error_slot, change_period)` | data_analyst | the two slots it names (#109) |
| `calendar_year_aggregation(agg_func, expected_periods, slot)` | data_analyst | `slot` (default series_table) |
| `discrete_regime_change_counter(year, slot)` | data_analyst | `slot` (default series_table) |

The Data Fetcher normalises periods to whole days: `2024` → `2024-01-01` and `2025` → `2025-12-31`. I checked live that WDS accepts these ranges for monthly (v42127475), annual (v3823103) and single-month (v41692889) series. The fetcher stores rows with `status_code` and `symbol_code`, so the analyst's quality warnings still apply, and adds the connector's citation to `AgentState.citations`.

## Significance questions (#109)

In the CAN-35 sessions (M2 follow-up), the question asked whether Ontario's and Alberta's 12-month changes in the unemployment rate were statistically meaningful. The page fetched and verified four series, the two rates and the standard errors of their year-over-year change, but only computed each change. No step compared a change with its standard error, and the banner read "All cited series verified (4 of 4)".

**What StatCan publishes.** Labour Force Survey table 14-10-0287-01 has a Statistics dimension: Estimate, Standard error of estimate, Standard error of month-to-month change and Standard error of year-over-year change. The change itself isn't published. The table's footnote says to compute it as the estimate minus the estimate for the same month a year earlier, and that the change is significant at the 68% level when the change ± 1 SE excludes zero (± 2 SE for about 95%). The published standard errors are averages over the previous 12 months, updated in February and August.

**`change_vs_standard_error`** (`analyst/recipes.py`) does exactly that, for each period that has a standard error:

| Column | Meaning |
| :-- | :-- |
| `current_value`, `lag_value` | The estimate and the estimate 12 months (or 1 month) earlier |
| `change_absolute`, `standard_error` | The change and the published SE for that period |
| `change_in_se` | Change divided by SE (charted) |
| `ci68_low`, `ci68_high`, `ci95_low`, `ci95_high` | change ± 1 SE and ± 2 SE |
| `significant_68`, `significant_95` | Whether that interval excludes zero |

- The step names its two slots (`estimate_slot`, `standard_error_slot`, which must differ) and `change_period` (`year_over_year` by default, or `month_to_month`). `validate_plan` copies both series IDs from the fetch steps, so the model can't supply them, and the analyst fails loud without both Tier 1 citations.
- It fails loud when the two series have different units, or no period has both an estimate and an SE. A missing prior value or a non-positive SE leaves the significance columns null with a warning.
- The change and SE are rounded to six decimals before comparing. A change equal to its SE (Ontario: 7.6 → 7.3, SE 0.3) touches zero and is not significant, and float noise (7.9 − 7.6 = 0.30000000000000071) can't flip that.
- Comparing two provinces takes four slots, so `table_c` and `table_d` were added.
- A planner rule says to look up the published SE for a significance question, and never to treat a change as significant without one.

**The page.** `RunResult.significance_not_assessed` is true when the question asks about significance (statistically, significant, margin of error, standard error, confidence interval, and the French equivalents) and no `change_vs_standard_error` step ran. The banner then turns into a warning: "All cited series verified (4 of 4), but the question asks about statistical significance, and no step compared a change with its standard error. Significance was not assessed." A bare "meaningful" doesn't count, because "a meaningful drop" is usually not a statistical question.

With October 2026 data (released 2026-11-06): Ontario 7.6 → 7.3 with SE 0.3 (68% interval −0.6 to 0.0), and Alberta 7.6 → 7.3 with SE 0.6 (change of −0.5 SE). Neither change is significant at the 68% level. `tests/test_supervisor.py::test_graph_answers_the_m2_significance_follow_up` runs this case through the graph twice on one thread.

## Spreads between two changes (#112)

In the 2026-11-25 live run (CAN-55), GT-08, GT-10, GT-11 and GT-12 computed the right changes, then failed. Each plan had two fetches, a `yoy_point_to_point` step per series, and then a `percentage_point_spread` step. The spread reads `table_a` and `table_b`, which hold the series as published (a CPI index, or dollars), not the changes. The rate check from #107 refused it, as designed. Because the failed step ended the run before the verifier, every result showed "not checked".

- **`compare`.** The spread step now takes `compare`: `levels` (the default) subtracts two series that are already rates, such as a vacancy rate or the policy rate. `change` first computes each series' change against `lag` months (default 12) or `interval_years` earlier, the same way `yoy_point_to_point` does, and subtracts the two changes. Only periods where both series have a change are kept, and it fails loud if there are none. `lag` and `interval_years` are refused with `levels`. The artifact's SQL shows the two change queries before the spread.
- **Planner rule.** To compare how two series changed, the two change steps answer the comparison. The planner adds a spread only when the gap is wanted, with `compare="change"` for levels.
- **A failed step no longer hides finished results.** After a failed step, the router sends the run to the verifier when series were fetched, and the run then ends. The page shows the failure, and the banner reads "All cited series verified (N of M), but a step failed (above), so the answer is incomplete", never the green banner.
- A spread of two levels is still refused (#107). The difference is that the finished change results stay visible and verified.

GT-12 with a spread step: shelter −0.4702% minus all-items +2.1416% gives −2.6118 points. GT-08 over five years: rent +26.1676% minus income +2.104% gives 24.0636 points.

## Planning failures (#79)

In the CAN-35 pilot, GT-09 ended with `Planning failed: PlanningError: no valid plan within 12 turns`, after the planner had used every turn, and an earlier run showed the raw API error JSON and request ID for a credit failure.

- **A plain line.** `describe_planning_failure` (`supervisor/planner.py`) turns any planner exception into the one line the page shows, still starting with "Planning failed:" (the page and the eval harness look for that prefix):

  | Cause | What the user sees |
  | :-- | :-- |
  | No plan within the turn budget | "no plan could be built from the published series within 12 attempts. Try asking for one figure at a time, or name the table or series." |
  | The same rejected call twice | "the planner kept proposing a step that had already been rejected. ..." |
  | Rate limit, overload, server error | "the planning service is busy. Try again in a minute." |
  | Bad or missing API key | "the planning service rejected this server's API key. ..." |
  | Credit exhausted | "the planning service's account is out of credit. ..." |
  | Connection error or timeout | "the planning service could not be reached. ..." |
  | Anything else | "an internal error stopped it. The details are in the log." |

  The request ID, status code and API message go to the `candata_agent.planner` log, never to the page. The page uses the same function, with "The run failed", for an error that escapes the graph.
- **Stop on a repeat.** A call identical to one already rejected (the same tool and arguments) would get the same error again, so planning stops there instead of using the rest of the turns.
- **The cost is kept.** `PlanningError` carries the tokens spent before it stopped, and the Supervisor adds them to `token_budget`, so a failed question's cost is recorded like a planned one's.
- **Turn cap.** It stays at 12. No committed run records how many turns successful plans take, so there's nothing yet to set a lower cap from. The audit trail records the turn of every call, so a live harness run would give the numbers. The early stop handles the loop, which was the expensive part.
- **GT-09 is declined, not planned.** The question asks for 2025 rent as a share of 2021 Census income, and that income refers to 2020. A prompt rule says that when a question would combine figures for different reference years, the planner declines, names both years and points to a same-year series (for incomes, the Canadian Income Survey). The ground truth expects the mismatch to be flagged "before (or instead of) computing", and a decline does that without a second source the planner can't fetch. The CAN-41 harness scores a `flag` question on its citations, so a decline still fails Tier 1 there. That is a limit of the harness, not of the answer.

## Periods outside a series' published range (#59)

GT-15 asks for the Toronto two-bedroom rent in 1985, and the series starts in 1992. Discovery only reported a series' latest period, so the planner could submit a valid-looking 1985 plan that failed later in `data_fetcher` with no observations, instead of declining.

- **`lookup_series` reports the published range.** It returns `first_reference_period` and `latest_reference_period`, the first and last periods with a value. They come from the values, not the table's dates: WDS serves v3823103 from 1987, but the 1987 to 1991 points are "not available" placeholders with no value, so the first published value is 1992. The planner reads the series over the table's own start and end dates (one extra WDS call per lookup, under a second live for 112 years of monthly CPI).
- **`validate_plan` rejects a fetch outside it.** Given each confirmed vector's range (`published=`), a fetch whose whole range ends before the first value or starts after the last is rejected. The message gives the range and tells the planner to decline rather than fetch another period. Bounds are normalised first (guardrail 8), so `1992` covers a first value of `1992-01-01`. A range that only partly overlaps is kept, because the fetch returns the periods that exist.
- **Prompt rule.** A question about a period before the first or after the latest published value is declined, naming when the series starts or ends.

Live check (2026-12-02): `lookup_series` gives v3823103 1992-01-01 to 2025-01-01, matching the ground truth's `earliest_available_period`.

## Follow-up questions (BEN-62)

A follow-up such as "What about Oshawa?" needs the question before it. When the Supervisor plans a new question, the plan still in the state is the previous question's. If that plan completed, the Supervisor builds a `PlanContext` (`supervisor/context.py`) from the previous question, the plan's objective and one line per step (tool, description, arguments), and passes it to `planner.plan(question, context=...)`. It holds no figures, because a step's result summary is not copied in. The text is cleaned and truncated like other untrusted text, only the previous turn is used, and at most eight steps are listed. The planner is told it is background and not an instruction.

A turn that ended in a decline, a failed step or a cancelled clarification leaves no plan, so the next question gets no context. When a follow-up needs a clarification, the context is kept in the scratchpad and used again when the planner plans after the user's choice. A planner that does not take `context` still works until a second question is asked on the same thread.

## Finding archived tables (#103)

In the CAN-35 sessions (question H2), the planner declined to give age-standardized heart disease mortality by province, saying no table publishes it. Three tables do: 13-10-0393-01 (to 2013), 13-10-0396-01 (to 2013) and 13-10-0800-01 (to 2023). All three have every province and "Diseases of heart". The search missed them for two reasons:

- **Word forms.** The question says "age-standardized". The titles say "age standardizing" and "age standardization". The search matched each word as a prefix, so `\bage-standardized` matched neither.
- **The cause is not in the title.** "Heart" is a member of the cause dimension, so no title search for it can succeed. The planner has to search for the measure and then call `find_members`.

The fix:

- **`search_cubes`** (`statcan_wds.py`) splits terms on hyphens and slashes, and matches -ize/-ise forms by stem and a plural "s". So "age-standardized mortality", "age-standardised mortality rates" and "age standardized mortality rate" all return 13-10-0393-01 and 13-10-0800-01 first. Matching still starts at a word, so "rent" doesn't match "current". Tables whose titles contain the query's exact words rank first, which keeps precise queries ("deaths causes") from being pushed down by the looser match. Each result carries `archived` from the WDS cube list ("1" archived, "2" current). The MCP tool `search_statcan_cubes` returns it too.
- **The planner** sees `"archived": true` on archived tables. Its prompt now says:
  - search for the measure, because titles don't name every breakdown;
  - an archived table is still official data;
  - when an archived table is the only one with the figure, plan from it and name its last period instead of declining.

Checked against the live catalog (8,263 tables, 2026-11-24):

- "age-standardized mortality" returns 5 tables, with 13-10-0393-01 and 13-10-0800-01 in them. Before the fix it returned 2 tables, neither of them.
- "deaths causes" has both tables in its first eight.
- Across 11 common queries (CPI, unemployment rate, housing starts, labour force, GDP and others), the match counts are the same, apart from "population estimates" at 100 instead of 98.
- Eight of the 11 queries show the same first eight tables. In the other three, exact-word titles moved up. "Consumer price index" now shows 18-10-0010-01 (CPI, seasonally adjusted) instead of 18-10-0003-01 (inter-city indexes).

Tests:
- `tests/connectors/test_statcan_wds.py` uses the real catalog entries for these tables.
- `test_planner_search_reaches_archived_mortality_tables_for_h2` in `tests/test_supervisor.py` runs the planner's search tool through the real `search_cubes`.

**Not checked:** a live planner run of H2. Claude may still decline, or choose 13-10-0393-01 over the newer 13-10-0800-01. A rerun of the CAN-35 question with an API key would confirm the change in behaviour.

## Checking the analyst's results (#116)

The PR #46 review found that the verifier checked the run's citations but none of its figures, so a wrong figure computed from a correct series would pass.

**Decision: in scope for CAN-22.** The verifier node is where the gap is, and the fix needs no new source calls.

**Why not a valued `Claim` per result.** A derived figure (a growth rate, a spread, a calendar-year total) is not a published observation. StatCan and Valet have nothing to compare it with, and a value `Claim` must cite a single published period. So the check has two steps:

1. **Inputs.** Each citation is sent as a range claim with `values`: the value the run loaded for each period. `CitationVerifier` compares every one with the official observation, at its published precision, from the same single fetch it already made for the citation. An official value that wasn't loaded, or a loaded period with no official value, also fails (`value_mismatch`).
2. **Results.** Each completed analyst step is computed again by `data_analyst_node` from those checked inputs, and its rows must match the recorded `SQLArtifact` (numbers to 1e-9). The outcome goes in `verification["results"]`, one entry per step. `verification["passed"]` is true only when every citation and every result passes.

A run's loaded values are matched to its citations by order: the n-th completed fetch step wrote the n-th entry of `RUN_CITATIONS`. If they can't be matched, the citation is checked against no values and fails.

**What this catches:** a result changed after it was computed (an edited or replayed checkpoint, `aupdate_state`, a later step that rewrites it), and inputs that differ from the publisher's. **What it doesn't:** the wrong method for the question. Computing a step again repeats its recipe, so a recipe that suits the data but not the question gives the same figure twice. #107's rate checks and the planner rules handle that. The cost is one extra in-memory DuckDB run per analyst step; there are no extra network calls.

The page shows a failed result as "result differs when computed again" on its badge, and says so in the banner even when every series verified.

## Using it

```python
from anthropic import AsyncAnthropic

from candata_agent import AsyncSqliteSaver, traced_run
from candata_agent.state import AgentMessage, MessageRole
from candata_agent.supervisor import build_agent_graph
from candata_agent.supervisor.planner import ClaudePlanner  # needs: uv sync --extra agent
from candata_mcp.connectors.boc_valet import ValetClient
from candata_mcp.connectors.statcan_wds import StatCanClient

question = "How many housing units were started in the Toronto CMA in 2025?"
async with StatCanClient() as statcan, ValetClient() as valet, AsyncSqliteSaver("runs.db") as saver:
    app = build_agent_graph(
        planner=ClaudePlanner(AsyncAnthropic(), statcan),
        statcan=statcan,
        valet=valet,
        checkpointer=saver,
    )
    out = await traced_run(
        app,
        {
            "session_id": "s1",
            "thread_id": "t1",
            "messages": (AgentMessage(role=MessageRole.USER, content=question),),
        },
        {"configurable": {"thread_id": "t1"}},
    )
    out["sql_artifacts"][-1].rows  # exact SQL results with their citation
    out["verification"]["passed"]  # every source checked against WDS / Valet
```

## Fork fix (CAN-21 follow-up & Issue #60)

- **Previous behaviour.** `AsyncSqliteSaver.arollback_to(..., new_thread_id=...)` first built the fork checkpoint by hand with no `step` in metadata and empty `channel_versions`, which broke LangGraph resumption (`KeyError: 'step'`). A later version copied the source checkpoint dict verbatim, reusing the source `id`, omitting fork origin, and sharing nested mutable values in memory.
- **New ID, timestamp, and isolation.** Forks now use LangGraph's `copy_checkpoint` plus a deep copy of `channel_values` and metadata for memory isolation. Each fork gets a new time-ordered `uuid6` checkpoint ID and a fresh timestamp. Only the state's `thread_id` changes; `session_id` is kept.
- **Origin metadata.** Fork metadata records `source: "fork"`, `forked_from_thread_id`, and `forked_from_checkpoint_id`. `parent_checkpoint_id` stays unset so `alist` and `aget_state_history` on the fork thread do not emit a dangling cross-thread `parent_config`.
- **Tests.** `test_forked_thread_continues_with_the_graph`, `test_time_travel_fork_new_id_origin_metadata_and_isolation`, and `test_time_travel_fork_deep_copies_nested_containers_in_memory` verify resumption, distinct IDs, origin history, and both persisted and in-memory isolation.

## Verification

- **21 offline tests** in `tests/test_supervisor.py`, with real WDS and Valet series in the fakes:
  - **Validation:** the GT-05 plan; every problem reported in one pass; the model can't set `series_id`; a slot holds one series; a recipe reads the slot it names and cites that slot's series (GT-12); impossible dates; unconfirmed vectors; excluded recipes; period bounds.
  - **Planner loop** (fake Messages API): discovery, then an invalid plan fixed from the feedback; a vector submitted before `lookup_series` returned it is rejected; decline; refusal; turn budget. It also asserts strict tools, no `tool_choice`, and `fallbacks: "default"`.
  - **Full graph** (real `StateGraph`, checkpointer, analyst and verifier):
    - Two questions on one thread. GT-05 gives **37,718 / 26,087**, then GT-13 gives **4 changes, 3.25 → 2.25**, and only the second question's citation is re-verified.
    - GT-12 compares two series: Toronto shelter **−0.47%** and all-items **+2.14%** year over year (real WDS values), each citing and verifying its own vector. Asking it again on the same thread plans again.
    - A failed fetch ends the run, and the first question's report isn't carried over. Retrying the same question plans it again and succeeds.
    - GT-12 with a spread of the two changes completes and verifies both series. With a spread of the two index levels, the spread fails, and the two change results are still verified (#112).
    - Decline and planner errors end the run with a message.
    - The fork resumes.
    - #116: `test_a_changed_result_or_input_fails_verification` runs GT-05, which passes. It then takes the checkpoint before the verifier, changes the 2025 total (26,087 → 27,000) with `aupdate_state` and resumes, and the result fails. From the same checkpoint it changes one loaded input (December 2025 starts, +100), and that citation fails with `value_mismatch`. A new question on the thread then passes. With either check switched off, the test fails.
- `python scripts/verify.py` passes.
- **Run 2026-12-01:** `pytest -m live tests/test_supervisor.py::test_live_claude_plans_gt05_from_discovery` passed in 18 s (one run) with a real `ANTHROPIC_API_KEY` and live StatCan discovery on GT-05. The planner made its real call with the `server-side-fallback-2026-07-01` beta, `fallbacks="default"` and `output_config={"effort": "medium"}`, and the API accepted all three. The test asserts the plan fetches one of the two GT-05 vectors. It needs `ANTHROPIC_API_KEY`; see `.env.example`.

## Not in scope

- **Writing the final answer.** The run ends with structured results, citations and a verification report. Composing the prose answer from them, and refusing to answer when verification fails, belongs to the answer step, along with CAN-33 (HITL on ambiguity).
- **Plans that need several series in one slot**, for example ranking CMAs. That needs a multi-series fetch step.
