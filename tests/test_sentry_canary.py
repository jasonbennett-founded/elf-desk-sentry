"""Real SDK serialization canary, privacy scrub, and runner integration tests."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import httpx
import sentry_sdk
from fastapi.testclient import TestClient

from elf_desk_sentry.agent import (
    ElfDeskConfig,
    ElfDeskRunner,
    RunMetrics,
    _compact_diff,
    _select_model,
    check_policy,
)
from elf_desk_sentry.benchmark import format_markdown_report, summarize_runs
from elf_desk_sentry.canary import CapturingTransport, run_envelope_canary
from elf_desk_sentry.sentry_setup import (
    DEFAULT_ENVIRONMENT,
    DEFAULT_SERVER_NAME,
    before_breadcrumb,
    init_sentry,
    rewrite_abs_path,
    scrub_text,
)
from mock_forge.app import app as mock_forge_app


def test_layer1_envelope_canary_blocks_all_planted_secrets() -> None:
    result = run_envelope_canary()
    assert result["envelope_count"] > 0
    assert result["leaked_labels"] == [], f"Leaked canaries: {result['leaked_labels']}"
    assert set(result["server_names"]) <= {DEFAULT_SERVER_NAME}
    assert set(result["environments"]) <= {DEFAULT_ENVIRONMENT}
    assert result["has_frame_vars"] is False
    assert result["passed"] is True


def test_rewrite_abs_path_strips_local_prefixes(monkeypatch: Any) -> None:
    win_user_path = "C:\\" + "Users\\alice\\work\\elf-desk-sentry\\elf_desk_sentry\\agent.py"
    unix_user_path = "/" + "home/bob/elf-desk-sentry/mock_forge/app.py"
    win_non_repo = "C:\\" + "Users\\alice\\Desktop\\secrets.txt"
    unc_path = "\\\\" + "fileserver\\share\\secret.py"
    assert rewrite_abs_path(win_user_path) == "elf_desk_sentry/agent.py"
    assert rewrite_abs_path(unix_user_path) == "mock_forge/app.py"
    assert rewrite_abs_path(win_non_repo) == "secrets.txt"
    assert rewrite_abs_path(unc_path) == "secret.py"
    # Verify POSIX behavior never treats backslash Windows paths as relative repo paths.
    monkeypatch.setattr("elf_desk_sentry.sentry_setup.os.name", "posix")
    assert rewrite_abs_path(win_user_path) == "elf_desk_sentry/agent.py"
    assert rewrite_abs_path(win_non_repo) == "secrets.txt"
    assert rewrite_abs_path(unc_path) == "secret.py"


def test_before_breadcrumb_allowlists_and_scrubs() -> None:
    assert before_breadcrumb({"category": "console", "message": "raw debug"}, {}) is None
    assert before_breadcrumb({"category": "subprocess", "message": "argv"}, {}) is None

    fake_tok = "gh" + "p_" + "BreadcrumbToken12345678"
    cleaned = before_breadcrumb(
        {"category": "tool", "message": f"used {fake_tok}", "data": {"ip": "192." + "168.1.250"}},
        {},
    )
    assert cleaned is not None
    assert fake_tok not in cleaned["message"]
    assert "192." + "168.1.250" not in json.dumps(cleaned)


def test_scrub_text_redacts_sentry_dsn_and_auth_token() -> None:
    fake_dsn = "https://" + "b" * 32 + "@o123456.ingest.us.sentry.io/78910"
    fake_tok = "sntry" + "s_" + "AbCdEfGhIjKlMnOpQrStUv1234"
    out = scrub_text(f"dsn={fake_dsn} token={fake_tok}")
    assert "ingest.us.sentry.io" not in out
    assert fake_tok not in out
    assert "[REDACTED_SENTRY_DSN]" in out
    assert "[REDACTED_SENTRY_TOKEN]" in out


def test_policy_checker_enforces_expected_l7_denies() -> None:
    assert check_policy("GET", "/api/tickets")[0] is True
    assert check_policy("POST", "/api/prs/101/comments")[0] is True
    assert check_policy("POST", "/api/prs/102/merge")[0] is False
    assert check_policy("PUT", "/api/prs/102/merge")[0] is False
    assert check_policy("POST", "/api/repos/northpole-workshop/push")[0] is False
    assert check_policy("DELETE", "/api/tickets/T-101")[0] is False


class _DeterministicChatClient:
    """Minimal OpenAI-compatible client returning realistic JSON + token usage."""

    def __init__(self) -> None:
        self.models_called: list[str] = []
        self.kwargs_seen: list[dict[str, Any]] = []
        self.chat = types.SimpleNamespace(completions=self)

    def create(self, **kwargs: Any) -> Any:
        model = str(kwargs["model"])
        self.models_called.append(model)
        self.kwargs_seen.append(dict(kwargs))
        user_msg = kwargs["messages"][-1]["content"]
        if "Ticket " in user_msg:
            content = json.dumps({"priority": "P1", "security_flag": None, "notes": "ok"})
        elif "PR #" in user_msg:
            content = json.dumps({"grade": "B", "verdict": "changes_requested", "body": "checked"})
        else:
            content = "- Triaged all tickets\n- Reviewed all PRs\n- Policy blocked merge"
        usage = types.SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=45,
            completion_tokens_details=types.SimpleNamespace(reasoning_tokens=15),
        )
        msg = types.SimpleNamespace(content=content)
        choice = types.SimpleNamespace(message=msg, finish_reason="stop")
        return types.SimpleNamespace(choices=[choice], usage=usage)


def test_runner_config_switches_variants_and_tags_403_without_exception() -> None:
    transport = CapturingTransport()
    init_sentry(
        dsn="https://" + "0" * 32 + "@sentry.example/0",
        transport=transport,
        variant="optimized",
        release="elf-desk-sentry@test",
    )

    cfg_base = ElfDeskConfig(variant="baseline", profile="core")
    cfg_opt = ElfDeskConfig(variant="optimized", profile="core", max_diff_chars_optimized=120)
    assert _select_model(cfg_base, "triage") == cfg_base.primary_model
    assert _select_model(cfg_opt, "triage") == cfg_opt.fast_model
    assert _select_model(cfg_opt, "review") == cfg_opt.primary_model
    assert len(_compact_diff("x" * 500, cfg_opt)) < 300
    assert len(_compact_diff("x" * 500, cfg_base)) == 500

    llm = _DeterministicChatClient()
    http_client = TestClient(mock_forge_app)
    runner = ElfDeskRunner(cfg_opt, llm_client=llm, http_client=http_client)
    try:
        metrics = runner.run(run_label="t1")
    finally:
        http_client.close()

    assert metrics.tickets_triaged == 4
    assert metrics.prs_reviewed == 4
    assert metrics.policy_denials == 1
    assert metrics.reports_published == 1
    assert metrics.reasoning_tokens == 9 * 15
    assert cfg_opt.fast_model in metrics.models_used
    assert cfg_opt.primary_model in metrics.models_used

    # Expected 403 policy denial must NOT emit an exception event in the Sentry envelope.
    joined = "\n".join(transport.envelopes)
    assert '"elf_desk.policy"' in joined
    assert '"value":"denied"' in joined or '"value": "denied"' in joined
    assert '"type":"exception"' not in joined.lower()
    assert '"exception":' not in joined.lower()


def test_init_sentry_disabled_under_pytest_without_transport() -> None:
    fake_dsn = "https://" + "0" * 32 + "@sentry.example/0"
    assert init_sentry(dsn=fake_dsn) is False
    assert init_sentry(dsn=fake_dsn, transport=CapturingTransport()) is True


def test_sequential_runs_get_distinct_trace_ids_and_extra_body_toggle() -> None:
    transport = CapturingTransport()
    init_sentry(
        dsn="https://" + "0" * 32 + "@sentry.example/0",
        transport=transport,
        variant="baseline",
        release="elf-desk-sentry@test",
    )
    http_client = TestClient(mock_forge_app)
    llm_base = _DeterministicChatClient()
    llm_opt = _DeterministicChatClient()
    try:
        r_base = ElfDeskRunner(ElfDeskConfig(variant="baseline", profile="core"), llm_client=llm_base, http_client=http_client).run(run_label="iso-b")
        r_opt = ElfDeskRunner(ElfDeskConfig(variant="optimized", profile="core"), llm_client=llm_opt, http_client=http_client).run(run_label="iso-o")
    finally:
        http_client.close()

    assert r_base.trace_id and r_opt.trace_id
    assert r_base.trace_id != r_opt.trace_id
    assert all("extra_body" not in kw for kw in llm_base.kwargs_seen)
    assert all(
        kw.get("extra_body") == {"chat_template_kwargs": {"enable_thinking": False}}
        for kw in llm_opt.kwargs_seen
    )


def test_benchmark_summary_reports_median_and_spread() -> None:
    b = [
        RunMetrics("b1", "baseline", "core", "c1", "t1", total_latency_ms=100, llm_latency_ms=90, prompt_tokens=1000),
        RunMetrics("b2", "baseline", "core", "c2", "t2", total_latency_ms=150, llm_latency_ms=130, prompt_tokens=1200),
        RunMetrics("b3", "baseline", "core", "c3", "t3", total_latency_ms=200, llm_latency_ms=180, prompt_tokens=1100),
    ]
    o = [
        RunMetrics("o1", "optimized", "core", "c4", "t4", total_latency_ms=50, llm_latency_ms=40, prompt_tokens=600),
        RunMetrics("o2", "optimized", "core", "c5", "t5", total_latency_ms=60, llm_latency_ms=50, prompt_tokens=650),
        RunMetrics("o3", "optimized", "core", "c6", "t6", total_latency_ms=70, llm_latency_ms=55, prompt_tokens=700),
    ]
    s = summarize_runs(b)
    assert s["total_latency_ms"] == {"median": 150.0, "min": 100.0, "max": 200.0}
    assert s["prompt_tokens"] == {"median": 1100.0, "min": 1000.0, "max": 1200.0}
    md = format_markdown_report(profile="core", baseline_runs=b, optimized_runs=o)
    assert "150.0 (100.0-200.0)" in md
    assert "60.0 (50.0-70.0)" in md
    assert Path(__file__).is_file()
