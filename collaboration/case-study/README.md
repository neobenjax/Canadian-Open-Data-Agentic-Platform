# CAN-55 case study: index and status

**The report: [`CAN_55_case_study.md`](CAN_55_case_study.md)** (2026-12-04). It combines the
sections below into one document, using the measured results to 2026-12-04. "4 hours vs 12
seconds" is not claimed: the agent's measured median is 25.9 s, and manual research has not been
timed to an answer. If manual timing sessions run before 2026-12-16, their results are added as
a new section of the report.

CAN-55 is the case study comparing manual research with agentic synthesis. The files below are
the section drafts and the raw evidence the report is built from. Nothing here claims more than
a committed test, run file or official source supports.

## Sections

| # | Section | Owner | Status |
|---|---------|-------|--------|
| 1 | Framing and what we claim: `CAN_55_framing_and_claims_DRAFT.md` | Yassir | Draft |
| 2 | Benchmark, baseline and agent harness: `CAN_55_evaluation_method_and_results_DRAFT.md` | Samir | Draft in PR #68, not merged |
| 3 | Manual-research timing: `CAN_55_manual_research_protocol.md` | Yassir | Protocol only. No one has been timed yet |
| 4 | User testing and what broke: `CAN_55_user_testing_and_lessons_DRAFT.md` | Yassir | Draft, from the pilot (2026-11-09, 2026-11-10) and the researcher sessions (2026-11-17) |
| 5 | Limits and reproduction | Both | In the report, sections 7 and 9 |

## What is still open before this can be published

1. **Time manual research.** No manual research has been timed. Without it, the "4 hours" in the
   task title cannot be claimed. See section 3.
2. **Time the agent end to end on the 15 benchmark questions.** Done once on 2026-11-25 (#113):
   a median of 25.9 s with the live planner. A rerun with
   `collaboration/benchmarks/run_agent_evals.py run`, after the fixes below, needs an API key.
   Nothing measured supports "12 seconds".
3. **Re-run the CanData-MCP baseline arm on `main`.** The committed arm is from 2026-10-22 and
   scored 3 of 15. #114 re-ran it on `main` on 2026-11-25: 11 correct, 4 partial, 0 declined
   (closed #54, BEN-58).
4. **Re-test the fixed problems live.** The live run of 2026-11-25 (#113) re-tested #106 and
   #107. The page now flags GT-05's missing prior year but the planner still returns only 2025,
   and the #107 rate check made four comparison plans end in a failed step (#112, closed by PR
   #115 on 2026-12-02; not yet re-run with the live planner). #108 and #111 merged on 2026-11-26
   and were checked live on their branches.
5. **Decide where the report is published.** Decided: this folder,
   [`CAN_55_case_study.md`](CAN_55_case_study.md).
6. **Align the owner.** `TASKS.md` lists Yassir and Samir; BEN-36 in Linear lists Samir as owner
   and Yassir as collaborator.

## Issues this case study points to

These are the open and recent issues behind the findings. Re-check their status before
publishing.

| Issue | Linear | What it covers | State on 2026-12-09 |
|---|---|---|---|
| #109 | BEN-77 | Significance questions get no answer, though standard errors are verified | Closed by PR #111 (2026-11-26) |
| #103 | BEN-75 | A wrong "no table" decline | Closed by PR #108 (2026-11-26) |
| #102 | BEN-76 | A French question answered in English; a wrong axis label | Closed by PR #130 (2026-12-04): the page says the reply is in English and shows French series titles; the axis label follows the input unit |
| #80 | BEN-69 | No plain-language answer line | Open |
| #79 | BEN-68 | GT-09 uses all 12 planning turns and shows a raw error | Closed by PR #117 (2026-12-02) |
| #112 | BEN-78 | Four correct comparison answers end in a failed spread step | Closed by PR #115 (2026-12-02) |
| #54 | BEN-58 | Re-run the CanData-MCP baseline arm on `main` | Closed by PR #114 (2026-11-26) |
| #55 | BEN-59 | The harness targets 30 questions but the benchmark has 15 | Closed (2026-11-28) |
| #78, #101 | BEN-67, BEN-74 | Missing prior year; wrong spread | Closed by PRs #106 and #107 |

## Rules for every section

- Cite a source for each number: a committed run file, a report or an official table.
- Say when a result is simulated. The researcher sessions used imaginary, AI-played personas
  and say nothing about how real researchers behave.
- Report results that do not favour the project. On 2026-10-22 the community server answered 11
  of 15 questions and CanData-MCP answered 3.
