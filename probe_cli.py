"""HepAI transport diagnostics CLI.

Usage::

    python ~/.hermes/plugins/model-providers/hepai/probe_cli.py <model-id>

Sends one minimal non-streaming request to each of the three HepAI inference
endpoints (``responses``, ``chat/completions``, ``anthropic/v1/messages``),
classifies each result and prints the suggested transport in the plugin's
priority order. These are real, potentially billable requests capped at 16
output tokens. Routing and caches are never modified.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path


def _load_plugin():
    """Import this directory as a package so ``.catalog`` resolves."""
    here = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "_hepai_probe_plugin", here / "__init__.py", submodule_search_locations=[str(here)]
    )
    if spec is None or spec.loader is None:
        raise SystemExit("cannot load the HepAI provider plugin")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _api_key() -> str | None:
    key = (os.environ.get("HEPAI_API_KEY") or "").strip()
    if key:
        return key
    try:
        from hermes_cli.config import get_env_value_prefer_dotenv

        return (get_env_value_prefer_dotenv("HEPAI_API_KEY") or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip())
        return 2
    model = argv[1]
    key = _api_key()
    if not key:
        print("No HEPAI_API_KEY (env or ~/.hermes/.env).", file=sys.stderr)
        return 2
    plugin = _load_plugin()
    results = plugin.probe_transports(model, key)
    supported = [r for r in results if r["kind"] == "supported"]
    for result in results:
        print(f"{result['endpoint']}: {result['kind']} (HTTP {result['status']})")
        if result["kind"] != "supported" and result.get("detail"):
            print(f"    {result['detail']}")
    suggested = None
    if supported:
        from agent.transports import registered_api_modes  # noqa: F401 - host sanity check

        ordered = plugin.catalog.choose_supported_transport(model, results)
        suggested = ordered
    print(f"\nsuggested: {suggested or 'none'}")
    return 0 if supported else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
