"""HepAI catalog: discovery, merge, filtering and price mapping.

* five-stage filter order (display name -> ``demo`` -> unqualified alias ->
  Specific -> Agent, plus the test filter) with exact-ID exemptions,
* field-level shallow merge in cloud -> website-details -> API-key order,
* CNY ledger conversion ``CNY / 7`` with ``model_pricing.discount_rate`` so ×7 display recovers native CNY,
* placeholder-limit repair (``8192/2048``, K-token values) with local
  models.dev metadata preferred where available.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable, Mapping, Sequence

# ── Endpoints (endpoints.ts) ────────────────────────────────────────────────
HEPAI_ORIGIN = "https://aiapi.ihep.ac.cn"
HEPAI_BASE_URL = f"{HEPAI_ORIGIN}/apiv2"
HEPAI_ANTHROPIC_BASE_URL = f"{HEPAI_BASE_URL}/anthropic"
HEPAI_WEBSITE_ORIGIN = "https://ai.ihep.ac.cn"
HEPAI_WEBSITE_LOGIN_URL = f"{HEPAI_WEBSITE_ORIGIN}/oauth/ihep/login"
HEPAI_MODEL_DETAILS_URL = f"{HEPAI_WEBSITE_ORIGIN}/apiv2/portal/model/cloud_models_details"
HEPAI_CLOUD_MODELS_URL = f"{HEPAI_BASE_URL}/portal/model/list_cloud_models"

#: HepAI prices are quoted in CNY; the canonical USD ledger stores CNY / 7 so the
#: fork's CNY display (USD × 7) recovers the platform's native CNY exactly.
HEPAI_CNY_TO_USD = 1.0 / 7.0

REQUIRED_CONTEXT_FALLBACK = 128_000
REQUIRED_OUTPUT_FALLBACK = 16_384
DETAIL_CONCURRENCY = 8
DETAIL_TIMEOUT = 15.0

INVALID_DISPLAY_NAMES = frozenset({"", "{}", "[]", "null", "undefined"})
GLOBAL_FILTER_ID_EXEMPTIONS = frozenset({"moonshot/kimi-k3", "anthropic/claude-fable-5-1"})

#: Unlisted models that answer on ``/apiv2/chat/completions`` but are not listed by
#: ``GET /apiv2/models`` (hidden/grey deployments, no catalogue entry). Pinned here so the
#: provider picker, metadata and pricing include them without editing platform records.
EXTRA_MODEL_IDS: tuple[str, ...] = (
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-4-hydrogen",
)

#: Platform routing aliases that are not standalone models. ``llm-vl-normal-auto``
#: is a ``routing`` pricing entry that forwards to ``deepseek-v4.1-flash-1214``.
EXCLUDED_MODEL_IDS = frozenset({"llm-vl-normal-auto"})

#: Anonymous HAI model catalogue with DDF runtime status (``runtime.online``).
HEPAI_MODEL_CATALOG_URL = "https://ai.ihep.ac.cn/api/v1/model-catalog?resource_type=model&include_runtime=true"
#: Measured models whose ``runtime.online=false`` flag is stale but whose endpoint works.
OFFLINE_MODEL_EXEMPTIONS = frozenset({"hepai/bge-m3-hybrid"})

SPECIFIC_MODEL_KEYWORDS = (
    "BOSS", "COMET", "Reconstruct", "Sensor", "HXMT", "simulation", "NRS", "XRD",
    "BESIII", "HEPS", "Metadata", "xiwu", "filter", "OCLIMAX", "NPD", "Materials", "analysis",
    "number", "protein", "Algorithm", "particle",
    # Platform agents exposed as model ids (Auto-PWA: the partial-wave-analysis
    # agent) are not chat models — no context_window, no api_types, free.
    "PWA",
)
AGENT_MODEL_KEYWORDS = ("Agent", "master", "Dr", "explorer")

#: ``test`` as a delimiter-separated token in a model id / display name. Deliberately NOT a
#: substring match: ``bge-m3:latest`` contains "test" inside "latest".
_TEST_TOKEN = re.compile(r"(?:^|[-_./:\s])test(?:$|[-_./:\s])", re.IGNORECASE)

#: HepAI provider prefixes → models.dev provider ids, for local metadata lookups.
_REFERENCE_PROVIDER_ALIASES = {
    "moonshot": "moonshotai",
    "aliyun": "alibaba",
    "zhipu": "zhipuai",
    "deepseek-ai": "deepseek",
}


# ── Scalar coercion ────────────────────────────────────────────────────────
def non_negative_number(value: Any) -> float | None:
    """Finite, non-negative number from a JSON scalar, else ``None``.

    Matching HepAI API semantics: numeric strings are accepted, empty/whitespace
    strings, booleans, negatives and non-finite values are not.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        out = float(value)
        return out if out == out and out not in (float("inf"), float("-inf")) and out >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            out = float(text)
        except ValueError:
            return None
        return out if out == out and out not in (float("inf"), float("-inf")) and out >= 0 else None
    return None


def positive_integer(value: Any) -> int | None:
    parsed = non_negative_number(value)
    return int(parsed) if parsed is not None and parsed > 0 else None


def nested_record(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def pricing_details(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    model_pricing = nested_record((record or {}).get("model_pricing"))
    details = (model_pricing or {}).get("pricing_details")
    return details if isinstance(details, dict) else None


def catalog_discount_rate(record: Mapping[str, Any] | None) -> float:
    model_pricing = nested_record((record or {}).get("model_pricing"))
    value = non_negative_number((model_pricing or {}).get("discount_rate"))
    return 1.0 if value is None else value


def _rounded(value: float) -> float:
    return round(value, 12)


def _per_million(value: Any) -> float | None:
    """A CNY-per-million-token rate from either the legacy scalar or the schema_version 3
    ``rates`` object (``{"price": "2", "per": 1000000, "unit": "token"}``)."""
    if isinstance(value, dict):
        price = non_negative_number(value.get("price"))
        if price is None:
            return None
        per = non_negative_number(value.get("per"))
        if per is not None and per > 0 and per != 1_000_000:
            return price * 1_000_000.0 / per
        return price
    return non_negative_number(value)


def _rate(primary: Any, fallback: Any, discount_rate: float) -> float:
    base = _per_million(primary)
    if base is None:
        base = _per_million(fallback)
    if base is None:
        base = 0.0
    return _rounded(base * discount_rate * HEPAI_CNY_TO_USD)


def _first_rate(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


# ── Display names ──────────────────────────────────────────────────────────
def valid_display_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return None if trimmed.lower() in INVALID_DISPLAY_NAMES else trimmed


def _first_valid_name(value: Any) -> str | None:
    if isinstance(value, (list, tuple)):
        for item in value:
            found = valid_display_name(item)
            if found is not None:
                return found
        return None
    return valid_display_name(value)


def exempt_display_name(model_id: str) -> str | None:
    if model_id not in GLOBAL_FILTER_ID_EXEMPTIONS:
        return None
    slash = model_id.find("/")
    return model_id[slash + 1:] if slash >= 0 else model_id


def has_display_name(record: Mapping[str, Any] | None, model_id: str | None = None) -> bool:
    record = record or {}
    return (
        _first_valid_name(record.get("display_name")) is not None
        or valid_display_name(record.get("display_label")) is not None
        or bool(model_id) and exempt_display_name(model_id or "") is not None
    )


# ── Catalogue -> model config ──────────────────────────────────────────────
def _reference_limits(model_id: str) -> tuple[int | None, int | None]:
    """Bundled-catalog reference for the ``8192/2048`` / K-token placeholder limits.

    Hermes consults the local models.dev registry (already on disk); a model it
    does not know falls back to the documented ``128000/32768`` defaults at the
    call site. Offline and exception-safe: this runs inside provider hot paths.
    """
    candidates: list[tuple[str, str]] = []
    slash = model_id.find("/")
    if slash > 0:
        provider_prefix, bare = model_id[:slash], model_id[slash + 1:]
        candidates.append((provider_prefix, bare))
        alias = _REFERENCE_PROVIDER_ALIASES.get(provider_prefix.lower())
        if alias:
            candidates.append((alias, bare))
    candidates.append((model_id, model_id))
    try:  # pragma: no cover - depends on the host registry cache
        from agent.models_dev import get_model_info

        for provider_id, bare_id in candidates:
            info = get_model_info(provider_id, bare_id, allow_network=False)
            if info is None:
                continue
            context = positive_integer(getattr(info, "context_window", None))
            output = positive_integer(getattr(info, "max_output", None)) \
                or positive_integer(getattr(info, "max_output_tokens", None))
            if context or output:
                return context, output
    except Exception:  # noqa: BLE001 - a missing registry must never break discovery
        pass
    return None, None


def is_test_model(model_id: str, record: Mapping[str, Any] | None = None) -> bool:
    """Whether a model id / display name marks a test deployment (``-test``, ``test-`` …).

    ``latest`` is matched by a bare substring but not by this delimiter-token regex.
    """
    if _TEST_TOKEN.search(model_id or ""):
        return True
    record = record or {}
    names: list[str] = []
    display_name = record.get("display_name")
    if isinstance(display_name, (list, tuple)):
        names.extend(str(item) for item in display_name if item)
    elif isinstance(display_name, str):
        names.append(display_name)
    display_label = record.get("display_label")
    if isinstance(display_label, str):
        names.append(display_label)
    return any(_TEST_TOKEN.search(name) for name in names)


def label_extra_models(catalog: dict[str, dict[str, Any]]) -> None:
    """Give pinned ``EXTRA_MODEL_IDS`` their bare-id label when the platform has no display name."""
    for model_id in EXTRA_MODEL_IDS:
        record = catalog.setdefault(model_id, {"id": model_id})
        if valid_display_name(record.get("display_label")) is None \
                and _first_valid_name(record.get("display_name")) is None:
            record["display_label"] = model_id.rsplit("/", 1)[-1]


def record_to_model(
    model_id: str,
    record: Mapping[str, Any] | None = None,
    normalize_limits: bool = True,
) -> dict[str, Any]:
    """Map one merged catalogue record to the fields Hermes consumes."""
    record = record or {}
    details = pricing_details(record) or {}
    rates = nested_record(details.get("rates")) or {}
    discount_rate = catalog_discount_rate(record)
    has_source_discount = isinstance(nested_record(record.get("model_pricing")), dict) and \
        non_negative_number((nested_record(record.get("model_pricing")) or {}).get("discount_rate")) is not None
    limitations = nested_record(record.get("limitations")) or {}
    capabilities = nested_record(record.get("capabilities")) or {}

    source_modalities = capabilities.get("input_modalities")
    if source_modalities is None:
        source_modalities = record.get("input_modalities")
    modalities = source_modalities if isinstance(source_modalities, (list, tuple)) else []
    inputs = ["text"]
    if "image" in modalities:
        inputs.append("image")

    name = (
        _first_valid_name(record.get("display_name"))
        or valid_display_name(record.get("display_label"))
        or exempt_display_name(model_id)
        or model_id
    ).lower()

    raw_context = record.get("context_window")
    if raw_context is None:
        raw_context = limitations.get("context_window")
    raw_output = record.get("max_output_tokens")
    if raw_output is None:
        raw_output = limitations.get("max_output_tokens")
    context_window = positive_integer(raw_context)
    max_tokens = positive_integer(raw_output)

    if normalize_limits and (context_window is None or (context_window == 8192 and max_tokens == 2048)):
        ref_context, ref_output = _reference_limits(model_id)
        context_window = ref_context or REQUIRED_CONTEXT_FALLBACK
        max_tokens = min(ref_output or 32_768, context_window)
    elif normalize_limits and context_window is not None \
            and 0 < context_window <= 1024 and (max_tokens is None or max_tokens <= 1024):
        if context_window < 1024:
            # K-token placeholder (128 / 256 …): prefer Hermes' local models.dev limits;
            # fall back to the documented x1000 repair when the registry does not know it.
            ref_context, ref_output = _reference_limits(model_id)
            if ref_context or ref_output:
                context_window = ref_context or context_window * 1_000
                if ref_output:
                    max_tokens = min(ref_output, context_window)
                else:
                    max_tokens = min(max_tokens * 1_000 if max_tokens else 32_768, context_window)
            else:
                context_window *= 1_000
                max_tokens = min(max_tokens * 1_000 if max_tokens else 32_768, context_window)
        else:
            context_window *= 1_000
            max_tokens = max_tokens * 1_000 if max_tokens else min(32_768, context_window)

    return {
        "id": model_id,
        "name": name,
        "input": inputs,
        # HepAI capability metadata is not reliable; keep thinking controls
        # available and let the serving endpoint decide. Hermes sends reasoning
        # fields only when requested.
        "reasoning": True,
        "cost": {
            "input": _rate(record.get("input_price_per_mtoken"),
                           _first_rate(details.get("input_cost_per_million_tokens"), rates.get("prompt"),
                                       rates.get("input")), discount_rate),
            "output": _rate(record.get("output_price_per_mtoken"),
                            _first_rate(details.get("output_cost_per_million_tokens"), rates.get("completion"),
                                        rates.get("output")), discount_rate),
            "cache_read": _rate(details.get("cache_read_input_cost_per_million_tokens"),
                                _first_rate(rates.get("input_cache_read"), rates.get("cache_read")), discount_rate),
            "cache_write": _rate(details.get("cache_creation_cost_per_million_tokens"),
                                 _first_rate(rates.get("input_cache_write"), rates.get("cache_write")),
                                 discount_rate),
        },
        "catalog_discount": discount_rate if has_source_discount else None,
        "context_window": context_window if context_window is not None else REQUIRED_CONTEXT_FALLBACK,
        "max_tokens": max_tokens if max_tokens is not None else REQUIRED_OUTPUT_FALLBACK,
    }


# ── Merge ──────────────────────────────────────────────────────────────────
def index_catalog(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for record in records:
        model_id = record.get("id")
        if isinstance(model_id, str) and model_id:
            indexed[model_id] = dict(record)
    return indexed


def merge_catalog_records(
    cloud_records: Sequence[Mapping[str, Any]],
    detail_records: Sequence[Mapping[str, Any]],
    api_records: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Field-level shallow merge, later sources winning on non-empty fields."""
    merged: dict[str, dict[str, Any]] = {}
    for source in (cloud_records, detail_records, api_records):
        for record in source:
            model_id = record.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue
            nxt = dict(merged.get(model_id) or {})

            raw_name = record.get("display_name")
            display_name: Any
            if isinstance(raw_name, (list, tuple)):
                display_name = [item for item in raw_name if valid_display_name(item) is not None]
            else:
                display_name = valid_display_name(raw_name)
            display_label = valid_display_name(record.get("display_label"))
            name_present = len(display_name) > 0 if isinstance(display_name, list) else display_name is not None
            if name_present or display_label is not None:
                nxt.pop("display_name", None)
                nxt.pop("display_label", None)

            for key, value in record.items():
                if key in ("display_name", "display_label"):
                    continue
                if value is not None and value != "":
                    nxt[key] = value

            if name_present:
                nxt["display_name"] = display_name
            if display_label is not None:
                nxt["display_label"] = display_label
            merged[model_id] = nxt
    return merged


# ── Five-stage filter ──────────────────────────────────────────────────────
def exclude_unqualified_aliases(ids: Sequence[str]) -> list[str]:
    """Drop unqualified ``B`` when the exact ``A/B`` is also present."""
    suffixes = set()
    for model_id in ids:
        slash = model_id.find("/")
        if slash > 0:
            suffixes.add(model_id[slash + 1:])
    return [
        model_id for model_id in ids
        if model_id in GLOBAL_FILTER_ID_EXEMPTIONS or "/" in model_id or model_id not in suffixes
    ]


def exclude_demo_models(ids: Sequence[str]) -> list[str]:
    return [i for i in ids if i in GLOBAL_FILTER_ID_EXEMPTIONS or "demo" not in i.lower()]


def is_specific_model(model_id: str) -> bool:
    lowered = model_id.lower()
    return any(keyword.lower() in lowered for keyword in SPECIFIC_MODEL_KEYWORDS)


def exclude_specific_models(ids: Sequence[str], enabled: bool) -> list[str]:
    return [i for i in ids if not is_specific_model(i)] if enabled else list(ids)


def is_agent_model(model_id: str) -> bool:
    raw = model_id or ""
    lowered = raw.lower()
    for keyword in AGENT_MODEL_KEYWORDS:
        if keyword == "Dr":
            # Word start or CamelCase boundary: "Dr.Sai" / "OpenDrSai" match, "hydrogen" must not.
            if re.search(r"(?<![A-Za-z0-9])[Dd]r|[a-z]Dr", raw):
                return True
            continue
        if keyword.lower() in lowered:
            return True
    return False


def exclude_agent_models(ids: Sequence[str], enabled: bool) -> list[str]:
    return [i for i in ids if not is_agent_model(i)] if enabled else list(ids)


# ── Sorting ────────────────────────────────────────────────────────────────
def natural_key(value: str) -> tuple:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", value or "")
    )


def model_provider(model_id: str, record: Mapping[str, Any] | None = None) -> str:
    provider = (record or {}).get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip()
    slash = model_id.find("/")
    return model_id[:slash] if slash > 0 else "Other"


# The desktop shows only the first 50 models per provider by default
# (``DEFAULT_VISIBLE_PER_PROVIDER``) in payload order, so the ordering decides what
# a user sees without curating visibility. Sorting by provider name alone buried
# every Moonshot/OpenAI model behind HepAI's OCR/embedding utilities; this ranks
# conversational providers first and utility models last.
_UTILITY_HINTS = (
    "mineru", "bge", "whisper", "tts", "embedding", "segment", "nougat",
    "web_search", "rerank", "ocr", "hai-nougat", "hainougat",
)
_UNKNOWN_RANK = 11  # after every known vendor, before utility models
_PROVIDER_ORDER = {
    # The platform's own chat models lead (they are what `hepai/...` users run),
    # then the major external vendors; utility models sink regardless of provider.
    "hepai": 0, "deepseek-ai": 1, "anthropic": 2, "openai": 3, "moonshot": 4,
    "zhipu": 5, "aliyun": 6, "google": 7, "xiaomi": 8, "minimax": 9, "xai": 10,
}


def _provider_rank(*names: str) -> int:
    """Rank a provider label / id prefix against ``_PROVIDER_ORDER`` (8 = unknown).

    Catalogue ``provider`` labels and id prefixes disagree (``DeepSeek`` vs
    ``deepseek-ai``, ``Z.ai`` vs ``zhipu``), so both are matched and the best rank
    wins; prefix matching keeps future suffixes (``-ai``, ``-cloud``) in family.
    """
    best: int | None = None
    for raw in names:
        name = (raw or "").strip().lower()
        if not name:
            continue
        for key, rank in _PROVIDER_ORDER.items():
            if name == key or name.startswith(key) or key.startswith(name):
                best = rank if best is None else min(best, rank)
                break
    return _UNKNOWN_RANK if best is None else best


#: Manual limit fixes, applied after mapping: the HepAI-served id inherits the
#: context/output window of the vendor-hosted twin (the platform publishes the
#: 8192/2048 placeholder for it, which our repair would otherwise inflate).
CONTEXT_ALIASES = {
    "hepai/deepseek-v4.1-flash": "deepseek-ai/deepseek-v4.1-flash",
    # 100-token context on the platform row (K-unit placeholder with a 2048 output
    # cap, so the <=1024 repair rule cannot catch it).
    "hepai/deepseek-flash": "deepseek-ai/deepseek-flash",
}


def apply_context_aliases(models: list[dict[str, Any]]) -> None:
    by_id = {model["id"]: model for model in models}
    for target_id, source_id in CONTEXT_ALIASES.items():
        target, source = by_id.get(target_id), by_id.get(source_id)
        if not target or not source:
            continue
        # Context only: the twin's output cap (384k) is far beyond what the HepAI
        # deployment reserves, and max_tokens goes on the wire when the user has
        # not set one — copying it would turn every turn into a huge reservation.
        target["context_window"] = source["context_window"]


def sort_models(models: Sequence[dict[str, Any]], catalog: Mapping[str, Mapping[str, Any]],
                priority: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Order for the picker; ``priority`` (the configured model) always leads."""
    def key(model: dict[str, Any]) -> tuple:
        record = catalog.get(model["id"])
        provider = model_provider(model["id"], record)
        prefix = model["id"].split("/", 1)[0] if "/" in model["id"] else ""
        lowered = model["id"].lower()
        utility = 1 if any(hint in lowered for hint in _UTILITY_HINTS) else 0
        return (
            0 if model["id"] in priority else 1,
            utility,
            _provider_rank(provider, prefix),
            natural_key(provider),
            natural_key(model.get("name") or ""),
            natural_key(model["id"]),
        )

    return sorted(models, key=key)


# ── HTTP fetchers ──────────────────────────────────────────────────────────
def _get_json(url: str, *, headers: Mapping[str, str] | None = None, timeout: float = DETAIL_TIMEOUT) -> Any:
    request = urllib.request.Request(url, headers=dict(headers or {}))
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed HepAI hosts
        return json.loads(response.read().decode("utf-8"))


def page_rows(payload: Any) -> list[dict[str, Any]]:
    root = nested_record(payload) or {}
    data = root.get("data")
    container = nested_record(data) or {}
    if isinstance(data, list):
        rows = data
    else:
        rows = None
        for key in ("list", "items", "records", "results", "models"):
            if isinstance(container.get(key), list):
                rows = container[key]
                break
    if not isinstance(rows, list):
        raise ValueError("HepAI cloud model list returned no model array")
    return [row for row in rows if isinstance(row, dict)]


def fetch_cloud_models(timeout: float = DETAIL_TIMEOUT) -> list[dict[str, Any]]:
    """Public initial catalogue (no auth). Pricing and limits live here."""
    payload = _get_json(
        f"{HEPAI_CLOUD_MODELS_URL}?page=1&page_size=-1",
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in page_rows(payload):
        model_id = row.get("model_name") if isinstance(row.get("model_name"), str) else row.get("id")
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)
        records.append({**row, "id": model_id})
    return records


def fetch_online_models(timeout: float = 8.0) -> dict[str, bool | None]:
    """``runtime.online`` per model from the HAI catalogue; {} on any failure."""
    try:
        data = _get_json(HEPAI_MODEL_CATALOG_URL, timeout=timeout)
    except Exception:  # noqa: BLE001 - availability enrichment is best-effort
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    online: dict[str, bool | None] = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        runtime = item.get("runtime")
        value = runtime.get("online") if isinstance(runtime, dict) else None
        online[item["id"]] = value if isinstance(value, bool) else None
    return online


def exclude_offline_models(ids: Sequence[str], online: Mapping[str, bool | None]) -> list[str]:
    """Drop models whose live runtime status is unchecked-offline (with measured exemptions)."""
    if not online:
        return list(ids)
    return [model_id for model_id in ids
            if online.get(model_id) is not False or model_id in OFFLINE_MODEL_EXEMPTIONS]


def fetch_api_models(api_key: str | None, *, base_url: str = HEPAI_BASE_URL,
                     timeout: float = DETAIL_TIMEOUT) -> list[dict[str, Any]] | None:
    """``GET /apiv2/models`` — the authoritative key-scoped model list."""
    if not api_key:
        return None
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    payload = _get_json(f"{base_url.rstrip('/')}/models", headers=headers, timeout=timeout)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("HepAI /models returned no data array")
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]]


def fetch_model_detail(model_id: str, access_token: str, *, timeout: float = DETAIL_TIMEOUT) -> dict[str, Any] | None:
    payload = _get_json(
        f"{HEPAI_MODEL_DETAILS_URL}?model_name={urllib.parse.quote(model_id, safe='')}",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Cookie": f"token={access_token}",
            "Accept": "application/json",
        },
        timeout=timeout,
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    candidates = data if isinstance(data, list) else [data]
    for item in candidates:
        if isinstance(item, dict) and (item.get("id") == model_id or item.get("model_name") == model_id):
            return item
    return None


def fetch_model_details(
    model_ids: Sequence[str],
    access_token: str,
    *,
    concurrency: int = DETAIL_CONCURRENCY,
    timeout: float = DETAIL_TIMEOUT,
) -> list[dict[str, Any]]:
    """Website-SSO detail records, bounded concurrency, failures skipped."""
    ids = [i for i in model_ids if i]
    if not ids:
        return []
    records: list[dict[str, Any]] = []

    def one(model_id: str) -> dict[str, Any] | None:
        try:
            record = fetch_model_detail(model_id, access_token, timeout=timeout)
        except Exception:  # noqa: BLE001 - enrichment is optional
            return None
        return {**record, "id": model_id} if record else None

    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, len(ids)))) as pool:
        for record in pool.map(one, ids):
            if record:
                records.append(record)
    return records


# ── Discovery pipeline (index.ts :: discover) ──────────────────────────────
def discover(
    api_key: str | None,
    *,
    filter_specific: bool = True,
    filter_agent: bool = True,
    website_token: str | None = None,
    base_url: str = HEPAI_BASE_URL,
    priority: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the full registration order; returns (models, merged catalogue).

    ``models`` is already filtered, mapped and sorted — the caller only needs
    the ids for Hermes and the catalogue for pricing/limits.
    """
    api_records: list[dict[str, Any]] | None = None
    api_error: Exception | None = None
    if api_key:
        try:
            api_records = fetch_api_models(api_key, base_url=base_url)
        except Exception as exc:  # noqa: BLE001
            api_error = exc

    cloud_records: list[dict[str, Any]] = []
    cloud_error: Exception | None = None
    try:
        cloud_records = fetch_cloud_models()
    except Exception as exc:  # noqa: BLE001
        cloud_error = exc

    if api_records is None and cloud_error is not None:
        raise api_error or cloud_error

    ids = [r["id"] for r in (api_records if api_records is not None else cloud_records)]
    unique_ids = list(dict.fromkeys(ids))
    for extra_id in EXTRA_MODEL_IDS:
        if extra_id not in unique_ids:
            unique_ids.append(extra_id)

    details = fetch_model_details(unique_ids, website_token) if website_token else []
    catalog = merge_catalog_records(cloud_records, details, api_records or [])
    label_extra_models(catalog)

    named_ids = [i for i in unique_ids if has_display_name(catalog.get(i), i)]
    non_demo = exclude_demo_models(named_ids)
    deduplicated = exclude_unqualified_aliases(non_demo)
    deduplicated = [
        i for i in deduplicated
        if not is_test_model(i, catalog.get(i)) and i not in EXCLUDED_MODEL_IDS
    ]
    # Limit repair applies to the five-stage survivor set with both optional
    # class filters ON, regardless of the visibility switches.
    normalized_ids = set(exclude_agent_models(exclude_specific_models(deduplicated, True), True))
    visible = exclude_specific_models(deduplicated, filter_specific)
    visible = exclude_agent_models(visible, filter_agent)
    visible = exclude_offline_models(visible, fetch_online_models())

    models = [
        record_to_model(model_id, catalog.get(model_id), model_id in normalized_ids)
        for model_id in visible
    ]
    apply_context_aliases(models)
    return sort_models(models, catalog, priority), catalog


# ── Transport diagnostics (capabilities.ts) ────────────────────────────────
TRANSPORTS = ("responses", "chat", "anthropic")
PROBE_ENDPOINTS = ("responses", "chat/completions", "anthropic/v1/messages")


def build_probe_body(endpoint: str, model: str) -> dict[str, Any]:
    if endpoint == "responses":
        return {"model": model, "input": "Reply with OK", "max_output_tokens": 16, "stream": False}
    return {"model": model, "messages": [{"role": "user", "content": "Reply with OK"}],
            "max_tokens": 16, "stream": False}


def transport_for_endpoint(endpoint: str) -> str:
    return {"responses": "responses", "chat/completions": "chat"}.get(endpoint, "anthropic")


def ordered_transports(model_id: str, preferred: str | None = None) -> list[str]:
    native_first = (
        ["anthropic", "responses", "chat"]
        if re.search(r"(^|/)anthropic/|claude", model_id, re.IGNORECASE)
        else ["responses", "chat", "anthropic"]
    )
    if preferred:
        return [preferred] + [t for t in native_first if t != preferred]
    return native_first


#: OpenAI models measured to answer on HepAI ``/apiv2/responses``.
_OPENAI_RESPONSES_EXACT = frozenset({
    "gpt-5.4-pro", "gpt-5.5", "gpt-6-luna", "gpt-6-sol",
})
_OPENAI_RESPONSES_PREFIXES = ("gpt-5.6-", "gpt-6.1-", "gpt-6.2-", "gpt-6.3-")
#: OpenAI models measured as chat-only (``/responses`` → MODEL_INTERFACE_UNSUPPORTED).
_OPENAI_CHAT_ONLY = frozenset({
    "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "gpt-4o-mini", "gpt-6-astra",
})


def api_mode_for_model(model_id: str) -> str | None:
    """Route a model to its wire protocol on HepAI.

    Claude → Anthropic Messages; the measured responses-capable OpenAI models →
    OpenAI Responses; every other OpenAI model (including tested chat-only
    ``gpt-4.1*``, ``gpt-4o-mini``, ``gpt-6-astra``) and all non-OpenAI models →
    Chat Completions.
    """
    name = (model_id or "").strip().lower()
    if not name:
        return None
    if "claude" in name or name.startswith("anthropic/"):
        return "anthropic_messages"
    base = name.split("/", 1)[1] if name.startswith("openai/") else name
    if name.startswith("openai/") or base.startswith("gpt-"):
        if base in _OPENAI_CHAT_ONLY:
            return "chat_completions"
        if base in _OPENAI_RESPONSES_EXACT or base.startswith(_OPENAI_RESPONSES_PREFIXES):
            return "codex_responses"
        return "chat_completions"
    return "chat_completions"


def choose_supported_transport(model_id: str, results: Sequence[Mapping[str, Any]]) -> str | None:
    supported = {transport_for_endpoint(r["endpoint"]) for r in results if r.get("kind") == "supported"}
    return next((t for t in ordered_transports(model_id) if t in supported), None)


_KIND_PATTERNS = re.compile(
    r"model|not support|unsupported|not available|permission|模型.*不支持|不支持.*协议",
    re.IGNORECASE,
)


def classify_probe(endpoint: str, status: int, body: Any) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    detail = re.sub(r"\s+", " ", text or "")[:180]
    if 200 <= status < 300:
        return {"endpoint": endpoint, "kind": "supported", "status": status, "detail": "ok"}
    if status in (401, 403):
        return {"endpoint": endpoint, "kind": "auth-failed", "status": status, "detail": detail}
    if status >= 500:
        return {"endpoint": endpoint, "kind": "upstream-error", "status": status, "detail": detail}
    if _KIND_PATTERNS.search(text or ""):
        return {"endpoint": endpoint, "kind": "model-unsupported", "status": status, "detail": detail}
    if status in (404, 405):
        return {"endpoint": endpoint, "kind": "endpoint-missing", "status": status, "detail": detail}
    return {"endpoint": endpoint, "kind": "request-rejected", "status": status, "detail": detail}


_FALLBACK_MESSAGE = re.compile(
    r"responses?.*(?:unsupported|not supported|not found)|model.*(?:unsupported|not available)|模型.*不支持|不支持.*协议",
    re.IGNORECASE,
)


def should_fallback_status(status: int | None, message: str) -> bool:
    if status in (401, 403) or (status is not None and status >= 500):
        return False
    return status in (404, 405, 400, 422) or bool(_FALLBACK_MESSAGE.search(message or ""))
