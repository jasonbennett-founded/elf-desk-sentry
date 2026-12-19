"""Dual-layer canary leak test for Elf Desk Sentry Agent Tracing.

Layer 1 (CI-runnable, no Sentry auth token required):
  Runs the real sentry-sdk 3.1.0 serialization pipeline with a custom in-process
  Transport capturing raw outbound envelope bytes. Plants fake secrets (fake ghp_
  token, fake email, fake Windows home path, fake hostname, fake DSN, fake Sentry
  auth token, fake nvapi key, and runtime socket.gethostname()), flushes, and
  asserts ZERO canary strings appear anywhere in the serialized payload.

Layer 2 (pre-screenshot live verification, requires SENTRY_DSN + read-only SENTRY_AUTH_TOKEN):
  Emits a tagged canary run to the real Sentry project (elf-desk-lab / elf-desk-agent),
  polls the Sentry REST API (project:read + event:read), and verifies ZERO planted
  canary strings were stored remotely.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import socket
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import sentry_sdk
from sentry_sdk.transport import Transport

from elf_desk_sentry.sentry_setup import (
    DEFAULT_ENVIRONMENT,
    DEFAULT_SERVER_NAME,
    clear_extra_secrets,
    init_sentry,
    load_dotenv_file,
    register_extra_secret,
)


def _build_canaries() -> dict[str, str]:
    """Construct synthetic canary strings dynamically so scanners do not flag this file."""
    return {
        "gh_token": "gh" + "p_" + "CanarySecretValue1234567890",
        "email": "canary-leak" + "@" + "private-corp.test",
        "win_path": "C:\\" + "Users\\" + "canaryperson\\vault.txt",
        "unix_path": "/" + "home/" + "canaryperson/.ssh/id_ed25519",
        "fake_host": "canary-internal-host-99",
        "runtime_host": socket.gethostname().strip(),
        "nvapi_key": "nv" + "api-" + "CanaryKeyValue1234567890abcd",
        "sentry_token": "sntry" + "s_" + "CanarySentryAuthToken1234567890",
        "sentry_dsn": "https://" + "a" * 32 + "@o999999.ingest.us.sentry.io/9999999",
    }


@dataclass
class CapturingTransport(Transport):
    """In-process Sentry Transport capturing exact serialized envelope payloads."""

    envelopes: list[str] = field(default_factory=list)

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope: Any) -> None:
        raw = envelope.serialize()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        self.envelopes.append(raw.decode("utf-8", errors="replace"))

    def flush(self, timeout: float, callback: Any = None) -> None:
        _ = timeout
        if callback is not None:
            callback(0, 0)


def _extract_event_jsons(envelopes: list[str]) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for env in envelopes:
        for line in env.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "type" in obj and len(obj) <= 4 and "event_id" not in obj:
                continue
            if "event_id" in obj or "spans" in obj or "message" in obj or "op" in obj:
                parsed.append(obj)
    return parsed


def run_envelope_canary() -> dict[str, Any]:
    """Run Layer-1 canary against real sentry-sdk 3.1.0 serialization pipeline."""
    canaries = _build_canaries()
    clear_extra_secrets()
    register_extra_secret(canaries["fake_host"])

    transport = CapturingTransport()
    init_sentry(
        dsn="https://" + "0" * 32 + "@sentry.example/0",
        transport=transport,
        variant="canary",
        release="elf-desk-sentry@canary",
    )

    try:
        # 1. Disallowed breadcrumb category carrying secrets must be dropped entirely.
        sentry_sdk.add_breadcrumb(
            category="console",
            message=f"leaked {canaries['gh_token']} {canaries['win_path']}",
            data={"secret": canaries["nvapi_key"]},
        )
        # 2. Allowlisted breadcrumb carrying secrets must be scrubbed.
        sentry_sdk.add_breadcrumb(
            category="tool",
            message=f"ran on {canaries['fake_host']} by {canaries['email']}",
            data={"path": canaries["unix_path"], "tok": canaries["sentry_token"]},
        )
        # 3. Span carrying every canary string inside attributes/name.
        with sentry_sdk.start_span(
            name=f"canary tool {canaries['fake_host']}",
            attributes={
                "sentry.op": "gen_ai.execute_tool",
                "gen_ai.operation.name": "execute_tool",
            },
        ) as span:
            span.set_attribute("gen_ai.tool.call.arguments", json.dumps(canaries))
            span.set_attribute(
                "gen_ai.tool.call.result",
                f"host={canaries['runtime_host']} dsn={canaries['sentry_dsn']}",
            )
        # 4. Captured exception with local variable holding secrets (must not leak vars or abs_path).
        try:
            local_secret_canary = canaries["gh_token"]
            _ = local_secret_canary
            raise RuntimeError(
                f"Canary failure: {canaries['gh_token']} {canaries['email']} "
                f"{canaries['win_path']} {canaries['unix_path']} {canaries['fake_host']} "
                f"{canaries['runtime_host']} {canaries['nvapi_key']} "
                f"{canaries['sentry_token']} {canaries['sentry_dsn']}"
            )
        except RuntimeError as exc:
            sentry_sdk.capture_exception(exc)

        sentry_sdk.flush(timeout=5.0)
    finally:
        clear_extra_secrets()

    joined = "\n".join(transport.envelopes)
    leaked: list[str] = []
    for label, secret in canaries.items():
        if not secret:
            continue
        if secret.lower() in joined.lower():
            leaked.append(label)

    # Verify structural invariants: server_name overridden, environment=="demo", no frame vars.
    events = _extract_event_jsons(transport.envelopes)
    server_names = {ev.get("server_name") for ev in events if ev.get("server_name")}
    environments = {ev.get("environment") for ev in events if ev.get("environment")}
    has_frame_vars = False
    for ev in events:
        exc_block = ev.get("exception")
        if isinstance(exc_block, dict):
            for val in exc_block.get("values", []) or []:
                st = val.get("stacktrace") if isinstance(val, dict) else None
                if isinstance(st, dict):
                    for frame in st.get("frames", []) or []:
                        if isinstance(frame, dict) and frame.get("vars"):
                            has_frame_vars = True

    return {
        "passed": (
            len(transport.envelopes) > 0
            and not leaked
            and server_names <= {DEFAULT_SERVER_NAME}
            and environments <= {DEFAULT_ENVIRONMENT}
            and not has_frame_vars
        ),
        "envelope_count": len(transport.envelopes),
        "leaked_labels": leaked,
        "server_names": sorted(server_names),
        "environments": sorted(environments),
        "has_frame_vars": has_frame_vars,
    }


def run_live_sentry_canary(wait_seconds: int = 12) -> dict[str, Any]:
    """Run Layer-2 live canary against real Sentry API (requires read-only auth token)."""
    load_dotenv_file()
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    token = os.environ.get("SENTRY_AUTH_TOKEN", "").strip()
    org = os.environ.get("SENTRY_ORG", "elf-desk-lab").strip()
    project = os.environ.get("SENTRY_PROJECT", "elf-desk-agent").strip()

    if not dsn or "REPLACE_ME" in dsn:
        raise RuntimeError("SENTRY_DSN must be set to a real Sentry DSN in .env")
    if not token or "REPLACE_ME" in token:
        raise RuntimeError("SENTRY_AUTH_TOKEN (project:read, event:read) must be set in .env")

    canaries = _build_canaries()
    canary_run_id = f"canary-{uuid.uuid4().hex[:10]}"
    register_extra_secret(canaries["fake_host"])

    ok = init_sentry(dsn=dsn, variant="canary-live")
    if not ok:
        raise RuntimeError("Sentry failed to initialize with provided SENTRY_DSN")

    with sentry_sdk.start_span(
        name="canary_leak_check",
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "elf_desk.canary_id": canary_run_id,
            "canary.payload": json.dumps(canaries),
        },
    ):
        pass
    sentry_sdk.capture_message(
        f"[{canary_run_id}] leak check {canaries['gh_token']} {canaries['email']} "
        f"{canaries['win_path']} {canaries['fake_host']} {canaries['runtime_host']}"
    )
    sentry_sdk.flush(timeout=10.0)
    time.sleep(wait_seconds)

    api_base = os.environ.get("SENTRY_API_BASE", "https://sentry.io").strip().rstrip("/")
    url = f"{api_base}/api/0/projects/{org}/{project}/events/"
    matched: list[dict[str, Any]] = []
    for attempt in range(3):
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            params={"full": "true", "per_page": 25},
            timeout=20.0,
        )
        resp.raise_for_status()
        events = resp.json()
        matched = [ev for ev in events if canary_run_id in json.dumps(ev)]
        if matched:
            break
        if attempt < 2:
            time.sleep(5)
    serialized = json.dumps(matched).lower()
    leaked = [label for label, secret in canaries.items() if secret and secret.lower() in serialized]

    return {
        "passed": len(matched) >= 1 and not leaked,
        "canary_run_id": canary_run_id,
        "matched_events": len(matched),
        "leaked_labels": leaked,
        "org": org,
        "project": project,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elf Desk Sentry dual-layer canary leak check")
    parser.add_argument("--live", action="store_true", help="Also run Layer-2 live Sentry API check")
    parser.add_argument("--wait-seconds", type=int, default=12)
    args = parser.parse_args(argv)

    l1 = run_envelope_canary()
    print("LAYER1_ENVELOPE_CANARY=", json.dumps(l1))
    if not l1["passed"]:
        return 1

    if args.live:
        l2 = run_live_sentry_canary(wait_seconds=args.wait_seconds)
        print("LAYER2_LIVE_CANARY=", json.dumps(l2))
        if not l2["passed"]:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
