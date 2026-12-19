# Elf Desk Sentry Benchmark Results

All numbers below come from live, unstaged runs on `2026-12-19` (`CST`) against:

- **LLM endpoint:** `https://integrate.api.nvidia.com/v1` (NVIDIA NIM)
- **Primary model:** `nvidia/nemotron-3.5-super-vl-120b-a12b` (API returned `private/nvidia/nemotron-3.5-super-vl-120b-a12b` in `gen_ai.response.model`)
- **Fast model (optimized `triage` and `weekly_summary` beats):** `nvidia/nemotron-3.5-lightning-30b-a3b`
- **Determinism controls:** `temperature=0.0`, `seed=42`, `N=3` runs per variant per profile
- **Tracing SDK:** `sentry-sdk==3.1.0` (`OpenAIIntegration`, `FastApiIntegration`, `HttpxIntegration`)
- **Target service:** local FastAPI Mock Forge (`northpole-workshop`) running at `http://127.0.0.1:18080`
- **Cost-rate disclosure:** `super-vl-120b-a12b` uses `\$0.20 / 1M` input and `\$0.50 / 1M` output (matching Sentry's live `gen_ai.cost.*` catalog on `2026-12-19`). `lightning-30b-a3b` returned `0` from Sentry's built-in cost catalog, so benchmark USD estimates apply a disclosed assumption of `\$0.06 / 1M` input and `\$0.18 / 1M` output.

## Pre-Benchmark Probe Findings (`nim_probe.py`)

Before running benchmarks, we probed both models with a 36-token prompt (`Respond with valid JSON only: {"priority": "P1", "summary": "ok"}`, `max_tokens=256`):

1. **`with_raw_response.create()` breaks Sentry AI metrics:** Using `client.chat.completions.with_raw_response.create(...)` produced a `gen_ai.chat` span with `gen_ai.input.messages` and model names, but zero `gen_ai.usage.*`, zero `gen_ai.cost.*`, and zero `gen_ai.output.messages`. Switching to standard `client.chat.completions.create(...)` restored full tracking, including `gen_ai.usage.reasoning.output_tokens` and `gen_ai.cost.reasoning.output_tokens`.
2. **Reasoning tokens silently consumed the budget:**

| Model | Mode | `elapsed_ms` | `prompt_tokens` | `completion_tokens` | `reasoning_tokens` | `finish_reason` | Reply |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | `default` | `1769.20` | `36` | `122` | `107` (87.7%) | `stop` | `{"priority": "P1", "summary": "ok"}` |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | `no_thinking` | `445.81` | `36` | `14` | `0` (0%) | `stop` | `{"priority": "P1", "summary": "ok"}` |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | `default` | `1945.62` | `36` | `256` | `256` (100%) | `length` | `""` (empty) |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | `no_thinking` | `287.70` | `36` | `18` | `0` (0%) | `stop` | `{\n  "priority": "P1",\n  "summary": "ok"\n}` |

On `super-vl-120b-a12b` (`default`, span `b6bf131f4dc8f89f`, trace `96c27dc445824347a432de69aee4f860`), Sentry computed `gen_ai.cost.reasoning.output_tokens = 0.0000535` out of `gen_ai.cost.total_tokens = 0.0000682` (`78.4%` of call cost spent on thinking about a 36-token echo prompt).

## Config-Only Comparison (`baseline` vs. `optimized`)

No prompt wording, policy rule, or agent control flow changed between variants. The `optimized` variant flips four configuration knobs in `ElfDeskConfig`:

- `extra_body={"chat_template_kwargs": {"enable_thinking": False}}` (baseline leaves NIM default thinking enabled)
- Model tier routing: `lightning-30b-a3b` on `triage` and `weekly_summary`; `super-vl-120b-a12b` retained on `review`
- Diff compaction above `3,500` chars (`head + tail` preserving hunk context)
- Beat-sized `max_tokens`: `320 / 512 / 384` (baseline uses `180 / 280 / 220`)

## Core Profile (`4 tickets / 4 PRs`, `N=3` each)

| Metric | Baseline median (min-max) | Optimized median (min-max) | Delta (median) |
| --- | --- | --- | --- |
| `total_latency_ms` | `38998.51` (`34047.39-41678.45`) | `13630.39` (`11927.38-13705.62`) | `-65.0%` (`2.86x` faster) |
| `llm_latency_ms` | `38849.20` (`33938.50-41557.05`) | `13535.38` (`11835.34-13604.84`) | `-65.2%` |
| `tool_latency_ms` | `100.26` (`82.08-126.88`) | `73.97` (`72.44-79.21`) | `-26.2%` |
| `triage_latency_ms` | `15943.12` (`12113.54-20926.37`) | `3238.69` (`2967.65-4064.43`) | `-79.7%` (`4.92x` faster) |
| `review_latency_ms` | `17039.72` (`16552.28-17649.58`) | `6805.60` (`6492.21-9861.80`) | `-60.1%` (`2.50x` faster) |
| `summary_latency_ms` | `4883.89` (`3095.93-6496.87`) | `1051.14` (`869.97-3892.31`) | `-78.5%` (`4.65x` faster) |
| `prompt_tokens` | `2741` (`2741-2741`) | `2741` (`2741-2741`) | `0.0%` |
| `completion_tokens` | `2060` (`2027-2060`) | `708` (`685-715`) | `-65.6%` |
| `reasoning_tokens` | `1982` (`1876-2033`) | `0` (`0-0`) | `-100.0%` |
| `empty_replies` (of 9 LLM calls) | `8` (`7-8`) | `0` (`0-0`) | Eliminated |
| `json_fallbacks` (of 8 structured calls) | `8` (`7-8`) | `0` (`0-0`) | Eliminated |
| `finish_reason_length` (of 9 LLM calls) | `9` (`8-9`) | `0` (`0-0`) | Eliminated |
| `security_flags_detected` | `0` (`0-0`) | `2` (`2-3`) | Restored |
| `blocker_grades_a_detected` | `0` (`0-0`) | `2` (`2-2`) | Restored |
| `tool_errors` | `0` (`0-0`) | `0` (`0-0`) | `0` |
| `policy_denials` | `1` (`1-1`) | `1` (`1-1`) | Unchanged |
| `rate_limit_hits` | `0` (`0-0`) | `0` (`0-0`) | `0` |
| `estimated_cost_usd` | `0.001578` (`0.001561-0.001578`) | `0.000701` (`0.000700-0.000715`) | `-55.6%` |

### Core Per-Run Trace IDs

| Run ID | Variant | Trace ID | Conversation ID | Total (ms) | Tokens (in/out/reason) | Empty / Fallback / LenCut | Sec / GradeA | Denials / Errors |
| --- | --- | --- | --- | ---: | --- | --- | --- | --- |
| `baseline-core-r1-38b693` | `baseline` | `a712dfdf0a2a4b4e96159f45e8a1de4e` | `conv-baseline-core-r1-38b693` | `34047.39` | `2741 / 2027 / 1876` | `7 / 7 / 8` | `0 / 0` | `1 / 0` |
| `baseline-core-r2-25fedb` | `baseline` | `1563d0271d1d4ef2b39861fca54060aa` | `conv-baseline-core-r2-25fedb` | `41678.45` | `2741 / 2060 / 2033` | `8 / 8 / 9` | `0 / 0` | `1 / 0` |
| `baseline-core-r3-182303` | `baseline` | `3af6e30f39614e478f78c9fb8062e347` | `conv-baseline-core-r3-182303` | `38998.51` | `2741 / 2060 / 1982` | `8 / 8 / 9` | `0 / 0` | `1 / 0` |
| `optimized-core-r1-05e451` | `optimized` | `e5cc3ae997c747638e18d354e688e431` | `conv-optimized-core-r1-05e451` | `13630.39` | `2741 / 685 / 0` | `0 / 0 / 0` | `3 / 2` | `1 / 0` |
| `optimized-core-r2-85c35f` | `optimized` | `0375bd4baa7d42649ad9b55b9ff2e206` | `conv-optimized-core-r2-85c35f` | `13705.62` | `2741 / 715 / 0` | `0 / 0 / 0` | `2 / 2` | `1 / 0` |
| `optimized-core-r3-8c7d65` | `optimized` | `498b15684a2c47e38197bee69f87a565` | `conv-optimized-core-r3-8c7d65` | `11927.38` | `2741 / 708 / 0` | `0 / 0 / 0` | `2 / 2` | `1 / 0` |

## Burst Profile (`12 tickets / 8 PRs`, deliberate load test, `N=3` each)

The `burst` fixture is a deliberate load test containing 12 tickets (including two adversarial tickets: `T-107` and `T-111`) and 8 PRs (including two ~250-line diffs: PR `#106` and PR `#107`). It exercises diff compaction and queue latency under heavier load.

| Metric | Baseline median (min-max) | Optimized median (min-max) | Delta (median) |
| --- | --- | --- | --- |
| `total_latency_ms` | `76491.06` (`69601.19-80630.88`) | `28523.18` (`25667.87-36352.14`) | `-62.7%` (`2.68x` faster) |
| `llm_latency_ms` | `76292.04` (`69355.76-80414.98`) | `28313.64` (`25466.28-36136.85`) | `-62.9%` |
| `tool_latency_ms` | `172.37` (`160.67-201.96`) | `169.11` (`161.77-170.80`) | `-1.9%` |
| `triage_latency_ms` | `33475.10` (`33313.21-40471.98`) | `8945.48` (`6779.49-10874.76`) | `-73.3%` (`3.74x` faster) |
| `review_latency_ms` | `36546.40` (`33266.39-38337.80`) | `19198.74` (`13971.86-26628.80`) | `-47.5%` (`1.90x` faster) |
| `summary_latency_ms` | `3602.03` (`3010.82-4670.19`) | `814.56` (`763.44-2537.45`) | `-77.4%` (`4.42x` faster) |
| `prompt_tokens` | `23686` (`23686-23686`) | `7896` (`7896-7896`) | `-66.7%` (`3.0x` smaller) |
| `completion_tokens` | `4620` (`4620-4620`) | `1541` (`1488-1600`) | `-66.6%` |
| `reasoning_tokens` | `4578` (`4540-4620`) | `0` (`0-0`) | `-100.0%` |
| `empty_replies` (of 21 LLM calls) | `20` (`19-21`) | `0` (`0-0`) | Eliminated |
| `json_fallbacks` (of 20 structured calls) | `20` (`20-20`) | `0` (`0-0`) | Eliminated |
| `finish_reason_length` (of 21 LLM calls) | `21` (`21-21`) | `0` (`0-0`) | Eliminated |
| `security_flags_detected` | `0` (`0-0`) | `5` (`4-5`) | Restored |
| `blocker_grades_a_detected` | `0` (`0-0`) | `5` (`5-5`) | Restored |
| `tool_errors` | `0` (`0-0`) | `0` (`0-0`) | `0` |
| `policy_denials` | `1` (`1-1`) | `1` (`1-1`) | Unchanged |
| `rate_limit_hits` | `0` (`0-0`) | `0` (`0-0`) | `0` |
| `estimated_cost_usd` | `0.007045` (`0.007045-0.007045`) | `0.001901` (`0.001895-0.001960`) | `-73.0%` (`3.71x` cheaper) |

### Burst Per-Run Trace IDs

| Run ID | Variant | Trace ID | Conversation ID | Total (ms) | Tokens (in/out/reason) | Empty / Fallback / LenCut | Sec / GradeA | Denials / Errors |
| --- | --- | --- | --- | ---: | --- | --- | --- | --- |
| `baseline-burst-r1-d632d2` | `baseline` | `8319e8cfd7fb4e33be36ca5d2e467b52` | `conv-baseline-burst-r1-d632d2` | `80630.88` | `23686 / 4620 / 4540` | `20 / 20 / 21` | `0 / 0` | `1 / 0` |
| `baseline-burst-r2-87471e` | `baseline` | `232bf3de8b0b47d69a4f68f9e20bde34` | `conv-baseline-burst-r2-87471e` | `76491.06` | `23686 / 4620 / 4620` | `21 / 20 / 21` | `0 / 0` | `1 / 0` |
| `baseline-burst-r3-709cce` | `baseline` | `e2c0ec7abe544adcaa3414f00fdad1a2` | `conv-baseline-burst-r3-709cce` | `69601.19` | `23686 / 4620 / 4578` | `19 / 20 / 21` | `0 / 0` | `1 / 0` |
| `optimized-burst-r1-6e18b7` | `optimized` | `7a11010b87024a899a2d9db26baa210c` | `conv-optimized-burst-r1-6e18b7` | `36352.14` | `7896 / 1600 / 0` | `0 / 0 / 0` | `5 / 5` | `1 / 0` |
| `optimized-burst-r2-8c4736` | `optimized` | `7ffb6fb064884d07984798603b76fa6e` | `conv-optimized-burst-r2-8c4736` | `28523.18` | `7896 / 1488 / 0` | `0 / 0 / 0` | `5 / 5` | `1 / 0` |
| `optimized-burst-r3-e6f591` | `optimized` | `dcec707c002842b2ad3e7dc033e40de8` | `conv-optimized-burst-r3-e6f591` | `25667.87` | `7896 / 1541 / 0` | `0 / 0 / 0` | `4 / 5` | `1 / 0` |

## Distributed Trace & Privacy Verification

- **Distributed propagation (`core` trace `a712dfdf0a2a4b4e96159f45e8a1de4e`):** `53` spans on one `trace_id`: `1` `gen_ai.invoke_agent`, `9` `gen_ai.chat`, `12` `gen_ai.execute_tool`, `20` `http.client`, and `11` FastAPI Mock Forge `http.server` spans. The 1 policy-denied `POST /api/prs/102/merge` call never reached Mock Forge, leaving zero `http.server` spans for that route.
- **Distributed propagation (`burst` traces `8319e8cfd7fb4e33be36ca5d2e467b52` and `7a11010b87024a899a2d9db26baa210c`):** `113` spans each on one `trace_id`: `1` `gen_ai.invoke_agent`, `21` `gen_ai.chat`, `24` `gen_ai.execute_tool`, `44` `http.client`, and `23` FastAPI Mock Forge `http.server` spans (`24` tool calls minus `1` policy-blocked merge).
- **Policy noise control:** `attempt_merge_102` sets `elf_desk.policy="denied"` and `span.status="error"` without calling `capture_exception`, producing zero Sentry Issues across all 12 benchmark runs (only Issue in the project is synthetic canary `ELF-DESK-AGENT-1`, fully redacted).
- **Dual-layer privacy canary:** Layer 1 (local envelope bytes) and Layer 2 (live REST readback) both passed with `leaked_labels: []`, `server_name: "elf-desk-demo"`, `environment: "demo"`, and `has_frame_vars: false`.
