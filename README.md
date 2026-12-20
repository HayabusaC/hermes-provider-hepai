# HepAI provider for Hermes Agent

English | [简体中文](README.zh-CN.md)

[HepAI](https://ai.ihep.ac.cn) is the AI platform built by the Computing Center of the Institute of High Energy Physics (IHEP), Chinese Academy of Sciences, for particle physics, astrophysics, synchrotron radiation, neutron science, and accelerator science. It exposes mainstream LLMs plus scientific tools and agents through standards-compatible APIs.

This repository is the **Hermes Agent plugin** for HepAI. It registers the `hepai` model provider, discovers the models available to the current API key, merges catalogue/detail metadata, maps HepAI's CNY price sheet to USD, and ships the companion SSO + billing-settlement plugin (`hepai-portal/`). It uses a HepAI model API key for inference and discovery, and an optional website SSO session for model details and invoice settlement.

**HepAI API compatibility verified:** 2026-12-19 (see [MAINTENANCE.md](MAINTENANCE.md) for the ledger).

## HepAI links

- HepAI Portal: <https://ai.ihep.ac.cn>
- HepAI production API: <https://aiapi.ihep.ac.cn/apiv2>
- API docs: <https://aiapi.ihep.ac.cn/#/api-reference/docs> · <https://docs-ai.ihep.ac.cn/s/hai/doc/api-UticaXRzFe>
- HaiDDF source: <https://github.com/stcapo/hai-ddf>
- HepAI tutorial: <https://indico.ihep.ac.cn/event/30798/>

HepAI monetary values are CNY: catalogue prices, `original_price`, `discount_amount`, `payable_amount`, and all `cost_breakdown.*.cost`. The plugin stores USD-ledger values as `CNY / 7` so the fork's CNY display (`USD × 7`) recovers native CNY exactly. Token counts, IDs and `total_discount_rate` retain their original values.

## Repository layout

```text
__init__.py        HepAIProfile + provider hooks + get_usage_cost + probe_transports
catalog.py         discovery / merge / filters / price + limit mapping / probe classification
probe_cli.py       CLI diagnostics: 3 real 16-token probes on the three API endpoints
plugin.yaml        Hermes model-provider manifest (name: hepai-provider)
tests/             stdlib unittest acceptance matrix for catalog + filtering + pricing
hepai-portal/      companion standalone plugin: website SSO + invoice settlement
  __init__.py      CLI commands (/hepai-login|auth|settle|test|refresh|bill), worker, hooks
  billing.py       invoice normalisation + sidecar + authoritative cost write-back
  ids.py           x-request-id capture queue shared with the provider plugin
  portal.py        invoice client (exact remarks.request_id match, ±1 day window)
  sso.py           IHEP SSO browser capture + hai_refresh → JWT refresh
  tests/           billing parser unit tests
MAINTENANCE.md     live findings: catalogue / billing schema / platform metadata + overrides
install.sh         copy both plugins into $HERMES_HOME/plugins
```

## Quick start

Requirements: Hermes Agent with user plugins enabled, Python 3.11+, a HepAI model API key.

```bash
git clone https://github.com/HayabusaC/hermes-provider-hepai.git
cd hermes-provider-hepai
./install.sh                      # copies provider → ~/.hermes/plugins/model-providers/hepai
                                  # copies portal   → ~/.hermes/plugins/hepai-portal

# credentials (env or ~/.hermes/.env)
echo 'HEPAI_API_KEY=sk-...' >> ~/.hermes/.env

# website SSO for details + invoice settlement (optional, browser-based)
hermes hepai-login

# verify
hermes hepai-auth
hermes -z "hello" -m hepai/deepseek-v4.1-flash --provider hepai
```

Provider plugins under `plugins/model-providers/` are discovered automatically; the companion is a standalone plugin and must be enabled (`hermes plugins enable hepai-portal`, prompts if needed). On a **running** gateway/desktop process, changed plugin code or config only takes effect after that process reloads (provider snapshots swap on the next lookup; standalone plugin code needs a restart).

Manual installation without the script:

```bash
cp __init__.py catalog.py probe_cli.py plugin.yaml ~/.hermes/plugins/model-providers/hepai/
cp -r hepai-portal ~/.hermes/plugins/hepai-portal
```

## HepAI API surface

Model API and cloud-list use `https://aiapi.ihep.ac.cn`; website SSO, model details and billing use `https://ai.ihep.ac.cn`.

| Method | Host | Path | Auth | Purpose |
| --- | --- | --- | --- | --- |
| `GET` | `aiapi.ihep.ac.cn` | `/apiv2/models` | Model API key | Authoritative key-scoped model list |
| `GET` | `aiapi.ihep.ac.cn` | `/apiv2/portal/model/list_cloud_models?page=1&page_size=-1` | none | Public catalogue / metadata fallback |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/chat/completions` | Model API key | Chat Completions transport + probe |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/responses` | Model API key | Responses transport + probe |
| `POST` | `aiapi.ihep.ac.cn` | `/apiv2/anthropic/v1/messages` | Model API key | Anthropic transport + probe |
| `GET` | `ai.ihep.ac.cn` | `/oauth/ihep/login` | browser SSO session | Capture `hai_refresh` cookie |
| `POST` | `ai.ihep.ac.cn` | `/api/v1/auths/refresh` | `hai_refresh` cookie, `X-HAI-Session: 1` | Obtain / refresh website JWT |
| `GET` | `ai.ihep.ac.cn` | `/apiv2/portal/model/cloud_models_details?model_name=<id>` | Website token (Bearer + `token` cookie) | Per-model metadata (optional enrichment) |
| `POST` | `ai.ihep.ac.cn` | `/apiv2/portal/billing/invoke_records` | Website token | Invoice records / authoritative amounts |

## Credentials

| Credential | Used by | Storage |
| --- | --- | --- |
| HepAI model API key | provider: discovery + inference; provider hooks capture `x-request-id` | `HEPAI_API_KEY` in env or `~/.hermes/.env` |
| Website SSO (`hai_refresh`, JWT) | portal: `cloud_models_details` enrichment, invoice lookup, settlement | `~/.hermes/hepai-sso.json` (0600), refreshed 15 min before expiry |
| `HEPAI_WEBSITE_TOKEN` / `HEPAI_SSO_TOKEN` (optional) | provider detail enrichment override | env or `.env` |

The provider sends the model API key as `Authorization: Bearer`. The website token is sent to details/billing as Bearer + `token` cookie. The public cloud list is anonymous.

## Model discovery

Discovery (`catalog.py::discover`) runs when Hermes builds the model picker or `hermes hepai-refresh` / `hermes model-manager refresh` asks for the catalogue:

1. Read `GET /apiv2/models` with the model API key; its `data[].id` are authoritative. If it fails, IDs come from `list_cloud_models`.
2. Request `list_cloud_models?page=1&page_size=-1` once for metadata/filter fallback.
3. Deduplicate IDs, append pinned hidden models (`google/gemini-4-neon`, `google/gemini-4-carbon`, `google/gemini-4-hydrogen` — callable but absent from `/apiv2/models`; `cloud_models_details` reports them as `unregistered`), then fetch `cloud_models_details` per candidate (concurrency 8) when a website token is available.
4. Merge shallowly in `cloud list → website details → /apiv2/models` order; later non-null/non-empty fields win.
5. Filter in order: no valid display name → `demo` → unqualified duplicate alias → **test token** → **Specific** → **Agent**. Exact exemptions: `moonshot/kimi-k3`, `anthropic/claude-fable-5-1`.
6. Repair limits only for models passing all five filters (see below); map to Hermes model config (`record_to_model`); sort naturally by provider/name.

Current catalogue snapshot (2026-12-19): `/apiv2/models` 179 IDs → plugin `fetch_models()` **107** → Hermes picker/chat catalogue **100** (Hermes core removes 7 image-generation models). Details in [MAINTENANCE.md](MAINTENANCE.md).

### Filters and settings

Plugin settings live under `plugins.entries.hepai-provider.settings` (`providers.hepai` still works as a legacy fallback but triggers Hermes' unknown-key warning):

```yaml
plugins:
  entries:
    hepai-provider:
      settings:
        filters:
          filter_specific_models: true   # BOSS/COMET/HXMT/BESIII/HEPS/NRS/NPD/XRD/…
          filter_agent_models: true      # Agent/master/Dr/explorer
        pricing:
          discount_rate: 0.3             # account fallback only; catalogue discount wins when present
          cache_read_ratio: 0.02
          models:
            hepai/deepseek-v4.1-flash: 0.7
```

**Specific** keywords (case-insensitive substring on model id): `BOSS`, `COMET`, `Reconstruct`, `Sensor`, `HXMT`, `simulation`, `NRS`, `XRD`, `BESIII`, `HEPS`, `Metadata`, `xiwu`, `filter`, `OCLIMAX`, `NPD`, `Materials`, `analysis`, `number`, `protein`, `Algorithm`, `particle`, `PWA`.

**Agent** keywords: `Agent`, `master`, `Dr`, `explorer`. `Dr` matches at word start or CamelCase boundary (`Dr.Sai`, `OpenDrSai`, `drsai`) so `hydrogen` is not misclassified.

**Test filter** matches `test` as a delimiter-separated token in id/display name (`deepseek-flash-test`, `hai-test-llm`); it does **not** match `bge-m3:latest`.

Models whose IDs are in `catalog.EXTRA_MODEL_IDS` are pinned ahead of the live catalogue and get their bare-id display label when the platform has none.

### Limit and metadata mapping

| Hermes field | HepAI source / behaviour |
| --- | --- |
| `id` | `/apiv2/models.data[].id`, preserved verbatim |
| `name` | `display_name` → `display_label` → bare id for pinned extras; placeholders (`{}`, `[]`, `null`, `undefined`) invalid |
| `input` | `["text"]`, plus `"image"` when platform/cached modalities include it |
| `context_window` / `max_tokens` | `context_window` + `max_output_tokens` (nested `limitations` also read) |
| placeholder pair | `8192/2048` or K-token values `<1024` (e.g. `128`, `256`): first try Hermes' local models.dev registry (provider aliases `moonshot→moonshotai`, `aliyun→alibaba`, `zhipu→zhipuai`, `deepseek-ai→deepseek`); else ×1000 repair; missing output → `min(32768, ctx)` |
| `reasoning` | catalogue `reasoning` + models.dev metadata (capability overrides allowed from the model-manager plugin) |
| `cost` | CNY/M × `model_pricing.discount_rate` / 7 in the USD ledger (displayed as native CNY via × 7). Supports both legacy flat fields (`input_cost_per_million_tokens`) and schema v3 `rates: {input|output|input_cache_read|input_cache_write: {price, per, unit}}` |

Cache: `~/.hermes/cache/hepai-catalog.json` (TTL 6 h). Delete it (or run `hermes hepai-refresh`) to force discovery. `hepai-catalog.json`, `provider_models_cache.json` and `cloud_models_details` details may disagree on capability metadata — see [MAINTENANCE.md](MAINTENANCE.md) §2 for observed platform inconsistencies and the 58 manual overrides maintained in the separate `model-manager` plugin (`~/.hermes/plugin-data/model-manager/overrides.json`).

### Hidden/unlisted and unavailable models

- Hidden but **callable**: `google/gemini-4-neon`, `google/gemini-4-carbon`, `google/gemini-4-hydrogen` (unregistered, no catalogue entry; TTFB varies 8–70 s; use streaming / long timeout). Not `gemini-4-helium`, not effort variants.
- Catalogue entries marked `active` but `is_available=false` (61 observed, e.g. `openai/gpt-5.4`, `anthropic/claude-opus-4-5`, `google/gemini-3.8-flash`): calls return `403 model_forbidden: catalog_unavailable` — do not pin them.
- `minimax/MiniMax-M4`, `step-*` etc.: no records at all → `400 MODEL_UNAVAILABLE`.

## Pricing, cost estimation and settlement

### Estimate (provider)

`get_usage_cost` returns a `CostResult(status="estimated", source="provider_models_api")` priced from the catalogue (USD/M). When the catalogue has its own `model_pricing.discount_rate` it is applied once at mapping time and the configured `pricing.discount_rate` is ignored (no double discount); the account multiplier is only a fallback. Unpriced/free-only models return `None` so Hermes reports `unknown` rather than a dishonest `$0.00`. Catalogue prices are list prices: the invoice's `payable_amount` is authoritative.

### Authoritative settlement (companion `hepai-portal`)

1. Provider calls wrap the OpenAI client: every response's `x-request-id` / `x-trace-id` go to a shared JSONL queue (`~/.hermes/cache/hepai-billing/ids.jsonl`).
2. On each completed API call the portal hook consumes the id, enqueues a pending record (`pending.json`) and a daemon worker settles.
3. Settlement queries `POST /apiv2/portal/billing/invoke_records` over `requested_at ± 1 day`, accepting **only** an exact `remarks.request_id` (and `trace_id` when known) match; no heuristic matching.
4. `billing.settle_record` requires a finite `payable_amount`; stores `CNY / 7` in the USD ledger (displayed × 7 as native CNY); writes a sidecar `~/.hermes/cache/hepai-billing/<session>.json`; sets `sessions.actual_cost_usd` / `cost_status='actual'` / `cost_source='provider_cost_api'` once the session has no pending calls (idempotent SET, never double counts).

Observed billing JSON (verified 2026-12-19): `invoke_records` envelope unchanged (`items/total/page/page_size`); records keep old keys and add `api_key, duration, final_worker_address, funding_sources, retry_count, request_channel, resource_type, is_billing_failed, username`; `remarks` expanded to 53 fields; `std_amounts` adds audio/image/video/web_search/web_fetch keys. Legacy cache (1208 records) + live records both parse.

Commands:

```bash
hermes hepai-login                 # isolated Chromium, capture hai_refresh, exchange JWT
hermes hepai-auth                  # show SSO status; --cookie <hai_refresh> to import
hermes hepai-refresh               # re-run discovery (uses website details when logged in)
hermes hepai-settle                # settle pending calls now
hermes hepai-bill [--session S]    # show settled invoice totals per session
hermes hepai-test <model-id>       # 3-endpoint transport probe (16 tokens each)
```

SSO notes: access JWT lives 1 h; refresh cookie rotates on use and expires (HTTP 401 → run `hermes hepai-login` again). `~/.hermes/hepai-sso.json` must be valid JSON; the file is chmod 0600. `request-id` capture requires the companion `hepai-portal` to be discoverable — `_ids_module()`/`_website_token()` search (in order) the sibling source layout, `hepai-portal/` bundled inside this plugin directory, and `$HERMES_HOME/plugins/hepai-portal/`. After login, the worker retries pending calls with backoff; old entries that have no invoice in the ±1-day window remain pending and should be pruned if stale.

Measured rate card (invoices, 2026-10-29; `shency@ihep.ac.cn`): list input 2.00 / output 8.00 / cache-read 0.04 / cache-write 2.0 CNY per Mtok for `deepseek-v4.1-flash`; cache read 0.04 (2%), 0.35 (10%), 2.8 (10%) for haiku-5-5 / gpt-5.6-sol; account discount 0.30 (0.50 on some models), `total_discount_rate` often null → derive `payable_amount / original_price`. `internal_reasoning` is already inside `std_amounts.completion` — never add it again.

## Transports and diagnostics

Hermes resolves one `api_mode` per provider; this plugin pins `chat_completions` (verified live for models whose catalogue `api_types` omit chat completions). There is no per-request Responses → Chat → Anthropic retry ladder; run the probe when a model misbehaves:

```bash
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py hepai/deepseek-v4.1-flash
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py openai/gpt-5.6-sol
```

Each probe makes 3 real (billable) 16-token requests (responses / chat/completions / anthropic/v1/messages), classifies the outcome and prints the suggested transport; routing is not changed. `probe_transports()` is the library entry point.

## Known platform behaviour

- Throughput/stalls are shared-cluster dependent: decode ≈ 320–380 tok/s at 2k–500k context; occasional 0.1–1.2 s (sometimes longer) streaming stalls; TTFT grows with context (500k ≈ 20–30 s prefill, ~17–25k tok/s); reasoning tokens are **not** streamed as `reasoning_content` (their time folds into TTFT).
- Prefix caching works: 500k cached prompt TTFT drops to ~3 s. `cache_read` price 0.04 CNY/M for deepseek-v4.1-flash.
- `cloud_models_details` is per-name only (no list endpoint); hidden-model sweeps require candidate probing.
- Platform metadata can be missing/contradictory (`capabilities.input_modalities` vs top-level `input_modalities`, `category=text-generation` for OCR/segmentation tools, reasoning only inside `capabilities.reasoning` / `supported_parameters`). See `MAINTENANCE.md` for the complete per-model ledger and the 58 override entries applied by the `model-manager` dashboard plugin.
- `minimax/MiniMax-M4`, `step-*`, `gemini-4-helium` are not deployed (400 / 404).

## Configuration reference

```yaml
plugins:
  entries:
    hepai-provider:
      settings:
        filters:
          filter_specific_models: true
          filter_agent_models: true
        pricing:
          discount_rate: 0.3        # fallback only when catalogue has no per-model discount
          cache_read_ratio: 0.02    # used when a model has input price but no cache rate
          models: {}
```

Environment: `HEPAI_API_KEY`, optional `HEPAI_WEBSITE_TOKEN` / `HEPAI_SSO_TOKEN`, `HEPAI_SSO_CHROME` / `CHROME_PATH` (login browser), `HERMES_HOME`.

Files: `~/.hermes/cache/hepai-catalog.json` (catalogue), `~/.hermes/cache/hepai-billing/` (ids.jsonl, pending.json, per-session sidecars), `~/.hermes/cache/hepai-invoices.json` (invoice cache), `~/.hermes/hepai-sso.json`.

## Development and verification

```bash
# unit tests (stdlib)
python -m unittest discover -s tests -v
python -m unittest discover -s hepai-portal/tests -v

# syntax/lint check (optional)
python -m py_compile __init__.py catalog.py probe_cli.py hepai-portal/*.py

# live checks with a real key
hermes hepai-refresh
hermes hepai-auth
python ~/.hermes/plugins/model-providers/hepai/probe_cli.py hepai/deepseek-v4.1-flash
hermes -z "仅回答 ok" -m hepai/deepseek-v4.1-flash --provider hepai
```

Tests are offline and deterministic; live probes are opt-in and billable. When changing discovery/filtering, keep `tests/test_catalog.py` green and update `MAINTENANCE.md` counts when the platform shifts.

## Security

- Keep `.env` and `~/.hermes/hepai-sso.json` private (portal writes 0600); sidecars contain usage and CNY/USD amounts, never prompts or raw keys.
- `ids.jsonl`/`pending.json` hold request/trace IDs and session ids only.
- The OAuth/SSO flow opens an isolated Chromium profile; credentials stay in the browser. Never commit tokens.
- Settlement is fail-closed: a record without `payable_amount` is refused; no record is written back as authoritative unless the invoice matched by exact `request_id`.

## License

MIT (see [LICENSE](LICENSE)).
