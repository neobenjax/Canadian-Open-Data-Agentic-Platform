# CAN-24: Citation Verifier

**Owner:** Samir · **Milestone:** 2 (Sprint 2) · **Linear:** BEN-19 · **Code:** `packages/agent-orchestrator/src/candata_agent/verifier.py`

The Citation Verifier is the last node before an answer leaves the graph. Every figure the agent wants to state comes in as a **claim**: a value plus its two-tier Citation Envelope. The verifier checks each claim against Statistics Canada WDS, Bank of Canada Valet, or Open Government Canada CKAN, and only an all-verified report may go to the user.

## What it checks

For each claim, in order. The first failure decides the verdict.

| Step | Check | Verdict on failure |
| :-- | :-- | :-- |
| 1 | Tier 1 is well formed: `NN-NN-NNNN-NN` table and `vNNN` vector (StatCan), Valet series name, or UUID `table_id` / `vector_id` (CKAN). Period is `YYYY`, `YYYY-MM`, `YYYY-MM-DD`, or `start/end` (may be `None` for CKAN datasets with no `time_period_coverage`). StatCan citations must carry `release_or_revision_date`. | `malformed_citation` (the source is never called) |
| 2 | The vector or CKAN package exists. | `not_found` |
| 3 | The vector belongs to the cited table (and coordinate when given: `125.3.3` equals `125.3.3.0.0.0.0.0.0.0`), or the CKAN resource belongs to the cited package. | `table_mismatch` |
| 4 | Every cited period has an observation with a published value (or the cited CKAN DataStore row and field exist and are non-empty). | `period_not_found`, `not_found`, `suppressed` |
| 5 | The stated value matches the official value to its published precision (±half the last published decimal). | `value_mismatch` |
| 6 | The cited release date is the official one (`releaseTime` for StatCan, `metadata_modified` for CKAN). Older means the series was revised (StatCan) or the package was modified (CKAN) since. | `stale_release`, `release_mismatch` |
| — | The source can't be reached (network error, outage page) or no `CKANSource` is configured for a CKAN claim. | `source_unavailable`, which never passes |

- **Citation-only claims:** a claim with `value=None` checks the citation only. Use it for range citations (for example `2024-01/2025-12` behind a computed annual total), CKAN package/resource citations without a row coordinate, and the inputs of computed figures. A value claim must cite a single period (StatCan/Valet) or a DataStore row and field (CKAN).
- **Range values (#116):** a range claim can carry `values`, the value used for each period (`{"2025-01-01": 2045.0, ...}`). Each one is compared with the official observation at its published precision, from the same single fetch. An official value missing from `values`, or a value used for a period with no official value, fails with `value_mismatch`. A period carried as `None` (a "not available" or suppressed row the fetcher keeps) passes when the publisher has no value for it either. A claim can't carry both `value` and `values`. The Supervisor's verifier node sends every fetched series this way (`docs/CAN_22_SUPERVISOR.md`).
- **Quality flags:** StatCan `statusCode` and `symbolCode` are passed through on every verdict, so the answer can carry "use with caution" without failing.
- **Valet:** publishes no release dates, so step 6 doesn't apply to Bank of Canada claims.
- **Open Government Canada (CKAN):** routed when `publisher` starts with `"Open Government Canada"` or `table_id` is a UUID. Pass an optional `ckan: CKANSource | None = None` to `CitationVerifier` (and `build_agent_graph`). When `ckan` is omitted, CKAN claims fail with `source_unavailable` rather than `malformed_citation`.
  - Package citations (`vector_id == table_id`) and resource citations (`vector_id == resource_id`) verify package existence, resource membership (`table_mismatch`), and `metadata_modified` freshness (`stale_release` / `release_mismatch`).
  - **CKAN `stale_release` semantics:** on `open.canada.ca`, `metadata_modified` changes on *any* edit to the package, including metadata-only edits (tags, descriptions, or adding another resource). As a result, `stale_release` for CKAN means "the package was modified since", **not** necessarily "the data was revised". That errs on the safe side, though it triggers more often than StatCan's `releaseTime`. A possible follow-up for resource citations is comparing against the resource's own `last_modified` timestamp.
  - **Missing `metadata_modified`:** if `package_show` returns no `metadata_modified`, package existence, resource membership, and (when applicable) DataStore cell values are still checked, and the verdict remains `verified` with a message explicitly noting that the release date was not checked because no `metadata_modified` was published.
  - Value claims (`value is not None`) require a DataStore resource citation with `enrichment.coordinate` in `row=<_id>, field=<column>` form, which is checked live via `datastore_search` (`filters={"_id": row_id}`). Citations that cannot identify a row (package-level citations or the default `"DataStore (N rows)"` summary coordinate) are not faked: they fail with `malformed_citation` instructing callers to use `value=None` for table-level verification or supply a row coordinate.

## Using it

```python
from candata_agent.verifier import CitationVerifier, Claim, make_citation_verifier_node
from candata_mcp.connectors.boc_valet import ValetClient
from candata_mcp.connectors.ckan_open_canada import CKANClient
from candata_mcp.connectors.statcan_wds import StatCanClient

async with StatCanClient() as statcan, ValetClient() as valet, CKANClient() as ckan:
    verifier = CitationVerifier(statcan, valet, ckan=ckan)
    report = await verifier.verify([Claim(citation, 2045.0, "Toronto 2BR rent, 2025")])
    report.passed  # False if any claim failed
    report.failures  # the failing ClaimVerdicts, each with code + message
    report.to_dict()  # JSON-safe, for traces and audit logs

node = make_citation_verifier_node(
    verifier
)  # LangGraph node: reads `claims`, writes `verification`
```

The node accepts a dict state or an attribute-style state. That lets it be wired before the CAN-21 `AgentState` (#34) settles. Once it does, add a `claims` channel and a `verification` field, and route a failed report back to the Data Analyst (CAN-23) or to a HITL interrupt, never to the final answer.

**For CAN-25 tracing:**
- The node is a single async function, `citation_verifier`.
- `report.to_dict()` gives per-claim codes, which can go on the span as attributes.
- The verifier makes no LLM calls, so it uses no tokens. Its latency is the WDS and Valet round trips, one per claim.

## Connector change

`StatCanClient.get_data_by_reference_period(vector_id, start, end=None)` wraps WDS `getDataFromVectorByReferencePeriodRange` (GET). The other WDS calls are POSTs, so `_post_json` now delegates to a shared `_request_json(method, …)`. Retries, the 409 maintenance-window handling and JSON validation are unchanged.

## Verification

- 22 offline tests in `tests/test_citation_verifier.py`, built from real figures:
  - GT-01 rent, $2,045 and $1,972
  - the $2,632 listing-site trap
  - the v729961 July 2025 gap (statusCode 1)
  - the GT-13 policy rate
  - malformed IDs, stale and non-existent release dates, an unknown vector against an outage
  - the node with both state styles
  - the new client call
- **Live:** `uv run pytest -m live tests/test_citation_verifier.py` verifies all 37 citations in `gta_ground_truth_v1.json` against WDS and Valet, plus the GT-01 values. It passed on Oct 28, 2026, with no stale release dates.

## Hardening follow-ups (BEN-46, BEN-47, BEN-48)

Three fixes from the #36 review (GitHub #37, #38, #39):

- **Release dates are parsed, not compared as text (BEN-46, AGENTS.md §8).**
  - `release_or_revision_date` and the WDS `releaseTime` are both parsed as Eastern Time before step 6. An offset such as `+00:00` is converted.
  - `2025-12-17T08:30:00` and `2025-12-17T13:30:00+00:00` now match a `2025-12-17T08:30` release. As text, they were a `release_mismatch`.
  - A date-only citation (`2025-12-17`) matches any release that day. As text it sorted before `2025-12-17T08:30`, so a same-day citation came out `stale_release`.
  - The latest release among several observations is picked by time, not by string order.
  - A cited date that isn't ISO 8601 is `malformed_citation` at step 1, so the source is never called. An official release time that can't be parsed never matches.
- **Unknown vectors come from the exception type (BEN-47).**
  - The WDS client raises `StatCanFailedStatusError`, a subclass of `StatCanResponseError`, when WDS answers 200 with `status: FAILED`. The verifier maps that to `not_found`.
  - Every other `StatCanResponseError` is `source_unavailable`, even if its message says "WDS call failed".
- **Valet precision comes from the raw payload (BEN-48).**
  - The Valet `Observation` now carries `decimals`, counted from the published string: `"3.00"` is 2, `"4"` is 0.
  - The tolerance is half the last published decimal, so `3.04` no longer passes against a published `3.00`. Reading precision from `repr(3.0)` had widened it tenfold.
  - When Valet sends a JSON number or an exponent form, `decimals` is `None`, and the verifier falls back to the float's own digits.
- **No bare `assert`s.** The four in the verifier are now explicit checks that return a failing verdict, so running Python with `-O` can't skip them.

Tests:
- `tests/test_citation_verifier.py`: 8 new tests.
  - Release dates: three equivalent formats, an earlier date-only citation, a later release in another format, an unparseable date, and picking the latest release by time.
  - Unknown vectors: the type is what counts, not the message text, plus a mocked WDS `FAILED` response through the real client.
  - Valet: the tolerance from published decimals.
  - 7 of them fail against the previous verifier.
- `tests/connectors/test_boc_valet.py`: precision read from five raw values.

## Not in scope

- Extracting claims from model text. The Data Analyst or Supervisor hands over structured claims.
- Checking computed figures (growth rates, shares). Verify their inputs here; the arithmetic is the Data Analyst's exact SQL (CAN-23).
- Concurrency. Claims are checked one at a time, which keeps WDS usage polite. Batch per vector if latency matters once traced.
