"""Billing normalization for HepAI invoice records.

HepAI bills in CNY and returns ``payable_amount`` as the authoritative amount;
token groups (``prompt`` / ``completion`` / ``input_cache_read`` /
``input_cache_write`` / ``internal_reasoning``) are priced at the record's own
``total_discount_rate``. Records without a ``payable_amount`` are refused.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

HEPAI_CNY_TO_USD = 1.0 / 7.0


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _finite(value: Any, field: str) -> float:
    if not isinstance(value, (int, float)) or value != value:
        raise ValueError(f"HepAI billing record has no finite {field}")
    return float(value)


def _token_count(*values: Any) -> int | None:
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _component_amount(breakdown: Mapping[str, Any], names: list[str]) -> int:
    total = 0
    for name in names:
        item = breakdown.get(name)
        if isinstance(item, dict) and "amount" in item:
            value = item.get("amount")
            if isinstance(value, (int, float)) and value == value and value >= 0:
                total += int(value)
    return total


def _component_cost(breakdown: Mapping[str, Any], names: list[str]) -> float:
    total = 0.0
    for name in names:
        item = breakdown.get(name)
        if isinstance(item, dict) and "cost" in item:
            value = item.get("cost")
            if isinstance(value, (int, float)) and value == value:
                total += float(value)
    return total


def converted_breakdown(breakdown: Mapping[str, Any]) -> dict[str, Any]:
    """CNY component costs → USD; token ``amount`` values are left untouched."""
    out: dict[str, Any] = {}
    for name, value in breakdown.items():
        if not isinstance(value, dict):
            out[name] = value
            continue
        component = dict(value)
        cost = component.get("cost")
        if isinstance(cost, (int, float)) and cost == cost:
            component["cost"] = float(cost) * HEPAI_CNY_TO_USD
        out[name] = component
    return out


def estimate_components(usage: Mapping[str, Any], pricing: Mapping[str, Any]) -> dict[str, float]:
    """USD cost components from a hook usage summary and provider rates (USD / 1M tokens)."""
    def tokens(*keys: str) -> int:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return 0

    def rate(key: str) -> float:
        value = pricing.get(key)
        if isinstance(value, (int, float)) and value == value and value >= 0:
            return float(value)
        return 0.0

    input_tokens = tokens("input_tokens", "input", "prompt_tokens")
    output_tokens = tokens("output_tokens", "output", "completion_tokens")
    cache_read_tokens = tokens("cache_read_tokens", "cache_read")
    cache_write_tokens = tokens("cache_write_tokens", "cache_write")
    input_rate = rate("input")
    cache_read_rate = rate("cache_read")
    if cache_read_rate == 0 and input_rate > 0:
        cache_read_rate = input_rate * 0.02
    million = 1_000_000.0
    parts = {
        "input": input_tokens * input_rate / million,
        "output": output_tokens * rate("output") / million,
        "cache_read": cache_read_tokens * cache_read_rate / million,
        "cache_write": cache_write_tokens * rate("cache_write") / million,
    }
    parts["total"] = sum(parts.values())
    return parts


def _scaled_estimated(estimated: Mapping[str, Any], total_usd: float) -> dict[str, float]:
    """Scale estimated component amounts so their sum equals the authoritative total."""
    keys = ("input", "output", "cache_read", "cache_write")
    parts: dict[str, float] = {}
    for key in keys:
        value = estimated.get(key)
        parts[key] = float(value) if isinstance(value, (int, float)) and value == value and value >= 0 else 0.0
    subtotal = sum(parts.values())
    if subtotal > 0 and total_usd > 0:
        scale = total_usd / subtotal
        parts = {key: value * scale for key, value in parts.items()}
    return parts


def settle_record(record: Mapping[str, Any], *, estimated_cost: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Normalize one ``invoke_records`` row into Hermes usage + USD costs + sidecar billing.

    Raises ``ValueError`` when ``payable_amount`` is missing — an estimate must
    never be written back as an authoritative bill.
    """
    payable = _finite(record.get("payable_amount"), "payable_amount")
    original = (
        float(record["original_price"])
        if isinstance(record.get("original_price"), (int, float))
        else payable + (float(record["discount_amount"]) if isinstance(record.get("discount_amount"), (int, float)) else 0.0)
    )
    discount_amount = (
        float(record["discount_amount"])
        if isinstance(record.get("discount_amount"), (int, float))
        else max(0.0, original - payable)
    )
    standard = record.get("standard_invoke_record") if isinstance(record.get("standard_invoke_record"), dict) else None
    basis = _object(record.get("billing_basis"))
    basis_usage = _object(basis.get("usage"))
    usage_std = _object(basis_usage.get("std_amounts"))
    standard_std = _object((standard or {}).get("std_amounts"))
    live_breakdown = basis.get("cost_breakdown")
    breakdown = live_breakdown if isinstance(live_breakdown, dict) else record.get("cost_breakdown")
    breakdown = _object(breakdown)

    estimated = _object(estimated_cost)
    # ``estimated_cost`` carries USD component amounts (not token counts); the UI
    # estimate is only used when the invoice omits its own cost breakdown.

    if standard or basis:
        input_tokens = _token_count(
            (standard or {}).get("input_tokens"), standard_std.get("prompt"),
            usage_std.get("prompt"), _component_amount(breakdown, ["prompt", "input"]),
        ) or 0
        completion = _token_count(
            (standard or {}).get("output_tokens"), basis_usage.get("output_tokens"),
            standard_std.get("completion"), usage_std.get("completion"),
            _component_amount(breakdown, ["completion", "output"]),
        ) or 0
        cache_read = _token_count(
            (standard or {}).get("cache_read_tokens"), standard_std.get("input_cache_read"),
            usage_std.get("input_cache_read"), basis_usage.get("cache_read_input_tokens"),
            _component_amount(breakdown, ["input_cache_read", "cache_read", "cacheRead"]),
        ) or 0
        cache_write = _token_count(
            (standard or {}).get("cache_write_tokens"), standard_std.get("input_cache_write"),
            usage_std.get("input_cache_write"), basis_usage.get("cache_creation_input_tokens"),
            _component_amount(breakdown, ["input_cache_write", "cache_write", "cacheWrite"]),
        ) or 0
        output_details = _object(basis_usage.get("output_tokens_details"))
        reasoning = _token_count(
            (standard or {}).get("reasoning_tokens"), output_details.get("reasoning_tokens"),
            output_details.get("thinking_tokens"), standard_std.get("internal_reasoning"),
            usage_std.get("internal_reasoning"), _component_amount(breakdown, ["internal_reasoning"]),
        ) or 0
        # HepAI's invoice prices ``completion`` only; ``internal_reasoning`` is a
        # SUBSET marker (53 of 110 on a measured call), not an extra bucket.
        output = completion
        rate = basis.get("total_discount_rate")
        if not isinstance(rate, (int, float)) or rate != rate:
            rate = record.get("total_discount_rate")
        if not isinstance(rate, (int, float)) or rate != rate:
            # Observed HepAI records leave total_discount_rate null; the discount is
            # payable/original (a consistent 0.30 on the IHEP account).
            rate = (payable / original) if original > 0 else None
        rate_value = float(rate) if isinstance(rate, (int, float)) and rate == rate else None

        def usd(cny: float, _rate: float | None = rate_value) -> float:
            return cny * (_rate if _rate is not None else 1.0) * HEPAI_CNY_TO_USD

        has_breakdown = bool(breakdown)
        total_usd = payable * HEPAI_CNY_TO_USD
        if has_breakdown:
            components = {
                "input": usd(_component_cost(breakdown, ["prompt", "input"])),
                "output": usd(_component_cost(breakdown, ["completion", "output", "internal_reasoning"])),
                "cache_read": usd(_component_cost(breakdown, ["input_cache_read", "cache_read", "cacheRead"])),
                "cache_write": usd(_component_cost(breakdown, ["input_cache_write", "cache_write", "cacheWrite"])),
            }
        else:
            components = _scaled_estimated(estimated, total_usd)
        cost = {**components, "total": total_usd}
        billing = {
            "currency": "USD", "source_currency": "CNY", "exchange_rate": HEPAI_CNY_TO_USD,
            "total_discount_rate": rate_value,
            "cost_breakdown": converted_breakdown(breakdown),
            "standard_invoke_record": {
                "input_tokens": input_tokens, "output_tokens": completion,
                "cache_read_tokens": cache_read, "cache_write_tokens": cache_write,
                "reasoning_tokens": reasoning,
            },
            "original_price": original * HEPAI_CNY_TO_USD,
            "discount_amount": discount_amount * HEPAI_CNY_TO_USD,
            "payable_amount": payable * HEPAI_CNY_TO_USD,
        }
        return {
            "usage": {"input": input_tokens, "output": output, "cache_read": cache_read,
                      "cache_write": cache_write, "reasoning": reasoning,
                      "total": input_tokens + output + cache_read + cache_write},
            "cost": cost,
            "billing": billing,
        }

    if not breakdown:
        raise ValueError("HepAI billing record has neither cost_breakdown nor standard_invoke_record")
    rate = record.get("total_discount_rate")
    if not isinstance(rate, (int, float)) or rate != rate:
        rate = (payable / original) if original > 0 else 1.0
    rate = float(rate)

    def legacy_usd(cny: float) -> float:
        return cny * rate * HEPAI_CNY_TO_USD

    input_tokens = _component_amount(breakdown, ["prompt", "input"])
    generated = _component_amount(breakdown, ["completion", "output"])
    reasoning = _component_amount(breakdown, ["internal_reasoning"])
    output = generated  # reasoning is a subset marker, see above
    cache_read = _component_amount(breakdown, ["input_cache_read", "cache_read", "cacheRead"])
    cache_write = _component_amount(breakdown, ["input_cache_write", "cache_write", "cacheWrite"])
    return {
        "usage": {"input": input_tokens, "output": output, "cache_read": cache_read,
                  "cache_write": cache_write, "reasoning": reasoning,
                  "total": input_tokens + output + cache_read + cache_write},
        "cost": {
            "input": legacy_usd(_component_cost(breakdown, ["prompt", "input"])),
            "output": legacy_usd(_component_cost(breakdown, ["completion", "output", "internal_reasoning"])),
            "cache_read": legacy_usd(_component_cost(breakdown, ["input_cache_read", "cache_read", "cacheRead"])),
            "cache_write": legacy_usd(_component_cost(breakdown, ["input_cache_write", "cache_write", "cacheWrite"])),
            "total": payable * HEPAI_CNY_TO_USD,
        },
        "billing": {
            "currency": "USD", "source_currency": "CNY", "exchange_rate": HEPAI_CNY_TO_USD,
            "total_discount_rate": rate,
            "cost_breakdown": converted_breakdown(breakdown),
            "original_price": original * HEPAI_CNY_TO_USD,
            "discount_amount": discount_amount * HEPAI_CNY_TO_USD,
            "payable_amount": payable * HEPAI_CNY_TO_USD,
        },
    }


# ── Hermes persistence ────────────────────────────────────────────────────
def billing_dir() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "cache" / "hepai-billing"


def sidecar_path(session_id: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in session_id)[-120:]
    return billing_dir() / f"{safe}.json"


def write_sidecar(session_id: str, entry: dict[str, Any]) -> None:
    path = sidecar_path(session_id)
    try:
        data: dict[str, Any] = {"session_id": session_id, "records": {}}
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("records", {})[entry["request_id"]] = entry
        data["updated_at"] = time.time()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - sidecar is bookkeeping, never fatal
        pass


def pending_for_session(session_id: str) -> int:
    """Unsettled calls still queued for *session_id* (invoice not out yet)."""
    try:
        home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
        data = json.loads((Path(home) / "cache" / "hepai-billing" / "pending.json").read_text(encoding="utf-8"))
        return sum(1 for entry in data if isinstance(entry, dict) and entry.get("session_id") == session_id)
    except Exception:  # noqa: BLE001
        return 0


def sidecar_total(session_id: str) -> float:
    """Sum of settled ``cost.total`` in the sidecar (authoritative, idempotent)."""
    try:
        data = json.loads(sidecar_path(session_id).read_text(encoding="utf-8"))
        records = data.get("records") or {}
        return float(sum(float((entry.get("cost") or {}).get("total") or 0.0)
                         for entry in records.values() if isinstance(entry, dict)))
    except Exception:  # noqa: BLE001
        return 0.0


def sidecar_by_model(session_id: str) -> dict[str, float]:
    """Settled total per model for a session (drives ``session_model_usage``)."""
    totals: dict[str, float] = {}
    try:
        data = json.loads(sidecar_path(session_id).read_text(encoding="utf-8"))
        for entry in (data.get("records") or {}).values():
            if not isinstance(entry, dict):
                continue
            model = str(entry.get("model") or "")
            total = float((entry.get("cost") or {}).get("total") or 0.0)
            if model and total:
                totals[model] = totals.get(model, 0.0) + total
    except Exception:  # noqa: BLE001
        pass
    return totals


def apply_actual_cost(session_id: str, cost_usd: float | None = None) -> bool:
    """Set ``sessions.actual_cost_usd`` to the sidecar's settled total.

    SET, not accumulate: a retry or a second settler must not double-count. When
    ``cost_usd`` is given (no sidecar), it is used verbatim.
    """
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    db = Path(home) / "state.db"
    if not db.exists() or not session_id:
        return False
    # A session's calls settle one invoice at a time. While some are still pending,
    # publish the already-settled subtotal (never zero it) so actual_cost keeps the
    # invoiced portion visible; the final pass below promotes it to ``actual``.
    if pending_for_session(session_id):
        total = sidecar_total(session_id) if cost_usd is None else float(cost_usd)
        if total <= 0:
            return False
        try:
            import sqlite3 as _sq

            conn = _sq.connect(str(db), timeout=10)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("UPDATE sessions SET actual_cost_usd = ?, cost_status = 'estimated' WHERE id = ?",
                             (total, session_id))
                for model, model_total in sidecar_by_model(session_id).items():
                    conn.execute(
                        "UPDATE session_model_usage SET actual_cost_usd = ?, cost_status = 'estimated'"
                        " WHERE session_id = ? AND model = ? AND (task IS NULL OR task = '')",
                        (model_total, session_id, model),
                    )
                conn.commit()
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        return False
    total = sidecar_total(session_id) if cost_usd is None else float(cost_usd)
    if total <= 0:
        return False
    try:
        import sqlite3

        conn = sqlite3.connect(str(db), timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                "UPDATE sessions SET actual_cost_usd = ?, cost_status = 'actual',"
                " cost_source = 'provider_cost_api' WHERE id = ?",
                (total, session_id),
            )
            # ``hermes insights`` reads the per-model table, not ``sessions``: write the
            # settled amount onto the main-loop row (task = '') so Actual shows up there too.
            for model, model_total in sidecar_by_model(session_id).items():
                conn.execute(
                    "UPDATE session_model_usage SET actual_cost_usd = ?, cost_status = 'actual',"
                    " cost_source = 'provider_cost_api'"
                    " WHERE session_id = ? AND model = ? AND (task IS NULL OR task = '')",
                    (model_total, session_id, model),
                )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False
