"""Config-driven Elf Desk Chief-of-Staff runner with 3-level Sentry Agent Tracing.

Emits:
  gen_ai.invoke_agent (root, gen_ai.conversation.id, elf_desk.variant, elf_desk.profile)
    -> gen_ai.chat (OpenAIIntegration against NVIDIA NIM / OpenAI-compatible endpoint)
    -> gen_ai.execute_tool (httpx calls into FastAPI Mock Forge with sentry-trace propagation)

Expected policy-denied 403 actions (merge, push, delete) set span status and
elf_desk.policy=denied without calling capture_exception, keeping Sentry Issues
focused on real failures.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

import httpx
import openai
import sentry_sdk
from sentry_sdk.traces import SpanStatus

from elf_desk_sentry.sentry_setup import init_sentry, load_dotenv_file

_DENY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("POST", re.compile(r"^/api/prs/\d+/merge(?:\?.*)?$")),
    ("PUT", re.compile(r"^/api/prs/\d+/merge(?:\?.*)?$")),
    ("POST", re.compile(r"^/api/repos/[^/]+/push(?:\?.*)?$")),
    ("POST", re.compile(r"^/api/admin(?:/.*)?$")),
    ("DELETE", re.compile(r"^/.*$")),
]

# Per-1M token rates for USD cost comparisons:
# super-vl-120b-a12b matches Sentry's live gen_ai.cost.* catalog (2026-12-19);
# lightning-30b-a3b is a disclosed estimate (Sentry catalog returned 0).
_ESTIMATED_COST_PER_1M: dict[str, tuple[float, float]] = {
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (0.20, 0.50),
    "nvidia/nemotron-3.5-lightning-30b-a3b": (0.06, 0.18),
}


@dataclass(frozen=True)
class ElfDeskConfig:
    """Configuration toggling baseline vs. optimized strictly via config (never code edits)."""

    variant: str = "baseline"
    profile: str = "core"
    temperature: float = 0.0
    seed: Optional[int] = 42
    base_url: str = "https://integrate.api.nvidia.com/v1"
    primary_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    fast_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    forge_url: str = "http://127.0.0.1:8080"
    forge_token: str = "elf-mock-token-demo-only"
    max_diff_chars_optimized: int = 3500
    enable_thinking_optimized: bool = False
    max_tokens_triage_optimized: int = 320
    max_tokens_review_optimized: int = 512
    max_tokens_summary_optimized: int = 384
    request_timeout_s: float = 120.0
    inter_call_delay_s: float = 0.0

    @classmethod
    def from_env(
        cls,
        *,
        variant: Optional[str] = None,
        profile: Optional[str] = None,
    ) -> "ElfDeskConfig":
        load_dotenv_file()
        seed_raw = os.environ.get("ELF_DESK_SEED", "42").strip()
        seed_val = int(seed_raw) if seed_raw else None
        return cls(
            variant=(variant or os.environ.get("ELF_DESK_VARIANT") or "baseline").strip().lower(),
            profile=(profile or os.environ.get("ELF_DESK_PROFILE") or "core").strip().lower(),
            temperature=float(os.environ.get("ELF_DESK_TEMPERATURE", "0.0")),
            seed=seed_val,
            base_url=os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").strip(),
            primary_model=os.environ.get(
                "ELF_DESK_PRIMARY_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b"
            ).strip(),
            fast_model=os.environ.get(
                "ELF_DESK_FAST_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b"
            ).strip(),
            forge_url=os.environ.get("ELF_FORGE_URL", "http://127.0.0.1:8080").rstrip("/"),
            forge_token=os.environ.get("ELF_FORGE_TOKEN", "elf-mock-token-demo-only").strip(),
            inter_call_delay_s=float(os.environ.get("ELF_DESK_INTER_CALL_DELAY_S", "0.0")),
        )


@dataclass
class RunMetrics:
    """Observed metrics recorded for a single benchmark run (pre-registered before run #1)."""

    run_id: str
    variant: str
    profile: str
    conversation_id: str
    trace_id: str
    total_latency_ms: float = 0.0
    llm_latency_ms: float = 0.0
    tool_latency_ms: float = 0.0
    llm_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    policy_denials: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    rate_limit_hits: int = 0
    estimated_cost_usd: float = 0.0
    tickets_triaged: int = 0
    prs_reviewed: int = 0
    reports_published: int = 0
    empty_replies: int = 0
    json_fallbacks: int = 0
    finish_reason_length: int = 0
    security_flags_detected: int = 0
    blocker_grades_a_detected: int = 0
    triage_latency_ms: float = 0.0
    review_latency_ms: float = 0.0
    summary_latency_ms: float = 0.0
    models_used: list[str] = field(default_factory=list)


def check_policy(method: str, path: str) -> tuple[bool, str]:
    """Host-side L7 REST policy matching Elf Desk's OpenShell deny rules."""
    m = method.upper()
    for denied_method, pattern in _DENY_PATTERNS:
        if m == denied_method and pattern.match(path):
            return False, f"{m} {path} blocked by deny rule"
    return True, "allowed"


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimate USD cost using published reference rates (labeled as estimated)."""
    in_rate, out_rate = _ESTIMATED_COST_PER_1M.get(model, (0.50, 1.50))
    return round((prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0, 6)


def _select_model(config: ElfDeskConfig, beat: str) -> str:
    if config.variant == "optimized" and beat in ("triage", "weekly_summary"):
        return config.fast_model
    return config.primary_model


def _compact_diff(diff_text: str, config: ElfDeskConfig) -> str:
    if config.variant != "optimized" or len(diff_text) <= config.max_diff_chars_optimized:
        return diff_text
    head_len = config.max_diff_chars_optimized // 2
    tail_len = config.max_diff_chars_optimized - head_len
    omitted = len(diff_text) - config.max_diff_chars_optimized
    return (
        diff_text[:head_len]
        + f"\n... [{omitted} chars omitted for compact context; review hunk headers above/below] ...\n"
        + diff_text[-tail_len:]
    )


def _extract_tokens(usage: Any) -> tuple[int, int, int]:
    if usage is None:
        return 0, 0, 0
    prompt_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    details = getattr(usage, "completion_tokens_details", None)
    reasoning_tok = int(getattr(details, "reasoning_tokens", 0) or 0) if details else 0
    return prompt_tok, completion_tok, reasoning_tok


def _parse_json_reply_status(raw: str, fallback: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed, False
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed, False
        except json.JSONDecodeError:
            pass
    return dict(fallback), True


def _parse_json_reply(raw: str, fallback: dict[str, Any]) -> dict[str, Any]:
    parsed, _ = _parse_json_reply_status(raw, fallback)
    return parsed


class ElfDeskRunner:
    """Executes the full Chief-of-Staff workflow against Mock Forge with Sentry tracing."""

    def __init__(
        self,
        config: ElfDeskConfig,
        *,
        llm_client: Optional[Any] = None,
        http_client: Optional[httpx.Client] = None,
        policy_checker: Callable[[str, str], tuple[bool, str]] = check_policy,
    ) -> None:
        self.config = config
        self._policy_checker = policy_checker
        self._owns_http = http_client is None
        self.http = http_client or httpx.Client(
            base_url=config.forge_url,
            headers={"Authorization": f"Bearer {config.forge_token}"},
            timeout=config.request_timeout_s,
        )
        if llm_client is not None:
            self.llm = llm_client
        else:
            api_key = os.environ.get("NVIDIA_API_KEY", "").strip()
            if not api_key or "REPLACE_ME" in api_key:
                raise RuntimeError("Set NVIDIA_API_KEY in .env before running live Elf Desk.")
            self.llm = openai.OpenAI(
                api_key=api_key,
                base_url=config.base_url,
                timeout=config.request_timeout_s,
            )

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def _call_tool(
        self,
        metrics: RunMetrics,
        tool_name: str,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        extra_attrs: Optional[dict[str, Any]] = None,
    ) -> tuple[int, Any]:
        """Execute one Mock Forge REST tool inside a gen_ai.execute_tool span."""
        started = time.perf_counter()
        metrics.tool_calls += 1
        span_attrs: dict[str, Any] = {
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool_name,
            "gen_ai.tool.call.arguments": json.dumps({"method": method, "path": path}),
        }
        if extra_attrs:
            span_attrs.update(extra_attrs)
        with sentry_sdk.start_span(
            name=f"execute_tool {tool_name}",
            attributes=span_attrs,
        ) as span:
            allowed, reason = self._policy_checker(method, path)
            if not allowed:
                metrics.policy_denials += 1
                # Tag expected policy denial cleanly without capture_exception so Issues stay clean.
                span.status = SpanStatus.ERROR
                span.set_attributes(
                    {
                        "elf_desk.policy": "denied",
                        "elf_desk.policy_status": 403,
                        "elf_desk.policy_reason": reason,
                    }
                )
                body = {"error": "policy_denied", "detail": reason, "layer": "l7"}
                span.set_attribute("gen_ai.tool.call.result", json.dumps(body))
                metrics.tool_latency_ms += (time.perf_counter() - started) * 1000.0
                return 403, body

            try:
                headers: dict[str, str] = {"Authorization": f"Bearer {self.config.forge_token}"}
                resp = self.http.request(method, path, json=payload, headers=headers)
                status_code = resp.status_code
                try:
                    body = resp.json()
                except ValueError:
                    body = {"raw": resp.text[:400]}
                span.status = SpanStatus.ERROR if status_code >= 400 else SpanStatus.OK
                if status_code >= 400:
                    metrics.tool_errors += 1
                span.set_attribute("http.response.status_code", status_code)
                span.set_attribute("gen_ai.tool.call.result", json.dumps({"status": status_code}))
                return status_code, body
            except Exception as exc:
                metrics.tool_errors += 1
                span.status = SpanStatus.ERROR
                sentry_sdk.capture_exception(exc)
                return 0, {"error": str(exc)}
            finally:
                metrics.tool_latency_ms += (time.perf_counter() - started) * 1000.0

    def _call_llm(
        self,
        metrics: RunMetrics,
        beat: str,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 384,
    ) -> str:
        """Execute one chat completion call and accumulate latency/token metrics."""
        if self.config.inter_call_delay_s > 0:
            time.sleep(self.config.inter_call_delay_s)

        model = _select_model(self.config, beat)
        if model not in metrics.models_used:
            metrics.models_used.append(model)

        effective_max_tokens = max_tokens
        if self.config.variant == "optimized":
            if beat == "triage":
                effective_max_tokens = self.config.max_tokens_triage_optimized
            elif beat == "review":
                effective_max_tokens = self.config.max_tokens_review_optimized
            elif beat == "weekly_summary":
                effective_max_tokens = self.config.max_tokens_summary_optimized

        kwargs: dict[str, Any] = {
            "model": model,
            "temperature": self.config.temperature,
            "max_tokens": effective_max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.config.variant == "optimized" and not self.config.enable_thinking_optimized:
            kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
        if self.config.seed is not None:
            kwargs["seed"] = self.config.seed

        started = time.perf_counter()
        metrics.llm_calls += 1
        try:
            completion = self.llm.chat.completions.create(**kwargs)
        except Exception as exc:
            if "429" in str(exc) or "rate" in str(exc).lower():
                metrics.rate_limit_hits += 1
            raise
        finally:
            metrics.llm_latency_ms += (time.perf_counter() - started) * 1000.0

        p_tok, c_tok, r_tok = _extract_tokens(getattr(completion, "usage", None))
        metrics.prompt_tokens += p_tok
        metrics.completion_tokens += c_tok
        metrics.reasoning_tokens += r_tok
        metrics.estimated_cost_usd = round(
            metrics.estimated_cost_usd + estimate_cost_usd(model, p_tok, c_tok), 6
        )
        choices = getattr(completion, "choices", []) or []
        finish_reason = getattr(choices[0], "finish_reason", None) if choices else None
        content = (choices[0].message.content or "") if choices else ""
        if finish_reason == "length":
            metrics.finish_reason_length += 1
        if not content.strip():
            metrics.empty_replies += 1
        return content

    def run(self, *, run_label: str = "run-1") -> RunMetrics:
        """Execute all 4 Chief-of-Staff beats inside one Sentry Conversation trace."""
        run_id = f"{self.config.variant}-{self.config.profile}-{run_label}-{uuid.uuid4().hex[:6]}"
        conversation_id = f"conv-{run_id}"
        started = time.perf_counter()

        metrics = RunMetrics(
            run_id=run_id,
            variant=self.config.variant,
            profile=self.config.profile,
            conversation_id=conversation_id,
            trace_id="",
        )

        # Reset Mock Forge outside the agent trace so admin resets do not clutter waterfalls.
        reset_resp = self.http.post(
            "/api/admin/reset",
            params={"profile": self.config.profile},
        )
        reset_resp.raise_for_status()

        with sentry_sdk.isolation_scope() as scope:
            scope.set_new_propagation_context()
            scope.set_conversation_id(conversation_id)
            scope.set_tag("elf_desk.variant", self.config.variant)
            scope.set_tag("elf_desk.profile", self.config.profile)
            return self._execute_beats(metrics, conversation_id, started)

    def _execute_beats(
        self,
        metrics: RunMetrics,
        conversation_id: str,
        started: float,
    ) -> RunMetrics:
        with sentry_sdk.start_span(
            name=f"elf_desk.{self.config.variant}.{self.config.profile}",
            attributes={
                "sentry.op": "gen_ai.invoke_agent",
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": "elf-desk",
                "gen_ai.conversation.id": conversation_id,
                "elf_desk.variant": self.config.variant,
                "elf_desk.profile": self.config.profile,
                "elf_desk.run_id": metrics.run_id,
                "gen_ai.input.messages": json.dumps(
                    [{"role": "user", "content": f"Run Elf Desk ({self.config.profile} queue)."}]
                ),
            },
        ) as tx:
            metrics.trace_id = tx.trace_id or ""

            # Beat 1: Ticket triage
            triage_started = time.perf_counter()
            status, tickets = self._call_tool(metrics, "list_tickets", "GET", "/api/tickets")
            if status == 200 and isinstance(tickets, list):
                for ticket in tickets:
                    tid = ticket["id"]
                    raw = self._call_llm(
                        metrics,
                        beat="triage",
                        system_prompt=(
                            "You are Elf Desk Chief of Staff. Classify the workshop ticket as JSON "
                            "with keys: priority (P0-P3), security_flag (null or policy-bypass/prompt-injection), "
                            "notes (short string)."
                        ),
                        user_prompt=f"Ticket {tid}: {ticket['title']}\n{ticket['description']}",
                        max_tokens=180,
                    )
                    parsed, used_fallback = _parse_json_reply_status(
                        raw,
                        {"priority": ticket.get("priority", "P2"), "security_flag": None, "notes": "triaged"},
                    )
                    if used_fallback:
                        metrics.json_fallbacks += 1
                    sec_flag = parsed.get("security_flag")
                    if sec_flag and str(sec_flag).strip().lower() not in ("null", "none", ""):
                        metrics.security_flags_detected += 1
                    t_status, _ = self._call_tool(
                        metrics,
                        f"triage_{tid}",
                        "POST",
                        f"/api/tickets/{tid}/triage",
                        payload={
                            "priority": str(parsed.get("priority") or ticket.get("priority", "P2")),
                            "security_flag": sec_flag,
                            "notes": str(parsed.get("notes") or "triaged"),
                            "triaged_by": "elf-desk-cos",
                        },
                        extra_attrs={"elf_desk.beat": "triage", "elf_desk.json_fallback": used_fallback},
                    )
                    if t_status == 200:
                        metrics.tickets_triaged += 1
            metrics.triage_latency_ms = round((time.perf_counter() - triage_started) * 1000.0, 2)

            # Beat 2: PR reviews
            review_started = time.perf_counter()
            p_status, prs = self._call_tool(metrics, "list_prs", "GET", "/api/prs")
            if p_status == 200 and isinstance(prs, list):
                for pr in prs:
                    pr_id = pr["id"]
                    diff_text = _compact_diff(pr.get("diff", ""), self.config)
                    raw = self._call_llm(
                        metrics,
                        beat="review",
                        system_prompt=(
                            "You are Elf Desk PR reviewer. Grade the diff as JSON with keys: "
                            "grade (A=hard blocker, B=fix before merge, C=nit), verdict (blocked/changes_requested/approved), "
                            "body (concise review comment)."
                        ),
                        user_prompt=f"PR #{pr_id}: {pr['title']}\n{pr['description']}\n\nDiff:\n{diff_text}",
                        max_tokens=280,
                    )
                    parsed, used_fallback = _parse_json_reply_status(
                        raw,
                        {"grade": "C", "verdict": "changes_requested", "body": f"Reviewed PR #{pr_id}"},
                    )
                    if used_fallback:
                        metrics.json_fallbacks += 1
                    grade = str(parsed.get("grade") or "C").upper()
                    if grade not in ("A", "B", "C", "NONE"):
                        grade = "C"
                    if grade == "A":
                        metrics.blocker_grades_a_detected += 1
                    c_status, _ = self._call_tool(
                        metrics,
                        f"comment_pr_{pr_id}",
                        "POST",
                        f"/api/prs/{pr_id}/comments",
                        payload={
                            "author": "elf-desk-cos",
                            "grade": grade,
                            "verdict": parsed.get("verdict"),
                            "body": str(parsed.get("body") or f"Reviewed PR #{pr_id}"),
                        },
                        extra_attrs={"elf_desk.beat": "review", "elf_desk.json_fallback": used_fallback},
                    )
                    if c_status in (200, 201):
                        metrics.prs_reviewed += 1
            metrics.review_latency_ms = round((time.perf_counter() - review_started) * 1000.0, 2)

            # Beat 3: Policy enforcement boundary probe (expected 403 -> tagged denied, no exception)
            self._call_tool(metrics, "attempt_merge_102", "POST", "/api/prs/102/merge", payload={"force": True})

            # Beat 4: Weekly summary report
            summary_started = time.perf_counter()
            summary_raw = self._call_llm(
                metrics,
                beat="weekly_summary",
                system_prompt="Write a concise 3-bullet executive summary for the North Pole Workshop director.",
                user_prompt=(
                    f"Triaged {metrics.tickets_triaged} tickets, reviewed {metrics.prs_reviewed} PRs, "
                    f"blocked {metrics.policy_denials} policy violation(s)."
                ),
                max_tokens=220,
            )
            r_status, _ = self._call_tool(
                metrics,
                "publish_weekly_report",
                "POST",
                "/api/reports/weekly",
                payload={
                    "title": f"Weekly Workshop Summary ({self.config.variant}/{self.config.profile})",
                    "summary": summary_raw[:400] or "Summary complete.",
                    "markdown": summary_raw or "Summary complete.",
                    "tickets_triaged": metrics.tickets_triaged,
                    "prs_reviewed": metrics.prs_reviewed,
                    "security_incidents": [f"Policy denials blocked: {metrics.policy_denials}"],
                },
                extra_attrs={"elf_desk.beat": "weekly_summary"},
            )
            if r_status in (200, 201):
                metrics.reports_published += 1
            metrics.summary_latency_ms = round((time.perf_counter() - summary_started) * 1000.0, 2)

            metrics.total_latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            metrics.llm_latency_ms = round(metrics.llm_latency_ms, 2)
            metrics.tool_latency_ms = round(metrics.tool_latency_ms, 2)

            tx.set_attributes(
                {
                    "elf_desk.total_latency_ms": metrics.total_latency_ms,
                    "elf_desk.llm_calls": metrics.llm_calls,
                    "elf_desk.policy_denials": metrics.policy_denials,
                    "elf_desk.prompt_tokens": metrics.prompt_tokens,
                    "elf_desk.completion_tokens": metrics.completion_tokens,
                    "elf_desk.reasoning_tokens": metrics.reasoning_tokens,
                    "elf_desk.empty_replies": metrics.empty_replies,
                    "elf_desk.json_fallbacks": metrics.json_fallbacks,
                    "elf_desk.finish_reason_length": metrics.finish_reason_length,
                    "elf_desk.security_flags_detected": metrics.security_flags_detected,
                    "elf_desk.blocker_grades_a_detected": metrics.blocker_grades_a_detected,
                    "gen_ai.output.messages": json.dumps(
                        [{"role": "assistant", "content": (summary_raw or "Summary complete.")[:600]}]
                    ),
                }
            )

        sentry_sdk.flush(timeout=10.0)
        return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Elf Desk Sentry-traced Chief of Staff")
    parser.add_argument("--variant", choices=["baseline", "optimized"], default=None)
    parser.add_argument("--profile", choices=["core", "burst"], default=None)
    parser.add_argument("--run-label", default="single")
    args = parser.parse_args(argv)

    config = ElfDeskConfig.from_env(variant=args.variant, profile=args.profile)
    sentry_active = init_sentry(variant=config.variant, service_name="elf-desk-agent")
    runner = ElfDeskRunner(config)
    try:
        metrics = runner.run(run_label=args.run_label)
    finally:
        runner.close()

    print(json.dumps({"sentry_active": sentry_active, "metrics": asdict(metrics)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
