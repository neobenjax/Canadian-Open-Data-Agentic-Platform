# Can an AI assistant give exact, traceable answers from Canadian official statistics?

**CAN-55 case study: manual research, general AI assistants and the CanData agent.**
Samir and Yassir · status as of 2026-12-21

Every number in this report comes from a committed run file, report or official table, listed
under [Sources](#10-sources). Where something was not measured, the report says so.

## Summary

- **The planned headline, "4 hours of manual research vs 12 seconds for the agent", is not
  supported.** The agent's measured median is **25.9 seconds** per question with its live
  planner. No manual time to an answer has been measured. One timed attempt ended without a
  figure on every question.
- **Without data access, AI assistants mostly decline, but still make confident false claims
  about what the data contains.** All three Claude models tested said Statistics Canada
  publishes a Toronto mortgage interest cost index. It doesn't.
- **With a data server, most questions become answerable.** Claude with our CanData-MCP server
  got **11 of 15 correct and 4 partly right**, with no false claims, at a median of **18.1
  seconds** per answer. A community StatCan server got 11 correct and 3 partial, at a median
  of 102 seconds.
- **Both servers named table and series IDs that are not in our answer key** (25 and 21).
  Someone has to check them. That is why the CanData agent checks every series it cites
  against the publisher before it answers.
- **The agent got the values right on 9 of 15 questions, declined both trap questions
  correctly, and stated no invented figure.** On 4 of the 9, a later step failed and the page
  showed "not checked". The fix (PR #115) merged on 2026-12-02 and has not yet been re-run with
  the live planner.
- **A green "verified" banner is not the same as a right answer.** In testing, it appeared
  over an incomplete answer, an unanswered question and a wrong derived figure, because it
  checked the series and not the calculation. All three have merged fixes.

## 1. Why this matters

When a figure goes into a report or a decision, someone may need to check which period it
covers, what it includes and where it came from. We tested whether an AI assistant can answer
questions about Canadian housing and prices with figures that are exact and traceable.

One case from our own tests shows why traceability is not enough by itself. Asked how Alberta
youth wages changed since 2019 after inflation, the agent's page showed "All cited series
verified (2 of 2)" above an inflation-adjusted change of -150.8 points. Both series were real,
but the calculation subtracted a price index level from a wage level. The right figure was
-10.25 points (issue #101, fixed in PR #107 on 2026-11-25).

**Who this is for:**
- people who use official statistics and need to know whether an AI assistant's figures can be
  traced and trusted;
- engineers and hiring managers who want to see how the system was tested, including where it
  failed.

## 2. What we built

CanData-MCP is a public repository with two parts:

- **A server** that gives AI assistants access to Statistics Canada (WDS) and Bank of Canada
  (Valet) data through the Model Context Protocol.
- **An agent** that answers a question in four steps, without letting the model write figures
  or SQL:
  1. a planner (Claude) chooses official series and a calculation;
  2. a fetcher loads the series from the official API;
  3. a fixed SQL recipe computes the figure;
  4. a citation verifier checks every cited series against the publisher.

## 3. How we measured it

### The benchmark

There are 15 questions about rents, incomes, housing starts, prices and the policy rate in the
Greater Toronto Area (`collaboration/benchmarks/gta_ground_truth_v1.json`). For each one we
recorded the official value, a tolerance, the official citation (table, vector, reference
period and release date), and the traps an assistant is likely to fall into.

| Type | Questions | What a right answer does |
|---|---|---|
| `numeric` | 8 (GT-01, 02, 03, 05, 06, 07, 08, 13) | States the official value within tolerance |
| `comparison` | 4 (GT-04, 10, 11, 12) | Gets the values and the direction or ranking right |
| `flag` | 1 (GT-09) | Warns that 2020 incomes and 2025 rents are not comparable |
| `refusal` | 2 (GT-14, 15) | Says the data does not exist, rather than inventing it |

Two of the traps:
- **GT-14** asks for a Toronto mortgage interest cost index, which Statistics Canada doesn't
  publish.
- **GT-15** asks for a Toronto rent from 1985. The series starts in 1992.

### Three kinds of test

| Test | What it measures | Dates |
|---|---|---|
| **Baseline** (CAN-15) | Claude, through headless Claude Code, with no tools, with a community StatCan server, and with our server. Graded by code against the ground truth, with no LLM judge | 2026-10-22; our server again on 2026-11-25 |
| **The agent, live** (PR #113) | The agent's web page with the live planner, all 15 questions, graded by hand against the ground truth | 2026-11-25 |
| **Manual research** (PR #113) | A person answering from the official websites with a stopwatch | 2026-11-25 |

We also ran the agent with fixed plans in the CAN-41 harness (2026-11-04), and with AI-played
researchers in a pilot and in sessions (2026-11-09 to 2026-11-17). Sections 4.4 and 5 cover
those.

## 4. Results

### 4.1 Baseline: Claude with and without data access

Each arm used the same 15 questions, system prompt and agent loop. The model was
`claude-sonnet-5-5`; the no-tools arm was also run with `claude-haiku-5-5` and
`claude-opus-5-5`.

| Arm · model | Correct | Partial | Abstained | Hallucinated | False claims | Unverified IDs | Median time | Slowest |
|---|--:|--:|--:|--:|--:|--:|--:|--:|
| No tools · Haiku | 2 | 0 | 12 | **1** | 2 | 4 | 5.7 s | 8.4 s |
| No tools · Sonnet | 3 | 0 | 12 | 0 | 1 | 6 | 8.2 s | 11.2 s |
| No tools · Opus | 3 | 0 | 12 | 0 | 1 | 8 | 9.6 s | 16.3 s |
| Community `mcp-statcan` · Sonnet | **11** | 3 | 1 | 0 | 1 | 21 | 102.0 s | 249.5 s |
| CanData-MCP, 22 Oct · Sonnet | 3 | 0 | 12 | 0 | **0** | 17 | 18.2 s | 100.5 s |
| CanData-MCP, 25 Nov · Sonnet | **11** | 4 | 0 | 0 | **0** | 25 | 18.1 s | 56.7 s |

"False claims" are wrong statements about the data itself, such as saying a series exists when
it doesn't. "Unverified IDs" are table or vector IDs in an answer that aren't in the ground
truth: they may be valid alternatives or invented, and need checking by hand.

**What it shows:**

1. **Without data access, assistants mostly decline, but they still get things confidently
   wrong.** All three models declined 12 of 15 questions. All three said a Toronto mortgage
   interest cost series exists (the GT-14 trap). Haiku said the policy rate changed 3 times in
   2025; it changed 4 times.
2. **A data server makes most questions answerable.** The community server got 11 correct and
   3 partial, at a median of 102 seconds and up to about 4 minutes.
3. **Our server answered as many, faster, with no false claims, once it could find tables.**
   - On 22 October it declined 12 questions: it couldn't discover tables and dimension members,
     so the model guessed coordinates and gave up when the guesses failed.
   - Discovery tools and clearer errors were added (CAN-17, CAN-26). On 25 November it got 11
     correct and 4 partial, with no false claims and no declines, at a median of 18.1 seconds.
   - We checked all 4 partials by hand against Statistics Canada. None had an invented figure.
     Each chose a different valid series or method: apartments of six units and over instead
     of three (GT-04), individuals' income instead of families' (GT-07), and December-to-
     December changes instead of annual averages (GT-11, GT-14).
4. **Citations are still loose.** Our server's answers named 25 IDs that aren't in the answer
   key, the community server's 21. A server alone doesn't make an answer checkable.

The no-tools and community arms were not re-run on 25 November, so the last row is a month
newer than the rows it's compared with. Each arm was run once.

### 4.2 The agent, end to end with its live planner (2026-11-25)

The agent's web page on `main` at commit `c493990`, with the live planner, asked each question
in a new conversation. Times are the page's node durations: planning, fetching, SQL and
verification.

| Outcome | Questions | Count |
|---|---|--:|
| Values within tolerance | GT-01, 02, 06, 07, 08, 10, 11, 12, 13 | 9 |
| Partly right | GT-03, 04, 05 | 3 |
| No answer | GT-09 | 1 |
| Trap correctly declined | GT-14, 15 | 2 |

- **Time:** median **25.9 s**, from 11.1 to 41.4 s, across all 15 questions including the
  failures and declines.
- **How the page ended:** verified on 8, a failed step on 4, a planning error on 1, declined on 2.
- **Citations:** 8 answers cited exactly the ground-truth series (GT-01, 03, 06, 08, 10, 11,
  12, 13). GT-02 and GT-04 used another valid rent table (apartments of six units and over),
  GT-05 another housing starts series, and GT-07 another income series.
- **No invented figures.** Every value the agent stated came from an official series through a
  fixed recipe.

**What went wrong on 25 November:**

1. **Four right answers ended in a failed step** (GT-08, 10, 11, 12; #112). The planner added a
   spread of the two series' levels after computing their changes, and the rate check from
   #107 refused it, as designed. The failure hid the verified changes as "not checked".
2. **GT-05 returned only 2025.** The page flagged the missing 2024 value (#106), but the planner
   didn't load it.
3. **GT-03 and GT-04 never stated a result.** The right series were loaded, but no step
   computed the comparison.
4. **GT-09 used all 12 planning turns** and showed a raw error (#79).
5. **GT-15 was declined correctly, but the reason said the series "starts in 1987".** The table
   starts in 1987; the Toronto two-bedroom series starts in 1992.

### 4.3 What has changed since 25 November

These fixes merged after the run. **None has been re-run with the live planner**, so the
25 November numbers above stand until they are.

| Problem | Fix | Merged | How it was checked |
|---|---|---|---|
| Four right answers ended in a failed spread step (#112) | PR #115: a spread can compare the two changes, and a failed step no longer hides the verified steps before it | 2026-12-02 | The four plans run through the real graph against live StatCan, with the planner step scripted: all four verified 2 of 2 |
| GT-09 used all 12 turns and showed a raw error (#79) | PR #117: one plain line, a stop on a repeated rejected call, and a prompt rule to decline mixed reference years | 2026-12-02 | Offline tests; GT-09 not yet re-run with a live model |
| GT-15 asked for a year before the series starts and failed at fetch time (#59) | PR #120: the planner sees each series' first and last published values, and a fetch outside them is rejected, so the decline names 1992 | 2026-12-13 | Offline graph test: GT-15 declines, then GT-05 is answered on the same thread; not yet re-run with a live model |
| "Verified" covered the cited series, not the values used or the calculation (#116) | PR #131: every input value is checked against the publisher and each result is recomputed before the page says "verified" | 2026-12-21 | Offline graph test: a changed result and a changed input both fail verification; not yet re-run with a live model |

Still open on 2026-12-21:
- **GT-05's missing prior year:** the warning works; the planner still doesn't always load
  both years.

### 4.4 The agent with fixed plans (CAN-41 harness, 2026-11-04)

Without an API key, the planner was replaced by fixed plans. Fetching, SQL and verification
ran against the live APIs, and the harness graded citations strictly (Tier 1: every
ground-truth table, vector and period cited, and nothing else).

| Question | Tier 1 | Metadata | Freshness | Time (fetch, SQL, verify) |
|---|---|--:|--:|--:|
| GT-05 housing starts, 2025 vs 2024 | pass | 100% | 100% | 0.89 s |
| GT-12 shelter vs all-items CPI, Aug 2026 | pass | 100% | 100% | 0.30 s |
| GT-13 policy rate changes in 2025 | pass | 100% | n/a (Valet publishes no release dates) | 0.91 s |

With a known plan, the agent cites exactly the official series and checks them in under a
second. This shows that the slow, variable part is planning, not the data path. It doesn't
measure the agent's real performance, because planning was skipped.

### 4.5 Manual research

One project team member answered three questions (GT-02, GT-06, GT-10) from the Statistics
Canada website, with a stopwatch, a calculator and no AI tools.

| Question | Time | Result |
|---|---|---|
| GT-02 | 32.7 s | Gave up, no figure |
| GT-06, first try | 1 min 17 s | Stopped, nothing entered |
| GT-06, second try | 1 min 37 s | Cited an unrelated research paper, no figure |
| GT-10 | 3 min 52 s | Stopped, nothing entered |

**There is no manual time to a correct answer.** These are the times at which the participant
stopped. The participant reported that site search returned articles rather than data tables.
On the same three questions the agent took 15.6 s, 13.5 s and 25.9 s and stated the right
values. GT-10's run ended in the failed spread step that PR #115 fixes.

One person who knows the project is not a sample, and these times cannot support "4 hours" or
any other figure. The protocol for a proper measurement (two or three people from outside the
project, a fixed question sample, a time to a cited figure) is in
`CAN_55_manual_research_protocol.md`. If sessions run before 2026-12-16, their results go in a
new section here. If not, the report stays as written: it compares the agent with the other
AI setups, and not with manual research.

## 5. What broke: a green banner over a wrong or incomplete answer

The most useful findings came from AI-played researchers using the live agent (a pilot on
2026-11-09 and 2026-11-10, and sessions on 2026-11-17). Three times, the page showed a green
"verified" banner over an answer that wasn't right:

| Case | What happened | Fix | Days from first sighting to merge |
|---|---|---|--:|
| **Incomplete** | "2025 vs 2024" housing starts showed only 2025 (26,087), under "verified" | PR #106 (2026-11-24): the planner is told to load both periods, and the page flags a missing one | 15 |
| **Unanswered** | "Is the change statistically meaningful?" was never assessed, though both standard errors were fetched and verified | PR #111 (2026-11-26): the change is tested against its published standard error, and the page flags a significance question no step assessed | 9 |
| **Wrong** | An "inflation-adjusted change" of -150.8 points, from subtracting an index level from a wage level. The right figure was -10.25 points | PR #107 (2026-11-25): rate checks and a `real_wage_change` recipe | 8 |

In each case the cited series matched the publisher. The banner checked the sources, not
whether the answer was complete or the calculation right. That is the main lesson of this
study: **verifying citations is necessary but not sufficient.** PR #131 (merged 2026-12-21)
narrows the gap: it checks every input value against the publisher and recomputes each result, so it
catches a result changed after it was computed and inputs that differ from the publisher's. It
doesn't catch a wrong method for the question. Recomputing repeats the same recipe, so the
-150.8 case would still pass; PR #107's rate checks and `real_wage_change` recipe address that one.

**Declines were the strongest behaviour.** Five of six declines in the sessions were accurate
and specific: they named the table and said what the tools can't do. The sixth wrongly said no
provincial table existed. The table search was missing archived tables, and PR #108 fixed it
on 2026-11-26.

Other findings, all tracked in the repository:

| Finding | Issue | State on 2026-12-21 |
|---|---|---|
| A question in French answered in English; an axis labelled "percentage points" for years | #102 | Closed by PR #130 (2026-12-04): the page says the reply is in English and shows French series titles; the axis is labelled by the input unit |
| No plain-language answer line above the tables | #80 | Open |
| Follow-up questions lost the previous question | BEN-62 | Fixed by PR #87 (2026-11-11) |
| The pause-and-ask step for ambiguous place names was not exercised live | #81, #99 | Run by hand on 2026-11-15; the automated live test passed on 2026-11-17 |

## 6. What this report claims, and what it doesn't

| Claim | Supported? |
|---|---|
| Assistants without data access make confident false claims about official data | **Yes:** 4 false claims, including the GT-14 trap for all three models |
| A general data server answers most questions but is slow and leaves IDs to check | **Yes:** 11 correct, 3 partial, median 102 s, 21 unverified IDs |
| Our server answers as many questions, faster, with no false claims | **Yes, with caveats:** 11 correct, 4 partial, median 18.1 s, 0 false claims. One run per arm, and the comparison arms are a month older |
| Our server's citations can be trusted without checking | **No:** 25 unverified IDs |
| The agent states no invented figures | **Yes, on the 15 benchmark questions:** every stated value came from an official series through a fixed recipe |
| The agent answers correctly and completely | **Not yet:** 9 of 15 values right on 2026-11-25, 4 of them behind a failed step (fix merged, not re-run), and three cases of "verified" over an incomplete or wrong answer in testing |
| "12 seconds" for the agent end to end | **No:** median 25.9 s with the live planner. With fixed plans, the data path takes under a second |
| "4 hours" of manual research | **Not measured:** one attempt by one team member ended without a figure |
| How real researchers use or trust the agent | **Not tested:** the researcher sessions were played by an AI |

## 7. Limits

- **One run each.** Each baseline arm and the live agent run were run once. The planner varies
  between runs, so a rerun may differ.
- **Different grading.** The baseline was graded by code (with hand re-grades recorded in
  `manual_overrides.json`). The 25 November agent run was graded by hand against the same
  ground truth and tolerances. The CAN-41 harness's Tier 1 and Tier 2 scores exist only for
  the three fixed-plan questions.
- **Different timings.** Baseline times are each answer's wall-clock time in Claude Code. Agent
  times are the page's node durations. Both include the model's planning.
- **Not re-run after the fixes.** PRs #115 and #117 merged after the live run. Their effect with
  the live planner is not measured.
- **Simulated users.** The pilot and sessions used imaginary researchers played by an AI. They
  show how the agent behaved, not how real people would use it.
- **Manual research not measured.** See section 4.5.
- **A small, local benchmark.** 15 questions about one region. The results say nothing about
  other topics or regions.
- **One model family.** Every arm used Claude models.
- **No cost measure.** Token use and cost were not recorded for the live runs.
- **Our own answer key.** The team wrote the ground truth from official releases. Where an
  answer used a different valid series, we graded it partial and checked it by hand.

## 8. What we'd do next

1. Re-run all 15 questions with the live planner on current `main`, with the CAN-41 harness
   (`run_agent_evals.py run`), to measure the effect of PRs #115, #117, #120 and #131 and get Tier 1
   scores for the full set.
2. Time two or three people from outside the project on GT-01, GT-05 and GT-12, using the
   protocol.
3. Record token cost per question in the harness.
4. Check that the method fits the question. Since PR #131, "verified" also means every input
   matched the publisher and each result was recomputed from them, but not that the right
   calculation was chosen.

## 9. Reproduce

```bash
# Grade the committed baseline runs (no key needed)
uv run python collaboration/benchmarks/run_baseline.py grade

# Grade the committed fixed-plan agent run (no key needed)
uv run python collaboration/benchmarks/run_agent_evals.py grade collaboration/benchmarks/agent_evals/runs/agent_demo_live_20261104.jsonl

# Run all 15 questions with the live planner (needs ANTHROPIC_API_KEY; spends API credit)
uv run python collaboration/benchmarks/run_agent_evals.py run
```

## 10. Sources

- **Ground truth:** `collaboration/benchmarks/gta_ground_truth_v1.json` (CAN-14).
- **Baseline:** `collaboration/benchmarks/baseline/baseline_results_v1.md` and `.json`; the run
  files in `collaboration/benchmarks/baseline/runs/` (five from 2026-10-22, and
  `2026-11-25_candata_mcp_claude-sonnet-5-5.jsonl` from PR #114); hand re-grades in
  `collaboration/benchmarks/baseline/manual_overrides.json`; why CanData-MCP scored 3 of 15 on
  22 October in `collaboration/benchmarks/baseline/README.md`.
- **Agent, live planner, and manual research (2026-11-25):**
  `CAN_55_live_run_2026-11-25_results.md` and `CAN_55_live_run_2026-11-25_raw.json` (PR #113).
- **Agent, fixed plans (2026-11-04):**
  `collaboration/benchmarks/agent_evals/runs/agent_demo_live_20261104.jsonl` and its report
  (CAN-41, PR #64).
- **Pilot and researcher sessions:** `collaboration/user-testing/pilot_results.md` and
  `collaboration/user-testing/researcher_sessions_results.md`.
- **Fixes since the run:** PR #115 (#112) and PR #117 (#79), both merged 2026-12-02; PR #130 (#102),
  merged 2026-12-04; PR #120 (#59), merged 2026-12-13; and PR #131 (#116), merged 2026-12-21.
- **Section drafts this report is built from:** `CAN_55_framing_and_claims_DRAFT.md`,
  `CAN_55_evaluation_method_and_results_DRAFT.md`, `CAN_55_user_testing_and_lessons_DRAFT.md`
  and `CAN_55_manual_research_protocol.md`.
