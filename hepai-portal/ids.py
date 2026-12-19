"""Request-id capture for HepAI responses (file-backed, cross-plugin).

HepAI puts the billing keys on the HTTP response: ``x-request-id`` (matched by
``remarks.request_id`` in ``invoke_records``) and ``x-trace-id``. Hermes' provider
hooks do not see response headers, so the provider profile's ``create_client``
records them here; the portal plugin's ``post_api_request`` hook consumes them in
order per model. A JSON-lines file (not process memory) so CLI / gateway /
desktop processes all see the same queue.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

_MAX_PENDING = 64


def _queue_path() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "cache" / "hepai-billing" / "ids.jsonl"


def _headers_of(response: Any) -> Any:
    for attr in ("response", "_response", "http_response"):
        candidate = getattr(response, attr, None)
        if candidate is not None and hasattr(candidate, "headers"):
            return candidate.headers
    if hasattr(response, "headers"):
        return response.headers
    return None


def capture(model: str | None, response: Any, *, response_id: str | None = None) -> dict[str, Any] | None:
    """Record the billing ids of one API response; never raises."""
    try:
        headers = _headers_of(response)
        if headers is None:
            return None
        request_id = headers.get("x-request-id") or headers.get("X-Request-Id")
        if not request_id:
            return None
        entry = {
            "model": model or "",
            "request_id": str(request_id),
            "trace_id": headers.get("x-trace-id") or headers.get("X-Trace-Id"),
            "response_id": response_id or getattr(response, "id", None),
            "captured_at": time.time(),
        }
        path = _queue_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry
    except Exception:  # noqa: BLE001 - diagnostics must never break a turn
        return None


def _read_all() -> list[dict[str, Any]]:
    try:
        lines = _queue_path().read_text(encoding="utf-8").splitlines()
    except Exception:  # noqa: BLE001
        return []
    entries = []
    for line in lines:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("request_id"):
            entries.append(data)
    return entries[-_MAX_PENDING:]


def _write_all(entries: list[dict[str, Any]]) -> None:
    path = _queue_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def take(model: str | None) -> dict[str, Any] | None:
    """Consume the oldest entry for *model* (else the oldest overall)."""
    entries = _read_all()
    if not entries:
        return None
    picked: dict[str, Any] | None = None
    for index, entry in enumerate(entries):
        if not model or entry.get("model") == model:
            picked = entries.pop(index)
            break
    if picked is None:
        picked = entries.pop(0)
    _write_all(entries)
    return picked


def pending_count() -> int:
    return len(_read_all())
