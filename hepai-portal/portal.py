"""Portal billing client for HepAI ``invoke_records``.

Searches the whole ±1 day window, one page at a time, accepting ONLY an exact
``remarks.request_id`` match (plus ``remarks.trace_id`` when known). Ordering and
temporal proximity are never used as identity.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

WEBSITE_ORIGIN = "https://ai.ihep.ac.cn"
BILLING_BASE_URL = f"{WEBSITE_ORIGIN}/apiv2"
INVOICE_CACHE_TTL_S = 30 * 24 * 3600
DEFAULT_MAX_PAGES = 2


class PortalHttpError(RuntimeError):
    def __init__(self, endpoint: str, status: int) -> None:
        super().__init__(f"HepAI Portal {endpoint} failed with HTTP {status}")
        self.endpoint = endpoint
        self.status = status


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(payload: Any, endpoint: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise RuntimeError(f"HepAI Portal {endpoint} returned an invalid object")
    items = payload.get("items")
    if not isinstance(items, list):
        raise RuntimeError(f"HepAI Portal {endpoint} returned no items array")
    return [item for item in items if isinstance(item, dict)]


def _finite(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and value == value else 0.0


def portal_json(access_token: str, endpoint: str, *, body: Mapping[str, Any] | None = None,
                timeout: float = 30.0) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Cookie": f"token={access_token}",
        "Accept": "application/json",
        "Origin": WEBSITE_ORIGIN,
        "Referer": f"{WEBSITE_ORIGIN}/",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{BILLING_BASE_URL}{endpoint}", data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise PortalHttpError(endpoint, exc.code) from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"HepAI Portal {endpoint} returned invalid JSON") from exc


def portal_date(moment: datetime | date) -> str:
    """Production validates billing dates as date-only strings, max length 10."""
    if isinstance(moment, datetime):
        return moment.date().isoformat()
    return moment.isoformat()


# ── Invoice cache (billing-cache.ts) ──────────────────────────────────────
def cache_path() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "cache" / "hepai-invoices.json"


def _read_cache() -> dict[str, Any]:
    try:
        with open(cache_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def cached_invoice(request_id: str, trace_id: str | None = None) -> dict[str, Any] | None:
    entries = _object(_read_cache().get("by_request_id"))
    entry = entries.get(request_id)
    if not isinstance(entry, dict):
        return None
    if trace_id and entry.get("trace_id") and entry["trace_id"] != trace_id:
        return None
    saved = entry.get("saved_at")
    if not isinstance(saved, (int, float)) or time.time() - saved > INVOICE_CACHE_TTL_S:
        return None
    record = entry.get("record")
    if not isinstance(record, dict):
        return None
    # Rebuild the shape settlement expects (``remarks`` is trimmed in the cache).
    record = dict(record)
    record["remarks"] = {"request_id": request_id, "trace_id": entry.get("trace_id")}
    return record


def cache_invoices(records: list[dict[str, Any]]) -> None:
    """Persist only identity + money fields; never raw remarks or prompts."""
    path = cache_path()
    data = _read_cache()
    entries = _object(data.get("by_request_id"))
    now = time.time()
    entries = {
        key: value for key, value in entries.items()
        if isinstance(value, dict) and isinstance(value.get("saved_at"), (int, float))
        and now - value["saved_at"] <= INVOICE_CACHE_TTL_S
    }
    for record in records:
        remarks = _object(record.get("remarks"))
        request_id = remarks.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            continue
        # Cache a settlement-ready copy: money + token detail, never remarks beyond the
        # two ids, never api_key / username / prompt text.
        keep = ("invoke_id", "request_time", "payable_amount", "original_price",
                "discount_amount", "total_discount_rate", "standard_invoke_record",
                "cost_breakdown", "billing_basis", "request_model", "status")
        entries[request_id] = {
            "trace_id": remarks.get("trace_id"),
            "invoke_id": record.get("invoke_id"),
            "request_time": record.get("request_time"),
            "saved_at": now,
            "payable_amount": record.get("payable_amount"),
            "original_price": record.get("original_price"),
            "discount_amount": record.get("discount_amount"),
            "record": {key: record.get(key) for key in keep if key in record},
        }
    data["by_request_id"] = entries
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - cache is an optimisation
        pass


# ── Exact-ID search (findPortalInvocation) ───────────────────────────────
def _match_invocation(item: dict[str, Any], request_id: str, trace_id: str | None) -> bool:
    remarks = _object(item.get("remarks"))
    if remarks.get("request_id") != request_id:
        return False
    if trace_id and remarks.get("trace_id") != trace_id:
        return False
    return True


def _window_for(moment: datetime) -> tuple[str, str]:
    return portal_date(moment - timedelta(days=1)), portal_date(moment + timedelta(days=1))


def find_invocations(
    access_token: str,
    lookups: list[Mapping[str, Any]],
    *,
    page_size: int = 100,
    max_pages: int | None = DEFAULT_MAX_PAGES,
    use_cache: bool = True,
    timeout: float = 30.0,
) -> dict[str, dict[str, Any] | None]:
    """Batch exact-ID search: one page scan serves every lookup sharing a date window."""
    if not (1 <= page_size <= 100):
        raise ValueError("Invalid HepAI billing page size")
    if max_pages is not None and max_pages < 1:
        raise ValueError("Invalid HepAI billing page limit")

    results: dict[str, dict[str, Any] | None] = {}
    groups: dict[tuple[str, str], dict[str, Mapping[str, Any]]] = {}
    for lookup in lookups:
        request_id = str(lookup.get("request_id") or "")
        if not request_id:
            continue
        trace_id = lookup.get("trace_id")
        if use_cache:
            cached = cached_invoice(request_id, trace_id)
            if cached:
                results[request_id] = cached
                continue
        moment = lookup.get("requested_at") or datetime.now()
        if isinstance(moment, (int, float)):
            moment = datetime.fromtimestamp(moment)
        if not isinstance(moment, datetime):
            moment = datetime.now()
        groups.setdefault(_window_for(moment), {})[request_id] = lookup

    for (start, end), wanted in groups.items():
        found: set[str] = set()
        seen: list[dict[str, Any]] = []
        page = 1
        while max_pages is None or page <= max_pages:
            payload = portal_json(
                access_token,
                "/portal/billing/invoke_records",
                body={"page": page, "page_size": page_size, "start_date": start, "end_date": end},
                timeout=timeout,
            )
            items = _items(payload, "invoke records")
            seen.extend(items)
            for item in items:
                remarks = _object(item.get("remarks"))
                request_id = remarks.get("request_id")
                if not isinstance(request_id, str):
                    continue
                lookup = wanted.get(request_id)
                if lookup is not None and _match_invocation(item, request_id, lookup.get("trace_id")):
                    results[request_id] = item
                    found.add(request_id)
            if len(found) == len(wanted):
                break
            total = _finite(_object(payload).get("total"))
            total_pages = max(1, int((total + page_size - 1) // page_size))
            if len(items) < page_size or page >= total_pages:
                break
            page += 1
        if use_cache and seen:
            cache_invoices(seen)
        for request_id in wanted:
            results.setdefault(request_id, None)
    return results


def find_invocation(
    access_token: str,
    request_id: str,
    *,
    trace_id: str | None = None,
    requested_at: datetime | None = None,
    page_size: int = 100,
    max_pages: int | None = DEFAULT_MAX_PAGES,
    use_cache: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any] | None:
    if not request_id:
        raise ValueError("request_id is required")
    results = find_invocations(
        access_token,
        [{"request_id": request_id, "trace_id": trace_id, "requested_at": requested_at}],
        page_size=page_size,
        max_pages=max_pages,
        use_cache=use_cache,
        timeout=timeout,
    )
    return results.get(request_id)
