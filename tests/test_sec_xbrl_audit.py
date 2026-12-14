"""Offline tests for SEC EDGAR XBRL + CrossFoot Audit MCP (0 external network calls)."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from src.main import run_actor_payload
from src.mcp_server import create_standby_http_server, handle_jsonrpc_message
from src.sec_client import SecFairAccessError, validate_user_agent
from src.xbrl_audit import (
    get_company_facts,
    period_diff_anomalies,
    provenance_audit,
    three_statement_reconcile,
)

FIXTURES_ROOT = Path(__file__).resolve().parent / "fixtures"
REAL_FILINGS_DIR = FIXTURES_ROOT / "real_filings"
FAIL_CLOSED_DIR = FIXTURES_ROOT / "fail_closed"

REAL_FILING_PATHS = sorted(REAL_FILINGS_DIR.glob("*.json"))


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero outbound network calls during pytest (allow only 127.0.0.1 loopback)."""
    orig_urlopen = urllib.request.urlopen

    def guarded_urlopen(req: Any, *args: Any, **kwargs: Any) -> Any:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if not (url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:")):
            raise AssertionError(f"Unexpected external network call in offline test: {url}")
        return orig_urlopen(req, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", guarded_urlopen)


def test_at_least_ten_real_sec_filings_present() -> None:
    assert len(REAL_FILING_PATHS) >= 10, f"Expected >= 10 real filings, found {len(REAL_FILING_PATHS)}"


@pytest.mark.parametrize("fixture_path", REAL_FILING_PATHS, ids=[p.stem for p in REAL_FILING_PATHS])
def test_real_sec_filings_reconcile_and_facts_extract(fixture_path: Path) -> None:
    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    target = payload["targetFiling"]

    facts_res = get_company_facts(company_facts=payload, accn=target["accn"])
    assert facts_res["verdict"] == "PASS"
    assert facts_res["factsCount"] >= 5

    rec_res = three_statement_reconcile(
        company_facts=payload,
        form=target["form"],
        accn=target["accn"],
        tolerance=1.0,
    )
    assert rec_res["checksTotal"] >= 2
    assert rec_res["provenance"]["total_assets"]["tag"] == "Assets"
    assert rec_res["provenance"]["total_assets"]["accn"] == target["accn"]
    # Note: TSLA reports Mezzanine / Redeemable Noncontrolling Interests between Liabilities and
    # StockholdersEquity, so Assets == LiabilitiesAndStockholdersEquity passes while Assets != L + SE.
    if payload["ticker"] == "TSLA":
        lse_checks = [c for c in rec_res["checks"] if c["id"] == "sec_assets_vs_liabilities_and_equity"]
        assert lse_checks and lse_checks[0]["passed"] is True
    else:
        assert rec_res["verdict"] == "PASS", f"{fixture_path.name} failed: {rec_res}"


def test_real_aapl_provenance_audit_passes_and_catches_hallucination() -> None:
    aapl_10k = json.loads((REAL_FILINGS_DIR / "AAPL_10-K_2026-09-26.json").read_text(encoding="utf-8"))
    accn = aapl_10k["targetFiling"]["accn"]
    end = aapl_10k["targetFiling"]["end"]
    assets_val = [
        x for x in aapl_10k["facts"]["us-gaap"]["Assets"]["units"]["USD"]
        if x["accn"] == accn and x["end"] == end
    ][-1]["val"]
    rev_val = [
        x for x in aapl_10k["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]
        if x["accn"] == accn and x["end"] == end
    ][-1]["val"]

    ok_res = provenance_audit(
        company_facts=aapl_10k,
        claims=[
            {"label": "Total Assets", "tag": "Assets", "value": assets_val, "unit": "USD", "accn": accn, "end": end},
            {"label": "Revenue", "tag": "RevenueFromContractWithCustomerExcludingAssessedTax", "value": rev_val, "unit": "USD", "accn": accn, "end": end},
        ],
    )
    assert ok_res["verdict"] == "PASS"
    assert ok_res["checksPassed"] == 2

    tampered = provenance_audit(
        company_facts=aapl_10k,
        claims=[
            {"label": "Total Assets", "tag": "Assets", "value": assets_val + 1000, "unit": "USD", "accn": accn, "end": end},
        ],
    )
    assert tampered["verdict"] == "FAIL"
    assert tampered["checksFailed"] == 1
    assert "numeric mismatch" in tampered["claimResults"][0]["reasons"][0]


def test_fail_closed_missing_required_tag() -> None:
    missing_payload = json.loads((FAIL_CLOSED_DIR / "missing_required_tag.json").read_text(encoding="utf-8"))
    rec = three_statement_reconcile(company_facts=missing_payload, form="10-K")
    assert rec["verdict"] == "FAIL"
    assert "revenue" in rec["missingRequiredRoles"]

    diff = period_diff_anomalies(
        company_facts=missing_payload,
        required_concepts=["Assets", "Revenues"],
    )
    assert diff["verdict"] == "FAIL"
    assert "Revenues" in diff["missingRequiredConcepts"]


def test_fail_closed_restated_period_detected() -> None:
    restated_payload = json.loads((FAIL_CLOSED_DIR / "restated_period_mismatch.json").read_text(encoding="utf-8"))
    res = period_diff_anomalies(company_facts=restated_payload, threshold_pct=50.0)
    assert res["verdict"] == "ANOMALY_DETECTED"
    assert len(res["restatements"]) == 1
    r0 = res["restatements"][0]
    assert r0["tag"] == "Revenues"
    assert r0["originalValue"] == "2400000000"
    assert r0["restatedValue"] == "2150000000"
    assert r0["delta"] == "-250000000"


def test_sec_user_agent_never_hardcoded_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(SecFairAccessError, match="Missing SEC fair-access User-Agent"):
        validate_user_agent(None)
    with pytest.raises(SecFairAccessError, match="contact email or URL"):
        validate_user_agent("NoContactBot/1.0")
    assert validate_user_agent("AuditTool/1.0 (ops@example.org)") == "AuditTool/1.0 (ops@example.org)"


def test_mcp_tools_list_and_standby_request_id_billing() -> None:
    charged_events: list[tuple[str, int, str | None, str | None]] = []

    async def mock_charge(
        event_name: str,
        count: int = 1,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        charged_events.append((event_name, count, request_id, idempotency_key))

    aapl_10k = json.loads((REAL_FILINGS_DIR / "AAPL_10-K_2026-09-26.json").read_text(encoding="utf-8"))
    httpd = create_standby_http_server("127.0.0.1", 0, charge_cb=mock_charge)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. GET /health
        req_h = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with urllib.request.urlopen(req_h, timeout=5) as resp:
            assert resp.status == 200
            hbody = json.loads(resp.read().decode("utf-8"))
            assert hbody["server"] == "sec-xbrl-audit-mcp"
            assert set(hbody["tools"]) == {
                "get_company_facts",
                "three_statement_reconcile",
                "period_diff_anomalies",
                "provenance_audit",
            }

        # 2. POST /mcp tools/call with X-Actor-Request-ID
        rpc = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "req-42",
                "method": "tools/call",
                "params": {
                    "name": "three_statement_reconcile",
                    "arguments": {
                        "company_facts": aapl_10k,
                        "form": "10-K",
                    },
                },
            }
        ).encode("utf-8")
        req_m = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=rpc,
            headers={
                "Content-Type": "application/json",
                "X-Actor-Request-ID": "apify-tenant-req-999",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_m, timeout=10) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
            assert body["result"]["isError"] is False
            assert body["result"]["structuredContent"]["verdict"] == "PASS"

        assert charged_events == [
            (
                "filing-reconcile",
                1,
                "apify-tenant-req-999",
                "apify-tenant-req-999:req-42:filing-reconcile",
            )
        ]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_batch_actor_payload_charges_actor_start_and_tool_event() -> None:
    charged: list[tuple[str, int]] = []

    async def mock_charge(event_name: str, count: int = 1) -> None:
        charged.append((event_name, count))

    msft_10k = json.loads((REAL_FILINGS_DIR / "MSFT_10-K_2026-06-30.json").read_text(encoding="utf-8"))
    res = asyncio.run(
        run_actor_payload(
            {
                "mode": "get_company_facts",
                "company_facts": msft_10k,
                "concepts": ["Assets", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"],
            },
            charge_cb=mock_charge,
        )
    )
    assert res["verdict"] == "PASS"
    assert charged == [("actor-start", 1), ("company-facts-fetch", 1)]
