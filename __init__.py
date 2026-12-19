"""HepAI (IHEP) provider profile for Hermes.

Registers ``hepai`` with live model discovery, catalogue pricing and transport
diagnostics:

* ``GET /apiv2/models`` as the authoritative key-scoped list, the public
  ``list_cloud_models`` catalogue as metadata/pricing fallback, and
  ``cloud_models_details`` enrichment when a website SSO token is available;
* the five-stage filter (display name, ``demo``, unqualified alias, Specific,
  Agent, plus the test filter) with the two exact-ID exemptions, both class
  filters controlled by config;
* catalogue price mapping ``CNY × discount_rate × 0.143`` per million tokens;
* the ``8192/2048`` placeholder-limit repair, the ``<=1024`` K-token fix and
  the ``128000``/``32768`` fallbacks, preferring local models.dev metadata;
* the three-endpoint transport diagnostic (``/apiv2/responses``,
  ``/apiv2/chat/completions``, ``/apiv2/anthropic/v1/messages``) — see
  :func:`probe_transports` and ``probe_cli.py``.

Hermes pins one wire protocol per provider (``chat_completions``) and estimates
cost through ``ProviderProfile.get_usage_cost``. The companion ``hepai-portal``
plugin supplies website SSO, invoice lookup and authoritative settlement.
"""

from __future__ import annotations

import json
import os
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Sequence

from providers import register_provider
from providers.base import ProviderProfile

from . import catalog
from .catalog import (
    HEPAI_BASE_URL,
    HEPAI_CNY_TO_USD,
    discover,
)

CACHE_TTL_SECONDS = 6 * 3600
_CACHE_LOCK = threading.Lock()


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - never break provider import over a path
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def cache_path() -> Path:
    return _hermes_home() / "cache" / "hepai-catalog.json"


_CACHE_MEMO: dict[str, Any] = {"mtime": None, "data": {}}


def _read_cache() -> dict[str, Any]:
    """Read the catalogue cache, re-parsing only when the file changed.

    The picker asks for every model's context window / price in one build, so an
    un-memoized version re-read and re-parsed a 200 KB JSON a hundred times.
    """
    path = cache_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    if _CACHE_MEMO.get("mtime") == mtime:
        return _CACHE_MEMO.get("data") or {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:  # noqa: BLE001
        return {}
    data = data if isinstance(data, dict) else {}
    _CACHE_MEMO["mtime"] = mtime
    _CACHE_MEMO["data"] = data
    return data


def _write_cache(data: dict[str, Any]) -> None:
    path = cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - cache is an optimisation, never an error
        pass


def _cache_fresh(data: dict[str, Any], ttl: int = CACHE_TTL_SECONDS) -> bool:
    fetched = data.get("fetched_at")
    return isinstance(fetched, (int, float)) and (time.time() - fetched) < ttl and bool(data.get("models"))


def _plugin_settings() -> dict[str, Any]:
    """Knobs live at ``plugins.entries.hepai-provider.settings``.

    ``providers.hepai`` is only a legacy fallback: Hermes' provider-entry
    normalizer warns about unknown keys there, and a plugin profile has no
    provider block of its own.
    """
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        entry = (((cfg.get("plugins") or {}).get("entries") or {}).get("hepai-provider") or {})
        settings = entry.get("settings") if isinstance(entry, dict) else None
        if isinstance(settings, dict) and settings:
            return settings
        legacy = ((cfg.get("providers") or {}).get("hepai") or {})
        return legacy if isinstance(legacy, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _config_filters() -> tuple[bool, bool]:
    """``providers.hepai.filters.*`` — both on by default, like the plugin."""
    filters = _plugin_settings().get("filters")
    specific, agent = True, True
    if isinstance(filters, dict):
        specific = filters.get("filter_specific_models", True) is not False
        agent = filters.get("filter_agent_models", True) is not False
    return specific, agent


def _valid_rate(value: Any) -> float | None:
    rate = catalog.non_negative_number(value)
    return rate if rate is not None and 0 < rate <= 1 else None


def _account_discount(model: str) -> float:
    """Account-level price multiplier for *model*.

    HepAI's response ``std_costs`` and the public catalogue are BOTH list
    price; the invoiced amount applies an account/agreement discount that only
    the website billing record exposes (``total_discount_rate`` /
    ``payable_amount``). Until that settlement path exists, the discount is
    configured explicitly so the estimate stops overstating spend:

    ``providers.hepai.pricing.discount_rate: 0.8``          # account-wide
    ``providers.hepai.pricing.models: {<model-id>: 0.7}``   # per model
    """
    pricing = _plugin_settings().get("pricing")
    if not isinstance(pricing, dict):
        return 1.0
    models = pricing.get("models")
    if isinstance(models, dict):
        per_model = _valid_rate(models.get(model))
        if per_model is not None:
            return per_model
    return _valid_rate(pricing.get("discount_rate")) or 1.0


def _cache_read_ratio() -> float:
    """HepAI bills cache reads at 2% of the input rate (inferred from invoices).

    The public catalogue publishes no cache price at all, so mapping it as 0 made
    cache-heavy calls look ~5x cheaper than the invoice. Evidence: 20160 cached
    tokens cost CNY 0.000806 → 0.04/M against a 2.0/M input rate.
    """
    pricing = _plugin_settings().get("pricing")
    if isinstance(pricing, dict):
        ratio = catalog.non_negative_number(pricing.get("cache_read_ratio"))
        if ratio is not None and 0 <= ratio <= 1:
            return ratio
    return 0.02


_REFRESH_LOCK = threading.Lock()
_REFRESH_RUNNING = False


def _spawn_refresh(api_key: str | None, base_url: str) -> None:
    """One background discovery at a time; picker probes never wait on the network."""
    global _REFRESH_RUNNING
    with _REFRESH_LOCK:
        if _REFRESH_RUNNING:
            return
        _REFRESH_RUNNING = True

    def run() -> None:
        global _REFRESH_RUNNING
        try:
            refresh_catalog(api_key, force=True, base_url=base_url)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _REFRESH_LOCK:
                _REFRESH_RUNNING = False

    threading.Thread(target=run, name="hepai-catalog-refresh", daemon=True).start()


def _website_token() -> str | None:
    """Website SSO token for detail enrichment (``cloud_models_details``).

    Order: explicit env override, then the ``hepai-portal`` plugin's stored
    session (``hai_refresh`` → JWT, auto-refreshed). Discovery is enrichment-only
    without it, exactly like upstream before ``/login hepai-website-sso``.
    """
    for name in ("HEPAI_WEBSITE_TOKEN", "HEPAI_SSO_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    try:
        import importlib.util
        import sys
        from pathlib import Path as _Path

        here = _Path(__file__).resolve()
        home = _Path(os.environ.get("HERMES_HOME") or (_Path.home() / ".hermes"))
        candidates = (
            here.parent.parent.parent / "hepai-portal" / "sso.py",
            here.parent / "hepai-portal" / "sso.py",  # companion bundled inside this repo/plugin dir
            home / "plugins" / "hepai-portal" / "sso.py",
        )
        candidate = next((p for p in candidates if p.is_file()), None)
        if candidate is None:
            return None
        name = "_hepai_portal_sso"
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(name, candidate)
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return module.current_access_token()
    except Exception:  # noqa: BLE001 - enrichment must never block discovery
        return None


def _priority_models() -> tuple[str, ...]:
    """Ids that must lead the picker: the configured default (and aux) model.

    The desktop shows only the first 50 models per provider, so a model the user
    is actually running must never be pushed past that cut by catalogue order.
    """
    ids: list[str] = []
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        for key in ("default", "aux", "auxiliary"):
            value = ((cfg.get("model") or {}).get(key))
            if isinstance(value, str) and value.strip():
                ids.append(value.strip())
    except Exception:  # noqa: BLE001
        pass
    return tuple(dict.fromkeys(ids))


def refresh_catalog(api_key: str | None, *, force: bool = False,
                    base_url: str = HEPAI_BASE_URL) -> dict[str, Any]:
    """Run discovery and persist the catalogue; returns the cached payload."""
    with _CACHE_LOCK:
        current = _read_cache()
        token = _website_token()
        has_details = bool((current.get("models") or {}) and current.get("details") is True)
        if not force and _cache_fresh(current) and (not token or has_details):
            return current
        specific, agent = _config_filters()
        models, merged = discover(
            api_key,
            filter_specific=specific,
            filter_agent=agent,
            website_token=token,
            base_url=base_url,
            priority=_priority_models(),
        )
        payload = {
            "fetched_at": time.time(),
            "filters": {"filter_specific_models": specific, "filter_agent_models": agent},
            "order": [model["id"] for model in models],
            "models": {model["id"]: model for model in models},
            "catalog_size": len(merged),
            "details": bool(token),
            "detail_records": sum(1 for entry in merged.values() if isinstance(entry, dict) and entry.get("display_name")),
        }
        _write_cache(payload)
        return payload


def _model_entry(model: str) -> dict[str, Any] | None:
    """Catalogue entry for *model*, tolerating the provider's bare wire id.

    HepAI echoes ``claude-haiku-5-5`` in response bodies while the catalogue keys
    ``anthropic/claude-haiku-5-5``; auxiliary calls record the response spelling, so
    an exact-only lookup would price them as unknown (0) and split their rows.
    """
    models = _read_cache().get("models") or {}
    if not isinstance(models, dict):
        return None
    entry = models.get(model)
    if isinstance(entry, dict):
        return entry
    bare = (model or "").rsplit("/", 1)[-1].strip().lower()
    if not bare:
        return None
    hits = [value for key, value in models.items()
            if isinstance(value, dict) and key.rsplit("/", 1)[-1].lower() == bare]
    return hits[0] if len(hits) == 1 else None


class HepAIProfile(ProviderProfile):
    """HepAI — IHEP's HaiDDF gateway behind a bearer model API key."""

    def fetch_models(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """Serve the cached catalogue immediately; refresh out of band.

        The picker probes every provider under a ~1.5 s budget, so a cold network
        discovery here reads as "no models" and the picker falls back to the five
        curated ids. Anything cached — however old — is returned at once, and a
        stale cache is refreshed by a daemon thread.
        """
        cached = _read_cache()
        order = cached.get("order")
        if isinstance(order, list) and order:
            needs_refresh = not _cache_fresh(cached)
            if needs_refresh or (cached.get("details") is not True and _website_token()):
                _spawn_refresh(api_key, base_url or self.base_url or HEPAI_BASE_URL)
            return list(order)
        try:
            payload = refresh_catalog(api_key, base_url=(base_url or self.base_url or HEPAI_BASE_URL))
        except Exception:  # noqa: BLE001 - caller falls back to fallback_models
            return None
        return list(payload.get("order") or []) or None

    def get_model_context_length(self, model: str) -> int | None:
        entry = _model_entry(model)
        return entry.get("context_window") if isinstance(entry, dict) else None

    def get_max_tokens(self, model: str | None) -> int | None:
        entry = _model_entry(model or "")
        if isinstance(entry, dict) and entry.get("max_tokens"):
            return int(entry["max_tokens"])
        return self.default_max_tokens

    def get_model_pricing(self, model: str) -> dict[str, Any] | None:
        """USD per million tokens from the HepAI price sheet (already discounted)."""
        entry = _model_entry(model)
        if not isinstance(entry, dict):
            return None
        cost = entry.get("cost") or {}
        if not any(cost.get(k) for k in ("input", "output")):
            return None
        return {
            "input": float(cost.get("input") or 0),
            "output": float(cost.get("output") or 0),
            "cache_read": float(cost.get("cache_read") or 0),
            "cache_write": float(cost.get("cache_write") or 0),
        }

    def get_usage_cost(self, model: str, usage: Any) -> Any | None:
        """Catalogue estimate from the HepAI price sheet (CNY → USD)."""
        entry = _model_entry(model)
        if not isinstance(entry, dict):
            return None
        cost = entry.get("cost") or {}
        rates = {
            "input": Decimal(str(cost.get("input") or 0)),
            "output": Decimal(str(cost.get("output") or 0)),
            "cache_read": Decimal(str(cost.get("cache_read") or 0)),
            "cache_write": Decimal(str(cost.get("cache_write") or 0)),
        }
        if not any(rates.values()):
            return None  # unpriced model: let Hermes report "unknown" honestly
        if rates["cache_read"] == 0 and rates["input"] > 0:
            rates["cache_read"] = rates["input"] * Decimal(str(_cache_read_ratio()))

        million = Decimal(1_000_000)
        amount = (
            Decimal(int(getattr(usage, "input_tokens", 0) or 0)) * rates["input"]
            + Decimal(int(getattr(usage, "output_tokens", 0) or 0)) * rates["output"]
            + Decimal(int(getattr(usage, "cache_read_tokens", 0) or 0)) * rates["cache_read"]
            + Decimal(int(getattr(usage, "cache_write_tokens", 0) or 0)) * rates["cache_write"]
        ) / million

        from agent.usage_pricing import CostResult, format_cost_label

        # The website-details catalogue carries ``model_pricing.discount_rate`` per
        # model (0.3 / 0.5 …); record_to_model already applied it. Stacking the
        # account-level discount on top would double-discount.
        discount = 1.0 if entry.get("catalog_discount") is not None else _account_discount(model)
        if discount != 1.0:
            amount = amount * Decimal(str(discount))
            notes = (
                f"HepAI list price x account discount {discount:g} x CNY->USD {HEPAI_CNY_TO_USD}"
                "; still an estimate, not the invoice payable_amount.",
            )
            version = f"hepai-catalog@CNY*{HEPAI_CNY_TO_USD}*{discount:g}"
        else:
            notes = (
                "HepAI list price (CNY x 0.143); no account discount configured, "
                "so this OVERSTATES a discounted invoice.",
            )
            version = f"hepai-catalog@CNY*{HEPAI_CNY_TO_USD}"

        return CostResult(
            amount_usd=amount,
            status="estimated",
            source="provider_models_api",
            label=format_cost_label(amount),
            pricing_version=version,
            notes=notes,
        )

    def create_client(self, **client_kwargs: Any) -> Any | None:
        """OpenAI client whose responses record ``x-request-id`` for settlement.

        Hermes never hands response headers to a ``ProviderProfile``; the
        companion ``hepai-portal`` plugin matches invoices by
        ``remarks.request_id``, so every call's ids are filed at response time.
        """
        try:
            import openai

            allowed = {
                key: value for key, value in client_kwargs.items()
                if key in ("api_key", "base_url", "timeout", "max_retries", "default_headers",
                           "http_client", "organization", "project")
            }
            client = openai.OpenAI(**allowed)
        except Exception:  # noqa: BLE001 - fall back to the core client
            return None
        return _CapturingClient(client, _ids_module())


    def base_url_for_model(self, model: str) -> str | None:
        """Claude speaks Messages at ``/apiv2/anthropic``; everything else at ``/apiv2``."""
        name = (model or "").strip().lower()
        if "claude" in name or name.startswith("anthropic/"):
            return catalog.HEPAI_ANTHROPIC_BASE_URL
        return None

    def api_mode_for_model(self, model: str) -> str | None:
        """HepAI wire per model family: GPT → Responses, Claude → Messages, else chat."""
        name = (model or "").strip().lower()
        if not name:
            return None
        if "claude" in name or name.startswith("anthropic/"):
            return "anthropic_messages"
        if "gpt" in name or name.startswith("openai/"):
            return "codex_responses"
        return "chat_completions"

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...] | None:
        # HepAI's own capability flags are unreliable (the original forces
        # ``reasoning: true`` for the same reason). Leave the wire untouched.
        return None


def probe_transports(model: str, api_key: str, *, base_url: str = HEPAI_BASE_URL,
                     timeout: float = 30.0) -> list[dict[str, Any]]:
    """Probe all three wirings in parallel.

    Produces real, potentially billable requests capped at 16 output tokens.
    Returns one ``{endpoint, kind, status, detail}`` record per endpoint.
    """
    import urllib.error
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    def one(endpoint: str) -> dict[str, Any]:
        body = json.dumps(catalog.build_probe_body(endpoint, model)).encode()
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if endpoint.startswith("anthropic"):
            headers["anthropic-version"] = "2023-06-01"
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}/{endpoint}", data=body, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                text = response.read().decode("utf-8", "replace")
                return catalog.classify_probe(endpoint, response.status, text)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            return catalog.classify_probe(endpoint, exc.code, text)
        except Exception as exc:  # noqa: BLE001
            return {"endpoint": endpoint, "kind": "upstream-error", "status": 0, "detail": str(exc)}

    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(one, catalog.PROBE_ENDPOINTS))


# ── Response-id capture (shared queue lives in the hepai-portal plugin) ────
_IDS_MODULE: Any = None


def _ids_module() -> Any:
    """Load the companion ``hepai-portal/ids.py`` once; ``None`` when it is absent.

    Checked from two layouts: the source tree (``$HERMES_HOME/plugins/model-providers/hepai``
    with a sibling ``hepai-portal``) and the per-process runtime snapshot
    (``$HERMES_HOME/runtime/provider-plugins/owned-*/.../hepai``), where the sibling does
    not exist — so the installed portal plugin under ``$HERMES_HOME/plugins`` is the fallback.
    """
    global _IDS_MODULE
    if _IDS_MODULE is not None:
        return _IDS_MODULE or None
    import importlib.util
    import sys
    from pathlib import Path as _Path

    here = _Path(__file__).resolve()
    home = _Path(os.environ.get("HERMES_HOME") or (_Path.home() / ".hermes"))
    candidates = (
        here.parent.parent.parent / "hepai-portal" / "ids.py",
        here.parent / "hepai-portal" / "ids.py",  # companion bundled inside this repo/plugin dir
        home / "plugins" / "hepai-portal" / "ids.py",
    )
    candidate = next((p for p in candidates if p.is_file()), None)
    if candidate is None:
        _IDS_MODULE = False
        return None
    spec = importlib.util.spec_from_file_location("_hepai_portal_ids", candidate)
    if spec is None or spec.loader is None:
        _IDS_MODULE = False
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001
        _IDS_MODULE = False
        return None
    _IDS_MODULE = module
    return module


class _CompletionsProxy:
    def __init__(self, inner: Any, ids: Any) -> None:
        self._inner = inner
        self._ids = ids

    def create(self, **kwargs: Any) -> Any:
        result = self._inner.create(**kwargs)
        try:
            self._ids.capture(kwargs.get("model"), result)
        except Exception:  # noqa: BLE001 - capture must never fail a turn
            pass
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ChatProxy:
    def __init__(self, inner: Any, completions: _CompletionsProxy) -> None:
        self._inner = inner
        self.completions = completions

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _CapturingClient:
    def __init__(self, inner: Any, ids: Any) -> None:
        self._inner = inner
        self._ids = ids
        self.chat = _ChatProxy(inner.chat, _CompletionsProxy(inner.chat.completions, ids))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


hepai = HepAIProfile(
    name="hepai",
    aliases=("ihep-ai", "hepai-ai"),
    display_name="HepAI (IHEP)",
    description="HepAI — IHEP HaiDDF gateway (live catalogue, CNY price sheet)",
    signup_url="https://ai.ihep.ac.cn",
    env_vars=("HEPAI_API_KEY",),
    base_url=HEPAI_BASE_URL,
    models_url=f"{HEPAI_BASE_URL}/models",
    auth_type="api_key",
    api_mode="chat_completions",
    supports_vision=True,
    # Empty on purpose: this curated list is merged INTO the picker ahead of the
    # live catalogue, so anything listed here is pinned to the top regardless of
    # the catalogue's own ordering. The plugin's catalogue is the authority; the
    # picker's disk cache is kept warm by ``fetch_models`` (cache-first + a
    # background refresh), so there is no cold-start gap to paper over.
    fallback_models=(),
)

register_provider(hepai)
