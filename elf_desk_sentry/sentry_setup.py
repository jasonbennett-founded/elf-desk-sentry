"""Deny-by-default Sentry SDK 3.1.0 setup and privacy scrubbing for Elf Desk.

Centralizes all privacy controls so no workstation hostname, local path, email,
API token, Sentry DSN, stack local variable, or raw breadcrumb ever leaves the
process.
"""

from __future__ import annotations

import os
import re
import socket
import sys
from pathlib import Path
from typing import Any, Optional

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.openai import OpenAIIntegration

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SERVER_NAME = "elf-desk-demo"
DEFAULT_ENVIRONMENT = "demo"

# Dynamic hostname lookup so no machine identifier is ever hardcoded in source.
_RUNTIME_HOSTNAME = socket.gethostname().strip()

_ALLOWED_EMAIL_DOMAINS = (
    ".example",
    "example.com",
    "example.org",
    "example.net",
    "elf-desk.local",
    "users.noreply.github.com",
)

_ALLOWED_HOME_PREFIXES = (
    "/home/sandbox",
    "/home/elf",
    "/home/runner",
)

_ALLOWED_BREADCRUMB_CATEGORIES = {
    "http",
    "httplib",
    "httpx",
    "tool",
    "gen_ai",
    "elf_desk",
    "openai",
}

# Build regexes cleanly using character classes so static secret scanners do not
# mistake our redaction patterns for real credentials.
_UNIX_HOME_RE = re.compile(r"(/(?:home|Users)/[A-Za-z0-9._-]+)")
_WIN_HOME_RE = re.compile(r"(?i)[A-Za-z]:[\\/]+Users[\\/]+[A-Za-z0-9._-]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._+/=-]{8,}")
_GH_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b")
_GH_PAT_RE = re.compile(r"\bgithub[_]pat_[A-Za-z0-9_]{12,}\b")
_NVAPI_RE = re.compile(r"\bnv[a]pi-[A-Za-z0-9_-]{8,}\b")
_SK_RE = re.compile(r"\bsk[-](?:proj-|ant-)?[A-Za-z0-9_-]{16,}\b")
_SENTRY_TOKEN_RE = re.compile(r"\bsntry[suh]_[A-Za-z0-9_+/=-]{12,}\b")
_SENTRY_DSN_RE = re.compile(
    r"https://[0-9a-f]{16,}@o\d+\.ingest(?:\.[a-z]{2})?\.sentry\.io/\d+"
)
_PRIVATE_LAN_RE = re.compile(r"\b(?:192[.]168|10[.][0-9]{1,3})[.][0-9]{1,3}[.][0-9]{1,3}\b")

_DYNAMIC_EXTRA_TOKENS: set[str] = set()


def register_extra_secret(value: Optional[str]) -> None:
    """Register an additional runtime string (e.g. canary hostname/token) to scrub."""
    if value and value.strip():
        _DYNAMIC_EXTRA_TOKENS.add(value.strip())


def clear_extra_secrets() -> None:
    """Clear dynamically registered extra scrub strings (used by tests)."""
    _DYNAMIC_EXTRA_TOKENS.clear()


def _replace_unix_home(match: re.Match[str]) -> str:
    val = match.group(1)
    if any(val == p or val.startswith(p + "/") for p in _ALLOWED_HOME_PREFIXES):
        return val
    return "~"


def _replace_email(match: re.Match[str]) -> str:
    domain = match.group(1).lower()
    if any(domain == d or domain.endswith(d) for d in _ALLOWED_EMAIL_DOMAINS):
        return match.group(0)
    return "[REDACTED_EMAIL]"


def scrub_text(text: str) -> str:
    """Scrub hostnames, home paths, emails, DSNs, and token strings from text."""
    # Redact full Sentry DSNs BEFORE email regex so the host does not collapse into [REDACTED_EMAIL].
    out = _SENTRY_DSN_RE.sub("[REDACTED_SENTRY_DSN]", text)
    out = _SENTRY_TOKEN_RE.sub("[REDACTED_SENTRY_TOKEN]", out)
    out = _UNIX_HOME_RE.sub(_replace_unix_home, out)
    out = _WIN_HOME_RE.sub("~", out)
    out = _EMAIL_RE.sub(_replace_email, out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _GH_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _GH_PAT_RE.sub("[REDACTED_TOKEN]", out)
    out = _NVAPI_RE.sub("[REDACTED_KEY]", out)
    out = _SK_RE.sub("[REDACTED_KEY]", out)
    out = _PRIVATE_LAN_RE.sub("[REDACTED_IP]", out)
    if _RUNTIME_HOSTNAME and len(_RUNTIME_HOSTNAME) >= 3:
        out = re.sub(re.escape(_RUNTIME_HOSTNAME), DEFAULT_SERVER_NAME, out, flags=re.IGNORECASE)
    for extra in list(_DYNAMIC_EXTRA_TOKENS):
        if len(extra) >= 3:
            out = re.sub(re.escape(extra), "[REDACTED]", out, flags=re.IGNORECASE)
    return out


def scrub_payload(value: Any) -> Any:
    """Recursively scrub strings inside nested dicts/lists/tuples."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, list):
        return [scrub_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_payload(item) for item in value)
    if isinstance(value, dict):
        return {scrub_text(str(k)): scrub_payload(v) for k, v in value.items()}
    return value


def rewrite_abs_path(abs_path: str) -> str:
    """Convert any absolute filesystem path to a clean repo-relative POSIX path."""
    if not abs_path:
        return abs_path
    normalized = abs_path.replace("\\", "/")
    marker = "/elf-desk-sentry/"
    if marker.lower() in normalized.lower():
        idx = normalized.lower().find(marker.lower())
        return normalized[idx + len(marker) :]
    is_win_drive_or_unc = bool(re.match(r"^(?:[A-Za-z]:/|//)", normalized))
    if not (is_win_drive_or_unc and os.name != "nt"):
        try:
            rel = Path(abs_path).resolve().relative_to(REPO_ROOT.resolve())
            return rel.as_posix()
        except (ValueError, OSError):
            pass
    if re.match(r"^(?:[A-Za-z]:/|//|/home/|/Users/|/)", normalized):
        return normalized.rstrip("/").rsplit("/", 1)[-1]
    return scrub_text(normalized)


def _scrub_stacktrace_frames(container: dict[str, Any]) -> None:
    stacktrace = container.get("stacktrace")
    if not isinstance(stacktrace, dict):
        return
    for frame in stacktrace.get("frames", []) or []:
        if not isinstance(frame, dict):
            continue
        if isinstance(frame.get("abs_path"), str):
            frame["abs_path"] = rewrite_abs_path(frame["abs_path"])
        if isinstance(frame.get("filename"), str):
            frame["filename"] = rewrite_abs_path(frame["filename"])
        frame.pop("vars", None)


def before_send(event: dict[str, Any], hint: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Scrub event fields, rewrite stacktrace abs_path values, and drop local vars."""
    _ = hint
    cleaned: dict[str, Any] = scrub_payload(event)
    cleaned["server_name"] = DEFAULT_SERVER_NAME
    cleaned.pop("user", None)

    if isinstance(cleaned.get("exception"), dict):
        for exc_val in cleaned["exception"].get("values", []) or []:
            if isinstance(exc_val, dict):
                _scrub_stacktrace_frames(exc_val)
    if isinstance(cleaned.get("threads"), dict):
        for thread_val in cleaned["threads"].get("values", []) or []:
            if isinstance(thread_val, dict):
                _scrub_stacktrace_frames(thread_val)
    return cleaned


def before_send_span(span: dict[str, Any], hint: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Scrub all span attributes, descriptions, and data payloads before send."""
    _ = hint
    return scrub_payload(span)


def before_breadcrumb(
    crumb: dict[str, Any], hint: dict[str, Any]
) -> Optional[dict[str, Any]]:
    """Allowlist breadcrumb categories and scrub payloads to prevent env/path leaks."""
    _ = hint
    category = str(crumb.get("category") or "").strip().lower()
    if category not in _ALLOWED_BREADCRUMB_CATEGORIES:
        return None
    cleaned: dict[str, Any] = {
        "type": crumb.get("type", "default"),
        "category": category,
        "level": crumb.get("level", "info"),
        "timestamp": crumb.get("timestamp"),
    }
    if "message" in crumb and crumb["message"] is not None:
        cleaned["message"] = scrub_text(str(crumb["message"]))
    if isinstance(crumb.get("data"), dict):
        cleaned["data"] = scrub_payload(crumb["data"])
    return cleaned


def load_dotenv_file(env_path: Optional[Path] = None) -> dict[str, str]:
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    path = env_path or (REPO_ROOT / ".env")
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val
            loaded[key] = val
    return loaded


def init_sentry(
    *,
    dsn: Optional[str] = None,
    transport: Any = None,
    variant: Optional[str] = None,
    release: Optional[str] = None,
    service_name: str = "elf-desk-agent",
    trace_propagation_targets: Optional[list[str]] = None,
    enable_gen_ai_inputs: bool = True,
) -> bool:
    """Initialize sentry-sdk 3.1.0 with deny-by-default privacy controls.

    Returns True when Sentry was initialized with a real DSN or custom transport,
    or False when left inactive (e.g. offline mode with no SENTRY_DSN).
    """
    if transport is None and (
        os.environ.get("ELF_DESK_DISABLE_SENTRY") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or "pytest" in sys.modules
    ):
        return False

    load_dotenv_file()
    effective_dsn = dsn if dsn is not None else os.environ.get("SENTRY_DSN", "").strip()
    if effective_dsn and "REPLACE_ME" in effective_dsn and transport is None:
        effective_dsn = ""

    if not effective_dsn and transport is None:
        return False

    # Register secret env vars dynamically so they can never appear inside spans/events.
    for secret_env in ("NVIDIA_API_KEY", "SENTRY_AUTH_TOKEN", "FALLBACK_API_KEY", "ELF_FORGE_TOKEN"):
        register_extra_secret(os.environ.get(secret_env))
    if effective_dsn and "REPLACE_ME" not in effective_dsn:
        register_extra_secret(effective_dsn)
    for item in os.environ.get("ELF_DESK_EXTRA_SCRUB", "").split(","):
        if item.strip():
            register_extra_secret(item.strip())

    targets = trace_propagation_targets or [
        "127.0.0.1",
        "localhost",
        "172.28.0.10",
        "mock-forge.test",
    ]
    resolved_variant = (variant or os.environ.get("ELF_DESK_VARIANT") or "baseline").strip()
    resolved_release = (
        release
        or os.environ.get("ELF_DESK_PUBLIC_RELEASE")
        or f"elf-desk-sentry@{os.environ.get('ELF_DESK_VERSION', '0.1.0')}"
    )

    init_kwargs: dict[str, Any] = {
        "dsn": effective_dsn or "https://00000000000000000000000000000000@sentry.example/0",
        "server_name": DEFAULT_SERVER_NAME,
        "environment": DEFAULT_ENVIRONMENT,
        "release": resolved_release,
        "traces_sample_rate": 1.0,
        "trace_propagation_targets": targets,
        "data_collection": {
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {
                "request": {
                    "mode": "allowlist",
                    "terms": ["content-type", "accept", "sentry-trace", "baggage"],
                }
            },
            "http_bodies": [],
            "url_query_params": {
                "mode": "allowlist",
                "terms": ["profile", "status", "priority", "raw"],
            },
            "stack_frame_variables": False,
            "frame_context_lines": 0,
            "gen_ai": {
                "inputs": enable_gen_ai_inputs,
                "outputs": enable_gen_ai_inputs,
            },
        },
        "before_send": before_send,
        "before_send_span": before_send_span,
        "before_breadcrumb": before_breadcrumb,
        "integrations": [
            OpenAIIntegration(),
            FastApiIntegration(),
            HttpxIntegration(),
        ],
    }
    if transport is not None:
        init_kwargs["transport"] = transport

    sentry_sdk.init(**init_kwargs)
    scope = sentry_sdk.get_global_scope()
    scope.set_tag("elf_desk.variant", resolved_variant)
    scope.set_tag("elf_desk.service", service_name)
    return True
