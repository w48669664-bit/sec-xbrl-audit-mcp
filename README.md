# SEC EDGAR XBRL + CrossFoot Audit MCP

Deterministic **SEC EDGAR CompanyFacts XBRL extraction**, **CrossFoot exact-Decimal three-statement reconciliation**, **restated-period & swing anomaly scanning**, and **fail-closed provenance verification** packaged as a Standby HTTP **MCP Server** and Apify Pay-Per-Event (PPE) Actor.

---

## Why Use This MCP Server?

LLMs routinely misread SEC filings (confusing 3-month vs 9-month 10-Q figures, dropping mezzanine equity, missing restatements across amended/subsequent filings, or hallucinating XBRL figures). This server wraps official `data.sec.gov` CompanyFacts JSON with the deterministic CrossFoot `Decimal` accounting engine:

1. **`get_company_facts`** — Extract structured US-GAAP facts (`10-K` / `10-Q`) with full accession (`accn`), filing date, period span, unit, and value provenance.
2. **`three_statement_reconcile`** — Extract canonical Balance Sheet, Income Statement, and Cash Flow XBRL tags, reconcile accounting identities (`Assets == Liabilities + Equity`, `Assets == LiabilitiesAndStockholdersEquity`, `Revenue - Cost == Gross Profit`, `Gross Profit - OpEx == Operating Income`, `Operating + Investing + Financing + FX == Net Cash Change`, `BS Cash == CF Ending Cash`), and fail closed when required tags are missing.
3. **`period_diff_anomalies`** — Compare periods across filings to flag **restated periods** (same concept & period span reported with a different value in a later accession), sequential swings above `threshold_pct`, and missing required concepts.
4. **`provenance_audit`** — Verify every LLM-extracted claim (`tag`, `value`, `unit`, `accn`, `end`) against ground-truth XBRL facts using exact `Decimal` comparison.

---

## SEC Fair-Access Policy (`SEC_USER_AGENT`)

Per SEC EDGAR fair-access rules (`data.sec.gov`), live requests require a declared application User-Agent containing a contact email or URL, and are strictly rate-limited (`<= 8 req/s` with backoff):

- Pass `user_agent` / `userAgent` in tool arguments / Actor input, **or**
- Set environment variable `SEC_USER_AGENT="YourApp/1.0 (contact@yourdomain.com)"`.
- No User-Agent is ever hardcoded; missing or invalid User-Agent headers fail closed.
- Offline `company_facts` payloads run with **zero network calls**.

---

## Connect via MCP (Claude Desktop / Cursor)

Hosted Apify Remote MCP Server URL:

```text
https://mcp.apify.com/?actors=tangible_flatfish/sec-xbrl-audit-mcp
```

Or configure `@apify/actors-mcp-server` in Claude Desktop / Cursor:

```json
{
  "mcpServers": {
    "sec-xbrl-audit": {
      "command": "npx",
      "args": [
        "-y",
        "@apify/actors-mcp-server",
        "--actors",
        "tangible_flatfish/sec-xbrl-audit-mcp"
      ],
      "env": {
        "APIFY_TOKEN": "<YOUR_APIFY_TOKEN>"
      }
    }
  }
}
```

### Example AI Agent Prompts

- *"Fetch Apple's (`CIK 0000320193`) latest 10-K facts via `get_company_facts` and reconcile all three statements using `three_statement_reconcile`."*
- *"Scan `CIK 0000789019` (`MSFT`) with `period_diff_anomalies` for any restated periods or >30% revenue/asset swings."*
- *"Run `provenance_audit` on these extracted 10-K metrics against `data.sec.gov` and reject any claim whose accession number or exact value mismatches."*

---

## Apify Pay-Per-Event (PPE) Pricing

| Event | Trigger | Price (USD) |
| :--- | :--- | ---: |
| `actor-start` | Batch Actor run initialization (not charged per Standby MCP tool call) | `$0.002` |
| `company-facts-fetch` | `get_company_facts` MCP tool / mode | `$0.005` |
| `filing-reconcile` | `three_statement_reconcile` MCP tool / mode *(Primary)* | `$0.015` |
| `anomaly-scan` | `period_diff_anomalies` MCP tool / mode | `$0.010` |
| `provenance-audit` | `provenance_audit` MCP tool / mode | `$0.010` |

---

## Local Verification & Docker Standby Smoke Test

```bash
NO_PROXY='127.0.0.1,localhost,*' python3 -m pytest -v
docker build -t sec-xbrl-audit-mcp:local .
docker run --rm --network none sec-xbrl-audit-mcp:local python3 -m pytest -v
```
