"""Deterministic financial verification engine (exact Decimal arithmetic, zero external deps).

Provides three MCP-ready audit capabilities:
1. verify_table_crossfoot: Parse Markdown/CSV/JSON tables and verify row & column totals.
2. reconcile_three_statements: Bilingual EN/CN unit normalization + Balance Sheet / Income
   Statement / Cash Flow accounting identity & cross-statement cash tie-out checks.
3. audit_source_provenance: Fail-closed verbatim source-document quote + digit-in-quote gate
   that blocks LLM hallucinations and mislabeled bilingual fields.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

# Supported bilingual financial scale multipliers (exact Decimal, never float!)
UNIT_MULTIPLIERS: dict[str, Decimal] = {
    # Base unit (1x)
    "unit": Decimal("1"),
    "units": Decimal("1"),
    "yuan": Decimal("1"),
    "rmb": Decimal("1"),
    "cny": Decimal("1"),
    "usd": Decimal("1"),
    "eur": Decimal("1"),
    "hkd": Decimal("1"),
    "gbp": Decimal("1"),
    "元": Decimal("1"),
    "人民币元": Decimal("1"),
    # Thousands (10^3)
    "thousand": Decimal("1000"),
    "thousands": Decimal("1000"),
    "k": Decimal("1000"),
    "千元": Decimal("1000"),
    "千": Decimal("1000"),
    # Ten-thousands (10^4, Chinese standard)
    "万元": Decimal("10000"),
    "万": Decimal("10000"),
    # Millions (10^6)
    "million": Decimal("1000000"),
    "millions": Decimal("1000000"),
    "m": Decimal("1000000"),
    "mn": Decimal("1000000"),
    "百万元": Decimal("1000000"),
    "百万": Decimal("1000000"),
    # Hundred-millions (10^8, Chinese 亿 standard)
    "亿元": Decimal("100000000"),
    "亿": Decimal("100000000"),
    # Billions (10^9)
    "billion": Decimal("1000000000"),
    "billions": Decimal("1000000000"),
    "b": Decimal("1000000000"),
    "bn": Decimal("1000000000"),
    "十亿元": Decimal("1000000000"),
}

_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:in\s+)?(?:usd|rmb|cny|hkd|eur|gbp|us\$|\$|￥|¥|人民币|美元|港元|欧元)\s*",
    flags=re.IGNORECASE,
)

_TOTAL_ROW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:grand\s+)?total\b", re.IGNORECASE),
    re.compile(r"\btotal\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:总计|合计|资产总计|负债合计|所有者权益合计|股东权益合计)\s*$"),
    re.compile(r"(?:总计|合计)\s*$"),
)

_TOTAL_COL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:grand\s+)?total\b", re.IGNORECASE),
    re.compile(r"^\s*(?:合计|总计|小计)\s*$"),
)

_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９，．－＋（）　",
    "0123456789,.-+() ",
)

_ZERO_PLACEHOLDERS = {"-", "--", "—", "–", "n/a", "na", "nil", "none", ""}


def normalize_unit(unit: str | None) -> tuple[str | None, Decimal | None]:
    """Normalize EN/CN currency-prefixed scale units to a canonical multiplier.

    Fail-closed: returns (None, None) for unsupported or ambiguous units.
    """
    if unit is None:
        return "unit", Decimal("1")
    raw = str(unit).translate(_FULLWIDTH_TRANS).strip()
    if not raw:
        return "unit", Decimal("1")

    low = raw.lower()
    if low in UNIT_MULTIPLIERS:
        return low, UNIT_MULTIPLIERS[low]

    stripped = _CURRENCY_PREFIX_RE.sub("", raw).strip().lower()
    if stripped in UNIT_MULTIPLIERS:
        return stripped, UNIT_MULTIPLIERS[stripped]
    # Handle trailing '元' stripped variant like 'RMB 元' -> '' (which means base currency = 1)
    if stripped == "" and _CURRENCY_PREFIX_RE.match(raw):
        return "unit", Decimal("1")

    return None, None


def parse_amount(value: Any, *, treat_dash_as_zero: bool = True) -> Decimal | None:
    """Parse an accounting number string or numeric value into exact Decimal.

    Supports commas, currency symbols ($, ¥, ￥, €, £), fullwidth characters,
    accounting parentheses `(1,234.50)` -> `-1234.50`, trailing/leading spaces.
    Rejects percentage strings and unparseable text.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))

    s = str(value).translate(_FULLWIDTH_TRANS).strip()
    if s.lower() in _ZERO_PLACEHOLDERS:
        return Decimal("0") if treat_dash_as_zero else None

    # Accounting negative parentheses e.g. "(1,234.56)" or "($1,234.56)"
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s = s[1:-1].strip()

    # Strip currency symbols & spaces around sign
    s = re.sub(r"^(?:USD|RMB|CNY|HKD|EUR|GBP|US\$|\$|￥|¥|€|£)\s*", "", s, flags=re.IGNORECASE)
    s = s.replace(",", "").replace(" ", "")

    if s.endswith("%"):
        return None  # Percentages are ratios, not additive amounts
    if s.startswith("−") or s.startswith("–") or s.startswith("—"):
        s = "-" + s[1:]

    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return None

    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None

    if negative:
        dec = -abs(dec)
    return dec


def _dec_to_str(val: Decimal) -> str:
    """Clean decimal string without scientific notation or unnecessary trailing zeros."""
    normalized = val.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s != "-0" else "0"


def _parse_markdown_table(markdown_text: str) -> tuple[list[str], list[list[str]]]:
    """Parse the first GitHub-flavored Markdown table from text."""
    lines = [ln.strip() for ln in markdown_text.splitlines() if ln.strip()]
    table_lines: list[str] = []
    for ln in lines:
        if "|" in ln:
            table_lines.append(ln)
        elif table_lines:
            break

    if len(table_lines) < 2:
        raise ValueError("No valid Markdown table found (need header, separator, and data rows).")

    def split_row(row_line: str) -> list[str]:
        s = row_line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [cell.strip() for cell in s.split("|")]

    headers = split_row(table_lines[0])
    # Skip separator row (e.g. |---|:---|---:|)
    start_idx = 2 if re.fullmatch(r"[\s|:\-]+", table_lines[1]) else 1
    rows = [split_row(ln) for ln in table_lines[start_idx:]]
    # Pad/trim rows to match header width
    width = len(headers)
    norm_rows = [r + [""] * max(0, width - len(r)) if len(r) < width else r[:width] for r in rows]
    return headers, norm_rows


def _parse_csv_table(csv_text: str) -> tuple[list[str], list[list[str]]]:
    reader = list(csv.reader(io.StringIO(csv_text.strip())))
    if len(reader) < 2:
        raise ValueError("CSV input must contain a header row and at least one data row.")
    headers = [h.strip() for h in reader[0]]
    width = len(headers)
    rows = [
        [c.strip() for c in r] + [""] * max(0, width - len(r))
        for r in reader[1:]
        if any(cell.strip() for cell in r)
    ]
    return headers, [r[:width] for r in rows]


def _is_total_label(label: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    clean = str(label or "").translate(_FULLWIDTH_TRANS).strip()
    return any(p.search(clean) for p in patterns)


def verify_table_crossfoot(
    *,
    headers: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    markdown_table: str | None = None,
    csv_text: str | None = None,
    total_row_indices: list[int] | None = None,
    total_col_index: int | None = None,
    tolerance: float | str | Decimal = Decimal("0.01"),
) -> dict[str, Any]:
    """Deterministically cross-foot rows and columns of a financial table using exact Decimal math."""
    tol = Decimal(str(tolerance))
    if tol < 0:
        raise ValueError("tolerance must be >= 0")

    if markdown_table:
        headers, rows = _parse_markdown_table(markdown_table)
    elif csv_text:
        headers, rows = _parse_csv_table(csv_text)
    elif headers is not None and rows is not None:
        headers = [str(h) for h in headers]
        rows = [list(r) for r in rows]
    else:
        raise ValueError("Provide one of: markdown_table, csv_text, or (headers + rows).")

    if not headers or not rows:
        raise ValueError("Table must contain non-empty headers and at least one row.")

    num_cols = len(headers)
    # Identify total rows (explicit or auto-detected by first-column label)
    if total_row_indices is not None:
        detected_total_rows = sorted({i for i in total_row_indices if 0 <= i < len(rows)})
    else:
        detected_total_rows = [
            idx for idx, row in enumerate(rows) if row and _is_total_label(str(row[0]), _TOTAL_ROW_PATTERNS)
        ]

    # Identify total column (explicit or auto-detected by header name)
    if total_col_index is not None:
        detected_total_col: int | None = total_col_index if 0 <= total_col_index < num_cols else None
    else:
        detected_total_col = next(
            (c_idx for c_idx, h in enumerate(headers) if c_idx > 0 and _is_total_label(h, _TOTAL_COL_PATTERNS)),
            None,
        )

    column_checks: list[dict[str, Any]] = []
    row_checks: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    # 1. Vertical column footing against each total row (summing preceding non-total rows in its block)
    total_row_set = set(detected_total_rows)
    prev_total_idx = -1
    for t_idx in detected_total_rows:
        # Grand total (last row with 'grand total'/'总计') sums either all non-total rows or subtotals;
        # standard single-block total sums all non-total rows above it.
        block_indices = [
            i for i in range(prev_total_idx + 1, t_idx) if i not in total_row_set
        ]
        # If there are multiple total rows and this one is explicitly grand total at bottom with no direct items,
        # sum the previous subtotal rows; otherwise sum all non-total rows above it.
        if not block_indices and detected_total_rows.index(t_idx) > 0:
            block_indices = [i for i in detected_total_rows if i < t_idx]
        elif len(detected_total_rows) == 1:
            block_indices = [i for i in range(0, t_idx) if i not in total_row_set]

        t_label = str(rows[t_idx][0]) if rows[t_idx] else f"Row {t_idx}"
        for col_idx in range(1, num_cols):
            stated = parse_amount(rows[t_idx][col_idx], treat_dash_as_zero=False)
            if stated is None:
                continue
            component_vals: list[Decimal] = []
            unparseable_cells: list[str] = []
            for r_idx in block_indices:
                cell_raw = rows[r_idx][col_idx] if col_idx < len(rows[r_idx]) else ""
                val = parse_amount(cell_raw, treat_dash_as_zero=True)
                if val is None:
                    unparseable_cells.append(f"R{r_idx}C{col_idx}='{cell_raw}'")
                else:
                    component_vals.append(val)

            if not component_vals or unparseable_cells:
                continue

            computed = sum(component_vals, Decimal("0"))
            delta = stated - computed
            passed = abs(delta) <= tol
            rec = {
                "checkType": "column_foot",
                "totalRowIndex": t_idx,
                "totalRowLabel": t_label,
                "columnIndex": col_idx,
                "columnHeader": headers[col_idx],
                "rowsSummed": block_indices,
                "computed": _dec_to_str(computed),
                "stated": _dec_to_str(stated),
                "delta": _dec_to_str(delta),
                "tolerance": _dec_to_str(tol),
                "passed": passed,
            }
            column_checks.append(rec)
            if not passed:
                discrepancies.append(rec)
        prev_total_idx = t_idx

    # 2. Horizontal row cross-footing against total column
    if detected_total_col is not None:
        sum_col_indices = [c for c in range(1, num_cols) if c != detected_total_col]
        for r_idx, row in enumerate(rows):
            stated = parse_amount(row[detected_total_col], treat_dash_as_zero=False)
            if stated is None:
                continue
            vals: list[Decimal] = []
            bad = False
            for c_idx in sum_col_indices:
                v = parse_amount(row[c_idx], treat_dash_as_zero=True)
                if v is None:
                    bad = True
                    break
                vals.append(v)
            if bad or not vals:
                continue
            computed = sum(vals, Decimal("0"))
            delta = stated - computed
            passed = abs(delta) <= tol
            rec = {
                "checkType": "row_crossfoot",
                "rowIndex": r_idx,
                "rowLabel": str(row[0]),
                "totalColIndex": detected_total_col,
                "totalColHeader": headers[detected_total_col],
                "computed": _dec_to_str(computed),
                "stated": _dec_to_str(stated),
                "delta": _dec_to_str(delta),
                "tolerance": _dec_to_str(tol),
                "passed": passed,
            }
            row_checks.append(rec)
            if not passed:
                discrepancies.append(rec)

    all_checks = column_checks + row_checks
    passed_count = sum(1 for c in all_checks if c["passed"])
    failed_count = len(all_checks) - passed_count

    if not all_checks:
        verdict = "INSUFFICIENT_DATA"
        summary = "No verifiable total rows or total columns were detected in the supplied table."
    elif failed_count == 0:
        verdict = "PASS"
        summary = f"All {passed_count}/{len(all_checks)} cross-foot checks passed within tolerance {tol}."
    else:
        verdict = "FAIL"
        first = discrepancies[0]
        where = (
            f"col '{first['columnHeader']}' at row '{first['totalRowLabel']}'"
            if first["checkType"] == "column_foot"
            else f"row '{first['rowLabel']}' at col '{first['totalColHeader']}'"
        )
        summary = (
            f"FAILED {failed_count}/{len(all_checks)} cross-foot checks. "
            f"First mismatch ({where}): computed={first['computed']}, stated={first['stated']}, delta={first['delta']}."
        )

    return {
        "mode": "verify_table_crossfoot",
        "verdict": verdict,
        "checksTotal": len(all_checks),
        "checksPassed": passed_count,
        "checksFailed": failed_count,
        "detectedTotalRows": detected_total_rows,
        "detectedTotalCol": detected_total_col,
        "columnChecks": column_checks,
        "rowChecks": row_checks,
        "discrepancies": discrepancies,
        "summary": summary,
    }


def reconcile_three_statements(
    *,
    facts: dict[str, Any],
    default_unit: str = "unit",
    tolerance_in_default_unit: float | str | Decimal = Decimal("0.01"),
) -> dict[str, Any]:
    """Reconcile Balance Sheet, Income Statement, and Cash Flow identities using exact Decimal scaling.

    Each entry in `facts` can be a raw number/string (inheriting `default_unit`) or
    `{"value": ..., "unit": ...}` for mixed-unit filings. Fail-closed on unsupported units.
    """
    if not isinstance(facts, dict) or not facts:
        raise ValueError("facts must be a non-empty dictionary of accounting line items.")

    norm_default_unit, default_mult = normalize_unit(default_unit)
    if default_mult is None or norm_default_unit is None:
        return {
            "mode": "reconcile_three_statements",
            "verdict": "FAIL",
            "checksTotal": 0,
            "checksPassed": 0,
            "checksFailed": 1,
            "errors": [f"Unsupported default_unit: '{default_unit}' (fail-closed)"],
            "checks": [],
            "skippedChecks": [],
            "summary": f"Fail-closed: unsupported default unit '{default_unit}'.",
        }

    tol_base = Decimal(str(tolerance_in_default_unit)) * default_mult
    if tol_base < 0:
        raise ValueError("tolerance must be >= 0")

    scaled_base: dict[str, Decimal] = {}
    parse_errors: list[str] = []
    normalized_facts: dict[str, dict[str, str]] = {}

    for role, raw_entry in facts.items():
        if isinstance(raw_entry, dict):
            raw_val = raw_entry.get("value")
            item_unit = raw_entry.get("unit", default_unit)
        else:
            raw_val = raw_entry
            item_unit = default_unit

        u_norm, mult = normalize_unit(item_unit)
        if mult is None or u_norm is None:
            parse_errors.append(f"Role '{role}': unsupported unit '{item_unit}' (fail-closed)")
            continue

        amt = parse_amount(raw_val, treat_dash_as_zero=False)
        if amt is None:
            parse_errors.append(f"Role '{role}': unparseable numeric value '{raw_val}'")
            continue

        base_val = amt * mult
        scaled_base[role] = base_val
        normalized_facts[role] = {
            "rawValue": _dec_to_str(amt),
            "unit": u_norm,
            "multiplier": _dec_to_str(mult),
            "baseValue": _dec_to_str(base_val),
        }

    if parse_errors:
        return {
            "mode": "reconcile_three_statements",
            "verdict": "FAIL",
            "checksTotal": 0,
            "checksPassed": 0,
            "checksFailed": len(parse_errors),
            "errors": parse_errors,
            "normalizedFacts": normalized_facts,
            "checks": [],
            "skippedChecks": [],
            "summary": f"Fail-closed input validation error(s): {'; '.join(parse_errors[:3])}",
        }

    checks: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    def run_identity(
        check_id: str,
        formula: str,
        required: list[str],
        lhs_fn: Any,
        rhs_fn: Any,
    ) -> None:
        missing = [k for k in required if k not in scaled_base]
        if missing:
            skipped.append({"id": check_id, "formula": formula, "missingRoles": missing})
            return
        lhs = lhs_fn()
        rhs = rhs_fn()
        diff_base = lhs - rhs
        diff_display = diff_base / default_mult
        passed = abs(diff_base) <= tol_base
        checks.append(
            {
                "id": check_id,
                "formula": formula,
                "lhsBase": _dec_to_str(lhs),
                "rhsBase": _dec_to_str(rhs),
                "varianceBase": _dec_to_str(diff_base),
                "varianceInDefaultUnit": _dec_to_str(diff_display),
                "toleranceInDefaultUnit": _dec_to_str(tol_base / default_mult),
                "passed": passed,
            }
        )

    # 1. Balance Sheet: Assets = Liabilities + Equity
    run_identity(
        "bs_accounting_equation",
        "total_assets == total_liabilities + total_equity",
        ["total_assets", "total_liabilities", "total_equity"],
        lambda: scaled_base["total_assets"],
        lambda: scaled_base["total_liabilities"] + scaled_base["total_equity"],
    )

    # 2. Balance Sheet Assets Breakdown
    run_identity(
        "bs_assets_breakdown",
        "current_assets + non_current_assets == total_assets",
        ["current_assets", "non_current_assets", "total_assets"],
        lambda: scaled_base["current_assets"] + scaled_base["non_current_assets"],
        lambda: scaled_base["total_assets"],
    )

    # 3. Balance Sheet Liabilities Breakdown
    run_identity(
        "bs_liabilities_breakdown",
        "current_liabilities + non_current_liabilities == total_liabilities",
        ["current_liabilities", "non_current_liabilities", "total_liabilities"],
        lambda: scaled_base["current_liabilities"] + scaled_base["non_current_liabilities"],
        lambda: scaled_base["total_liabilities"],
    )

    # 4. Income Statement: Gross Profit = Revenue - Cost of Revenue
    run_identity(
        "is_gross_profit",
        "revenue - cost_of_revenue == gross_profit",
        ["revenue", "cost_of_revenue", "gross_profit"],
        lambda: scaled_base["revenue"] - scaled_base["cost_of_revenue"],
        lambda: scaled_base["gross_profit"],
    )

    # 5. Income Statement: Operating Income = Gross Profit - Operating Expenses
    run_identity(
        "is_operating_income",
        "gross_profit - operating_expenses == operating_income",
        ["gross_profit", "operating_expenses", "operating_income"],
        lambda: scaled_base["gross_profit"] - scaled_base["operating_expenses"],
        lambda: scaled_base["operating_income"],
    )

    # 6. Cash Flow Statement: Net Change = Operating + Investing + Financing (+ FX if present)
    run_identity(
        "cf_net_change",
        "operating_cf + investing_cf + financing_cf + fx_effect_on_cash == net_change_in_cash",
        ["operating_cf", "investing_cf", "financing_cf", "net_change_in_cash"],
        lambda: (
            scaled_base["operating_cf"]
            + scaled_base["investing_cf"]
            + scaled_base["financing_cf"]
            + scaled_base.get("fx_effect_on_cash", Decimal("0"))
        ),
        lambda: scaled_base["net_change_in_cash"],
    )

    # 7. Cash Flow Roll-forward: Ending Cash = Beginning Cash + Net Change
    run_identity(
        "cf_ending_cash_rollforward",
        "beginning_cash + net_change_in_cash == ending_cash",
        ["beginning_cash", "net_change_in_cash", "ending_cash"],
        lambda: scaled_base["beginning_cash"] + scaled_base["net_change_in_cash"],
        lambda: scaled_base["ending_cash"],
    )

    # 8. Cross-Statement Tie-out: BS Cash (+ Restricted Cash if included in CF) == CF Ending Cash
    run_identity(
        "cross_bs_cf_cash_tieout",
        "bs_cash_and_equivalents + restricted_cash == ending_cash",
        ["bs_cash_and_equivalents", "ending_cash"],
        lambda: scaled_base["bs_cash_and_equivalents"] + scaled_base.get("restricted_cash", Decimal("0")),
        lambda: scaled_base["ending_cash"],
    )

    passed_count = sum(1 for c in checks if c["passed"])
    failed_checks = [c for c in checks if not c["passed"]]
    failed_count = len(failed_checks)

    if not checks:
        verdict = "INSUFFICIENT_DATA"
        summary = "No complete accounting identity could be evaluated with the supplied roles."
    elif failed_count == 0:
        verdict = "PASS"
        summary = (
            f"All {passed_count}/{len(checks)} accounting identities reconciled "
            f"(default unit: '{norm_default_unit}', tolerance: {tolerance_in_default_unit})."
        )
    else:
        verdict = "FAIL"
        f0 = failed_checks[0]
        summary = (
            f"FAILED {failed_count}/{len(checks)} accounting identities. "
            f"First breach: {f0['id']} ({f0['formula']}), variance={f0['varianceInDefaultUnit']} {norm_default_unit}."
        )

    return {
        "mode": "reconcile_three_statements",
        "verdict": verdict,
        "defaultUnit": norm_default_unit,
        "checksTotal": len(checks),
        "checksPassed": passed_count,
        "checksFailed": failed_count,
        "errors": [],
        "normalizedFacts": normalized_facts,
        "checks": checks,
        "skippedChecks": skipped,
        "summary": summary,
    }


def _norm_ws(text: str) -> str:
    s = str(text or "").translate(_FULLWIDTH_TRANS)
    s = s.replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s).strip()


def quote_in_source(quote: str, source_text: str) -> bool:
    """Return True iff `quote` appears verbatim in `source_text` (up to whitespace/pipe normalization)."""
    q = _norm_ws(quote)
    if len(q) < 4:
        return False
    src = _norm_ws(source_text)
    if q in src:
        return True
    q_nopipe = re.sub(r"\s*\|\s*", " ", q).strip()
    src_nopipe = re.sub(r"\s*\|\s*", " ", src).strip()
    return len(q_nopipe) >= 4 and q_nopipe in src_nopipe


def number_in_quote(value_text: str, quote: str) -> bool:
    """Verify the claimed numeric amount actually occurs in the verbatim quote.

    Handles comma formatting (`1234.50` vs `1,234.50`) and negative parentheses (`-500` vs `(500)`).
    """
    target = parse_amount(value_text, treat_dash_as_zero=False)
    if target is None:
        return False

    q_norm = str(quote or "").translate(_FULLWIDTH_TRANS)
    # Extract candidate numeric tokens (including optional accounting parentheses or minus sign)
    candidates = re.findall(r"\(\s*[\$￥¥€£]?\s*\d[\d,]*(?:\.\d+)?\s*\)|[+-]?\s*[\$￥¥€£]?\s*\d[\d,]*(?:\.\d+)?", q_norm)
    for tok in candidates:
        parsed = parse_amount(tok, treat_dash_as_zero=False)
        if parsed is not None and parsed == target:
            return True
    return False


def audit_source_provenance(
    *,
    source_text: str,
    claims: list[dict[str, Any]],
    default_unit: str = "unit",
) -> dict[str, Any]:
    """Fail-closed provenance gate verifying every LLM-extracted financial claim against source_text."""
    if not isinstance(source_text, str) or not source_text.strip():
        raise ValueError("source_text must be a non-empty string.")
    if not isinstance(claims, list):
        raise ValueError("claims must be a list of claim objects.")

    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_fields: set[str] = set()

    for idx, claim in enumerate(claims):
        if not isinstance(claim, dict):
            rejected.append({"index": idx, "reason": "claim_not_object", "claim": claim})
            continue

        field_name = str(claim.get("field") or claim.get("role") or "").strip()
        value_text = str(claim.get("value_text") or claim.get("value") or "").strip()
        quote = str(claim.get("quote") or "").strip()
        unit_raw = str(claim.get("unit") or default_unit).strip()
        label = str(claim.get("label") or field_name).strip()

        if not field_name or not value_text or not quote:
            rejected.append(
                {"index": idx, "field": field_name, "reason": "missing_required_fields"}
            )
            continue

        if field_name in seen_fields:
            rejected.append({"index": idx, "field": field_name, "reason": "duplicate_field"})
            continue

        u_norm, mult = normalize_unit(unit_raw)
        if mult is None or u_norm is None:
            rejected.append(
                {
                    "index": idx,
                    "field": field_name,
                    "reason": f"unsupported_unit:{unit_raw}",
                }
            )
            continue

        parsed_amt = parse_amount(value_text, treat_dash_as_zero=False)
        if parsed_amt is None:
            rejected.append(
                {
                    "index": idx,
                    "field": field_name,
                    "reason": f"unparseable_number:{value_text}",
                }
            )
            continue

        if not number_in_quote(value_text, quote):
            rejected.append(
                {
                    "index": idx,
                    "field": field_name,
                    "reason": "number_not_in_quote",
                    "value_text": value_text,
                    "quote": quote[:160],
                }
            )
            continue

        if not quote_in_source(quote, source_text):
            rejected.append(
                {
                    "index": idx,
                    "field": field_name,
                    "reason": "quote_not_in_source_document",
                    "quote": quote[:160],
                }
            )
            continue

        seen_fields.add(field_name)
        accepted.append(
            {
                "field": field_name,
                "label": label,
                "value_text": value_text,
                "parsed_decimal": _dec_to_str(parsed_amt),
                "unit": u_norm,
                "base_value": _dec_to_str(parsed_amt * mult),
                "quote": quote[:300],
            }
        )

    total = len(claims)
    passed = len(accepted)
    failed = len(rejected)

    if total == 0:
        verdict = "INSUFFICIENT_DATA"
        summary = "No claims were provided for provenance auditing."
    elif failed == 0:
        verdict = "PASS"
        summary = f"All {passed}/{total} claims passed verbatim source provenance and digit verification."
    else:
        verdict = "FAIL"
        reasons = ", ".join(sorted({r["reason"] for r in rejected}))
        summary = (
            f"Blocked {failed}/{total} unverified/hallucinated claims ({reasons}); "
            f"{passed}/{total} verified."
        )

    return {
        "mode": "audit_source_provenance",
        "verdict": verdict,
        "checksTotal": total,
        "checksPassed": passed,
        "checksFailed": failed,
        "hallucinationsBlocked": failed,
        "integrityRate": round(passed / total, 4) if total else 0.0,
        "acceptedClaims": accepted,
        "rejectedClaims": rejected,
        "summary": summary,
    }
