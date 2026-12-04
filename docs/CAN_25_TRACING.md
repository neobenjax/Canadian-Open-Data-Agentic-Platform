# CAN-25: OpenTelemetry Tracing for Sub-Agents

**Owner:** Yassir · **Milestone:** 2 (Sprint 2) · **Linear:** BEN-20 · **Code:** `packages/agent-orchestrator/src/candata_agent/tracing.py`

Every graph invocation emits one OpenTelemetry trace: a `graph.run` root span with one `agent.<name>` child span per node run. A node span records step latency and, for nodes that call a model, the tokens and estimated cost added by that step. Spans export over OTLP/HTTP to Arize Phoenix and LangSmith.

## Using it

```python
from candata_agent import TokenPricing, setup_tracing, traced_node, traced_run

setup_tracing()  # once at startup; reads the environment, returns None if nothing is set


@traced_node("supervisor", pricing=TokenPricing(input_per_million=3.0, output_per_million=15.0))
async def supervisor(state: AgentState) -> dict[str, Any]:
    ...
    return {"plan": plan, "token_budget": new_budget}


# Where the compiled graph is invoked, use traced_run instead of app.ainvoke:
result = await traced_run(app, {"run_id": run_id, ...}, {"configurable": {"thread_id": thread_id}})
```

`traced_node` works on any async node taking a Pydantic `AgentState` or a dict state, with extra positional or keyword arguments passed through. A node that returns `None` (which LangGraph allows) still returns `None`: the decorator hands back exactly what the node returned.

## What a span carries

| Attribute | Source |
| :-- | :-- |
| `candata.agent` | the name given to `traced_node` (node spans only) |
| `candata.run_id`, `candata.thread_id`, `candata.session_id` | `AgentState`, on node spans and the `graph.run` root (the root also reads `configurable.thread_id` from the config) |
| `candata.latency_ms` | wall time of the node or, on `graph.run`, of the whole invocation; also set when it raises |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.total_tokens` | node span: uncached input and output deltas from `token_budget` in the node's update minus the one it received, never below 0. `graph.run`: the sum over the run's nodes (0 when no node reports tokens) |
| `candata.tokens_remaining` | `TokenBudget.remaining_tokens` after the step — remaining billed-equivalent budget (excludes cache reads/writes; node spans only) |
| `candata.tokens_processed_cumulative` | `TokenBudget.raw_tokens_processed` after the step — a running total of raw tokens processed including cache writes and cache reads (node spans only). Unlike the per-step `gen_ai.usage.*` attributes on the same span, this is cumulative, so a dashboard must not sum it across spans |
| `candata.cost_usd` | tokens × `TokenPricing`, only when pricing is passed. On `graph.run`: the sum over the nodes that have pricing, absent if none do |

**One graph invocation is one trace.** `traced_run` opens the `graph.run` root span, calls `app.ainvoke` inside it, and the node spans become its children through OpenTelemetry's own context (checked with a real LangGraph graph; the context reaches the node tasks). The root span gives the run its end-to-end latency, so a run shows as one tree in Phoenix or LangSmith: `graph.run` → `agent.supervisor`, `agent.data_analyst`, `agent.citation_verifier`.

- **Two questions on one thread are two traces.** `AgentState.trace_context` is checkpointed, so a node that read its parent from state would attach the second question to the first question's finished span. Node spans therefore never read parent context from state. `traced_run` also overwrites `input.trace_context` with the new root's context, so the checkpoint always points at the latest run.
- **Tracing never writes a state channel.** `traced_node` returns the node's update unchanged. Two traced nodes in one parallel step cannot collide on `trace_context` (LangGraph rejects two writes to one key in a step).
- **Run totals are per run.** The `graph.run` span sums what its own nodes added rather than reading the final `token_budget`, because a checkpointed budget is cumulative over the thread and would count earlier questions again.
- **Resuming a trace.** To replay a checkpoint inside its original trace, pass the stored context: `traced_run(app, input, config, continue_from=stored_trace_context)`.
- **Without `traced_run`**, each node span is the root of its own trace. Use `traced_run` wherever the graph is invoked.

An exception is recorded on the span (status `ERROR`) and re-raised.

## Configuration

Set in `.env` (see `.env.example`). With none set, `setup_tracing()` returns `None` and spans go nowhere, which is the default in tests and CI.

| Variable | Effect |
| :-- | :-- |
| `PHOENIX_COLLECTOR_ENDPOINT` | Full OTLP traces URL. Local Phoenix is `http://localhost:6006/v1/traces`. |
| `PHOENIX_API_KEY` | Sent as a bearer token. Not needed for local Phoenix. |
| `PHOENIX_PROJECT_NAME` | Phoenix project, set as `openinference.project.name`. |
| `LANGSMITH_API_KEY` | Enables the LangSmith OTLP exporter (`api.smith.langchain.com/otel/v1/traces`). |
| `LANGSMITH_PROJECT` | Sent as the `Langsmith-Project` header. |
| `LANGSMITH_ENDPOINT` | LangSmith base URL, default `https://api.smith.langchain.com`. Use `https://eu.api.smith.langchain.com` for the EU region, or the self-hosted URL ending in `/api/v1`. The OTLP path `/otel/v1/traces` is appended. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Vendor-neutral fallback, used only when neither Phoenix nor LangSmith is configured. A base URL; `/v1/traces` is appended. `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` is taken as the full URL instead. |
| `OTEL_EXPORTER_OTLP_HEADERS` | Fallback headers as `key=value,key2=value2` (values percent-decoded). `OTEL_EXPORTER_OTLP_TRACES_HEADERS` takes precedence. |

**Dependencies.** `opentelemetry-api`, the SDK and the OTLP exporter are all in the optional `tracing` extra (`uv sync --extra tracing`) and the dev group. The standalone MCP server has no use for them, so the base install does not carry them (AGENTS.md §5). Without the extra, `import candata_agent` still works: `traced_node` returns the node unchanged, `traced_run` just calls `ainvoke`, and `setup_tracing()` returns `None` for an empty environment but raises an `ImportError` naming the extra if a backend is configured. The fallbacks live in `candata_agent/_tracing_off.py`.

## Contract for node authors and graph callers

- Decorate each node with `@traced_node("<name>")`: `supervisor`, `data_analyst`, `citation_verifier`. Each node's owner adds the line in their own PR.
- Invoke the compiled graph through `traced_run`, not `app.ainvoke`.
- A node that calls a model returns `token_budget` with the cumulative counts after the call. The decorator derives the delta.
- Nodes with no model call (the Citation Verifier) report latency only; its cost is the WDS and Valet round trips.
- No node logic changes: this PR adds the tracing module and does not edit the CAN-22 to CAN-24 nodes.

## Verification

- 33 offline tests in `tests/test_tracing.py`:
  - span name and attributes, token delta, total and cost, a shrinking budget clamped at 0, error status, dict state, `None` (returned as `None`) and non-mapping updates, the update returned unchanged;
  - **run totals:** `graph.run` carries latency and the summed tokens and cost of its nodes, only its own run's on a second question, zero tokens and no cost without model nodes, and still recorded when the run raises;
  - **optional dependency:** a subprocess with `opentelemetry` blocked imports `candata_agent` and gets the no-op fallbacks;
  - **traces:** a checkpointed fake graph invoked twice on one thread gives two distinct traces with the nodes parented to each run's root; a stale `trace_context` on the input is replaced; `continue_from` resumes the original trace; parallel nodes in one step do not conflict;
  - the environment-to-exporter mapping, including the standard `OTEL_EXPORTER_OTLP_*` fallback;
  - a **wire-level test** that runs a local OTLP/HTTP receiver and checks that Phoenix and LangSmith configurations each POST the span to the right path with the right headers (`authorization: Bearer …`, `x-api-key`, `langsmith-project`) and the project resource attribute.
- Each of the trace, update and total tests fails when its bug is put back (decorator writes `trace_context` again, `None` turned into `{}`, `traced_run` not resetting the context, no clamp on a shrinking budget, no totals on the root span).
- `ruff`, `ruff format --check`, `pyright` (strict) and `pytest` pass.
- **Smoke runs in a throwaway environment, not committed:**
  - A real LangGraph `StateGraph` with a `MemorySaver` checkpointer: two questions on one thread give two traces, each with a `graph.run` root and the three node spans as its children. A parallel step and a node returning `None` both run without error.
  - The same kind of graph exporting to a local Phoenix server: Phoenix accepted the export, listed the spans under the configured project, and showed the token, cost and latency attributes.
- LangSmith's endpoint and header names were checked against its OpenTelemetry documentation.
- **Live LangSmith export (checked 2026-11-03).** One question ran through the CAN-22 graph with `traced_run`, using a scripted plan (GT-13: Bank of Canada policy-rate changes in 2025, live Valet data) and `LANGSMITH_API_KEY` and `LANGSMITH_PROJECT=candata` from `.env`, on the default US endpoint. `setup_tracing()` returned a provider and `force_flush` returned `True`. Reading the project back through the LangSmith API:
  - **Spans arrive as one trace.** Seven runs, all `success`: `graph.run`, three `agent.supervisor`, `agent.data_fetcher`, `agent.data_analyst` and `agent.citation_verifier`.
  - **Custom attributes arrive.** They sit under the run's `extra.metadata` as `otel.span.candata.agent`, `candata.latency_ms`, `candata.run_id`, `candata.session_id`, `candata.thread_id` and `candata.tokens_remaining`; the resource carries `openinference.project.name` and `service.name`.
  - **LangSmith re-keys the trace.** Its trace and run IDs are built from the 8-byte span ID (`00000000-0000-0000-<span id>`), so the 16-byte OpenTelemetry trace ID in `traceparent` does not match it. The original IDs are kept in `extra.OTEL_TRACE_ID` and `OTEL_SPAN_ID`; use the span ID to find a run.
  - **Token counts are not checked with real values.** `gen_ai.usage.*` is read into LangSmith's own `prompt_tokens`, `completion_tokens` and `total_tokens` fields, and the scripted plan makes no model call, so all three were 0. Non-zero tokens and cost need a run with the Claude planner (`ANTHROPIC_API_KEY`), which is the live planner check in BEN-65.

## Not in scope

- Auto-instrumenting LLM client calls (OpenInference or LangChain callbacks). Nodes report their own token counts.
- Decorating the CAN-22 to CAN-24 nodes and switching the graph's callers to `traced_run`. Each node's owner adds the decorator in their own PR.
- A pricing table per model.
