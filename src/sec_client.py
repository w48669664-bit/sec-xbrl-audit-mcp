"""Fail-closed SEC EDGAR fair-access HTTP client (zero third-party dependencies)."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

SEC_COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

_CONTACT_RE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|https?://\S+)")


class SecFairAccessError(ValueError):
    """Raised when SEC fair-access policy (User-Agent, CIK, or rate/HTTP) fails closed."""


def validate_user_agent(user_agent: str | None) -> str:
    """Validate SEC EDGAR User-Agent header supplied via argument or SEC_USER_AGENT env var.

    SEC EDGAR fair-access requires a declared application name and contact email/URL.
    This helper never supplies a hardcoded fallback User-Agent.
    """
    ua = (user_agent or os.environ.get("SEC_USER_AGENT") or "").strip()
    if not ua:
        raise SecFairAccessError(
            "Missing SEC fair-access User-Agent. Pass 'user_agent' in tool arguments/Actor input "
            "or set SEC_USER_AGENT='AppName/1.0 (contact@yourdomain.com)'."
        )
    if not _CONTACT_RE.search(ua):
        raise SecFairAccessError(
            "Invalid SEC User-Agent: must include a valid contact email or URL "
            "(e.g. 'MyFirmAudit/1.0 (analyst@company.com)')."
        )
    return ua


def normalize_cik(cik: str | int) -> str:
    """Normalize a SEC CIK into a zero-padded 10-digit string."""
    raw = str(cik).strip()
    if raw.upper().startswith("CIK"):
        raw = raw[3:].strip()
    if not raw.isdigit() or int(raw) <= 0:
        raise SecFairAccessError(f"Invalid SEC CIK: {cik!r}")
    if len(raw) > 10:
        raise SecFairAccessError(f"CIK exceeds 10 digits: {cik!r}")
    return raw.zfill(10)


class RateLimiter:
    """Thread-safe token-spacing rate limiter honoring SEC <= 10 req/s (default 8 req/s)."""

    def __init__(self, max_requests_per_second: float = 8.0) -> None:
        if max_requests_per_second <= 0 or max_requests_per_second > 10.0:
            raise ValueError("max_requests_per_second must be in (0, 10.0]")
        self.min_interval = 1.0 / max_requests_per_second
        self._lock = threading.Lock()
        self._last_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_ts
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
            self._last_ts = time.monotonic()


_DEFAULT_LIMITER = RateLimiter(max_requests_per_second=8.0)


def fetch_sec_json(
    url: str,
    *,
    user_agent: str | None = None,
    timeout_seconds: int = 30,
    max_retries: int = 3,
    limiter: RateLimiter | None = None,
) -> dict[str, Any]:
    """Fetch JSON from SEC EDGAR with strict User-Agent validation, rate limit, and backoff."""
    ua = validate_user_agent(user_agent)
    rl = limiter or _DEFAULT_LIMITER

    last_exc: Exception | None = None
    for attempt in range(max_retries):
        rl.wait()
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                time.sleep(0.5 * (2**attempt))
                continue
            raise SecFairAccessError(f"SEC EDGAR HTTP {exc.code} for {url}") from exc
        except urllib.error.URLError as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                time.sleep(0.5 * (2**attempt))
                continue
            raise SecFairAccessError(f"SEC EDGAR network error for {url}: {exc.reason}") from exc
    raise SecFairAccessError(f"SEC EDGAR request failed after {max_retries} retries: {last_exc}")


def resolve_cik_for_ticker(
    ticker: str,
    *,
    user_agent: str | None = None,
    timeout_seconds: int = 30,
) -> str:
    """Resolve a US stock ticker to a 10-digit CIK via SEC company_tickers.json."""
    sym = str(ticker or "").strip().upper()
    if not sym:
        raise SecFairAccessError("Ticker must be a non-empty string.")
    mapping = fetch_sec_json(
        SEC_COMPANY_TICKERS_URL,
        user_agent=user_agent,
        timeout_seconds=timeout_seconds,
    )
    for entry in mapping.values():
        if str(entry.get("ticker", "")).upper() == sym:
            return normalize_cik(entry["cik_str"])
    raise SecFairAccessError(f"Ticker {sym!r} not found in SEC company_tickers.json.")


def load_company_facts(
    *,
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    company_facts: dict[str, Any] | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Return SEC CompanyFacts dict either from offline payload or live data.sec.gov fetch."""
    if company_facts is not None:
        if not isinstance(company_facts, dict) or "facts" not in company_facts:
            raise SecFairAccessError("Invalid offline company_facts payload: missing 'facts' object.")
        return company_facts

    if cik is not None and str(cik).strip():
        cik10 = normalize_cik(cik)
    elif ticker is not None and str(ticker).strip():
        cik10 = resolve_cik_for_ticker(ticker, user_agent=user_agent, timeout_seconds=timeout_seconds)
    else:
        raise SecFairAccessError(
            "Provide either 'company_facts' (offline), 'cik', or 'ticker' with a valid User-Agent."
        )

    url = SEC_COMPANY_FACTS_URL.format(cik10=cik10)
    return fetch_sec_json(url, user_agent=user_agent, timeout_seconds=timeout_seconds)


def load_submissions(
    *,
    cik: str | int | None = None,
    ticker: str | None = None,
    user_agent: str | None = None,
    submissions: dict[str, Any] | None = None,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Return SEC Submissions JSON either from offline payload or live data.sec.gov fetch."""
    if submissions is not None:
        if not isinstance(submissions, dict):
            raise SecFairAccessError("Invalid offline submissions payload.")
        return submissions

    if cik is not None and str(cik).strip():
        cik10 = normalize_cik(cik)
    elif ticker is not None and str(ticker).strip():
        cik10 = resolve_cik_for_ticker(ticker, user_agent=user_agent, timeout_seconds=timeout_seconds)
    else:
        raise SecFairAccessError("Provide either 'submissions' (offline), 'cik', or 'ticker'.")

    url = SEC_SUBMISSIONS_URL.format(cik10=cik10)
    return fetch_sec_json(url, user_agent=user_agent, timeout_seconds=timeout_seconds)
