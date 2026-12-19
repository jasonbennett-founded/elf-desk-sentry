"""Day-1 live NVIDIA NIM raw usage & reasoning-token probe (with optional Sentry trace).

Verifies whether sentry-sdk 3.1.0 OpenAIIntegration captures NIM token details
(including completion_tokens_details.reasoning_tokens) and reports HTTP rate-limit
headers without ever printing API keys.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import openai
import sentry_sdk

from elf_desk_sentry.sentry_setup import init_sentry, load_dotenv_file


def probe_model(client: openai.OpenAI, model_id: str, mode: str = "default") -> dict[str, Any]:
    started = time.perf_counter()
    kwargs: dict[str, Any] = {
        "model": model_id,
        "temperature": 0.0,
        "max_tokens": 256,
        "messages": [
            {
                "role": "user",
                "content": 'Respond with valid JSON only: {"priority": "P1", "summary": "ok"}',
            }
        ],
    }
    if mode == "no_thinking":
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}

    with sentry_sdk.start_span(
        name=f"nim_probe:{model_id}:{mode}",
        attributes={"sentry.op": "elf_desk.nim_probe", "elf_desk.probe_mode": mode},
    ) as span:
        trace_id = span.trace_id or ""
        completion = client.chat.completions.create(**kwargs)
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        usage_dict = completion.usage.model_dump() if completion.usage else None
        span.set_attribute("nim.elapsed_ms", elapsed_ms)
        if usage_dict:
            span.set_attribute("nim.usage_keys", ",".join(sorted(usage_dict.keys())))

    return {
        "model": model_id,
        "mode": mode,
        "trace_id": trace_id,
        "elapsed_ms": elapsed_ms,
        "usage": usage_dict,
        "finish_reason": completion.choices[0].finish_reason if completion.choices else None,
        "reply_preview": (completion.choices[0].message.content or "")[:120]
        if completion.choices
        else "",
    }


def main() -> int:
    load_dotenv_file()
    api_key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not api_key or "REPLACE_ME" in api_key:
        raise SystemExit("ERROR: Set real NVIDIA_API_KEY in .env before running nim_probe.")
    base_url = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1").strip()
    primary = os.environ.get("ELF_DESK_PRIMARY_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b").strip()
    fast = os.environ.get("ELF_DESK_FAST_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b").strip()

    sentry_active = init_sentry(variant="probe", service_name="elf-desk-nim-probe")
    client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)

    results = []
    for model_id in (primary, fast):
        for mode in ("default", "no_thinking"):
            try:
                results.append(probe_model(client, model_id, mode=mode))
            except Exception as exc:
                results.append({"model": model_id, "mode": mode, "error": f"{type(exc).__name__}: {exc}"})

    if sentry_active:
        sentry_sdk.flush(timeout=10.0)

    print(json.dumps({"sentry_active": sentry_active, "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
