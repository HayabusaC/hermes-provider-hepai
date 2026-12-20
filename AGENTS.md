# AGENTS.md — working on hermes-provider-hepai

This repository is a Hermes Agent **model-provider plugin** (`hepai-provider`) plus its companion standalone plugin (`hepai-portal/`). Keep both importable and tested with the stdlib only (plus Hermes host modules at runtime).

## Layout / invariants

- `plugin.yaml` (name `hepai-provider`, kind `model-provider`) + `__init__.py` (`HepAIProfile`, `hepai` instance) + `catalog.py` + `probe_cli.py`.
- `hepai-portal/` is a **separate** standalone plugin (must be copied to `$HERMES_HOME/plugins/hepai-portal/` or kept bundled in this plugin directory; `_ids_module()`/`_website_token()` resolve both layouts).
- Model IDs on the wire are **never rewritten** (`hepai/deepseek-v4.1-flash` stays as-is).
- Discovery order: `/apiv2/models` → cloud list fallback → `EXTRA_MODEL_IDS` (hidden callable models) → `cloud_models_details` enrichment → merge cloud → details → api → filters (name / demo / alias / test / Specific / Agent) → limit repair → mapping → sort.
- `Dr` is matched at word start or CamelCase boundary; test filter matches delimiter token `test` (not `latest`).
- Pricing is CNY: `CNY/M × model_pricing.discount_rate / 7` in the USD ledger (displayed as native CNY via × 7); support legacy flat fields and schema v3 `rates` objects. Never add `internal_reasoning` on top of `std_amounts.completion`.
- Settlement is fail-closed: exact `remarks.request_id` match, finite `payable_amount` required, idempotent write-back.
- Do not commit credentials (`.env`, `hepai-sso.json`, tokens); never log API keys.

## Tests

```bash
python -m unittest discover -s tests -v
python -m unittest discover -s hepai-portal/tests -v
python -m py_compile __init__.py catalog.py probe_cli.py hepai-portal/*.py
```

Live probes (`probe_cli.py`) make real billable 16-token requests — only run with a real key intentionally. Keep `README.md` / `README.zh-CN.md` / `MAINTENANCE.md` in sync when behavior or platform counts change.
