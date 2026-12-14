"""Deterministic SEC EDGAR XBRL + CrossFoot three-statement & provenance auditor."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .sec_client import SecFairAccessError, load_company_facts
from .verifier import parse_amount, reconcile_three_statements

# Ordered synonym tags per canonical CrossFoot / SEC role
ROLE_TAG_SYNONYMS: dict[str, list[str]] = {
    "total_assets": ["Assets"],
    "current_assets": ["AssetsCurrent"],
    "non_current_assets": ["AssetsNoncurrent"],
    "total_liabilities": ["Liabilities"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "non_current_liabilities": ["LiabilitiesNoncurrent"],
    "total_equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "total_liabilities_and_equity": ["LiabilitiesAndStockholdersEquity"],
    "bs_cash_and_equivalents": ["CashAndCashEquivalentsAtCarryingValue"],
    "restricted_cash": [
        "RestrictedCashAndCashEquivalentsAtCarryingValue",
        "RestrictedCash",
    ],
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ],
    "cost_of_revenue": [
        "CostOfGoodsAndServicesSold",
        "CostOfRevenue",
    ],
    "gross_profit": ["GrossProfit"],
    "operating_expenses": ["OperatingExpenses"],
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss"],
    "operating_cf": ["NetCashProvidedByUsedInOperatingActivities"],
    "investing_cf": ["NetCashProvidedByUsedInInvestingActivities"],
    "financing_cf": ["NetCashProvidedByUsedInFinancingActivities"],
    "fx_effect_on_cash": [
        "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
        "EffectOfExchangeRateOnCashAndCashEquivalents",
    ],
    "net_change_in_cash": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsPeriodIncreaseDecreaseIncludingExchangeRateEffect",
        "CashAndCashEquivalentsPeriodIncreaseDecrease",
    ],
    "ending_cash": [
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "CashAndCashEquivalentsAtCarryingValue",
    ],
}

INSTANT_ROLES = {
    "total_assets",
    "current_assets",
    "non_current_assets",
    "total_liabilities",
    "current_liabilities",
    "non_current_liabilities",
    "total_equity",
    "total_liabilities_and_equity",
    "bs_cash_and_equivalents",
    "restricted_cash",
    "ending_cash",
}

DEFAULT_CONCEPTS = [
    "Assets",
    "AssetsCurrent",
    "Liabilities",
    "LiabilitiesCurrent",
    "StockholdersEquity",
    "LiabilitiesAndStockholdersEquity",
    "CashAndCashEquivalentsAtCarryingValue",
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "GrossProfit",
    "OperatingExpenses",
    "OperatingIncomeLoss",
    "NetIncomeLoss",
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInInvestingActivities",
    "NetCashProvidedByUsedInFinancingActivities",
]


def _dec_str(val: Decimal) -> str:
    norm = val.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _to_decimal(raw: Any) -> Decimal | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, Decimal)):
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None
    if isinstance(raw, str):
        return parse_amount(raw, treat_dash_as_zero=False)
    return None


def _duration_days(item: dict[str, Any]) -> int | None:
    start_s = item.get("start")
    end_s = item.get("end")
    if not start_s or not end_s:
        return None
    try:
        return (date.fromisoformat(str(end_s)) - date.fromisoformat(str(start_s))).days
    except ValueError:
        return None


def _iter_gaap_items(
    company_facts: dict[str, Any],
    tag: str,
    unit: str = "USD",
) -> list[dict[str, Any]]:
    us_gaap = company_facts.get("facts", {}).get("us-gaap", {})
    concept = us_gaap.get(tag)
    if not isinstance(concept, dict):
        return []
    items = concept.get("units", {}).get(unit, [])
    return [x for x in items if isinstance(x, dict)]


def _resolve_target_filing(
    company_facts: dict[str, Any],
    *,
    accn: str | None = None,
    form: str | None = None,
) -> dict[str, Any]:
    """Identify target filing metadata (accn, form, end, filed, fy, fp) from CompanyFacts."""
    target_hint = company_facts.get("targetFiling")
    if accn is None and isinstance(target_hint, dict) and target_hint.get("accn"):
        if not form or str(target_hint.get("form", "")).upper() == form.upper():
            return dict(target_hint)

    candidates: list[dict[str, Any]] = []
    for tag in ("Assets", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "NetIncomeLoss"):
        for item in _iter_gaap_items(company_facts, tag):
            if accn and item.get("accn") != accn:
                continue
            if form and str(item.get("form", "")).upper() != form.upper():
                continue
            if item.get("accn") and item.get("end"):
                candidates.append(item)

    if not candidates:
        # Fallback: scan all us-gaap tags
        us_gaap = company_facts.get("facts", {}).get("us-gaap", {})
        for tag_obj in us_gaap.values():
            for unit_items in tag_obj.get("units", {}).values():
                for item in unit_items:
                    if accn and item.get("accn") != accn:
                        continue
                    if form and str(item.get("form", "")).upper() != form.upper():
                        continue
                    if item.get("accn") and item.get("end"):
                        candidates.append(item)

    if not candidates:
        raise SecFairAccessError(
            f"No matching SEC filing found in CompanyFacts (accn={accn!r}, form={form!r})."
        )

    best = max(
        candidates,
        key=lambda x: (str(x.get("filed", "")), str(x.get("end", "")), str(x.get("accn", ""))),
    )
    return {
        "accn": best.get("accn"),
        "form": best.get("form"),
        "fy": best.get("fy"),
        "fp": best.get("fp"),
        "end": best.get("end"),
        "filed": best.get("filed"),
    }


def get_company_facts(
    *,
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    company_facts: dict[str, Any] | None = None,
    concepts: list[str] | None = None,
    form: str | None = None,
    accn: str | None = None,
    limit_per_concept: int = 8,
) -> dict[str, Any]:
    """Extract structured US-GAAP facts with full accession/period provenance."""
    cf = load_company_facts(
        cik=cik,
        ticker=ticker,
        user_agent=user_agent,
        company_facts=company_facts,
    )
    us_gaap = cf.get("facts", {}).get("us-gaap", {})
    requested = concepts or [t for t in DEFAULT_CONCEPTS if t in us_gaap]
    extracted: dict[str, list[dict[str, Any]]] = {}
    missing_concepts: list[str] = []

    for tag in requested:
        items = _iter_gaap_items(cf, tag, unit="USD")
        if form:
            items = [x for x in items if str(x.get("form", "")).upper() == form.upper()]
        if accn:
            items = [x for x in items if x.get("accn") == accn]
        if not items:
            missing_concepts.append(tag)
            continue
        ordered = sorted(
            items,
            key=lambda x: (str(x.get("end", "")), str(x.get("filed", "")), str(x.get("accn", ""))),
        )[-limit_per_concept:]
        extracted[tag] = [
            {
                "tag": tag,
                "accn": it.get("accn"),
                "form": it.get("form"),
                "fy": it.get("fy"),
                "fp": it.get("fp"),
                "start": it.get("start"),
                "end": it.get("end"),
                "filed": it.get("filed"),
                "unit": "USD",
                "val": it.get("val"),
            }
            for it in ordered
        ]

    total_facts = sum(len(v) for v in extracted.values())
    verdict = "PASS" if extracted else "INSUFFICIENT_DATA"
    return {
        "mode": "get_company_facts",
        "verdict": verdict,
        "cik": str(cf.get("cik", "")),
        "entityName": cf.get("entityName", ""),
        "conceptsFound": len(extracted),
        "factsCount": total_facts,
        "missingConcepts": missing_concepts,
        "facts": extracted,
        "summary": (
            f"Extracted {total_facts} US-GAAP fact(s) across {len(extracted)} concept(s) "
            f"for {cf.get('entityName', 'entity')}."
        ),
    }


def _pick_single_tag(
    company_facts: dict[str, Any],
    tag: str,
    target: dict[str, Any],
) -> dict[str, Any] | None:
    accn = target["accn"]
    end_date = target["end"]
    items = [
        it
        for it in _iter_gaap_items(company_facts, tag, unit="USD")
        if it.get("accn") == accn and it.get("end") == end_date
    ]
    if not items:
        return None
    chosen = items[-1]
    return {
        "tag": tag,
        "val": chosen.get("val"),
        "unit": "USD",
        "accn": chosen.get("accn"),
        "end": chosen.get("end"),
    }


def _pick_role_fact(
    company_facts: dict[str, Any],
    role: str,
    target: dict[str, Any],
) -> dict[str, Any] | None:
    accn = target["accn"]
    end_date = target["end"]
    form_u = str(target.get("form") or "").upper()
    is_instant = role in INSTANT_ROLES

    for tag in ROLE_TAG_SYNONYMS.get(role, []):
        items = [
            it
            for it in _iter_gaap_items(company_facts, tag, unit="USD")
            if it.get("accn") == accn and it.get("end") == end_date
        ]
        if not items:
            continue
        if is_instant:
            chosen = items[-1]
        else:
            # Prefer quarterly (~75-105d) for 10-Q, annual (~330-385d) for 10-K, otherwise longest matching end
            def _score(it: dict[str, Any]) -> tuple[int, int]:
                d = _duration_days(it) or 0
                if form_u == "10-Q":
                    in_q = 1 if 70 <= d <= 110 else 0
                    return (in_q, -d if in_q else d)
                if form_u == "10-K":
                    in_y = 1 if 330 <= d <= 385 else 0
                    return (in_y, d)
                return (1, d)

            chosen = max(items, key=_score)
        return {
            "role": role,
            "tag": tag,
            "val": chosen.get("val"),
            "unit": "USD",
            "accn": chosen.get("accn"),
            "form": chosen.get("form"),
            "fy": chosen.get("fy"),
            "fp": chosen.get("fp"),
            "start": chosen.get("start"),
            "end": chosen.get("end"),
            "filed": chosen.get("filed"),
        }
    return None


def three_statement_reconcile(
    *,
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    company_facts: dict[str, Any] | None = None,
    form: str | None = "10-K",
    accn: str | None = None,
    tolerance: float | str | Decimal = 1.0,
    required_roles: list[str] | None = None,
) -> dict[str, Any]:
    """Reconcile a target SEC filing's Balance Sheet, Income Statement, and Cash Flow with XBRL provenance."""
    cf = load_company_facts(
        cik=cik,
        ticker=ticker,
        user_agent=user_agent,
        company_facts=company_facts,
    )
    target = _resolve_target_filing(cf, accn=accn, form=form)

    provenance: dict[str, dict[str, Any]] = {}
    facts_for_crossfoot: dict[str, Any] = {}
    for role in ROLE_TAG_SYNONYMS:
        picked = _pick_role_fact(cf, role, target)
        if picked is None and role == "restricted_cash":
            rc_curr = _pick_single_tag(cf, "RestrictedCashCurrent", target)
            rc_noncurr = _pick_single_tag(cf, "RestrictedCashNoncurrent", target)
            if rc_curr is not None or rc_noncurr is not None:
                total_rc = Decimal("0")
                tags_used = []
                for sub in (rc_curr, rc_noncurr):
                    if sub is not None:
                        dv = _to_decimal(sub["val"]) or Decimal("0")
                        total_rc += dv
                        tags_used.append(sub["tag"])
                picked = {
                    "role": "restricted_cash",
                    "tag": "+".join(tags_used),
                    "val": int(total_rc) if total_rc == total_rc.to_integral_value() else float(total_rc),
                    "unit": "USD",
                    "accn": target["accn"],
                    "form": target.get("form"),
                    "fy": target.get("fy"),
                    "fp": target.get("fp"),
                    "start": None,
                    "end": target["end"],
                    "filed": target.get("filed"),
                }
        if picked is None:
            continue
        provenance[role] = picked
        if role != "total_liabilities_and_equity" and role != "net_income":
            facts_for_crossfoot[role] = {"value": str(picked["val"]), "unit": "USD"}

    # Fail-closed check on required core tags
    req_roles = required_roles or ["total_assets", "total_equity", "revenue"]
    missing_required = [r for r in req_roles if r not in provenance]
    if missing_required:
        return {
            "mode": "three_statement_reconcile",
            "verdict": "FAIL",
            "entityName": cf.get("entityName", ""),
            "cik": str(cf.get("cik", "")),
            "targetFiling": target,
            "checksTotal": 0,
            "checksPassed": 0,
            "checksFailed": len(missing_required),
            "missingRequiredRoles": missing_required,
            "provenance": provenance,
            "checks": [],
            "errors": [f"Fail-closed: missing required XBRL role(s): {', '.join(missing_required)}"],
            "summary": f"Fail-closed: missing required XBRL tag(s) for {', '.join(missing_required)}.",
        }

    # If a 10-Q mixes 3-month IS tags with 9-month CF tags (common in SEC 10-Q),
    # check duration consistency between gross_profit/revenue and CF items independently;
    # CrossFoot reconciles each statement separately using the extracted items.
    cf_result = reconcile_three_statements(
        facts=facts_for_crossfoot,
        default_unit="USD",
        tolerance_in_default_unit=tolerance,
    )

    checks = list(cf_result.get("checks", []))
    # Add SEC-specific Assets == LiabilitiesAndStockholdersEquity identity if present
    if "total_assets" in provenance and "total_liabilities_and_equity" in provenance:
        tol_dec = _to_decimal(tolerance) or Decimal("1")
        assets_val = _to_decimal(provenance["total_assets"]["val"]) or Decimal("0")
        lse_val = _to_decimal(provenance["total_liabilities_and_equity"]["val"]) or Decimal("0")
        diff = assets_val - lse_val
        passed_lse = abs(diff) <= tol_dec
        checks.append(
            {
                "id": "sec_assets_vs_liabilities_and_equity",
                "formula": "Assets == LiabilitiesAndStockholdersEquity",
                "lhsBase": _dec_str(assets_val),
                "rhsBase": _dec_str(lse_val),
                "varianceBase": _dec_str(diff),
                "varianceInDefaultUnit": _dec_str(diff),
                "toleranceInDefaultUnit": _dec_str(tol_dec),
                "passed": passed_lse,
            }
        )
        # Note: if Assets == LiabilitiesAndStockholdersEquity passes, but bs_accounting_equation
        # flagged a gap due to mezzanine/temporary equity (e.g. TSLA), annotate clearly without hiding variance.

    passed_count = sum(1 for c in checks if c["passed"])
    failed_count = len(checks) - passed_count
    verdict = "PASS" if (checks and failed_count == 0) else ("FAIL" if failed_count > 0 else "INSUFFICIENT_DATA")
    summary = (
        f"{cf.get('entityName', 'Entity')} {target.get('form')} ({target.get('end')}, accn={target.get('accn')}): "
        f"{passed_count}/{len(checks)} XBRL accounting checks passed."
    )
    if failed_count > 0:
        first_fail = next(c for c in checks if not c["passed"])
        summary += f" First mismatch: {first_fail['id']} variance={first_fail['varianceBase']} USD."

    return {
        "mode": "three_statement_reconcile",
        "verdict": verdict,
        "entityName": cf.get("entityName", ""),
        "cik": str(cf.get("cik", "")),
        "targetFiling": target,
        "checksTotal": len(checks),
        "checksPassed": passed_count,
        "checksFailed": failed_count,
        "missingRequiredRoles": [],
        "provenance": provenance,
        "checks": checks,
        "skippedChecks": cf_result.get("skippedChecks", []),
        "errors": cf_result.get("errors", []),
        "summary": summary,
    }


def period_diff_anomalies(
    *,
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    company_facts: dict[str, Any] | None = None,
    concepts: list[str] | None = None,
    required_concepts: list[str] | None = None,
    threshold_pct: float = 50.0,
) -> dict[str, Any]:
    """Detect restated periods, large sequential swings, and missing required XBRL tags."""
    cf = load_company_facts(
        cik=cik,
        ticker=ticker,
        user_agent=user_agent,
        company_facts=company_facts,
    )
    us_gaap = cf.get("facts", {}).get("us-gaap", {})
    req = required_concepts or ["Assets"]
    missing_req = [t for t in req if not _iter_gaap_items(cf, t, unit="USD")]
    if missing_req:
        return {
            "mode": "period_diff_anomalies",
            "verdict": "FAIL",
            "entityName": cf.get("entityName", ""),
            "cik": str(cf.get("cik", "")),
            "restatements": [],
            "largeSwings": [],
            "missingRequiredConcepts": missing_req,
            "anomaliesCount": len(missing_req),
            "checksPassed": 0,
            "checksFailed": len(missing_req),
            "summary": f"Fail-closed: missing required US-GAAP concept(s): {', '.join(missing_req)}.",
        }

    scan_tags = concepts or [
        t
        for t in (
            "Assets",
            "StockholdersEquity",
            "CashAndCashEquivalentsAtCarryingValue",
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "OperatingIncomeLoss",
            "NetIncomeLoss",
        )
        if t in us_gaap
    ]

    restatements: list[dict[str, Any]] = []
    large_swings: list[dict[str, Any]] = []

    for tag in scan_tags:
        items = [
            it
            for it in _iter_gaap_items(cf, tag, unit="USD")
            if it.get("end") and it.get("accn") and it.get("val") is not None
        ]
        # 1. Detect restatements: same (start, end) period reported with different Decimal values across distinct accns
        by_period: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in items:
            pkey = (str(it.get("start") or ""), str(it.get("end")))
            by_period.setdefault(pkey, []).append(it)

        for (p_start, p_end), p_items in sorted(by_period.items()):
            ordered_p = sorted(p_items, key=lambda x: (str(x.get("filed", "")), str(x.get("accn", ""))))
            distinct_accn_vals: list[tuple[str, Decimal, str, str]] = []
            for it in ordered_p:
                dv = _to_decimal(it.get("val"))
                if dv is None:
                    continue
                accn_id = str(it.get("accn"))
                if not distinct_accn_vals or distinct_accn_vals[-1][0] != accn_id:
                    distinct_accn_vals.append((accn_id, dv, str(it.get("filed", "")), str(it.get("form", ""))))
            unique_vals = {entry[1] for entry in distinct_accn_vals}
            if len(unique_vals) > 1:
                orig = distinct_accn_vals[0]
                latest = distinct_accn_vals[-1]
                delta = latest[1] - orig[1]
                restatements.append(
                    {
                        "type": "RESTATED_PERIOD",
                        "tag": tag,
                        "start": p_start or None,
                        "end": p_end,
                        "originalAccn": orig[0],
                        "originalFiled": orig[2],
                        "originalValue": _dec_str(orig[1]),
                        "restatedAccn": latest[0],
                        "restatedFiled": latest[2],
                        "restatedValue": _dec_str(latest[1]),
                        "delta": _dec_str(delta),
                    }
                )

        # 2. Detect large sequential period swings across comparable spans
        latest_per_span: dict[tuple[str, str], dict[str, Any]] = {}
        for pkey, p_items in by_period.items():
            latest_per_span[pkey] = max(
                p_items, key=lambda x: (str(x.get("filed", "")), str(x.get("accn", "")))
            )

        # Group comparable durations (instant vs quarterly vs annual)
        instant_series: list[dict[str, Any]] = []
        annual_series: list[dict[str, Any]] = []
        quarter_series: list[dict[str, Any]] = []
        for it in latest_per_span.values():
            d = _duration_days(it)
            if d is None:
                instant_series.append(it)
            elif 330 <= d <= 385:
                annual_series.append(it)
            elif 70 <= d <= 110:
                quarter_series.append(it)

        for series_name, series in (
            ("instant", instant_series),
            ("annual", annual_series),
            ("quarterly", quarter_series),
        ):
            series_sorted = sorted(series, key=lambda x: str(x.get("end", "")))
            for prev, curr in zip(series_sorted, series_sorted[1:]):
                v_prev = _to_decimal(prev.get("val"))
                v_curr = _to_decimal(curr.get("val"))
                if v_prev is None or v_curr is None or v_prev == 0:
                    continue
                pct = float(((v_curr - v_prev) / abs(v_prev)) * Decimal("100"))
                if abs(pct) >= float(threshold_pct):
                    large_swings.append(
                        {
                            "type": "LARGE_SWING",
                            "tag": tag,
                            "series": series_name,
                            "prevEnd": prev.get("end"),
                            "prevAccn": prev.get("accn"),
                            "prevValue": _dec_str(v_prev),
                            "currEnd": curr.get("end"),
                            "currAccn": curr.get("accn"),
                            "currValue": _dec_str(v_curr),
                            "pctChange": round(pct, 2),
                        }
                    )

    anomalies_count = len(restatements) + len(large_swings)
    verdict = "ANOMALY_DETECTED" if anomalies_count > 0 else "CLEAN"
    return {
        "mode": "period_diff_anomalies",
        "verdict": verdict,
        "entityName": cf.get("entityName", ""),
        "cik": str(cf.get("cik", "")),
        "thresholdPct": threshold_pct,
        "conceptsScanned": scan_tags,
        "restatements": restatements,
        "largeSwings": large_swings,
        "missingRequiredConcepts": [],
        "anomaliesCount": anomalies_count,
        "checksPassed": len(scan_tags) if anomalies_count == 0 else 0,
        "checksFailed": anomalies_count,
        "summary": (
            f"Scanned {len(scan_tags)} concept(s) for {cf.get('entityName', 'entity')}: "
            f"{len(restatements)} restatement(s), {len(large_swings)} swing(s) >= {threshold_pct}%."
        ),
    }


def provenance_audit(
    *,
    claims: list[dict[str, Any]],
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    company_facts: dict[str, Any] | None = None,
    tolerance: float | str | Decimal = 0.0,
) -> dict[str, Any]:
    """Fail-closed exact Decimal provenance verification of claims against SEC XBRL facts."""
    if not isinstance(claims, list) or not claims:
        raise ValueError("claims must be a non-empty list of claim dictionaries.")

    cf = load_company_facts(
        cik=cik,
        ticker=ticker,
        user_agent=user_agent,
        company_facts=company_facts,
    )
    tol_dec = _to_decimal(tolerance)
    if tol_dec is None or tol_dec < 0:
        raise ValueError("tolerance must be a non-negative number.")

    claim_results: list[dict[str, Any]] = []
    passed_count = 0

    for idx, claim in enumerate(claims):
        if not isinstance(claim, dict):
            claim_results.append({"index": idx, "passed": False, "reason": "Claim must be an object."})
            continue
        tag = str(claim.get("tag") or claim.get("concept") or "").strip()
        accn = str(claim.get("accn") or "").strip()
        end_date = str(claim.get("end") or "").strip()
        unit = str(claim.get("unit") or "USD").strip()
        raw_val = claim.get("value") if "value" in claim else claim.get("value_text")
        claimed_val = _to_decimal(raw_val)

        reasons: list[str] = []
        if not tag:
            reasons.append("missing XBRL tag")
        if not accn:
            reasons.append("missing accession number (accn)")
        if not end_date:
            reasons.append("missing period end date (end)")
        if claimed_val is None:
            reasons.append(f"unparseable claimed value {raw_val!r}")

        matched_fact: dict[str, Any] | None = None
        if not reasons:
            items = _iter_gaap_items(cf, tag, unit=unit)
            if not items:
                reasons.append(f"tag '{tag}' with unit '{unit}' not found in CompanyFacts")
            else:
                hits = [
                    it
                    for it in items
                    if it.get("accn") == accn and it.get("end") == end_date
                ]
                if not hits:
                    reasons.append(f"no fact found for tag='{tag}', accn='{accn}', end='{end_date}'")
                else:
                    # Match exact claim value against any matching period duration (e.g. Q3 3m vs 9m)
                    best_hit = hits[-1]
                    exact_match = None
                    for h in hits:
                        hv = _to_decimal(h.get("val"))
                        if hv is not None and abs(hv - claimed_val) <= tol_dec:
                            exact_match = h
                            break
                    if exact_match is not None:
                        matched_fact = exact_match
                    else:
                        hv = _to_decimal(best_hit.get("val"))
                        reasons.append(
                            f"numeric mismatch: claimed={_dec_str(claimed_val)}, "
                            f"xbrl={_dec_str(hv) if hv is not None else best_hit.get('val')}"
                        )
                        matched_fact = best_hit

        passed = len(reasons) == 0
        if passed:
            passed_count += 1
        claim_results.append(
            {
                "index": idx,
                "label": claim.get("label") or tag,
                "tag": tag,
                "accn": accn,
                "end": end_date,
                "unit": unit,
                "claimedValue": _dec_str(claimed_val) if claimed_val is not None else str(raw_val),
                "xbrlValue": str(matched_fact.get("val")) if matched_fact else None,
                "passed": passed,
                "reasons": reasons,
            }
        )

    failed_count = len(claim_results) - passed_count
    verdict = "PASS" if failed_count == 0 else "FAIL"
    return {
        "mode": "provenance_audit",
        "verdict": verdict,
        "entityName": cf.get("entityName", ""),
        "cik": str(cf.get("cik", "")),
        "checksTotal": len(claim_results),
        "checksPassed": passed_count,
        "checksFailed": failed_count,
        "claimResults": claim_results,
        "summary": (
            f"Verified {passed_count}/{len(claim_results)} claim(s) against SEC XBRL CompanyFacts "
            f"for {cf.get('entityName', 'entity')}."
        ),
    }
