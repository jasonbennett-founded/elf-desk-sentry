"""Pre-registered N=3 baseline vs. optimized benchmark runner for Elf Desk Sentry.

Writes every individual run plus median and min/max spread to artifacts/ (gitignored)
so every claim published under D5 (Honesty) reflects all measured runs rather than
a cherry-picked best run.
"""

from __future__ import annotations

import argparse
import json
import statistics
from dataclasses import asdict
from pathlib import Path
from typing import Any

from elf_desk_sentry.agent import ElfDeskConfig, ElfDeskRunner, RunMetrics
from elf_desk_sentry.sentry_setup import init_sentry

ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"


def summarize_runs(runs: list[RunMetrics]) -> dict[str, dict[str, float]]:
    """Compute median, min, and max across all runs for every pre-registered metric."""
    fields = (
        "total_latency_ms",
        "llm_latency_ms",
        "tool_latency_ms",
        "triage_latency_ms",
        "review_latency_ms",
        "summary_latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "empty_replies",
        "json_fallbacks",
        "finish_reason_length",
        "security_flags_detected",
        "blocker_grades_a_detected",
        "tool_errors",
        "policy_denials",
        "rate_limit_hits",
        "estimated_cost_usd",
    )
    summary: dict[str, dict[str, float]] = {}
    for name in fields:
        values = [float(getattr(r, name)) for r in runs]
        summary[name] = {
            "median": round(statistics.median(values), 6),
            "min": round(min(values), 6),
            "max": round(max(values), 6),
        }
    return summary


def format_markdown_report(
    *,
    profile: str,
    baseline_runs: list[RunMetrics],
    optimized_runs: list[RunMetrics],
) -> str:
    n_label = len(baseline_runs) if baseline_runs else len(optimized_runs)
    b_sum = summarize_runs(baseline_runs) if baseline_runs else {}
    o_sum = summarize_runs(optimized_runs) if optimized_runs else {}
    keys = list((b_sum or o_sum).keys())
    lines = [
        f"# Elf Desk Sentry Benchmark ({profile} profile, N={n_label})",
        "",
        "| Metric | Baseline median (min-max) | Optimized median (min-max) |",
        "| --- | --- | --- |",
    ]
    for key in keys:
        b = b_sum.get(key)
        o = o_sum.get(key)
        b_txt = f"{b['median']} ({b['min']}-{b['max']})" if b else "n/a"
        o_txt = f"{o['median']} ({o['min']}-{o['max']})" if o else "n/a"
        lines.append(f"| `{key}` | {b_txt} | {o_txt} |")
    lines.extend(["", "## Per-Run Trace IDs", ""])
    for r in [*baseline_runs, *optimized_runs]:
        lines.append(
            f"- `{r.run_id}` (`{r.variant}`): trace `{r.trace_id}` | conv `{r.conversation_id}` "
            f"| total `{r.total_latency_ms}ms` | tokens `{r.prompt_tokens}/{r.completion_tokens}` "
            f"(reasoning `{r.reasoning_tokens}`) | empty `{r.empty_replies}` | fallback `{r.json_fallbacks}` "
            f"| len_cut `{r.finish_reason_length}` | sec `{r.security_flags_detected}` "
            f"| gradeA `{r.blocker_grades_a_detected}` | denials `{r.policy_denials}` | errors `{r.tool_errors}`"
        )
    return "\n".join(lines) + "\n"


def run_benchmark(
    *,
    profile: str = "core",
    runs_per_variant: int = 3,
    variants: tuple[str, ...] = ("baseline", "optimized"),
) -> dict[str, Any]:
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    results: dict[str, list[RunMetrics]] = {"baseline": [], "optimized": []}

    for variant in variants:
        config = ElfDeskConfig.from_env(variant=variant, profile=profile)
        init_sentry(variant=variant, service_name="elf-desk-agent")
        runner = ElfDeskRunner(config)
        try:
            for idx in range(1, runs_per_variant + 1):
                metrics = runner.run(run_label=f"r{idx}")
                results[variant].append(metrics)
        finally:
            runner.close()

    md = format_markdown_report(
        profile=profile,
        baseline_runs=results["baseline"],
        optimized_runs=results["optimized"],
    )
    summary_dict: dict[str, Any] = {}
    if results["baseline"]:
        summary_dict["baseline"] = summarize_runs(results["baseline"])
    if results["optimized"]:
        summary_dict["optimized"] = summarize_runs(results["optimized"])

    payload = {
        "profile": profile,
        "runs_per_variant": runs_per_variant,
        "variants": list(variants),
        "baseline": [asdict(r) for r in results["baseline"]],
        "optimized": [asdict(r) for r in results["optimized"]],
        "summary": summary_dict,
    }
    stem = f"{variants[0]}-{profile}" if len(variants) == 1 else f"benchmark-{profile}"
    json_path = ARTIFACTS_DIR / f"{stem}.json"
    md_path = ARTIFACTS_DIR / f"{stem}.md"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    md_path.write_text(md, encoding="utf-8")
    return {"json_path": str(json_path), "md_path": str(md_path), "markdown": md}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run pre-registered N=3 Sentry benchmark")
    parser.add_argument("--profile", choices=["core", "burst"], default="core")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--variants",
        default="baseline,optimized",
        help="Comma-separated variants to run (baseline, optimized, or baseline,optimized)",
    )
    args = parser.parse_args(argv)
    variants = tuple(v.strip().lower() for v in args.variants.split(",") if v.strip())
    if not variants or any(v not in ("baseline", "optimized") for v in variants):
        raise SystemExit(f"ERROR: Invalid --variants {args.variants!r}")
    out = run_benchmark(profile=args.profile, runs_per_variant=args.runs, variants=variants)
    print(out["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
