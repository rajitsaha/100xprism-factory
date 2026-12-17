"""List-price helpers shared with 100xprism: fallback flagging and Codex counter validation."""

from __future__ import annotations

import unittest
from decimal import Decimal

from prism_factory import _prism_pricing as pricing


class PricingTests(unittest.TestCase):
    def test_rates_match_the_most_specific_pattern_and_flag_unknown_models(self):
        self.assertEqual(pricing.rates_for_model("claude-opus-5-5")[0]["input"], 4.0)
        self.assertEqual(pricing.rates_for_model("gpt-5.6-sol")[0]["input"], 4.0)  # not the broader gpt-5.6
        rates, fallback = pricing.rates_for_model("mystery-model")
        self.assertTrue(fallback)
        self.assertEqual(rates, pricing.rates_for_model(pricing.FALLBACK_KEY)[0])
        self.assertTrue(pricing.rates_for_model(None)[1])

    def test_cost_of_decimal_refuses_a_guess_when_asked(self):
        tokens = {"input": 1_000_000}
        self.assertIsNone(pricing.cost_of_decimal(tokens, "mystery-model", allow_fallback=False))
        self.assertEqual(pricing.cost_of_decimal(tokens, "claude-opus-5-5"), Decimal("4"))
        self.assertEqual(pricing.cost_of(tokens, "mystery-model"), 15.0)  # priced at the fallback rate

    def test_cost_by_model_counts_tokens_priced_with_fallback_rates(self):
        total, fallback = pricing.cost_by_model({
            "claude-opus-5-5": {"input": 1_000_000, "output": 0},
            "mystery-model": {"input": 1_000, "output": 2_000, "cache_read": 3, "cache_write": 4},
        })
        self.assertAlmostEqual(total, 4.0 + (1_000 * 15 + 2_000 * 75 + 3 * 1.5 + 4 * 18.75) / 1_000_000)
        self.assertEqual(fallback, 3_007)
        self.assertEqual(pricing.cost_by_model({}), (0.0, 0))

    def test_cost_breakdown_splits_by_token_purpose(self):
        out = pricing.cost_breakdown({"claude-opus-5-5": {"input": 1_000_000, "cache_read": 1_000_000},
                                      "claude-sonnet-5": {"output": 1_000_000}})
        self.assertEqual(out, {"input": 4.0, "output": 10.0, "cache_read": 0.2, "cache_write": 0.0})

    def test_codex_counters_reject_anything_but_non_negative_integers(self):
        self.assertIsNone(pricing.codex_counters(None))
        self.assertIsNone(pricing.codex_counters({"input_tokens": -1}))
        self.assertIsNone(pricing.codex_counters({"input_tokens": 1.5}))
        self.assertIsNone(pricing.codex_counters({"input_tokens": True}))  # a bool is not a count
        self.assertEqual(pricing.codex_counters({"input_tokens": 5}),
                         {"input_tokens": 5, "output_tokens": 0, "cached_input_tokens": 0, "cache_write_input_tokens": 0})

    def test_codex_input_is_split_into_uncached_reads_and_writes(self):
        self.assertEqual(pricing.normalize_codex_tokens({"input_tokens": 100, "output_tokens": 7,
                                                         "cached_input_tokens": 60, "cache_write_input_tokens": 10}),
                         {"input": 30, "output": 7, "cache_read": 60, "cache_write": 10})
        self.assertIsNone(pricing.normalize_codex_tokens({"input_tokens": 10, "cached_input_tokens": 11}))
        self.assertIsNone(pricing.normalize_codex_tokens("nope"))

    def test_codex_turn_economics(self):
        usage = {"input_tokens": 1_000_000, "output_tokens": 0}
        out = pricing.codex_turn_economics(usage, "gpt-5.6-sol")
        self.assertEqual(out["tokens"], {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0})
        self.assertEqual(Decimal(out["estimated_usd"]), Decimal(4))
        self.assertIsNone(pricing.codex_turn_economics(usage, "mystery-model")["estimated_usd"])  # never guessed
        self.assertIsNone(pricing.codex_turn_economics({"input_tokens": 1}, "gpt-5.6-sol"))  # no output count
        self.assertIsNone(pricing.codex_turn_economics(None, "gpt-5.6-sol"))
        self.assertIsNone(pricing.codex_turn_economics({"input_tokens": 1, "output_tokens": 0,
                                                        "cached_input_tokens": 2}, "gpt-5.6-sol"))


if __name__ == "__main__":
    unittest.main()
