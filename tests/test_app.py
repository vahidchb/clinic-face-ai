"""Unit tests for the pure logic in app.py — no gateway, no network.

Run:  python -m unittest discover -s tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402


class AmountTests(unittest.TestCase):
    def test_persian_digits(self):
        self.assertEqual(app._clean_amount("۲cc"), "2cc")

    def test_junk_is_dropped(self):
        self.assertEqual(app._clean_amount("lots please"), "")
        self.assertEqual(app._clean_amount(None), "")

    def test_ml_equals_cc(self):
        self.assertEqual(app._amount_number("1ml"), (1.0, "cc"))


class SimulatePromptTests(unittest.TestCase):
    def test_doctor_amount_rides_on_clause(self):
        prompt = app.build_simulate_prompt(
            [{"id": "lip-filler", "intensity": "ملایم", "amount": "2cc"}]
        )
        self.assertIn("(2cc)", prompt)

    def test_custom_point_location_is_in_prompt(self):
        prompt = app.build_simulate_prompt(
            [{"id": "cheek-filler", "intensity": "محسوس", "x": 62.4, "y": 55}]
        )
        self.assertIn("62% from the left", prompt)
        self.assertIn("55% from the top", prompt)

    def test_out_of_range_point_is_ignored(self):
        prompt = app.build_simulate_prompt(
            [{"id": "cheek-filler", "intensity": "محسوس", "x": 250, "y": -3}]
        )
        self.assertNotIn("doctor-marked point", prompt)

    def test_no_treatment_raises(self):
        with self.assertRaises(ValueError):
            app.build_simulate_prompt([])


class PhotoGateTests(unittest.TestCase):
    def test_not_an_image(self):
        self.assertEqual(app._photo_gate_error(b"demo"), "not_an_image")

    def test_tiny_png_rejected(self):
        png_header = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + (100).to_bytes(4, "big") + (100).to_bytes(4, "big")
        self.assertIsNotNone(app._photo_gate_error(png_header + b"\x00" * 20000))


class MergeTests(unittest.TestCase):
    def test_disagreement_flagged(self):
        first = app.demo_analysis()
        second = app.demo_analysis()
        second["glow_score"] = 30
        merged = app._merge_analyses(first, second)
        self.assertEqual(merged["agreement"], "low")
        self.assertEqual(merged["runs"], 2)


class RateLimitTests(unittest.TestCase):
    def test_cap_blocks_after_limit(self):
        class FakeClient:
            host = "203.0.113.9"

        class FakeRequest:
            client = FakeClient()

        app._rate_hits.clear()
        old = app.RATE_LIMITS["simulate"]
        app.RATE_LIMITS["simulate"] = 2
        try:
            self.assertFalse(app._rate_limited("simulate", FakeRequest()))
            self.assertFalse(app._rate_limited("simulate", FakeRequest()))
            self.assertTrue(app._rate_limited("simulate", FakeRequest()))
        finally:
            app.RATE_LIMITS["simulate"] = old
            app._rate_hits.clear()


if __name__ == "__main__":
    unittest.main()
