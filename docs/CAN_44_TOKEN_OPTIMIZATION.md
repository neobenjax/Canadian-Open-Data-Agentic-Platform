# CAN-44: Token Cost Optimization with Prompt Caching and Compressed Checkpoint Serialization

**Owners:** Yassir / Benjamin · **Milestone:** 4 · **Linear:** BEN-28 · **Code:** `packages/agent-orchestrator/src/candata_agent/`

CAN-44 optimizes token expenditure, planner execution latency, and checkpoint storage footprint across the multi-agent orchestration lifecycle. It introduces Anthropic Prompt Caching on planner turns and transparent zlib compression on LangGraph state serialization.

---

## 1. Architecture Overview

```
                                  Prompt Caching
                     ┌──────────────────────────────────────┐
                     │ Anthropic Messages API               │
                     │  - System Prompt (ephemeral cache)   │
                     │  - Tool Schemas  (ephemeral cache)   │
                     │  - Multi-Turn Msg(ephemeral cache)   │
                     └──────────────────┬───────────────────┘
                                        │ Token Metrics
                                        ▼
┌──────────────────┐            ┌───────────────┐            ┌──────────────────────────┐
│ ClaudePlanner    ├───────────►│ PlannerResult ├───────────►│ TokenBudget              │
│ (supervisor)     │            │               │            │ - cache_creation_tokens  │
└──────────────────┘            └───────────────┘            │ - cache_read_tokens      │
                                                             │ - cache_savings_rate     │
                                                             └──────────────────────────┘

                               Checkpointer Serialization
                     ┌──────────────────────────────────────┐
                     │ CompressedSerializer                 │
                     │  - <128 bytes: Raw JsonPlus          │
                     │  - >=128 bytes: zlib (+zlib tag)     │
                     └──────────────────┬───────────────────┘
                                        │
                                        ▼
                                ┌─────────────────┐
                                │ AsyncSqliteSaver│
                                └─────────────────┘
```

---

## 2. Anthropic Prompt Caching (`candata_agent/supervisor/planner.py`)

The supervisor planner frequently invokes Claude across multi-turn discovery loops (inspecting StatCan tables, dimensions, and coordinates). Each turn re-submits the extensive Canadian open data system instructions and tool definitions.

### Ephemeral Cache Breakpoints
Prompt caching places up to 3 ephemeral breakpoints (well within Anthropic's 4-breakpoint limit):
1. **System Prompt Block:** The core instructions and catalog of execution tools are passed as a structured `BetaTextBlockParam` with `"cache_control": {"type": "ephemeral"}`.
2. **Planner Tools Catalog:** Cache control is placed on the final tool in `PLANNER_TOOLS` (`decline`), caching the entire tool definitions list in a single breakpoint.
3. **Multi-Turn Conversation History:** In `_with_turn_cache(messages)`, ephemeral cache control is applied to the final content block of the latest message in the conversation. As multi-turn discovery turns accumulate (5–12 turns), previous turns are served directly from cache rather than reprocessed.

```python
self._system_blocks: list[BetaTextBlockParam] = [
    {
        "type": "text",
        "text": self._system,
        "cache_control": {"type": "ephemeral"},
    }
]
self._tools: list[BetaToolParam] = [
    cast(BetaToolParam, {**tool, "cache_control": {"type": "ephemeral"}})
    if i == len(PLANNER_TOOLS) - 1
    else tool
    for i, tool in enumerate(PLANNER_TOOLS)
]
```

### Beta Header Activation
Requests include `server-side-fallback-2026-07-01` in the API `betas` parameter. Prompt caching is generally available (GA) on Anthropic Messages API.

### Token Telemetry & Opus 5.5 Pricing
Anthropic API usage metrics `cache_creation_input_tokens` and `cache_read_input_tokens` are recorded and aggregated across turns in `PlannerResult`:
- Base input tokens on Claude Opus 5.5: \$4.00 per MTok.
- Cache writes cost $1.25\times$ base input tokens (\$5.00 per MTok).
- Cache reads cost $0.05\times$ base input tokens (\$0.20 per MTok, a **95% discount**).
- Subsequent turns within the 5-minute TTL read from cache, drastically reducing cost and latency.

---

## 3. Token Budget Tracking (`candata_agent/state.py`, `supervisor/node.py` & `tracing.py`)

### Billed-Equivalent vs. Raw Processed Tokens under Prompt Caching
Under Anthropic prompt caching, `response.usage.input_tokens` counts **only uncached prompt tokens** (tokens not covered by a cache breakpoint). Cache writes (`cache_creation_input_tokens`) and cache reads (`cache_read_input_tokens`) are returned in separate usage fields.

- **Planner accumulation (`candata_agent/supervisor/planner.py`):** Across turns in `ClaudePlanner.plan()`, `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, and `cache_read_input_tokens` are summed independently onto `PlannerResult` (and `PlanningError`).
- **State update (`candata_agent/supervisor/node.py`):** `AgentState.token_budget` is a plain replaced field (no custom reducer). The supervisor node's `_spent()` helper builds a new cumulative `TokenBudget` by adding each of the four counters from the planner outcome onto the incoming `TokenBudget`.
- **Budget semantics (`candata_agent/state.py`):**
  - `total_tokens_used` is synchronized to `prompt_tokens_used + completion_tokens_used` — i.e., **billed-equivalent uncached input + output**, not total raw tokens processed.
  - `cache_creation_tokens_used` and `cache_read_tokens_used` are tracked separately and are **not** included in `total_tokens_used` or subtracted from `max_budget`.

    Note that excluding cache writes means the budget (`total_tokens_used` / `remaining_tokens`) understates real spend when cache writes are large: cache writes are billed at ~1.25x the base input rate (5-minute TTL) yet are not counted against `max_budget`, whereas cache reads (~0.1x base input) are inexpensive enough to exclude without distorting budget tracking. OpenTelemetry cost reporting (`candata.cost_usd`) has the same gap because `TokenPricing.cost()` prices only uncached input and output tokens.
  - "Billed-equivalent" here means tokens billed at the base input/output rates. Cache writes and cache reads are billed too, at their own rates, so `total_tokens_used` is not the full bill; cost reporting (`TokenPricing`) uses the same uncached input and output counts.
  - **Design decision:** `max_budget` and `remaining_tokens` (`max(0, max_budget - total_tokens_used)`) deliberately remain on billed-equivalent tokens so cached prompt reuse does not prematurely exhaust the session budget.
- **Read-only raw processed token properties (not serialized by Pydantic):**
  - `raw_input_tokens_processed`: `prompt_tokens_used + cache_creation_tokens_used + cache_read_tokens_used`
  - `raw_tokens_processed`: `raw_input_tokens_processed + completion_tokens_used`
  - `cache_savings_rate`: ratio of input tokens served from cache to total raw input tokens processed:
    $$\text{cache\_savings\_rate} = \frac{\text{cache\_read\_tokens\_used}}{\text{raw\_input\_tokens\_processed}}$$
- **OpenTelemetry reporting (`candata_agent/tracing.py`):** `_record_tokens()` records per-step uncached input and output deltas on `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, and `gen_ai.usage.total_tokens`; cumulative remaining billed-equivalent budget on `candata.tokens_remaining`; and cumulative raw tokens processed on `candata.tokens_processed_cumulative`.

The denominator of `cache_savings_rate` uses `raw_input_tokens_processed` (uncached prompt + cache creation + cache read) to avoid inflating the savings rate on turns where cache writes occur.

---

## 4. Compressed Checkpoint Serialization (`candata_agent/checkpoint.py`)

Multi-agent LangGraph executions accumulate tabular data, message histories, and citation structures into `AgentState`. Default uncompressed JSON checkpoints can grow to several megabytes over long threads.

### `CompressedSerializer` Implementation
`CompressedSerializer` implements LangGraph's `SerializerProtocol`:
- **Threshold:** Payloads below 128 bytes skip compression to avoid compression overhead.
- **Algorithm:** Standard `zlib` compression (level 6) applied to serialized JSON bytes.
- **Type Tagging:** Prefixes the type string with `+zlib` (e.g., `json+zlib`).
- **Decompression:** `loads_typed` detects `+zlib` suffix and decompresses before delegating to the base serializer.
- **Backwards Compatibility:** Legacy checkpoints without `+zlib` are decoded directly without modification.

### Compression Benchmarks (Synthetic Test Fixture)
> [!NOTE]
> The benchmark below is measured on a synthetic test fixture (`test_compressed_serializer_large_payload_compresses_and_roundtrips` with 100 observations). In production environments, real-world compression ratios will vary based on observation payload variance, metadata diversity, and message lengths.

For realistic checkpoint payloads (containing 100+ observations and metadata):
- Uncompressed: ~3.8 KB
- Compressed: ~0.6 KB
- **Payload size reduction:** **84.2%** (well exceeding the 70% requirement).

`AsyncSqliteSaver` defaults to `CompressedSerializer`, providing zero-configuration compression for all checkpoints.

---

## 5. Verification & Unit Tests

Unit tests are implemented in `tests/test_token_optimization.py` and `tests/test_tracing.py`:
- `test_token_budget_defaults_and_validation`: Verifies initialization, `cache_savings_rate`, `raw_input_tokens_processed`, and `raw_tokens_processed` calculations.
- `test_token_budget_raw_processed_properties_and_serialization`: Verifies billed-equivalent vs. raw processed token properties, unchanged `remaining_tokens` semantics, and that computed properties are not serialized into Pydantic dumps.
- `test_compressed_serializer_small_payload_skips_compression`: Checks threshold behavior.
- `test_compressed_serializer_large_payload_compresses_and_roundtrips`: Verifies >70% compression ratio and Decimal/dict roundtrip fidelity.
- `test_compressed_serializer_backwards_compatibility_with_uncompressed`: Ensures legacy checkpoints load without error.
- `test_async_sqlite_saver_uses_compressed_serializer_by_default`: Validates checkpointer integration in SQLite.
- `test_claude_planner_prompt_caching_request_structure_and_usage`: Checks Anthropic request formatting with `cache_control` and usage parsing.
- `test_claude_planner_multi_turn_caching_request_structure`: Verifies multi-turn message history caching across sequential turns.
- `test_supervisor_node_accumulates_cache_tokens_into_token_budget`: Tests budget update and raw processed token properties in the supervisor node.
- `test_token_usage_records_raw_processed_tokens_with_cache`: Verifies `candata.tokens_processed_cumulative` alongside `candata.tokens_remaining` on node spans when cache tokens are present.

> [!NOTE]
> **Pending (#84 / BEN-84):** Empirical verification that `cache_read_input_tokens > 0` on turn 2 against the live Anthropic Messages API still requires a spend-capped live run.
