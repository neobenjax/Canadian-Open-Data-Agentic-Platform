# CAN-33: Human-in-the-loop `interrupt()` for ambiguous members

When a question's term matches more than one member of a table dimension, the agent no longer
picks one silently. It pauses with LangGraph's `interrupt()`, asks the user which one they mean,
and plans again with the answer. The guardrail 6 example is two members both named
"Smiths Falls, Ontario". Municipal and CMA boundaries are the same kind of problem.

**Stacked on #67 (CAN-43).** The clarification text goes through its output validators, and
every clarification call is in its audit trail.

## Where the interrupt fires, and why

There were two candidate trigger points:
- **At planning:** in `find_members` and `lookup_series`.
- **At fetch:** when the connector raises `StatCanAmbiguousMemberError`.

In the current graph, the fetcher loads series by **vector ID**, which is never ambiguous, and
nothing in the graph calls `resolve_coordinate`, the only place the connector raises
`StatCanAmbiguousMemberError`. So ambiguity can only arise while the planner chooses members,
and that's where the interrupt fires. If a fetch-by-name step is ever added, it should raise
into the same `human_clarification` node.

## Flow

```text
supervisor --plan--------------> data_fetcher / data_analyst ... --> citation_verifier --> END
           --clarification----> human_clarification --interrupt()-- (paused)
                                       ^-- Command(resume=<member>) --> supervisor (plans again)
```

1. **Planner** (`supervisor/planner.py`):
   - **Shared names are marked.** `find_members` marks every member whose name another member
     of the same dimension shares (`same_name_as_another_member`). The comparison ignores
     case, accents and spacing.
   - **Each match says where it sits (#57).** A match also gives its parent member
     (`parent_member_id` and `parent`) and its French name (`name_fr`, when it differs), and
     the query matches English or French names. So the model can tell two members with the
     same name apart, and a French term such as "femmes" finds "Women+".
   - **Options say which place is which (#57).** A member whose name is shared is offered with
     its parent, for example "Smiths Falls, Ontario (in Lanark, Ontario)", instead of the bare
     name twice. The page and the "Clarified" message still add the member ID.
   - **Shared names are refused.** `lookup_series` refuses a coordinate that uses such a
     member until the user has chosen it. This is deterministic and doesn't depend on the
     model's judgment.
   - **Looser ambiguity is the model's call.** For cases like a municipality versus a CMA,
     the model calls the new `request_clarification` tool, with the term, table, dimension,
     member IDs and a question for the user.
   - **Options must be real.** They have to be members that `find_members` returned for that
     table and dimension, at least two and distinct. The term and question pass the CAN-43
     text validators.
   - **Planning again.** `plan(question, resolved=[...])` adds each choice to the prompt and
     allows only the chosen member.
2. **Supervisor** (`supervisor/node.py`):
   - It stores the request as `active_interrupt`, a `HITLInterrupt` of type
     `ambiguous_member`, and routes to `human_clarification`.
   - The model call happens in the Supervisor and the pause in a separate node. LangGraph
     re-runs an interrupted node from the start on resume, so this split means resuming never
     repeats or bills the planner call.
3. **`human_clarification` node**:
   - It calls `interrupt(payload)`, with the question, term, table, dimension and options.
   - The resume value can be:
     - a member ID (int or text)
     - an exact member name
     - a mapping with `member_id` or `name`
     - `cancel`
   - Anything else asks again, with an `error` in the payload. The planner isn't called again.
   - The choice is saved in `scratchpad["clarifications"]` and the Supervisor plans again.
4. **Limits:**
   - At most 3 clarifications per question; after that the question is declined.
   - Asking a new question instead of answering replaces the pending clarification.
   - Cancelling declines the question.
5. **UI** (`ui/stream.py`, `apps/agent-ui/app.py`):
   - `stream_question` yields `ClarificationNeeded` when the run pauses.
   - `stream_question(..., resume=answer)` continues it.
   - The page shows the question as a radio list with Continue and Cancel buttons.

## Verification

- `tests/test_clarification.py` has 11 tests:
  - **Answer matching:** by ID or exact name only; bools, floats, partial names and unknown
    IDs are refused.
  - **Planner:**
    - same-name members are marked, even with irregular spacing
    - `lookup_series` refuses them
    - a clarification offering an undiscovered member is refused
    - a valid one ends planning
    - after a choice, only the chosen member is accepted
  - **Graph:**
    - a question pauses
    - a wrong answer asks again without re-planning
    - the right answer plans again with the choice and verifies
    - messages and audit merge across the runs
    - a fork from the paused checkpoint with the other member also verifies (guardrail 26:
      several invocations on one thread, checkpoint history, and fork)
  - **Edge cases:** cancel, a new question replacing an unanswered clarification, and the
    3-clarification limit.
  - **UI stream:** a `ClarificationNeeded` event, then a resumed run showing only its own
    messages.
- **Page, headless:** Streamlit `AppTest` with a scripted planner and fake sources showed the
  question, the two Smiths Falls options and a verified result after Continue. The planner
  received the user's choice.
- `scripts/verify.py` is clean: 430 passed.
- The test also caught a real bug: `find_members` didn't match member names with irregular
  spacing. Names are now compared with collapsed whitespace.

## Live check (Nov 15)

Run on `main` (4c42f49) with the live planner, in the Streamlit page.

- Asked: "How many homes were started in the Toronto area in 2025, and how is that different
  from 2024?" The page answered for Toronto (series v42127955), shown as verified.
- Follow-up in the same conversation: "What about Ottawa?" The page paused and asked whether
  to use the whole Ottawa-Gatineau area (member 12) or the Ontario part (member 13), as a
  radio list with Continue and Cancel.
- Chose member 13. The run resumed through Clarification, Supervisor, Data Fetcher, Data
  Analyst and Citation Verifier and answered for Ottawa-Gatineau (Ontario part), series
  v42127775: 10,864 for 2025, shown as verified. The follow-up kept the housing-starts
  context.
- Smiths Falls: a script scan of 150 candidate Statistics Canada tables found none with two
  Smiths Falls members, so the live test used Ottawa-Gatineau. The agent was not run on
  Smiths Falls.
- Seen in the same run: the 2024 value and the change were blank in the Ottawa result (#78).

## Live check of parents and French names (Dec 2, #57)

`find_members` against live WDS metadata:

| Table | Query | Match |
|---|---|---|
| 14-10-0287-01 (Labour Force Survey) | `femmes` | 3 "Women+" (`name_fr` "Femmes+"), parent 1 "Total - Gender". Before #57 nothing matched |
| 17-10-0009-01 (population estimates) | `québec` | 6 "Quebec" (`name_fr` "Québec"), parent 1 "Canada" |
| 98-10-0002-01 (2021 Census) | `smiths falls` | 2529 "Smiths Falls", parent 2521 "Lanark" |

## Known gaps / follow-ups

- **Live run covers one case.** The pause has been run live once, on Ottawa-Gatineau (see Live
  check). Whether Claude asks at the right times for other looser ambiguities is still only
  shown by more live runs. The same-name case is enforced in code.
- **Page layout.** The two-pane page (#86) keeps the `ClarificationNeeded` and `resume=`
  contract. The live run showed the radio list with Continue and Cancel.
- **Other interrupt types.** `HITLInterrupt` also defines `confidentiality_suppressed`,
  `policy_exception` and `user_confirmation`; only `ambiguous_member` is raised so far.
