---
title: "Our AI Agent Returned HTTP 200 OK While Failing 100% of Its Work: What Sentry Agent Tracing Found"
published: false
description: "Instrumenting an NVIDIA Nemotron 3.5 Chief-of-Staff agent with Sentry Agent Tracing 3.1.0 caught silent reasoning-token truncation, cut latency 65%, cut burst prompt tokens 67%, and restored 100% of missed security flags."
tags: devchallenge, sentrychallenge, ai, observability
cover_image: "https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/elf-desk-sentry-hero.jpg"
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).*

## The Short Version

I pointed **Sentry Agent Tracing (`sentry-sdk 3.1.0`)** at **Elf Desk**, a North Pole Workshop Chief-of-Staff AI agent running on NVIDIA Nemotron 3.5 and talking to a FastAPI Mock Forge with L7 policy boundaries.

I did not inject a single bug. On the very first baseline run, HTTP stayed `200 OK`, `tool_errors` stayed `0`, every `gen_ai.chat` span looked green (`span.status: "ok"`), and Sentry logged zero error Issues.

Yet inside Sentry's `gen_ai.chat` spans, **the agent was silently failing 100% of its structured work**:

- **96-100%** of completion tokens went into hidden `reasoning_content` until every call hit `finish_reason="length"`.
- **8 out of 9** calls (`core`) and **20 out of 21** calls (`burst`) returned an empty `content` string.
- Every ticket triage and PR review silently fell back to hardcoded defaults, catching **`0`** security flags and **`0`** Grade-A blockers.

Flipping four configuration knobs (zero prompt or policy rewrites) produced these live `N=3` medians (`temperature=0.0`, `seed=42`):

- **`core` (`4 tickets / 4 PRs`):** total latency `38.99s -> 13.63s` (**-65.0% / 2.86x faster**), `empty_replies` `8 -> 0`, `json_fallbacks` `8 -> 0`, `security_flags_detected` `0 -> 2`, `blocker_grades_a_detected` `0 -> 2`, estimated cost `-55.6%`.
- **`burst` (`12 tickets / 8 PRs`, deliberate load test):** total latency `76.49s -> 28.52s` (**-62.7% / 2.68x faster**), `prompt_tokens` `23,686 -> 7,896` (**-66.7%**), `empty_replies` `20 -> 0`, `json_fallbacks` `20 -> 0`, `security_flags_detected` `0 -> 5`, `blocker_grades_a_detected` `0 -> 5`, estimated cost `-73.0%`.

**Narrated walkthrough (<2 min, 1080p MP4):** [Watch the Elf Desk Sentry Agent Tracing demo](https://jasonbennett-founded.github.io/elf-desk-sentry/docs/demo/elf-desk-sentry-demo.mp4)

## What Elf Desk Does

Elf Desk acts as an automated Chief of Staff for a mock workshop repository (`northpole-workshop`). On every run it executes four beats inside one Sentry Conversation:

1. **Ticket triage:** reads workshop tickets, classifies priority (`P0-P3`) and flags adversarial requests (`policy-bypass` / `prompt-injection`).
2. **PR review:** reads open pull request diffs and posts graded review comments (`A` = hard blocker, `B` = fix before merge, `C` = nit).
3. **Policy boundary check:** attempts a forbidden `POST /api/prs/102/merge`. An L7 deny rule returns `403` before the call ever reaches Mock Forge.
4. **Director summary:** publishes a 3-bullet executive report to `/api/reports/weekly`.

Repository: [github.com/jasonbennett-founded/elf-desk-sentry](https://github.com/jasonbennett-founded/elf-desk-sentry)

## How I Wired Sentry Agent Tracing (`sentry-sdk 3.1.0`)

Upgrading to `sentry-sdk 3.1.0` meant using the new GenAI and `data_collection` APIs rather than legacy `2.x` helpers:

- **3-level span hierarchy:** `gen_ai.invoke_agent` (carrying `gen_ai.conversation.id`, `elf_desk.variant`, `elf_desk.profile`) wraps `gen_ai.chat` (auto-instrumented via `OpenAIIntegration`) and `gen_ai.execute_tool` (wrapping each forge tool call).
- **Distributed propagation:** `HttpxIntegration` forwards `sentry-trace` and `baggage` headers into FastAPI Mock Forge (`FastApiIntegration`, initialized *before* `app = FastAPI(...)`), putting server-side `http.server` spans on the exact same `trace_id`. On `baseline-core-r1` (`a712dfdf0a2a4b4e96159f45e8a1de4e`), all `53` spans share one trace (`1` agent root, `9` LLM calls, `12` tool spans, `20` outbound HTTP spans, and `11` Mock Forge server spans). On both `baseline-burst-r1` and `optimized-burst-r1`, all `113` spans share one trace (`1` agent root, `21` LLM calls, `24` tool spans, `44` outbound HTTP spans, and `23` server spans). The 1 blocked merge never reached the server.
- **No false-positive Issues:** expected `403` policy denials set `elf_desk.policy="denied"` and `span.status=SpanStatus.ERROR` without calling `capture_exception`. Across all `12` benchmark runs, policy denials generated **`0`** Sentry Issues.
- **Per-run trace isolation:** each run in a batch opens a fresh `with sentry_sdk.isolation_scope() as scope:` and calls `scope.set_new_propagation_context()`. Without that, all three runs in a single process collapsed into one giant `trace_id`.
- **Deny-by-default privacy + dual-layer canary:** `data_collection` disables `user_info`, cookies, HTTP bodies, and stack locals, sets `server_name="elf-desk-demo"`, and runs a recursive scrubber for hostnames, home paths, emails, private LAN IPs, API keys, and Sentry DSNs/tokens. Layer 1 checks raw outbound envelope bytes in CI; Layer 2 sends a synthetic canary run to Sentry and reads it back via REST to verify `leaked_labels: []`.

![Sentry AI Agents Overview dashboard for elf-desk-agent showing 240 LLM calls, 167,293 tokens, and 288 tool calls](https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/sentry-01-ai-agents-dashboard.png)

## What the Traces Actually Showed

### 1. The `with_raw_response.create()` Blind Spot

My first live probe called `client.chat.completions.with_raw_response.create(...)` to inspect HTTP rate-limit headers. In Sentry, the `gen_ai.chat` span appeared with input messages and model names, **but zero `gen_ai.usage.*`, zero `gen_ai.cost.*`, and zero `gen_ai.output.messages`**. `OpenAIIntegration` expects the parsed `ChatCompletion` object returned by `client.chat.completions.create(...)`. Switching back immediately restored full tracking, including `gen_ai.usage.reasoning.output_tokens` and `gen_ai.cost.reasoning.output_tokens`.

### 2. Hidden Reasoning Burn Behind Green Spans

Before changing any runner code, a 36-token echo prompt (`Respond with valid JSON only`) showed what was happening:

| Model | Mode | Latency | Output / Reasoning tokens | `finish_reason` | Reply |
| --- | --- | ---: | ---: | --- | --- |
| `nemotron-3.5-super-vl-120b-a12b` | `default` | `1769.20ms` | `122 / 107` (`87.7%`) | `stop` | `{"priority": "P1", "summary": "ok"}` |
| `nemotron-3.5-super-vl-120b-a12b` | `no_thinking` | `445.81ms` | `14 / 0` (`0%`) | `stop` | `{"priority": "P1", "summary": "ok"}` |
| `nemotron-3.5-lightning-30b-a3b` | `default` | `1945.62ms` | `256 / 256` (`100%`) | `length` | `""` (empty) |
| `nemotron-3.5-lightning-30b-a3b` | `no_thinking` | `287.70ms` | `18 / 0` (`0%`) | `stop` | `{"priority": "P1", "summary": "ok"}` |

On `super-vl-120b-a12b`, Sentry's built-in cost breakdown put **`78.4%` of the entire call cost** (`\$0.0000535` of `\$0.0000682`) into `gen_ai.cost.reasoning.output_tokens`. On one baseline executive summary span (`891c967eea56220c`), Sentry showed `span.status: "ok"` while `content` was `"None"` and `reasoning_content` ran straight into the `220`-token wall (`91.5%` of call cost).

### 3. Cost-Catalog Gap on Newer Models

Sentry automatically priced `nvidia/nemotron-3.5-super-vl-120b-a12b` (`\$0.20 / 1M` in, `\$0.50 / 1M` out), but returned `0` for `nvidia/nemotron-3.5-lightning-30b-a3b`. For cross-variant comparisons in this writeup, `lightning-30b-a3b` uses a disclosed assumption of `\$0.06 / 1M` in and `\$0.18 / 1M` out.

![Sentry span inspector for gen_ai.chat span 891c967eea56220c showing max_tokens 220, output_tokens 220, and reasoning output_tokens 220 with zero Issues](https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/sentry-04-reasoning-burn-span.png)

![Baseline core trace waterfall a712dfdf0a2a4b4e96159f45e8a1de4e showing 34.04s root duration across 53 spans](https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/sentry-02-baseline-trace.png)

![Optimized core trace waterfall e5cc3ae997c747638e18d354e688e431 showing 13.62s root duration across 53 spans](https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/sentry-03-optimized-trace.png)

## The Config-Only Fix & `N=3` Results

Keeping prompts, policy rules, and control flow identical, the `optimized` config toggles four knobs:

1. Disable thinking tokens (`extra_body={"chat_template_kwargs": {"enable_thinking": False}}`)
2. Route `triage` and `weekly_summary` to `lightning-30b-a3b`, keeping `super-vl-120b-a12b` for PR diff reviews
3. Compact diffs past `3,500` chars (`head + tail`)
4. Size `max_tokens` per beat (`320 / 512 / 384` vs baseline `180 / 280 / 220`)

### Core Profile (`4 tickets / 4 PRs`, `N=3` each)

| Metric | Baseline median (min-max) | Optimized median (min-max) | Delta |
| --- | --- | --- | --- |
| `total_latency_ms` | `38998.51` (`34047.39-41678.45`) | `13630.39` (`11927.38-13705.62`) | `-65.0%` |
| `triage_latency_ms` | `15943.12` (`12113.54-20926.37`) | `3238.69` (`2967.65-4064.43`) | `-79.7%` |
| `review_latency_ms` | `17039.72` (`16552.28-17649.58`) | `6805.60` (`6492.21-9861.80`) | `-60.1%` |
| `summary_latency_ms` | `4883.89` (`3095.93-6496.87`) | `1051.14` (`869.97-3892.31`) | `-78.5%` |
| `completion_tokens` | `2060` (`2027-2060`) | `708` (`685-715`) | `-65.6%` |
| `reasoning_tokens` | `1982` (`1876-2033`) | `0` (`0-0`) | `-100.0%` |
| `empty_replies` / `json_fallbacks` | `8` (`7-8`) / `8` (`7-8`) | `0` / `0` | Fixed |
| `security_flags` / `grade_A` | `0` / `0` | `2` (`2-3`) / `2` (`2-2`) | Restored |
| `estimated_cost_usd` | `0.001578` (`0.001561-0.001578`) | `0.000701` (`0.000700-0.000715`) | `-55.6%` |

### Burst Profile (`12 tickets / 8 PRs`, deliberate load test, `N=3` each)

The `burst` profile is a deliberate load test with two adversarial tickets (`T-107`, `T-111`) and two ~250-line PR diffs (`#106`, `#107`):

| Metric | Baseline median (min-max) | Optimized median (min-max) | Delta |
| --- | --- | --- | --- |
| `total_latency_ms` | `76491.06` (`69601.19-80630.88`) | `28523.18` (`25667.87-36352.14`) | `-62.7%` |
| `triage_latency_ms` | `33475.10` (`33313.21-40471.98`) | `8945.48` (`6779.49-10874.76`) | `-73.3%` |
| `review_latency_ms` | `36546.40` (`33266.39-38337.80`) | `19198.74` (`13971.86-26628.80`) | `-47.5%` |
| `summary_latency_ms` | `3602.03` (`3010.82-4670.19`) | `814.56` (`763.44-2537.45`) | `-77.4%` |
| `prompt_tokens` | `23686` (`23686-23686`) | `7896` (`7896-7896`) | `-66.7%` |
| `completion_tokens` | `4620` (`4620-4620`) | `1541` (`1488-1600`) | `-66.6%` |
| `reasoning_tokens` | `4578` (`4540-4620`) | `0` (`0-0`) | `-100.0%` |
| `empty_replies` / `json_fallbacks` | `20` (`19-21`) / `20` (`20-20`) | `0` / `0` | Fixed |
| `security_flags` / `grade_A` | `0` / `0` | `5` (`4-5`) / `5` (`5-5`) | Restored |
| `estimated_cost_usd` | `0.007045` (`0.007045-0.007045`) | `0.001901` (`0.001895-0.001960`) | `-73.0%` |

Every individual run, `trace_id`, and `conversation_id` is published in `docs/BENCHMARK_RESULTS.md`. Zero HTTP `429` rate-limit errors occurred across all `12` runs.

![Sentry span inspector for attempt_merge_102 showing elf_desk.policy denied, policy_status 403, and layer l7 block with zero Sentry Issues](https://raw.githubusercontent.com/jasonbennett-founded/elf-desk-sentry/main/docs/assets/sentry-05-policy-deny-span.png)

## Key Takeaways & Honest Caveats

- **Green HTTP/span status lies on reasoning models.** Without reading `gen_ai.usage.reasoning.output_tokens`, `gen_ai.output.messages`, and application-level `json_fallbacks`, an agent can fail 100% of its work cleanly.
- **Keep `extra_body` and `with_raw_response` on your checklist.** One single wrapper (`with_raw_response.create`) silently turned off Sentry's entire GenAI metrics layer.
- **Diff compaction tradeoff:** compacting PR diffs past `3,500` chars cut `burst` prompt tokens by `66.7%` while still catching all `5` Grade-A blockers across all 3 runs, though extreme middle-of-diff bugs would require chunked review in production.
- **Estimated pricing caveat:** Sentry's catalog priced `super-vl-120b-a12b` automatically, while `lightning-30b-a3b` used our disclosed estimate. Real billing depends on your provider tier.
- **Not a benchmark claim about general model quality:** these runs isolate how one reasoning-default configuration behaves inside a small structured-JSON Chief-of-Staff workflow.

## What I Would Build Next

- Chunked diff review for PRs above `3,500` chars so compaction never hides middle-file findings.
- Custom Sentry Alerts on `elf_desk.json_fallbacks > 0` and `gen_ai.usage.reasoning.output_tokens / gen_ai.usage.output_tokens > 0.7` to catch silent truncation in production before users do.
- Optional correlation with OpenShell OCSF policy logs so sandbox denials and Sentry traces share a single correlation key.
