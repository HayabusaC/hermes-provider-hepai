"""Acceptance tests for HepAI billing normalization.

The authoritative total is ``payable_amount × 0.143``, token groups come from
``standard_invoke_record`` before any breakdown, ``internal_reasoning`` merges
into the output bucket, and a record without ``payable_amount`` is refused.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_PLUGIN = Path(__file__).resolve().parent.parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_hepai_{name}_under_test", _PLUGIN / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


billing = _load("billing")


class StandardRecordTests(unittest.TestCase):
    def test_standard_invoke_record_is_authoritative(self) -> None:
        record = {
            "payable_amount": 0.031052,
            "original_price": 0.038815,
            "standard_invoke_record": {
                "input_tokens": 15118, "output_tokens": 102,
                "cache_read_tokens": 25344, "cache_write_tokens": 0, "reasoning_tokens": 22,
            },
            "billing_basis": {
                "total_discount_rate": 0.8,
                "cost_breakdown": {
                    "prompt": {"amount": 15118, "cost": 30236e-6},
                    "completion": {"amount": 102, "cost": 816e-6},
                    "internal_reasoning": {"amount": 22, "cost": 176e-6},
                    "input_cache_read": {"amount": 25344, "cost": 0},
                },
            },
        }
        out = billing.settle_record(record)
        self.assertEqual(out["usage"]["input"], 15118)
        # Invoice evidence: completion already contains the reasoning tokens
        # (110 of 163 on a measured call), so output is NOT completion+reasoning.
        self.assertEqual(out["usage"]["output"], 102)
        self.assertEqual(out["usage"]["reasoning"], 22)
        self.assertEqual(out["usage"]["cache_read"], 25344)
        self.assertEqual(out["usage"]["total"], 15118 + 102 + 25344)
        self.assertAlmostEqual(out["cost"]["total"], 0.031052 * 0.143, places=12)
        # component costs: CNY × discount rate × 0.143
        self.assertAlmostEqual(out["cost"]["input"], 30236e-6 * 0.8 * 0.143, places=12)
        self.assertAlmostEqual(out["cost"]["output"], (816e-6 + 176e-6) * 0.8 * 0.143, places=12)
        self.assertEqual(out["billing"]["total_discount_rate"], 0.8)
        self.assertEqual(out["billing"]["currency"], "USD")

    def test_missing_payable_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            billing.settle_record({"standard_invoke_record": {"input_tokens": 1, "output_tokens": 1}})

    def test_std_amounts_fall_back_when_standard_tokens_missing(self) -> None:
        record = {
            "payable_amount": 10,
            "billing_basis": {
                "usage": {"std_amounts": {"prompt": 1000, "completion": 200, "internal_reasoning": 50}},
                "cost_breakdown": {"prompt": {"cost": 2e-3}, "completion": {"cost": 1.6e-3}},
            },
        }
        out = billing.settle_record(record)
        self.assertEqual(out["usage"]["input"], 1000)
        self.assertEqual(out["usage"]["output"], 200)
        self.assertEqual(out["usage"]["reasoning"], 50)


class LegacyRecordTests(unittest.TestCase):
    def test_legacy_breakdown_requires_discount_rate(self) -> None:
        record = {
            "payable_amount": 1.0,
            "original_price": 2.0,
            "total_discount_rate": 0.5,
            "cost_breakdown": {
                "prompt": {"amount": 100, "cost": 200e-6},
                "completion": {"amount": 40, "cost": 320e-6},
                "internal_reasoning": {"amount": 10, "cost": 80e-6},
            },
        }
        out = billing.settle_record(record)
        self.assertEqual(out["usage"]["input"], 100)
        self.assertEqual(out["usage"]["output"], 40)
        self.assertEqual(out["usage"]["reasoning"], 10)
        self.assertAlmostEqual(out["cost"]["total"], 1.0 * 0.143, places=12)
        self.assertAlmostEqual(out["cost"]["input"], 200e-6 * 0.5 * 0.143, places=12)
        self.assertAlmostEqual(out["cost"]["output"], (320e-6 + 80e-6) * 0.5 * 0.143, places=12)

    def test_no_breakdown_and_no_standard_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            billing.settle_record({"payable_amount": 1.0})


class PortalDateTests(unittest.TestCase):
    def test_date_only_string(self) -> None:
        import datetime as dt

        portal = _load("portal")
        self.assertEqual(portal.portal_date(dt.datetime(2026, 10, 29, 17, 30)), "2026-10-29")
        self.assertEqual(portal.portal_date(dt.date(2026, 10, 29)), "2026-10-29")


if __name__ == "__main__":
    unittest.main(verbosity=2)
