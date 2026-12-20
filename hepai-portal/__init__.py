"""HepAI portal: website SSO login + authoritative billing settlement.

Companion plugin to the ``hepai`` model-provider profile. It provides:

* ``/login hepai-website-sso`` — isolated Chromium, ``hai_refresh`` capture,
  ``POST /api/v1/auths/refresh``, JWT refresh 15 minutes before expiry;
* the exact-ID billing lookup over ``/apiv2/portal/billing/invoke_records``;
* settlement of each HepAI call: native ``payable_amount`` (CNY) is stored in the
  USD ledger as CNY / 7 so the fork's CNY display (USD × 7) is exact, with the
  per-group breakdown in a sidecar.

Entry points: ``hermes hepai-login|hepai-auth|hepai-settle|hepai-test`` and the
in-session ``/hepai-auth``, ``/hepai-settle``, ``/hepai-test``.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from datetime import datetime
from typing import Any

from . import billing, ids, portal, sso
from .billing import HEPAI_CNY_TO_USD

SETTLE_MAX_BACKOFF_S = 3600
WORKER_INTERVAL_S = 45
PENDING_TTL_S = 24 * 3600
_worker_started = threading.Event()
_worker_lock = threading.Lock()


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def _pending_path() -> Path:
    return _home() / "cache" / "hepai-billing" / "pending.json"


def _read_pending() -> list[dict[str, Any]]:
    try:
        data = json.loads(_pending_path().read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _write_pending(entries: list[dict[str, Any]]) -> None:
    path = _pending_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def _already_settled(session_id: str, request_id: str) -> bool:
    try:
        data = json.loads(billing.sidecar_path(session_id).read_text(encoding="utf-8"))
        return request_id in (data.get("records") or {})
    except Exception:  # noqa: BLE001
        return False


def _enqueue(entry: dict[str, Any]) -> None:
    entries = _read_pending()
    if any(item.get("request_id") == entry.get("request_id") for item in entries):
        return
    entries.append(entry)
    _write_pending(entries)


def _backoff_seconds(attempts: int) -> float:
    return min(WORKER_INTERVAL_S * (2 ** min(attempts, 6)), SETTLE_MAX_BACKOFF_S)


def _stale_path() -> Path:
    return _home() / "cache" / "hepai-billing" / "stale.json"


def _archive_stale(entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    path = _stale_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: list[dict[str, Any]] = []
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                existing = data
        now = time.time()
        for entry in entries:
            archived = dict(entry)
            archived["status"] = "stale"
            archived["stale_at"] = now
            existing.append(archived)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing[-1000:], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def _estimate_cost_parts(model: str, usage: Any) -> dict[str, Any]:
    """USD component estimate from hook usage + provider catalogue rates."""
    try:
        pricing = None
        try:
            from providers import get_provider_profile

            profile = get_provider_profile("hepai")
            if profile is not None:
                pricing = profile.get_model_pricing(model)
        except Exception:  # noqa: BLE001
            pricing = None
        if not isinstance(pricing, dict) or not isinstance(usage, dict):
            return {}
        parts = billing.estimate_components(usage, pricing)
        if parts.get("total", 0) > 0:
            parts["pricing_version"] = "hepai-catalog"
            return parts
    except Exception:  # noqa: BLE001
        pass
    return {}


def _estimate_from_record(model: str, record: dict[str, Any]) -> dict[str, Any]:
    """Fallback components for a pending call without a hook-time estimate."""
    standard = record.get("standard_invoke_record")
    if not isinstance(standard, dict):
        basis = record.get("billing_basis")
        basis = basis if isinstance(basis, dict) else {}
        usage_obj = basis.get("usage")
        standard = usage_obj if isinstance(usage_obj, dict) else {}
        std_amounts = standard.get("std_amounts")
        if isinstance(std_amounts, dict):
            standard = {
                "input_tokens": std_amounts.get("prompt"),
                "output_tokens": std_amounts.get("completion"),
                "cache_read_tokens": std_amounts.get("input_cache_read"),
                "cache_write_tokens": std_amounts.get("input_cache_write"),
            }
        else:
            standard = {}
    usage = {
        "input_tokens": standard.get("input_tokens") or 0,
        "output_tokens": standard.get("output_tokens") or 0,
        "cache_read_tokens": standard.get("cache_read_tokens") or 0,
        "cache_write_tokens": standard.get("cache_write_tokens") or 0,
    }
    return _estimate_cost_parts(model, usage)


def _has_components(estimated: Any) -> bool:
    if not isinstance(estimated, dict):
        return False
    return any(isinstance(estimated.get(key), (int, float)) and estimated.get(key) > 0
               for key in ("input", "output", "cache_read", "cache_write"))


def settle_pending(limit: int = 5, *, verbose: bool = False, force: bool = False,
                   max_pages: int | None = None) -> dict[str, int]:
    """Try to settle queued calls; exact request-id match only.

    A miss is never fatal: HepAI's invoice list lags, so the record stays queued with
    exponential backoff (``force`` ignores it, e.g. ``hermes hepai-settle``). The
    lookup is batched per date window and bounded to the newest pages, so one slow
    portal query serves every due entry instead of scanning the whole day per call.
    """
    entries = _read_pending()
    if not entries:
        return {"settled": 0, "pending": 0, "failed": 0}
    now = time.time()
    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for entry in entries:
        requested_at = float(entry.get("requested_at") or now)
        if now - requested_at > PENDING_TTL_S and entry.get("status") != "settled":
            stale.append(entry)
        else:
            active.append(entry)
    if stale:
        _archive_stale(stale)
        _write_pending(active)
    if not active:
        return {"settled": 0, "pending": 0, "failed": 0}

    token = sso.current_access_token()
    if not token:
        return {"settled": 0, "pending": len(active), "failed": 0}

    due: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for entry in active:
        if len(due) < limit and (force or float(entry.get("next_attempt_at") or 0) <= now):
            due.append(entry)
        else:
            deferred.append(entry)
    if not due:
        _write_pending(active)
        return {"settled": 0, "pending": len(active), "failed": 0}

    lookups = [{
        "request_id": str(entry.get("request_id") or ""),
        "trace_id": entry.get("trace_id"),
        "requested_at": (datetime.fromtimestamp(entry["requested_at"])
                         if entry.get("requested_at") else None),
    } for entry in due]
    pages = max_pages if max_pages is not None else (6 if force else portal.DEFAULT_MAX_PAGES)
    try:
        records = portal.find_invocations(token, lookups, max_pages=pages)
    except portal.PortalHttpError as exc:
        if exc.status in (401, 403):
            sso.current_access_token(force_refresh=True)
        else:
            for entry in due:
                entry["attempts"] = int(entry.get("attempts") or 0) + 1
                entry["next_attempt_at"] = time.time() + _backoff_seconds(entry["attempts"])
        _write_pending(active)
        return {"settled": 0, "pending": len(active), "failed": 0}
    except Exception:  # noqa: BLE001
        for entry in due:
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["next_attempt_at"] = time.time() + _backoff_seconds(entry["attempts"])
        _write_pending(active)
        return {"settled": 0, "pending": len(active), "failed": 0}

    settled = failed = 0
    remaining: list[dict[str, Any]] = []
    for entry in due:
        request_id = str(entry.get("request_id") or "")
        record = records.get(request_id)
        if not record:
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["next_attempt_at"] = time.time() + _backoff_seconds(entry["attempts"])
            entry["status"] = "pending"
            remaining.append(entry)
            if verbose:
                print(f"  {request_id}: 发票未出，{int(_backoff_seconds(entry['attempts']))}s 后重试"
                      f"（第 {entry['attempts']} 次）")
            continue
        if _already_settled(entry.get("session_id") or "", request_id):
            continue  # settled in an earlier pass; never double-count
        try:
            estimated = entry.get("estimated_cost")
            if not _has_components(estimated):
                estimated = _estimate_from_record(str(entry.get("model") or ""), record)
            settled_cost = billing.settle_record(record, estimated_cost=estimated)
        except Exception as exc:  # noqa: BLE001
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["error"] = str(exc)
            entry["next_attempt_at"] = time.time() + _backoff_seconds(entry["attempts"])
            remaining.append(entry)
            failed += 1
            continue
        total_usd = float(settled_cost["cost"]["total"])
        session_id = str(entry.get("session_id") or "")
        billing.write_sidecar(session_id, {
            "request_id": request_id,
            "trace_id": entry.get("trace_id"),
            "model": entry.get("model"),
            "settled_at": time.time(),
            "usage": settled_cost["usage"],
            "cost": settled_cost["cost"],
            "billing": settled_cost["billing"],
        })
        billing.apply_actual_cost(session_id)  # SET from sidecar total: idempotent
        settled += 1
        if verbose:
            rate = float(settled_cost["billing"].get("exchange_rate") or HEPAI_CNY_TO_USD)
            payable_cny = settled_cost["billing"]["payable_amount"] / rate
            print(f"  {request_id}: ¥{total_usd / rate:.6f} (payable ¥{payable_cny:.6f})")
    _write_pending(deferred + remaining)
    return {"settled": settled, "pending": len(deferred) + len(remaining), "failed": failed}


def reconcile_ready() -> int:
    """Promote settled sessions to their invoice total once nothing is still queued."""
    applied = 0
    try:
        for path in billing.billing_dir().glob("*.json"):
            if path.name == "pending.json":
                continue
            try:
                session_id = json.loads(path.read_text(encoding="utf-8")).get("session_id")
            except Exception:  # noqa: BLE001
                continue
            if not session_id:
                continue
            # apply_actual_cost keeps settled subtotal visible while pending and
            # promotes the session to ``actual`` once the queue is empty.
            if billing.apply_actual_cost(session_id):
                applied += 1
    except Exception:  # noqa: BLE001
        pass
    return applied


def _worker_loop() -> None:
    while True:
        try:
            if sso.current_access_token():
                settle_pending(limit=10)
                reconcile_ready()
        except Exception:  # noqa: BLE001 - a worker crash must not kill the plugin
            pass
        time.sleep(WORKER_INTERVAL_S)


def _ensure_worker() -> None:
    if _worker_started.is_set():
        return
    with _worker_lock:
        if _worker_started.is_set():
            return
        threading.Thread(target=_worker_loop, name="hepai-billing-settler", daemon=True).start()
        _worker_started.set()


def _on_post_api_request(**payload: Any) -> None:
    try:
        if (payload.get("provider") or "") != "hepai":
            return
        model = payload.get("model") or ""
        captured = ids.take(model)
        if not captured:
            return
        usage = payload.get("usage") or {}
        _enqueue({
            "request_id": captured["request_id"],
            "trace_id": captured.get("trace_id"),
            "response_id": captured.get("response_id"),
            "session_id": payload.get("session_id") or "",
            "model": model,
            "requested_at": payload.get("started_at") or time.time(),
            # USD component estimates only; token counts stay in ``usage``.
            # The invoice's own breakdown wins whenever it exists.
            "estimated_cost": _estimate_cost_parts(model, usage),
            "attempts": 0,
            "status": "pending",
        })
        _ensure_worker()
    except Exception:  # noqa: BLE001
        pass


def _status_line() -> str:
    creds = sso.load_credentials()
    if not creds:
        return "HepAI website SSO: 未登录（运行 `hermes hepai-login`）"
    access = str(creds.get("access") or "")
    exp = sso.token_expiry(access)
    expired = exp - time.time() < sso.TOKEN_REFRESH_WINDOW_S
    pending = len(_read_pending())
    return (
        f"HepAI website SSO: 已保存（{'需刷新' if expired else '有效'}），"
        f"token 到期 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(exp))}；"
        f"待结算 {pending} 笔"
    )


def _probe(model: str) -> int:
    from providers import get_provider_profile
    import sys

    profile = get_provider_profile("hepai")
    if profile is None:
        print("hepai provider 未加载")
        return 2
    module = sys.modules.get(type(profile).__module__)
    probe = getattr(module, "probe_transports", None)
    if probe is None:
        print("provider 插件缺少 probe_transports")
        return 2
    key = (os.environ.get("HEPAI_API_KEY") or "").strip()
    if not key:
        try:
            from hermes_cli.config import get_env_value_prefer_dotenv

            key = (get_env_value_prefer_dotenv("HEPAI_API_KEY") or "").strip()
        except Exception:  # noqa: BLE001
            key = ""
    if not key:
        print("缺少 HEPAI_API_KEY")
        return 2
    results = probe(model, key)
    for result in results:
        print(f"{result['endpoint']}: {result['kind']} (HTTP {result['status']})")
    supported = [r for r in results if r["kind"] == "supported"]
    print("suggested:", portal_choice(model, results) if supported else "none")
    return 0 if supported else 1


def portal_choice(model: str, results: list[dict[str, Any]]) -> str | None:
    from providers import get_provider_profile
    import sys

    profile = get_provider_profile("hepai")
    module = sys.modules.get(type(profile).__module__) if profile else None
    catalog = getattr(module, "catalog", None) if module else None
    if catalog is None:
        return None
    return catalog.choose_supported_transport(model, results)


# ── CLI ───────────────────────────────────────────────────────────────────
def _hepai_api_key() -> str:
    key = (os.environ.get("HEPAI_API_KEY") or "").strip()
    if key:
        return key
    try:
        from hermes_cli.config import get_env_value_prefer_dotenv

        return (get_env_value_prefer_dotenv("HEPAI_API_KEY") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _provider_module() -> Any:
    from providers import get_provider_profile
    import sys

    profile = get_provider_profile("hepai")
    return sys.modules.get(type(profile).__module__) if profile else None


def refresh_catalog(force: bool = True) -> dict[str, Any]:
    """Re-run HepAI discovery (with website details when a token exists)."""
    module = _provider_module()
    if module is None:
        raise RuntimeError("hepai provider 未加载")
    return module.refresh_catalog(_hepai_api_key(), force=force)


def _cli_refresh(_args: Any) -> int:
    try:
        payload = refresh_catalog(force=True)
    except Exception as exc:  # noqa: BLE001
        print(f"刷新失败: {exc}")
        return 1
    models = payload.get("models") or {}
    detailed = sum(1 for m in models.values() if isinstance(m, dict) and m.get("input") and "image" in m["input"])
    print(f"模型 {len(models)} 个；网站详情合并：{'是' if payload.get('details') else '否'}；"
          f"多模态模型 {detailed} 个；缓存 {payload.get('catalog_size')} 条目录记录")
    return 0


def _cli_login(_args: Any) -> int:
    print("打开独立的浏览器窗口完成 IHEP 统一认证（凭据只留在浏览器里）…")
    try:
        creds = sso.login()
    except Exception as exc:  # noqa: BLE001
        print(f"登录失败: {exc}")
        return 1
    expiry = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(creds.get("expires_at") or 0)))
    print(f"登录成功，token 到期 {expiry}；凭据已保存到 {sso.store_path()}")
    try:
        payload = refresh_catalog(force=True)
        print(f"模型目录已用网站详情刷新：{len(payload.get('models') or {})} 个模型")
    except Exception as exc:  # noqa: BLE001 - catalog refresh is not part of login success
        print(f"目录刷新失败（不影响登录）: {exc}")
    return 0


def _cli_auth(args: Any) -> int:
    """``--cookie`` hands over a ``hai_refresh`` copied from an already-logged-in browser.

    The desktop app / any browser session on another machine cannot lend its cookie
    jar to this host, so the paste path imports a fresh refresh cookie captured
    from a browser login performed on another machine.
    """
    if getattr(args, "cookie", False):
        import getpass

        value = getpass.getpass("hai_refresh（粘贴后回车，不回显）: ").strip()
        if not value:
            print("没有输入，未改动")
            return 1
        try:
            creds = sso.exchange_refresh_cookie(value)
        except Exception as exc:  # noqa: BLE001
            print(f"换取 token 失败: {exc}")
            return 1
        sso.save_credentials(creds)
        expiry = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(creds.get("expires_at") or 0)))
        print(f"已保存 HepAI 网站 SSO 会话，token 到期 {expiry}")
    print(_status_line())
    return 0


def reconcile_all() -> int:
    """Re-apply every existing sidecar (fixes rows written before a schema change)."""
    applied = 0
    try:
        for path in billing.billing_dir().glob("*.json"):
            if path.name in ("pending.json",):
                continue
            session_id = json.loads(path.read_text(encoding="utf-8")).get("session_id")
            if session_id and billing.apply_actual_cost(session_id):
                applied += 1
    except Exception:  # noqa: BLE001
        pass
    return applied


def _cli_settle(_args: Any) -> int:
    result = settle_pending(limit=50, verbose=True, force=True)
    reconcile_ready()
    print(f"已结算 {result['settled']} 笔，仍待处理 {result['pending']} 笔，失败 {result['failed']} 笔")
    return 0


def _cli_bill(args: Any) -> int:
    """Authoritative settled amounts from the sidecars (native CNY via record exchange rate)."""
    want = getattr(args, "session", None)
    rows = []
    for path in sorted(billing.billing_dir().glob("*.json")):
        if path.name == "pending.json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        session_id = data.get("session_id") or ""
        if want and want not in session_id:
            continue
        records = data.get("records") or {}
        total_usd = 0.0
        payable_cny = 0.0
        actual_cny = 0.0
        for e in records.values():
            if not isinstance(e, dict):
                continue
            billing_meta = e.get("billing") or {}
            rate = float(billing_meta.get("exchange_rate") or HEPAI_CNY_TO_USD)
            total = float((e.get("cost") or {}).get("total") or 0)
            payable = float(billing_meta.get("payable_amount") or 0)
            total_usd += total
            payable_cny += payable / rate
            actual_cny += total / rate
        models = sorted({str(e.get("model")) for e in records.values() if isinstance(e, dict)})
        rows.append((session_id, len(records), ",".join(models), payable_cny, actual_cny))
    if not rows:
        print("没有已结算记录（先跑 hermes hepai-settle）")
        return 0
    print(f"{'session':<40} {'n':>3} {'payable CNY':>12} {'actual CNY':>12}  模型")
    for session_id, count, models, cny, actual_cny in sorted(rows, key=lambda r: -r[4]):
        print(f"{session_id:<40} {count:>3} {cny:>12.6f} {actual_cny:>12.8f}  {models}")
    print(f"\n合计 payable {sum(r[3] for r in rows):.6f} CNY  /  actual ¥{sum(r[4] for r in rows):.8f}")
    return 0


def _cli_test(args: Any) -> int:
    return _probe(args.model)


def _setup_auth(parser: Any) -> None:
    parser.add_argument("--cookie", action="store_true",
                        help="paste a hai_refresh cookie from a browser already logged in to ai.ihep.ac.cn (hidden input)")


def _setup_login(parser: Any) -> None:
    parser.add_argument("--timeout", type=int, default=sso.LOGIN_TIMEOUT_S)


def _setup_test(parser: Any) -> None:
    parser.add_argument("model", help="HepAI model id, e.g. hepai/deepseek-v4.1-flash")


def register(ctx: Any) -> None:
    ctx.register_cli_command("hepai-login", "Log in to the HepAI website (IHEP SSO) for billing",
                             _setup_login, _cli_login)
    ctx.register_cli_command("hepai-auth",
                             "Show or import the HepAI website SSO session (--cookie: paste hai_refresh)",
                             _setup_auth, _cli_auth)
    ctx.register_cli_command("hepai-settle", "Settle pending HepAI calls from the portal invoice",
                             lambda p: None, _cli_settle)
    ctx.register_cli_command("hepai-test", "Probe HepAI transports for one model", _setup_test, _cli_test)
    ctx.register_cli_command("hepai-refresh", "Re-run HepAI model discovery (website details when logged in)",
                             lambda p: None, _cli_refresh)
    def _setup_bill(parser: Any) -> None:
        parser.add_argument("--session", default=None, help="only this session id (substring)")

    ctx.register_cli_command("hepai-bill", "Show authoritative settled HepAI amounts per session", _setup_bill, _cli_bill)

    ctx.register_command("hepai-auth", lambda _raw: _status_line(),
                         description="HepAI website SSO session status")
    ctx.register_command("hepai-settle",
                         lambda _raw: (lambda r: f"已结算 {r['settled']} 笔，仍待 {r['pending']} 笔")(settle_pending(limit=20)),
                         description="Settle pending HepAI billing records")
    ctx.register_command("hepai-test",
                         lambda raw: (lambda m: f"探测 {m}…见 CLI 输出" if raw.strip() else "用法: /hepai-test <model-id>")(raw),
                         args_hint="<model-id>", description="Probe HepAI transports for a model")
    ctx.register_command("hepai-login",
                         lambda _raw: "浏览器登录请在命令行运行：hermes hepai-login",
                         description="How to log in to the HepAI website")

    ctx.register_hook("post_api_request", _on_post_api_request)
    _ensure_worker()
