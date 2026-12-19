# Elf Desk: Sentry Agent Tracing

![Elf Desk Sentry Agent Tracing hero banner](docs/assets/elf-desk-sentry-hero.jpg)

A North Pole Workshop Chief-of-Staff AI agent instrumented end-to-end with **Sentry Agent Tracing (`sentry-sdk==3.1.0`)**, built for the DEV Sentry Agent Tracing Challenge (`#sentrychallenge`).

Every ticket triage, PR review, L7 policy denial, and weekly director summary flows through one distributed trace across NVIDIA NIM (`openai` SDK) and a local FastAPI Mock Forge.

## What Sentry Traces Caught (Real, Unstaged)

Without Sentry Agent Tracing, the baseline agent looked healthy: HTTP `200 OK`, `tool_errors: 0`, `span.status: "ok"`, and zero error events.

Inspecting `gen_ai.chat` spans revealed the opposite:

1. **Silent 100% failure hidden behind reasoning tokens:** NVIDIA Nemotron 3.5 enables reasoning by default. Under baseline `max_tokens` (`180 / 280 / 220`), **96-100%** of output tokens went into `reasoning_content`, hitting `finish_reason="length"` on `9/9` (`core`) and `21/21` (`burst`) calls. Almost every model reply returned empty (`""`), silently triggering JSON fallback defaults (`8/8` on `core`, `20/20` on `burst`) and detecting **`0`** security flags and **`0`** Grade-A blockers.
2. **SDK trap (`with_raw_response.create()`):** Calling `client.chat.completions.with_raw_response.create(...)` silently dropped all `gen_ai.usage.*`, `gen_ai.cost.*`, and `gen_ai.output.messages` attributes in `sentry-sdk 3.1.0`. Switching to `client.chat.completions.create(...)` restored full token and cost tracking.
3. **Config-only fix verified (`N=3` each, `temperature=0.0`, `seed=42`):**

| Profile | Metric | Baseline median (min-max) | Optimized median (min-max) | Delta |
| --- | --- | --- | --- | --- |
| `core` (`4t/4p`) | `total_latency_ms` | `38998.51` (`34047.39-41678.45`) | `13630.39` (`11927.38-13705.62`) | `-65.0%` (`2.86x`) |
| `core` (`4t/4p`) | `reasoning_tokens` | `1982` (`1876-2033`) | `0` (`0-0`) | `-100.0%` |
| `core` (`4t/4p`) | `empty_replies` / `json_fallbacks` | `8` / `8` | `0` / `0` | Eliminated |
| `core` (`4t/4p`) | `security_flags` / `grade_A` | `0` / `0` | `2` / `2` | Restored |
| `core` (`4t/4p`) | `estimated_cost_usd` | `0.001578` | `0.000701` | `-55.6%` |
| `burst` (`12t/8p`) | `total_latency_ms` | `76491.06` (`69601.19-80630.88`) | `28523.18` (`25667.87-36352.14`) | `-62.7%` (`2.68x`) |
| `burst` (`12t/8p`) | `prompt_tokens` | `23686` (`23686-23686`) | `7896` (`7896-7896`) | `-66.7%` (`3.0x`) |
| `burst` (`12t/8p`) | `empty_replies` / `json_fallbacks` | `20` / `20` | `0` / `0` | Eliminated |
| `burst` (`12t/8p`) | `security_flags` / `grade_A` | `0` / `0` | `5` / `5` | Restored |
| `burst` (`12t/8p`) | `estimated_cost_usd` | `0.007045` | `0.001901` | `-73.0%` (`3.71x`) |

Full per-run tables, trace IDs, and pricing disclosures live in [docs/BENCHMARK_RESULTS.md](docs/BENCHMARK_RESULTS.md).

## Visual Walkthrough & Demo Video

- **Narrated Demo (<2 min, 1080p MP4):** [`docs/demo/elf-desk-sentry-demo.mp4`](docs/demo/elf-desk-sentry-demo.mp4) (hosted via GitHub Pages when published)
- **Sentry AI Agents Overview:** ![AI Agents Overview](docs/assets/sentry-01-ai-agents-dashboard.png)
- **Baseline Trace (`34.04s`, 53 spans, 0 Issues):** ![Baseline trace waterfall](docs/assets/sentry-02-baseline-trace.png)
- **Optimized Trace (`13.62s`, 53 spans, 0 Issues):** ![Optimized trace waterfall](docs/assets/sentry-03-optimized-trace.png)
- **Reasoning-Token Burn (`220 / 220` reasoning tokens):** ![Reasoning burn span](docs/assets/sentry-04-reasoning-burn-span.png)
- **L7 Policy Deny (`elf_desk.policy=denied`, 0 Issues):** ![Policy deny span](docs/assets/sentry-05-policy-deny-span.png)

## Architecture

```mermaid
flowchart LR
    A["gen_ai.invoke_agent\n(elf_desk.variant, gen_ai.conversation.id)"] --> B["gen_ai.chat\n(OpenAIIntegration -> NVIDIA NIM)"]
    A --> C["gen_ai.execute_tool\n(L7 policy check)"]
    C -->|"Allowed (sentry-trace + baggage)"| D["http.client -> FastAPI Mock Forge\nhttp.server (same trace_id)"]
    C -->|"Denied (POST /api/prs/102/merge)"| E["elf_desk.policy=denied\nspan.status=error (no Sentry Issue)"]
```

## Privacy-First Instrumentation & Canary Tests

All Sentry initialization flows through [`elf_desk_sentry/sentry_setup.py`](elf_desk_sentry/sentry_setup.py) with deny-by-default controls:

- `sentry-sdk 3.1.0` `data_collection`: `user_info: False`, `cookies: off`, allowlisted headers and query params, `http_bodies: []`, `stack_frame_variables: False`, `frame_context_lines: 0`
- Fixed `server_name="elf-desk-demo"` and `environment="demo"`
- Recursive scrubbing for hostnames, home paths, emails, private LAN IPs, `gh*`, `nvapi-`, `sk-`, `sntrys_`/`sntryu_`/`sntryh_`, Sentry DSNs, and optional `ELF_DESK_EXTRA_SCRUB` runtime tokens
- Allowlist `before_breadcrumb` drops noisy categories (`console`, `subprocess`, etc.)
- `init_sentry()` auto-disables live emission under `pytest` unless a `Transport` is injected
- **Dual-layer canary** ([`elf_desk_sentry/canary.py`](elf_desk_sentry/canary.py)): Layer 1 intercepts raw serialized envelope bytes in CI; Layer 2 sends a synthetic canary run to Sentry and reads it back via REST to verify zero leaks remotely.

## Quickstart

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env       # Fill NVIDIA_API_KEY and optional SENTRY_DSN
```

Run offline tests and the Layer-1 envelope canary (no API keys required):

```bash
pytest -q tests mock_forge/mock_repo
python -m elf_desk_sentry.canary
```

Run Mock Forge and live `N=3` benchmarks:

```bash
uvicorn mock_forge.app:app --host 127.0.0.1 --port 18080
ELF_FORGE_URL=http://127.0.0.1:18080 python -m elf_desk_sentry.benchmark --profile core --runs 3
ELF_FORGE_URL=http://127.0.0.1:18080 python -m elf_desk_sentry.benchmark --profile burst --runs 3
```

Run the secret and identifier sweep (the portable Python regex sweep is the default CI bar; pass `--require-gitleaks` to enforce `gitleaks` when installed):

```bash
bash scripts/secret_sweep.sh
# or directly (mode 100755):
./scripts/secret_sweep.sh --require-gitleaks
```

## License

MIT - Copyright (c) 2026 Jason Bennett. See [LICENSE](LICENSE).
