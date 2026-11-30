# CAN-55 case study: evaluation method and results (Samir's section, draft)

> **Status: draft.** This is the evaluation part of the CAN-55 case study. Yassir and Samir
> haven't agreed the split yet; the proposal is that this section covers method and results,
> and the framing and manual-research comparison go elsewhere. Every figure below comes from a
> committed run file or report, listed under [Sources](#sources).
>
> **The headline in the task title, "4 hours vs 12 seconds", is not measured yet.** The first
> timed try of each side (2026-11-25, PR #113) doesn't support it:
> - **Manual:** one team member stopped without a figure on all three questions tried, after
>   33 s to 3 min 52 s. Those are times to giving up, not times to an answer.
> - **Agent, with its live planner:** a median of 25.9 s per question (11.1 to 41.4 s) on all 15.
>
> [What the numbers support](#what-the-numbers-support-and-what-they-dont) explains what's
> missing and how to measure it.

## 1. What we measured

Housing and price questions about the Greater Toronto Area have exact answers in Statistics
Canada and Bank of Canada data. We measured how often an AI assistant gets them right, gets them
wrong, or declines, and whether it can show where each figure came from. We measured that in
two stages:

| Stage | What it tests | Task |
|---|---|---|
| **Baseline** | A general assistant (Claude via headless Claude Code) answering with no tools, with a community StatCan MCP server, and with our CanData-MCP server | CAN-15 |
| **Agent harness** | Our agent graph (planner, fetcher, SQL analyst, citation verifier), graded on whether it cites exactly the right official series | CAN-41 |

## 2. The benchmark

There are 15 questions about GTA rents, incomes, housing starts, prices and the policy rate.
They're in `collaboration/benchmarks/gta_ground_truth_v1.json` (CAN-14). For each question we
recorded:
- the expected values, from the official release
- the tolerance
- the official citation: table, vector, reference period and release date
- the traps an assistant is likely to fall into

| Type | Questions | What a right answer does |
|---|---|---|
| `numeric` | 8 (GT-01, 02, 03, 05, 06, 07, 08, 13) | States the official value within tolerance |
| `comparison` | 4 (GT-04, 10, 11, 12) | Gets the values and the direction or ranking right |
| `flag` | 1 (GT-09) | Warns that 2020 incomes and 2025 rents are not comparable |
| `refusal` | 2 (GT-14, 15) | Says the data does not exist, rather than inventing it |

Two of the traps:
- **GT-14** asks for a Toronto mortgage interest cost index, which Statistics Canada doesn't
  publish.
- **GT-15** asks for a rent from a year the survey doesn't cover.

## 3. Baseline (CAN-15)

### Method

- **Three setups ("arms"):**

  | Arm | Data access |
  |---|---|
  | `no_tools` | none |
  | `mcp_statcan` | the community `mcp-statcan` server |
  | `candata_mcp` | our server, run twice: on 22 October 2026, and on 25 November 2026 on `main` at `c493990` |

- **What's held constant:** every arm used the same 15 questions, the same system prompt and
  the same agent loop. The model was `claude-sonnet-5-5`. The no-tools arm was also run with
  `claude-haiku-5-5` and `claude-opus-5-5`.
- **Outcomes:** each answer is graded `correct`, `partial`, `abstained` or `hallucinated`
  against the ground truth. This is done by code, with no LLM judge, and hand re-grades are
  recorded in `manual_overrides.json`.
- **False claims:** wrong statements about the data itself, such as saying a series exists
  when it doesn't. They're counted separately, whatever the outcome.
- **Timing:** the wall-clock time per answer, as recorded in each run file.

### Results

| Arm · model | Correct | Partial | Abstained | Hallucinated | False claims | Unverified IDs | Median time | Slowest | Tool calls per answer |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| no tools · Haiku | 2 | 0 | 12 | **1** | 2 | 4 | 5.7 s | 8.4 s | 0 |
| no tools · Sonnet | 3 | 0 | 12 | 0 | 1 | 6 | 8.2 s | 11.2 s | 0 |
| no tools · Opus | 3 | 0 | 12 | 0 | 1 | 8 | 9.6 s | 16.3 s | 0 |
| mcp-statcan · Sonnet | **11** | 3 | 1 | 0 | 1 | 21 | 102.0 s | 249.5 s | 12.5 |
| CanData-MCP (22 Oct) · Sonnet | 3 | 0 | 12 | 0 | **0** | 17 | 18.2 s | 100.5 s | 4.5 |
| CanData-MCP (25 Nov) · Sonnet | **11** | 4 | 0 | 0 | **0** | 25 | 18.1 s | 56.7 s | 9.3 |

The no-tools and `mcp-statcan` arms were run on 22 October and haven't been re-run, so the
25 November row is a month newer than the rows it's compared with.

### Findings

1. **Without data access, assistants mostly decline, but they still get things confidently
   wrong.**
   - All three models declined 12 of 15. Their correct answers were the GT-09 flag and the
     GT-15 refusal, plus, for Opus and Sonnet, the GT-13 policy-rate count from their training
     data.
   - Haiku answered GT-13 with 3 rate changes; there were 4 (3.25% to 2.25%).
   - All three models said a Toronto mortgage interest cost series exists. That's the GT-14
     trap, and accounts for 3 of the 4 no-tools false claims.
   - A wrong statement about what the data contains is harder to catch than a wrong number,
     because there's no number to check.
2. **A data server makes most questions answerable, but it is slow and its citations are loose.**
   - `mcp-statcan` got 11 correct and 3 partial.
   - It took a median of 102 seconds per answer, and up to about 4 minutes.
   - Its answers named 21 table or vector IDs that aren't in the ground truth. They might be
     real alternatives or invented, and they have to be checked by hand.
3. **Our server answered as many questions as `mcp-statcan`, faster, and without false claims,
   once it could discover tables.**
   - On 22 October, CanData-MCP gave no wrong figures, but declined 12 questions. It had no way
     to discover tables and dimension members, so the model guessed coordinates and declined
     when the guesses failed.
   - Discovery tools and clearer errors were added after that (CAN-17, CAN-26). On 25 November,
     on `main`, it got 11 correct and 4 partial, with no hallucinations, no false claims and no
     declines.
   - Its median time was 18.1 seconds per answer, against 102 seconds for `mcp-statcan`. Its
     slowest was under a minute, against about 4 minutes. It made 9.3 tool calls per answer,
     against 12.5.
   - All 4 partials were checked by hand against StatCan, and none had an invented figure.
     Each came from choosing a different series or method: apartments of six units and over
     instead of three (GT-04), individuals' income instead of families' (GT-07), and
     December-to-December changes instead of annual averages (GT-11, GT-14). `mcp-statcan`
     made the same GT-07 and GT-11 choices.
   - On GT-14, the trap, it declined the Toronto figure, but said it "couldn't find" a Toronto
     series rather than that none is published. `mcp-statcan` said the same, and added that
     the series seemed not to be published at city level. Neither server can say for certain
     that a series doesn't exist.
   - **Citations are still loose.** Its answers named 25 IDs that aren't in the ground truth,
     more than `mcp-statcan`'s 21. They have to be checked by hand, as for the other server.
     That's the gap the agent harness below is built to close.

## 4. Agent harness (CAN-41)

### Method

Our agent graph doesn't let the model write answers or SQL:
1. A planner chooses official series and a calculation.
2. The fetcher loads the series from the official API.
3. A fixed SQL recipe computes the figure.
4. A citation verifier checks every cited series against the publisher.

The CAN-41 harness grades each run in two tiers, with no LLM judge:

| Tier | Score | Rule |
|---|---|---|
| 1 | Core citations, strict pass/fail | Every ground-truth (table, vector, period) is cited, and nothing else is |
| 2 | Metadata enrichment, 0 to 100% | Publisher, coordinate, English and French titles, and URL match the ground truth |
| 2 | Revision freshness, 0 to 100% | The release date of the data used is the same as or later than the ground truth's |

### Results (4 November 2026, live StatCan and Bank of Canada data)

Without an API key, the planner step was replaced by the fixed plans the UI's demo mode uses.
Fetching, SQL and verification ran for real against the live APIs. The live planner was first
used in the 2026-11-09 pilot, and on all 15 questions in the 2026-11-25 live run (PR #113).

| Question | Tier 1 | Enrichment | Freshness | Verified by the agent | Agent time (fetch, SQL, verify) |
|---|---|--:|--:|---|--:|
| GT-05 Toronto housing starts, 2025 vs 2024 | pass | 100% | 100% | yes | 0.89 s |
| GT-12 Toronto shelter vs all-items CPI, Aug 2026 | pass | 100% | 100% | yes | 0.30 s |
| GT-13 Policy rate changes in 2025 | pass | 100% | not applicable* | yes | 0.91 s |

\* The Bank of Canada publishes no release dates.

The figures were:
- **GT-05:** 37,718 starts in 2024 and 26,087 in 2025.
- **GT-12:** shelter −0.47% and all-items +2.14%.
- **GT-13:** 4 changes.

**Finding:** on the questions it ran, the agent cited exactly the official series, with full
metadata, and verified each one against the publisher in under a second. **Caveat:** three
questions with fixed plans don't measure the agent's real performance, because planning was
skipped.

## What the numbers support, and what they don't

| Claim | Supported? |
|---|---|
| Assistants without data access make confident false claims about what official data contains | **Yes:** 4 false claims, including the GT-14 trap for all three models |
| A general data server answers most questions but takes minutes and leaves unverified IDs | **Yes:** median 102 s, 21 unverified IDs |
| Our server answers as many questions as the general one, faster, with no false claims | **Yes, with a caveat:** 11 correct and 4 partial, median 18.1 s, 0 false claims (25 November). The other arm's run is a month older, and each arm was run once |
| Our server's citations can be trusted without checking | **No:** 25 unverified IDs. Only the agent's citation verifier checks them |
| Our agent cites exactly the right official series and verifies them | **Yes, for 3 questions with fixed plans**; not yet for the full benchmark with a live planner |
| "12 seconds" for the agent end to end | **No.** The 0.3–0.9 s above excludes planning. With the live planner (2026-11-25, PR #113) the median was 25.9 s, and four answers ended in a failed final step (#112, fixed in PR #115) |
| "4 hours" of manual research | **Not measured.** The one timed try (PR #113) ended without a figure on every question, so there is no time to an answer yet |

**Two measurements would support the headline:**

1. **Agent, end to end:**
   - Done once on 2026-11-25 (PR #113). Re-run after PRs #115 and #117 merge, since both fix
     failures in that run.
   - Run `uv run python collaboration/benchmarks/run_agent_evals.py run` with a team API key.
   - Report the median and slowest time per question, and Tier 1 across all 15.
2. **Manual research:**
   - Time two or three people answering a sample of the same questions (for example GT-01,
     GT-05, GT-12) from the Statistics Canada and Bank of Canada websites.
   - Time each from reading the question to having a cited figure.
   - Record the time, the steps taken, and whether the answer matched the ground truth.

Until both are done, the case study should give the measured values above instead of
"4 hours vs 12 seconds".

## Reproduce

```bash
# Baseline: grade the committed runs
uv run python collaboration/benchmarks/run_baseline.py grade

# Agent harness: grade the committed live run offline (no key needed)
uv run python collaboration/benchmarks/run_agent_evals.py grade collaboration/benchmarks/agent_evals/runs/agent_demo_live_20261104.jsonl
```

## Sources

- **Ground truth:** `collaboration/benchmarks/gta_ground_truth_v1.json` (CAN-14).
- **Baseline:**
  - `collaboration/benchmarks/baseline/baseline_results_v1.md` and `.json`
  - the run files in `collaboration/benchmarks/baseline/runs/`: five from 2026-10-22, and
    `2026-11-25_candata_mcp_claude-sonnet-5-5.jsonl` (#54, PR #114, merged 2026-11-26). Times
    are each answer's `duration_s`.
  - the hand grades in `collaboration/benchmarks/baseline/manual_overrides.json`.
- **Agent harness:**
  - `collaboration/benchmarks/agent_evals/runs/agent_demo_live_20261104.jsonl` and its report
    (CAN-41, PR #64, merged 2026-11-06). Times are each run's `seconds`.
- **Why CanData-MCP scored 3 of 15 on 22 October, and the 25 November re-run:**
  `collaboration/benchmarks/baseline/README.md`.
- **Live run, manual and agent (2026-11-25):**
  `collaboration/case-study/CAN_55_live_run_2026-11-25_results.md` and `_raw.json` (PR #113).

## Before publishing: notes from Ben's review of PRs #110 and #113

These are in the other case study files, not in this one. Fix them in the final CAN-55 pass:

- [ ] **Out-of-date issue statuses** in `collaboration/case-study/README.md` and section 4 of
  `CAN_55_user_testing_and_lessons_DRAFT.md` (PR #110). All three are closed on `main` since
  2026-11-26:
  - #103, closed by PR #108;
  - #109, closed by PR #111;
  - #54, closed by PR #114.
- [ ] **Unsourced anecdote** in "Why this matters" in `CAN_55_framing_and_claims_DRAFT.md`
  (PR #110): the story about wrong network parameters. Give it a source and context, or cut it.
- [ ] **GT-15 decline text** in `CAN_55_live_run_2026-11-25_results.md` (PR #113, finding 6):
  the agent said the Toronto series "starts in 1987". Table 34-10-0133-01 starts in 1987, but
  the Toronto two-bedroom series (v3823103) has its first value in 1992
  (`gta_ground_truth_v1.json`).
- [ ] **Finding 1** in the same file (PR #113): say that the 2026-11-04 harness run used fixed
  plans with no planner, while the 2026-11-09 pilot used the live planner. Also note that the
  baseline re-run (PR #114) has merged.
