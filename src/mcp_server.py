"""Standards-compliant MCP JSON-RPC 2.0 server for SEC EDGAR XBRL + CrossFoot Audit.

Supports:
- Apify Standby HTTP mode (Streamable HTTP JSON-RPC on POST `/mcp` or `/`, plus GET `/health`
  and `x-apify-container-server-readiness-probe` readiness probe) with multi-tenant
  `X-Actor-Request-ID` PPE billing forwarding.
- Local stdio mode (`--mcp-stdio`) for direct Claude Desktop / Cursor testing.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Awaitable, Callable

from . import __version__
from .xbrl_audit import (
    get_company_facts,
    period_diff_anomalies,
    provenance_audit,
    three_statement_reconcile,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "sec-xbrl-audit-mcp"

# Mapping from MCP tool name -> Apify Pay-Per-Event (PPE) event name in .actor/pay_per_event.json
TOOL_TO_PPE_EVENT: dict[str, str] = {
    "get_company_facts": "company-facts-fetch",
    "three_statement_reconcile": "filing-reconcile",
    "period_diff_anomalies": "anomaly-scan",
    "provenance_audit": "provenance-audit",
}

ChargeCallback = Callable[..., Awaitable[Any] | Any]

_COMMON_COMPANY_PROPS: dict[str, Any] = {
    "cik": {"type": "string", "description": "SEC CIK (10-digit or unpadded, e.g. '0000320193')."},
    "ticker": {"type": "string", "description": "US stock ticker symbol (e.g. 'AAPL')."},
    "user_agent": {
        "type": "string",
        "description": "SEC fair-access User-Agent with contact email (or set SEC_USER_AGENT env var).",
    },
    "company_facts": {
        "type": "object",
        "description": "Optional offline SEC CompanyFacts JSON payload for zero-network execution.",
    },
}

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_company_facts",
        "description": (
            "Extract structured SEC EDGAR US-GAAP CompanyFacts with exact accession number (accn), "
            "form (10-K/10-Q), fiscal period, filed date, unit, and value provenance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_COMPANY_PROPS,
                "concepts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of US-GAAP concept tags to extract.",
                },
                "form": {"type": "string", "description": "Optional form filter ('10-K' or '10-Q')."},
                "accn": {"type": "string", "description": "Optional SEC accession number filter."},
                "limit_per_concept": {"type": "integer", "default": 8},
            },
        },
    },
    {
        "name": "three_statement_reconcile",
        "description": (
            "Reconcile an SEC filing's Balance Sheet, Income Statement, and Cash Flow identities "
            "using the deterministic CrossFoot Decimal engine and attach XBRL tag + accession provenance. "
            "Fails closed when required tags are missing or accounting equations break."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_COMPANY_PROPS,
                "form": {"type": "string", "default": "10-K", "description": "Target form ('10-K' or '10-Q')."},
                "accn": {"type": "string", "description": "Optional specific accession number."},
                "tolerance": {"type": "number", "default": 1.0, "description": "Tolerance in USD."},
                "required_roles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Required canonical roles before fail-closed abort.",
                },
            },
        },
    },
    {
        "name": "period_diff_anomalies",
        "description": (
            "Compare SEC filing periods to detect restated numbers (same period with changed value in a "
            "later accession), large sequential QoQ/YoY swings, and missing required US-GAAP tags."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_COMPANY_PROPS,
                "concepts": {"type": "array", "items": {"type": "string"}},
                "required_concepts": {"type": "array", "items": {"type": "string"}},
                "threshold_pct": {"type": "number", "default": 50.0},
            },
        },
    },
    {
        "name": "provenance_audit",
        "description": (
            "Fail-closed provenance verification of LLM-extracted financial claims against ground-truth "
            "SEC XBRL tags, accession numbers, period end dates, units, and exact Decimal values."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_COMPANY_PROPS,
                "claims": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of {tag, value, unit, accn, end, label?} claim dicts.",
                },
                "tolerance": {"type": "number", "default": 0.0},
            },
            "required": ["claims"],
        },
    },
]


def execute_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool call to the deterministic SEC XBRL auditor."""
    args = arguments or {}
    cik = args.get("cik")
    ticker = args.get("ticker")
    user_agent = args.get("user_agent") or args.get("userAgent")
    company_facts = args.get("company_facts") or args.get("companyFacts")

    if tool_name == "get_company_facts":
        return get_company_facts(
            cik=cik,
            ticker=ticker,
            user_agent=user_agent,
            company_facts=company_facts,
            concepts=args.get("concepts"),
            form=args.get("form"),
            accn=args.get("accn"),
            limit_per_concept=int(args.get("limit_per_concept", 8)),
        )
    if tool_name == "three_statement_reconcile":
        return three_statement_reconcile(
            cik=cik,
            ticker=ticker,
            user_agent=user_agent,
            company_facts=company_facts,
            form=args.get("form", "10-K"),
            accn=args.get("accn"),
            tolerance=args.get("tolerance", 1.0),
            required_roles=args.get("required_roles") or args.get("requiredRoles"),
        )
    if tool_name == "period_diff_anomalies":
        return period_diff_anomalies(
            cik=cik,
            ticker=ticker,
            user_agent=user_agent,
            company_facts=company_facts,
            concepts=args.get("concepts"),
            required_concepts=args.get("required_concepts") or args.get("requiredConcepts"),
            threshold_pct=float(args.get("threshold_pct", args.get("thresholdPct", 50.0))),
        )
    if tool_name == "provenance_audit":
        return provenance_audit(
            claims=args.get("claims") or [],
            cik=cik,
            ticker=ticker,
            user_agent=user_agent,
            company_facts=company_facts,
            tolerance=args.get("tolerance", 0.0),
        )
    raise KeyError(f"Unknown tool: {tool_name}")


async def _maybe_charge(
    charge_cb: ChargeCallback | None,
    event_name: str,
    count: int = 1,
    *,
    request_id: str | None = None,
    idempotency_key: str | None = None,
) -> None:
    if charge_cb is None:
        return
    sig = inspect.signature(charge_cb)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw or ("request_id" in params and "idempotency_key" in params):
        res = charge_cb(
            event_name,
            count,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
    else:
        res = charge_cb(event_name, count)
    if inspect.isawaitable(res):
        await res


async def handle_jsonrpc_message(
    message: dict[str, Any],
    *,
    charge_cb: ChargeCallback | None = None,
    request_id: str | None = None,
) -> dict[str, Any] | None:
    """Process one MCP JSON-RPC 2.0 request and forward multi-tenant request_id to PPE billing."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {
            "jsonrpc": "2.0",
            "id": message.get("id") if isinstance(message, dict) else None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
        }

    req_id = message.get("id")
    method = str(message.get("method") or "")
    params = message.get("params") or {}

    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": __version__,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": MCP_TOOLS},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        if tool_name not in TOOL_TO_PPE_EVENT:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: '{tool_name}'"},
            }
        try:
            result = execute_tool(tool_name, tool_args)
            event_name = TOOL_TO_PPE_EVENT[tool_name]
            idem = f"{request_id}:{req_id}:{event_name}" if request_id else None
            await _maybe_charge(
                charge_cb,
                event_name,
                1,
                request_id=request_id,
                idempotency_key=idem,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, ensure_ascii=False, indent=2),
                        }
                    ],
                    "structuredContent": result,
                    "isError": False,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Tool error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: '{method}'"},
    }


def create_standby_http_server(
    host: str,
    port: int,
    *,
    charge_cb: ChargeCallback | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> ThreadingHTTPServer:
    """Create an HTTP server supporting Apify Standby probes + MCP POST /mcp."""

    class MCPRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.headers.get("x-apify-container-server-readiness-probe") or self.path in (
                "/",
                "/health",
                "/healthz",
            ):
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "server": SERVER_NAME,
                        "version": __version__,
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "tools": [t["name"] for t in MCP_TOOLS],
                    },
                )
                return
            self._send_json(404, {"error": "Not found. POST JSON-RPC 2.0 to /mcp or /."})

        def do_POST(self) -> None:  # noqa: N802
            if self.path not in ("/", "/mcp"):
                self._send_json(404, {"error": "Use POST /mcp or POST / for MCP JSON-RPC."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw_body)
            except Exception as exc:  # noqa: BLE001
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                )
                return

            actor_request_id = (
                self.headers.get("X-Actor-Request-ID")
                or self.headers.get("x-actor-request-id")
            )

            if loop is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(
                    handle_jsonrpc_message(
                        payload,
                        charge_cb=charge_cb,
                        request_id=actor_request_id,
                    ),
                    loop,
                )
                response = fut.result(timeout=30)
            else:
                response = asyncio.run(
                    handle_jsonrpc_message(
                        payload,
                        charge_cb=charge_cb,
                        request_id=actor_request_id,
                    )
                )

            if response is None:
                self.send_response(202)
                self.end_headers()
                return
            self._send_json(200, response)

    return ThreadingHTTPServer((host, port), MCPRequestHandler)


def run_stdio_server(charge_cb: ChargeCallback | None = None) -> int:
    """Serve newline-delimited MCP JSON-RPC over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        resp = asyncio.run(handle_jsonrpc_message(msg, charge_cb=charge_cb))
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
