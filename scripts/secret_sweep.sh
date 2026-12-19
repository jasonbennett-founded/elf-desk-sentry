#!/usr/bin/env bash
# Secret-clean and identifier sweep for Elf Desk.
#
# Runs:
#   1. Full-history gitleaks detection (when gitleaks is installed).
#   2. Portable Python 3 regex sweep banning private LAN IPs, personal emails,
#      non-sandbox user home paths, real API/PAT token prefixes, private keys,
#      and optional operator-supplied internal denylist patterns.
#
# Usage:
#   ./scripts/secret_sweep.sh [--require-gitleaks] [--deny-file /path/to/patterns.txt] [--include-history]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

REQUIRE_GITLEAKS=0
INCLUDE_HISTORY=0
DENY_FILE="${SECRET_SWEEP_DENY_FILE:-}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --require-gitleaks)
            REQUIRE_GITLEAKS=1
            shift
            ;;
        --include-history)
            INCLUDE_HISTORY=1
            shift
            ;;
        --deny-file)
            if [ "$#" -lt 2 ]; then
                echo "ERROR: --deny-file requires a file path." >&2
                exit 2
            fi
            DENY_FILE="$2"
            shift 2
            ;;
        -h|--help)
            echo "Usage: $0 [--require-gitleaks] [--deny-file PATH] [--include-history]"
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

echo "==> [1/2] Gitleaks secret scan..."
if command -v gitleaks >/dev/null 2>&1; then
    if [ -d "${REPO_ROOT}/.git" ]; then
        gitleaks detect --source "${REPO_ROOT}" --log-opts="--all" --redact --no-banner
    else
        gitleaks detect --source "${REPO_ROOT}" --no-git --redact --no-banner
    fi
    echo "    gitleaks: CLEAN"
else
    if [ "${REQUIRE_GITLEAKS}" -eq 1 ]; then
        echo "ERROR: gitleaks is required (--require-gitleaks) but not found on PATH." >&2
        exit 127
    fi
    echo "    WARN: gitleaks not installed on PATH; skipping gitleaks step (pass --require-gitleaks to enforce)."
fi

echo "==> [2/2] Regex sweep for private IPs, user paths, emails, and credentials..."
PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    PYTHON_BIN="python"
fi

"${PYTHON_BIN}" - "${REPO_ROOT}" "${DENY_FILE}" "${INCLUDE_HISTORY}" <<'PY'
import os
import re
import subprocess
import sys
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
deny_file = sys.argv[2].strip()
include_history = sys.argv[3] == "1"

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    "blueprint",
}

BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".mp4",
    ".webm",
    ".mp3",
    ".wav",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".pyc",
    ".so",
    ".exe",
}

ALLOWED_EMAIL_DOMAINS = (
    ".example",
    "example.com",
    "example.org",
    "example.net",
    "elf-desk.local",
    "localhost",
    "users.noreply.github.com",
)

ALLOWED_HOME_PREFIXES = (
    "/home/sandbox",
    "/home/elf",
    "/home/runner",
)

PLACEHOLDER_MARKERS = (
    "REPLACE_ME",
    "demo-only",
    "DEMO_ONLY",
    "placeholder",
    "PLACEHOLDER",
    "your-key-here",
)

# Regexes use character classes so this public script contains zero literal
# token prefixes or private LAN prefixes.
RULES = [
    ("private-lan-192", re.compile(r"\b192[.]168[.][0-9]{1,3}[.][0-9]{1,3}\b")),
    ("private-lan-10", re.compile(r"\b10[.][0-9]{1,3}[.][0-9]{1,3}[.][0-9]{1,3}\b")),
    ("user-home-path", re.compile(r"(/(?:home|Users)/[A-Za-z0-9._-]+)")),
    ("email-address", re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")),
    ("github-classic-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b")),
    ("github-pat-token", re.compile(r"\bgithub[_]pat_[A-Za-z0-9_]{12,}\b")),
    ("api-key-sk", re.compile(r"\bsk[-](?:proj-|ant-)?[A-Za-z0-9_-]{16,}\b")),
    ("api-key-xai", re.compile(r"\bxai[-][A-Za-z0-9_-]{16,}\b")),
    ("api-key-google", re.compile(r"\bAI[z]a[0-9A-Za-z_-]{20,}\b")),
    ("api-key-nvidia", re.compile(r"\bnv[a]pi-[A-Za-z0-9_-]{16,}\b")),
    ("sentry-dsn", re.compile(r"https://[0-9a-f]{32}@o\d+\.ingest(?:\.[a-z]{2})?\.sentry\.io/\d+")),
    ("sentry-auth-token", re.compile(r"\bsntry[suh]_[A-Za-z0-9_+/=-]{20,}")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

if deny_file:
    deny_path = Path(deny_file)
    if not deny_path.is_file():
        print(f"ERROR: --deny-file not found: {deny_path}", file=sys.stderr)
        sys.exit(2)
    for idx, raw_line in enumerate(deny_path.read_text(encoding="utf-8").splitlines(), start=1):
        pattern = raw_line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        RULES.append((f"extra-deny:{idx}", re.compile(pattern, re.IGNORECASE)))


def is_allowed_match(rule_name: str, match: re.Match[str], line: str) -> bool:
    if any(marker in line for marker in PLACEHOLDER_MARKERS) and rule_name.startswith("api-key-"):
        return True
    if rule_name == "email-address":
        domain = match.group(1).lower()
        return any(domain == d or domain.endswith(d) for d in ALLOWED_EMAIL_DOMAINS)
    if rule_name == "user-home-path":
        path_val = match.group(1)
        return any(path_val == allowed or path_val.startswith(allowed + "/") for allowed in ALLOWED_HOME_PREFIXES)
    return False


findings: list[str] = []


def scan_text(label: str, text: str) -> None:
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule_name, regex in RULES:
            for m in regex.finditer(line):
                if is_allowed_match(rule_name, m, line):
                    continue
                snippet = m.group(0)
                if len(snippet) > 8 and rule_name.startswith(("github-", "api-key-", "private-key-", "sentry-")):
                    snippet = snippet[:4] + "...<redacted>"
                findings.append(f"{label}:{lineno}: [{rule_name}] {snippet}")


for root, dirs, files in os.walk(repo_root):
    dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
    for filename in files:
        file_path = Path(root) / filename
        if file_path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        rel = file_path.relative_to(repo_root).as_posix()
        try:
            content = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        scan_text(rel, content)

if include_history and (repo_root / ".git").exists():
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", "--all", "-p", "--no-color", "--", ".", ":(exclude)blueprint"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout:
        scan_text("<git-history>", proc.stdout)

if findings:
    print(f"FAIL: Found {len(findings)} forbidden secret/identifier hit(s):", file=sys.stderr)
    for item in findings[:50]:
        print(f"  - {item}", file=sys.stderr)
    if len(findings) > 50:
        print(f"  ... and {len(findings) - 50} more.", file=sys.stderr)
    sys.exit(1)

print("PASS: Secret and identifier sweep clean (0 findings).")
PY
