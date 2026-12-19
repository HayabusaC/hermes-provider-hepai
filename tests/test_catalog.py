"""Acceptance tests for the HepAI catalogue.

Pins discovery, merge, filtering and price-mapping behaviour.

Run:  python -m unittest discover -s <plugin dir>/tests -v
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _load_catalog():
    spec = importlib.util.spec_from_file_location(
        "_hepai_catalog_under_test", _PLUGIN_DIR / "catalog.py"
    )
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RuntimeError("cannot load catalog.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


catalog = _load_catalog()


class DisplayNameTests(unittest.TestCase):
    def test_requires_non_empty_display_name_or_label(self) -> None:
        self.assertTrue(catalog.has_display_name({"display_name": "Model"}))
        self.assertTrue(catalog.has_display_name({"display_name": ["", "Model"]}))
        self.assertTrue(catalog.has_display_name({"display_name": None, "display_label": "Model label"}))
        self.assertFalse(catalog.has_display_name({"display_name": ""}))
        self.assertFalse(catalog.has_display_name({"display_name": []}))
        self.assertFalse(catalog.has_display_name({"display_label": ""}))
        self.assertFalse(catalog.has_display_name({"display_name": ["{}"], "display_label": " null "}))
        self.assertFalse(catalog.has_display_name({"display_name": "[]"}))
        self.assertFalse(catalog.has_display_name({"display_label": "UNDEFINED"}))
        self.assertEqual(
            catalog.record_to_model("model-a", {"display_name": ["{}", "Usable"]})["name"], "usable"
        )

    def test_exempt_ids_use_the_suffix_after_the_slash(self) -> None:
        self.assertTrue(catalog.has_display_name({"display_name": "{}"}, "anthropic/claude-fable-5-1"))
        self.assertTrue(catalog.has_display_name({"display_label": "null"}, "moonshot/kimi-k3"))
        self.assertEqual(
            catalog.record_to_model("anthropic/claude-fable-5-1", {"display_name": "{}"})["name"],
            "claude-fable-5-1",
        )
        self.assertEqual(
            catalog.record_to_model("moonshot/kimi-k3", {"display_label": "null"})["name"], "kimi-k3"
        )
        self.assertFalse(catalog.has_display_name({"display_name": "{}"}, "aliyun/qwen3.8-max"))
        self.assertFalse(catalog.has_display_name({"display_name": "{}"}, "Metadata_completion_model"))
        self.assertFalse(catalog.has_display_name({"display_label": "{}"}, "other/claude-fable-5-1"))
        self.assertFalse(catalog.has_display_name({"display_label": "{}"}, "Anthropic/claude-fable-5-1"))
        self.assertFalse(catalog.has_display_name({"display_name": "{}"}, "other/kimi-k3"))


class FilterTests(unittest.TestCase):
    def test_unqualified_alias_removed_when_exact_qualified_id_exists(self) -> None:
        self.assertEqual(
            catalog.exclude_unqualified_aliases(
                ["gpt-5.6-sol", "openai/gpt-5.6-sol", "other/gpt-5.6-sol", "GPT-5.6-sol", "standalone"]
            ),
            ["openai/gpt-5.6-sol", "other/gpt-5.6-sol", "GPT-5.6-sol", "standalone"],
        )

    def test_exemptions_survive_and_former_unqualified_exemption_is_gone(self) -> None:
        self.assertEqual(
            catalog.exclude_demo_models(["moonshot/kimi-k3", "anthropic/claude-fable-5-1", "demo-model"]),
            ["moonshot/kimi-k3", "anthropic/claude-fable-5-1"],
        )
        self.assertEqual(
            catalog.exclude_unqualified_aliases(
                ["Metadata_completion_model", "HepAI/Metadata_completion_model"]
            ),
            ["HepAI/Metadata_completion_model"],
        )

    def test_demo_is_case_insensitive(self) -> None:
        self.assertEqual(
            catalog.exclude_demo_models(["hepai/demo-model", "vendor/DeMoPreview", "vendor/model"]),
            ["vendor/model"],
        )

    def test_specific_keywords(self) -> None:
        for model_id in (
            "hepai/code-worker-v2-BOSS-8",
            "OClimax_Analysis_Agent",
            "hepai/Materials_Project_API",
            "hepai/add_number_tool",
            "hepai/ai-protein",
            "hepai/AlgorithmGeneration",
            "hepai/particle-spelling-variants",
            "Metadata_completion_model",
            "HepAI/Metadata_completion_model",
            "Auto-PWA",
        ):
            self.assertTrue(catalog.is_specific_model(model_id), model_id)
        self.assertFalse(catalog.is_specific_model("openai/gpt-5.6-sol"))

    def test_specific_filter_switch(self) -> None:
        ids = ["hepai/BESIIIEventSelector", "openai/gpt-5.6-sol", "XRD Sensor", "Metadata_completion_model"]
        self.assertEqual(catalog.exclude_specific_models(ids, False), ids)
        self.assertEqual(catalog.exclude_specific_models(ids, True), ["openai/gpt-5.6-sol"])

    def test_agent_keywords_and_switch(self) -> None:
        for model_id in ("DataAgent", "DocMaster", "hepai/drsai", "Your Explorer"):
            self.assertTrue(catalog.is_agent_model(model_id), model_id)
        self.assertFalse(catalog.is_agent_model("openai/gpt-5.6-sol"))
        ids = ["DataAgent", "openai/gpt-5.6-sol", "Your Explorer"]
        self.assertEqual(catalog.exclude_agent_models(ids, False), ids)
        self.assertEqual(catalog.exclude_agent_models(ids, True), ["openai/gpt-5.6-sol"])

    def test_filter_order_name_then_alias_then_demo(self) -> None:
        ids = ["model", "vendor/model"]
        index = catalog.index_catalog([
            {"id": "model", "display_name": "Usable model"},
            {"id": "vendor/model", "display_name": "{}"},
        ])
        named = [i for i in ids if catalog.has_display_name(index.get(i), i)]
        self.assertEqual(catalog.exclude_unqualified_aliases(named), ["model"])
        self.assertEqual(
            catalog.exclude_unqualified_aliases(catalog.exclude_demo_models(["model", "vendor/demo-model"])),
            ["model"],
        )


class MergeAndSortTests(unittest.TestCase):
    def test_sorts_by_catalog_provider_then_natural_name(self) -> None:
        records = catalog.index_catalog([
            {"id": "openai/model-10", "provider": "OpenAI", "display_label": "Model 10"},
            {"id": "openai/model-2", "provider": "OpenAI", "display_label": "Model 2"},
            {"id": "deepseek-ai/model", "provider": "DeepSeek", "display_label": "Model"},
        ])
        ids = ["openai/model-10", "other/model-b", "gpt-5", "openai/model-2", "deepseek-ai/model", "other/model-a"]
        models = [catalog.record_to_model(i, records.get(i)) for i in ids]
        self.assertEqual(
            [m["id"] for m in catalog.sort_models(models, records)],
            ["deepseek-ai/model", "openai/model-2", "openai/model-10", "gpt-5", "other/model-a", "other/model-b"],
        )  # deepseek-ai(0) < openai(2) < unknown(8); same rank keeps name order
        self.assertEqual([m["id"] for m in models], ids)

    def test_cloud_provider_survives_detail_without_provider(self) -> None:
        cloud = {"id": "zhipu/glm-5", "provider": "Zhipu", "display_label": "GLM 5"}
        details = {"id": "zhipu/glm-5", "provider": None, "display_name": "GLM 5.1"}
        merged = catalog.merge_catalog_records([cloud], [details], [])
        models = [
            catalog.record_to_model("zhipu/glm-5", merged.get("zhipu/glm-5")),
            catalog.record_to_model("other/model", {"provider": "Other"}),
        ]
        self.assertEqual([m["id"] for m in catalog.sort_models(models, merged)], ["zhipu/glm-5", "other/model"])
        self.assertEqual(models[0]["name"], "glm 5.1")

    def test_api_metadata_wins_over_details_and_cloud(self) -> None:
        model_id = "vendor/model"
        merged = catalog.merge_catalog_records(
            [{"id": model_id, "provider": "Cloud", "display_label": "Cloud name", "context_window": 32_000}],
            [{"id": model_id, "provider": "Website", "display_name": "Website name", "context_window": 64_000}],
            [{"id": model_id, "provider": "API", "display_label": "API name", "context_window": None}],
        )
        self.assertEqual(merged[model_id]["provider"], "API")
        self.assertEqual(merged[model_id]["display_label"], "API name")
        self.assertEqual(merged[model_id]["context_window"], 64_000)
        self.assertEqual(catalog.record_to_model(model_id, merged[model_id])["name"], "api name")

    def test_placeholder_display_name_does_not_erase_a_valid_one(self) -> None:
        model_id = "vendor/model"
        merged = catalog.merge_catalog_records(
            [{"id": model_id, "display_label": "Cloud name"}],
            [{"id": model_id, "display_name": "Website name"}],
            [{"id": model_id, "display_name": "{}", "display_label": " null "}],
        )
        self.assertEqual(catalog.record_to_model(model_id, merged[model_id])["name"], "website name")

    def test_model_id_breaks_display_name_ties(self) -> None:
        records = catalog.index_catalog([
            {"id": "vendor/z", "provider": "Vendor", "display_label": "Same name"},
            {"id": "vendor/a", "provider": "Vendor", "display_label": "Same name"},
        ])
        models = [catalog.record_to_model(i, records.get(i)) for i in ("vendor/z", "vendor/a")]
        self.assertEqual([m["id"] for m in catalog.sort_models(models, records)], ["vendor/a", "vendor/z"])


class PriceTests(unittest.TestCase):
    def test_verified_per_million_prices(self) -> None:
        model = catalog.record_to_model("anthropic/claude-sonnet-4-6", {
            "id": "anthropic/claude-sonnet-4-6",
            "display_label": "Anthropic: Claude Sonnet 4.6",
            "context_window": 1_000_000,
            "max_output_tokens": 128_000,
            "is_reasoning": {"mandatory": False, "supported_efforts": ["low", "high"]},
            "input_modalities": ["text", "image"],
            "input_price_per_mtoken": 22.68,
            "output_price_per_mtoken": 113.4,
        })
        self.assertEqual(model["name"], "anthropic: claude sonnet 4.6")  # names are lowercased
        self.assertTrue(model["reasoning"])
        self.assertEqual(model["input"], ["text", "image"])
        self.assertEqual(model["context_window"], 1_000_000)
        self.assertEqual(model["max_tokens"], 128_000)
        self.assertEqual(model["cost"], {"input": 3.24324, "output": 16.2162, "cache_read": 0, "cache_write": 0})

    def test_cache_prices_only_when_explicit(self) -> None:
        model = catalog.record_to_model("model-a", {
            "model_pricing": {"pricing_details": {
                "input_cost_per_million_tokens": "3",
                "output_cost_per_million_tokens": 15,
                "cache_creation_cost_per_million_tokens": 3.75,
                "cache_read_input_cost_per_million_tokens": 0.3,
            }},
        })
        self.assertEqual(model["cost"], {"input": 0.429, "output": 2.145, "cache_read": 0.0429, "cache_write": 0.53625})

    def test_discount_rate_applies_to_every_component(self) -> None:
        model = catalog.record_to_model("openai/gpt-5.6-sol", {
            "model_pricing": {
                "discount_rate": 0.3,
                "pricing_details": {
                    "input_cost_per_million_tokens": 28,
                    "output_cost_per_million_tokens": 140,
                    "cache_creation_cost_per_million_tokens": 35,
                    "cache_read_input_cost_per_million_tokens": 2.8,
                },
            },
        })
        self.assertEqual(model["cost"], {"input": 1.2012, "output": 6.006, "cache_read": 0.12012, "cache_write": 1.5015})

    def test_rounding_is_stable(self) -> None:
        model = catalog.record_to_model("model-a", {"input_price_per_mtoken": 1.2, "output_price_per_mtoken": 11.34})
        self.assertEqual(model["cost"]["input"], 0.1716)
        self.assertEqual(model["cost"]["output"], 1.62162)

    def test_schema_v3_rate_objects(self) -> None:
        model = catalog.record_to_model("hepai/deepseek-v4.1-flash", {
            "model_pricing": {
                "discount_rate": 0.3,
                "pricing_details": {
                    "schema_version": 3,
                    "rates": {
                        "input": {"price": "2", "per": 1_000_000, "unit": "token"},
                        "output": {"price": "8", "per": 1_000_000, "unit": "token"},
                        "input_cache_read": {"price": "0.04", "per": 1_000_000, "unit": "token"},
                        "input_cache_write": {"price": "2", "per": 1_000_000, "unit": "token"},
                    },
                },
            },
        })
        self.assertEqual(model["cost"], {
            "input": 0.0858, "output": 0.3432, "cache_read": 0.001716, "cache_write": 0.0858,
        })

    def test_no_invented_prices(self) -> None:
        model = catalog.record_to_model("model-a", {
            "context_window": None, "max_output_tokens": "unknown", "input_price_per_mtoken": -1,
        })
        self.assertEqual(model["context_window"], catalog.REQUIRED_CONTEXT_FALLBACK)
        self.assertEqual(model["max_tokens"], 32_768)
        self.assertEqual(model["cost"], {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})


class LimitRepairTests(unittest.TestCase):
    def test_placeholder_pair_is_repaired(self) -> None:
        placeholder = catalog.record_to_model(
            "vendor/model-without-catalog-reference",
            {"context_window": 8_192, "max_output_tokens": 2_048},
        )
        self.assertEqual(placeholder["context_window"], 128_000)
        self.assertEqual(placeholder["max_tokens"], 32_768)

    def test_missing_context_without_reference(self) -> None:
        model = catalog.record_to_model(
            "vendor/model-without-catalog-reference", {"max_output_tokens": 2_048}
        )
        self.assertEqual(model["context_window"], 128_000)
        self.assertEqual(model["max_tokens"], 32_768)

    def test_k_token_units(self) -> None:
        thousands = catalog.record_to_model("vendor/model", {"context_window": 128, "max_output_tokens": 64})
        self.assertEqual(thousands["context_window"], 128_000)
        self.assertEqual(thousands["max_tokens"], 64_000)

        inclusive = catalog.record_to_model("vendor/model", {"context_window": 1_024, "max_output_tokens": 384})
        self.assertEqual(inclusive["context_window"], 1_024_000)
        self.assertEqual(inclusive["max_tokens"], 384_000)

        mixed = catalog.record_to_model("vendor/model", {"context_window": 2_048, "max_output_tokens": 384})
        self.assertEqual(mixed["context_window"], 2_048)
        self.assertEqual(mixed["max_tokens"], 384)

    def test_filtered_class_keeps_raw_limits(self) -> None:
        model = catalog.record_to_model(
            "hepai/DataAgent", {"context_window": 8_192, "max_output_tokens": 2_048}, False
        )
        self.assertEqual(model["context_window"], 8_192)
        self.assertEqual(model["max_tokens"], 2_048)

    def test_nested_detail_limitations(self) -> None:
        model = catalog.record_to_model(
            "zhipu/glm-5.1", {"limitations": {"context_window": 200_000, "max_output_tokens": 32_000}}
        )
        self.assertEqual(model["context_window"], 200_000)
        self.assertEqual(model["max_tokens"], 32_000)

    def test_k_token_placeholder_prefers_local_registry(self) -> None:
        original = catalog._reference_limits
        try:
            catalog._reference_limits = lambda model_id: (262_144, 262_144)
            model = catalog.record_to_model("moonshot/kimi-k2.6", {"context_window": 256, "max_output_tokens": 256})
            self.assertEqual(model["context_window"], 262_144)
            self.assertEqual(model["max_tokens"], 262_144)

            catalog._reference_limits = lambda model_id: (1_000_000, 65_536)
            model = catalog.record_to_model("aliyun/qwen3.5-flash", {"context_window": 128, "max_output_tokens": 32})
            self.assertEqual(model["context_window"], 1_000_000)
            self.assertEqual(model["max_tokens"], 65_536)

            catalog._reference_limits = lambda model_id: (1_000_000, None)
            model = catalog.record_to_model("aliyun/qwen3.5-plus", {"context_window": 128, "max_output_tokens": 64})
            self.assertEqual(model["context_window"], 1_000_000)
            self.assertEqual(model["max_tokens"], 64_000)
        finally:
            catalog._reference_limits = original

    def test_zero_output_placeholder_gets_fallback_output(self) -> None:
        model = catalog.record_to_model("hepai/unknown-tiny", {"context_window": 100, "max_output_tokens": 0})
        self.assertEqual(model["context_window"], 100_000)
        self.assertEqual(model["max_tokens"], 32_768)


class TestModelFilterTests(unittest.TestCase):
    def test_test_token_filter(self) -> None:
        self.assertTrue(catalog.is_test_model("hepai/deepseek-flash-test"))
        self.assertTrue(catalog.is_test_model("deepseek-ai/deepseek-flash-test"))
        self.assertTrue(catalog.is_test_model("hai-test-llm"))
        self.assertFalse(catalog.is_test_model("hepai/bge-m3:latest"))
        self.assertFalse(catalog.is_test_model("hepai/deepseek-v4.1-flash"))
        self.assertTrue(catalog.is_test_model("vendor/x", {"display_label": "Model Test"}))
        self.assertTrue(catalog.is_test_model("vendor/x", {"display_name": ["Test-7B"]}))

    def test_routing_alias_excluded(self) -> None:
        self.assertIn("llm-vl-normal-auto", catalog.EXCLUDED_MODEL_IDS)
        self.assertNotIn("hepai/deepseek-v4.1-flash", catalog.EXCLUDED_MODEL_IDS)

    def test_offline_models_filtered_with_measured_exemption(self) -> None:
        ids = ["vendor/online", "vendor/offline", "hepai/bge-m3-hybrid", "vendor/unknown", "vendor/missing"]
        online = {
            "vendor/online": True,
            "vendor/offline": False,
            "hepai/bge-m3-hybrid": False,
            "vendor/unknown": None,
        }
        self.assertEqual(
            catalog.exclude_offline_models(ids, online),
            ["vendor/online", "hepai/bge-m3-hybrid", "vendor/unknown", "vendor/missing"],
        )
        self.assertEqual(catalog.exclude_offline_models(ids, {}), ids)

    def test_api_mode_for_model(self) -> None:
        self.assertEqual(catalog.api_mode_for_model("anthropic/claude-haiku-5-5"), "anthropic_messages")
        self.assertEqual(catalog.api_mode_for_model("claude-sonnet-5"), "anthropic_messages")
        for model in (
            "openai/gpt-5.4-pro", "gpt-5.4-pro", "openai/gpt-5.5",
            "openai/gpt-5.6-luna", "openai/gpt-5.6-sol", "openai/gpt-5.6-terra",
            "openai/gpt-6-luna", "openai/gpt-6-sol",
            "openai/gpt-6.1-sol", "openai/gpt-6.1-terra",
            "openai/gpt-6.2-astra", "openai/gpt-6.2-sol", "openai/gpt-6.3-astra",
        ):
            self.assertEqual(catalog.api_mode_for_model(model), "codex_responses", model)
        for model in (
            "openai/gpt-4.1", "openai/gpt-4.1-mini", "openai/gpt-4.1-nano",
            "openai/gpt-4o-mini", "openai/gpt-6-astra",
            "hepai/deepseek-v4.1-flash", "google/gemini-4-neon",
        ):
            self.assertEqual(catalog.api_mode_for_model(model), "chat_completions", model)

    def test_extra_models_get_labels(self) -> None:
        cat: dict = {}
        catalog.label_extra_models(cat)
        for model_id in catalog.EXTRA_MODEL_IDS:
            self.assertTrue(catalog.has_display_name(cat.get(model_id), model_id))

    def test_dr_keyword_does_not_match_inside_words(self) -> None:
        self.assertFalse(catalog.is_agent_model("google/gemini-4-hydrogen"))
        self.assertTrue(catalog.is_agent_model("hepai/drsai"))
        self.assertTrue(catalog.is_agent_model("My Dr.Sai"))
        self.assertTrue(catalog.is_agent_model("DrSai iPanda"))
        self.assertTrue(catalog.is_agent_model("hepai/DataAgent"))
        self.assertTrue(catalog.is_agent_model("OpenDrSai"))


class TransportTests(unittest.TestCase):
    def test_ordering_prefers_native_for_anthropic_ids(self) -> None:
        self.assertEqual(catalog.ordered_transports("anthropic/claude-sonnet-5"), ["anthropic", "responses", "chat"])
        self.assertEqual(catalog.ordered_transports("hepai/deepseek-v4.1-flash"), ["responses", "chat", "anthropic"])
        self.assertEqual(
            catalog.ordered_transports("hepai/deepseek-v4.1-flash", "chat"), ["chat", "responses", "anthropic"]
        )

    def test_fallback_status_matrix(self) -> None:
        self.assertFalse(catalog.should_fallback_status(401, ""))
        self.assertFalse(catalog.should_fallback_status(403, ""))
        self.assertFalse(catalog.should_fallback_status(503, ""))
        for status in (400, 404, 405, 422):
            self.assertTrue(catalog.should_fallback_status(status, ""))
        self.assertTrue(catalog.should_fallback_status(None, "模型不支持该协议"))

    def test_probe_classification(self) -> None:
        self.assertEqual(catalog.classify_probe("responses", 200, "{}")["kind"], "supported")
        self.assertEqual(catalog.classify_probe("responses", 401, "nope")["kind"], "auth-failed")
        self.assertEqual(catalog.classify_probe("responses", 500, "boom")["kind"], "upstream-error")
        self.assertEqual(catalog.classify_probe("chat/completions", 404, "404 page not found")["kind"], "endpoint-missing")
        self.assertEqual(catalog.classify_probe("chat/completions", 400, "model not supported")["kind"], "model-unsupported")
        self.assertEqual(catalog.classify_probe("chat/completions", 400, "bad temperature")["kind"], "request-rejected")

    def test_probe_body_shapes(self) -> None:
        self.assertEqual(catalog.build_probe_body("responses", "m")["max_output_tokens"], 16)
        self.assertEqual(catalog.build_probe_body("chat/completions", "m")["max_tokens"], 16)
        self.assertFalse(catalog.build_probe_body("responses", "m")["stream"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
