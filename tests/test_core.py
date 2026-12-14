"""Unit tests for the deterministic CrossFoot Decimal verification engine."""
from __future__ import annotations

import unittest
from decimal import Decimal

from src.verifier import (
    audit_source_provenance,
    normalize_unit,
    number_in_quote,
    parse_amount,
    quote_in_source,
    reconcile_three_statements,
    verify_table_crossfoot,
)


class TestBilingualParsers(unittest.TestCase):
    def test_parse_amount_accounting_and_bilingual_formats(self) -> None:
        self.assertEqual(parse_amount("1,234,567.89"), Decimal("1234567.89"))
        self.assertEqual(parse_amount("(1,234.50)"), Decimal("-1234.50"))
        self.assertEqual(parse_amount("($500.25)"), Decimal("-500.25"))
        self.assertEqual(parse_amount("￥８，８８８．１０"), Decimal("8888.10"))
        self.assertEqual(parse_amount("－42.5"), Decimal("-42.5"))
        self.assertEqual(parse_amount("—"), Decimal("0"))
        self.assertIsNone(parse_amount("12.5%"))
        self.assertIsNone(parse_amount("not-a-number"))

    def test_normalize_unit_bilingual_and_fail_closed(self) -> None:
        self.assertEqual(normalize_unit("RMB 百万元"), ("百万元", Decimal("1000000")))
        self.assertEqual(normalize_unit("USD millions"), ("millions", Decimal("1000000")))
        self.assertEqual(normalize_unit("万元"), ("万元", Decimal("10000")))
        self.assertEqual(normalize_unit("亿元"), ("亿元", Decimal("100000000")))
        self.assertEqual(normalize_unit("in USD thousands"), ("thousands", Decimal("1000")))
        # Fail-closed on unknown/ambiguous units
        self.assertEqual(normalize_unit("zillions"), (None, None))
        self.assertEqual(normalize_unit("bps"), (None, None))


class TestTableCrossFoot(unittest.TestCase):
    def test_valid_markdown_table_passes_rows_and_cols(self) -> None:
        md = """
        | Segment | Q1 | Q2 | Total |
        |:---|---:|---:|---:|
        | Cloud | 120.50 | 135.25 | 255.75 |
        | Hardware | 80.00 | (10.00) | 70.00 |
        | Total | 200.50 | 125.25 | 325.75 |
        """
        res = verify_table_crossfoot(markdown_table=md)
        self.assertEqual(res["verdict"], "PASS")
        self.assertEqual(res["checksFailed"], 0)
        # 3 column checks (Q1, Q2, Total) + 3 row checks (Cloud, Hardware, Total)
        self.assertEqual(res["checksTotal"], 6)
        self.assertEqual(res["checksPassed"], 6)

    def test_tampered_markdown_table_caught_with_exact_decimal_delta(self) -> None:
        md = """
        | 项目 | 2025年 | 2026年 | 合计 |
        |:---|---:|---:|---:|
        | 营业收入 | 1,000.10 | 1,200.20 | 2,200.30 |
        | 其他业务 | 50.05 | 49.95 | 100.00 |
        | 合计 | 1,050.15 | 1,250.99 | 2,300.30 |
        """
        res = verify_table_crossfoot(markdown_table=md, tolerance=Decimal("0.01"))
        self.assertEqual(res["verdict"], "FAIL")
        # 2026年 column sum is 1250.15 vs stated 1250.99 (delta +0.84) AND Total row horizontal sum fails
        self.assertEqual(res["checksFailed"], 2)
        col_err = [d for d in res["discrepancies"] if d["checkType"] == "column_foot"][0]
        self.assertEqual(col_err["computed"], "1250.15")
        self.assertEqual(col_err["stated"], "1250.99")
        self.assertEqual(col_err["delta"], "0.84")

    def test_csv_input_rounding_tolerance(self) -> None:
        csv_text = "Item,FY25,FY26\nA,10.004,20.004\nB,10.004,20.004\nTotal,20.01,40.01\n"
        res_pass = verify_table_crossfoot(csv_text=csv_text, tolerance=0.01)
        self.assertEqual(res_pass["verdict"], "PASS")
        res_strict = verify_table_crossfoot(csv_text=csv_text, tolerance=0.001)
        self.assertEqual(res_strict["verdict"], "FAIL")


class TestThreeStatementReconciliation(unittest.TestCase):
    def test_balanced_mixed_unit_statements_pass(self) -> None:
        # Mix RMB 百万元 (default) with one item reported in 亿元!
        facts = {
            "current_assets": "1,200.00",
            "non_current_assets": "2,800.00",
            "total_assets": {"value": "40.00", "unit": "亿元"},  # 40亿 == 4,000百万
            "current_liabilities": "900.00",
            "non_current_liabilities": "1,100.00",
            "total_liabilities": "2,000.00",
            "total_equity": "2,000.00",
            "revenue": "1,500.00",
            "cost_of_revenue": "950.00",
            "gross_profit": "550.00",
            "operating_cf": "320.00",
            "investing_cf": "(180.00)",
            "financing_cf": "(40.00)",
            "fx_effect_on_cash": "5.00",
            "net_change_in_cash": "105.00",
            "beginning_cash": "500.00",
            "ending_cash": "605.00",
            "bs_cash_and_equivalents": "595.00",
            "restricted_cash": "10.00",
        }
        res = reconcile_three_statements(facts=facts, default_unit="RMB 百万元")
        self.assertEqual(res["verdict"], "PASS")
        self.assertEqual(res["checksFailed"], 0)
        self.assertEqual(res["checksPassed"], 7)

    def test_balance_sheet_and_cash_tieout_breach_detected(self) -> None:
        facts = {
            "total_assets": 1000,
            "total_liabilities": 600,
            "total_equity": 350,  # Imbalance of +50
            "bs_cash_and_equivalents": 200,
            "ending_cash": 215,  # Cash tie-out breach of -15
        }
        res = reconcile_three_statements(facts=facts, default_unit="USD millions")
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["checksFailed"], 2)
        ids = {c["id"]: c for c in res["checks"]}
        self.assertFalse(ids["bs_accounting_equation"]["passed"])
        self.assertEqual(ids["bs_accounting_equation"]["varianceInDefaultUnit"], "50")
        self.assertFalse(ids["cross_bs_cf_cash_tieout"]["passed"])
        self.assertEqual(ids["cross_bs_cf_cash_tieout"]["varianceInDefaultUnit"], "-15")

    def test_unsupported_unit_fails_closed(self) -> None:
        res = reconcile_three_statements(
            facts={"total_assets": {"value": 100, "unit": "mystery_units"}},
            default_unit="USD millions",
        )
        self.assertEqual(res["verdict"], "FAIL")
        self.assertTrue(res["errors"])


class TestProvenanceGate(unittest.TestCase):
    def test_blocks_hallucinated_numbers_and_fabricated_quotes(self) -> None:
        source = (
            "Consolidated Balance Sheet (in RMB millions)\n"
            "Total assets | 12,450.80\n"
            "Cash and cash equivalents | 3,120.00\n"
            "Net cash used in investing activities | (480.50)\n"
        )
        claims = [
            # Valid positive
            {
                "field": "total_assets",
                "value_text": "12,450.80",
                "unit": "RMB millions",
                "quote": "Total assets | 12,450.80",
            },
            # Valid accounting negative parentheses matching signed value
            {
                "field": "investing_cf",
                "value_text": "-480.50",
                "unit": "millions",
                "quote": "Net cash used in investing activities | (480.50)",
            },
            # Hallucinated digit not in quote
            {
                "field": "bs_cash_and_equivalents",
                "value_text": "3,999.00",
                "unit": "millions",
                "quote": "Cash and cash equivalents | 3,120.00",
            },
            # Fabricated quote not in source document
            {
                "field": "revenue",
                "value_text": "8,888.00",
                "unit": "millions",
                "quote": "Total revenue | 8,888.00",
            },
            # Duplicate role interception
            {
                "field": "total_assets",
                "value_text": "12,450.80",
                "unit": "millions",
                "quote": "Total assets | 12,450.80",
            },
        ]
        res = audit_source_provenance(source_text=source, claims=claims)
        self.assertEqual(res["verdict"], "FAIL")
        self.assertEqual(res["checksPassed"], 2)
        self.assertEqual(res["hallucinationsBlocked"], 3)
        reasons = {r["reason"] for r in res["rejectedClaims"]}
        self.assertEqual(
            reasons,
            {"number_not_in_quote", "quote_not_in_source_document", "duplicate_field"},
        )
        self.assertTrue(number_in_quote("-480.50", "(480.50)"))
        self.assertTrue(quote_in_source("Total assets 12,450.80", source))


if __name__ == "__main__":
    unittest.main()
