"""Dual-mode Apify Actor + MCP Server entrypoint for SEC EDGAR XBRL + CrossFoot Audit MCP."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

from .mcp_server import (
    TOOL_TO_PPE_EVENT,
    ChargeCallback,
    create_standby_http_server,
    execute_tool,
    run_stdio_server,
)


async def run_actor_payload(
    actor_input: dict[str, Any],
    *,
    charge_cb: ChargeCallback | None = None,
) -> dict[str, Any]:
    """Execute one batch Actor payload and invoke the matching PPE billing hook."""
    if not isinstance(actor_input, dict):
        raise ValueError("Actor input must be a JSON object.")

    mode = str(actor_input.get("mode") or "three_statement_reconcile").strip()
    if mode not in TOOL_TO_PPE_EVENT:
        raise ValueError(
            f"Unsupported mode '{mode}'. Choose one of: {', '.join(TOOL_TO_PPE_EVENT)}"
        )

    if charge_cb is not None:
        res = charge_cb("actor-start", 1)
        if asyncio.iscoroutine(res):
            await res

    result = execute_tool(mode, actor_input)

    if charge_cb is not None:
        res2 = charge_cb(TOOL_TO_PPE_EVENT[mode], 1)
        if asyncio.iscoroutine(res2):
            await res2

    return result


async def apify_main() -> None:
    """Production Apify Cloud entrypoint with multi-tenant Standby X-Actor-Request-ID billing."""
    from apify import Actor  # type: ignore[import-not-found]

    async with Actor:
        async def _sdk_charge(
            event_name: str,
            count: int = 1,
            request_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> Any:
            try:
                return await Actor.charge(
                    event_name=event_name,
                    count=count,
                    idempotency_key=idempotency_key,
                    request_id=request_id,
                )
            except Exception as exc:  # noqa: BLE001
                Actor.log.warning(f"Actor.charge({event_name}) skipped/failed: {exc}")
                return None

        meta_origin = os.environ.get("APIFY_META_ORIGIN", "").upper()
        if meta_origin == "STANDBY":
            port = int(
                os.environ.get(
                    "APIFY_CONTAINER_PORT", os.environ.get("ACTOR_STANDBY_PORT", "4321")
                )
            )
            loop = asyncio.get_running_loop()
            httpd = create_standby_http_server("0.0.0.0", port, charge_cb=_sdk_charge, loop=loop)
            Actor.log.info(
                f"SEC EDGAR XBRL Audit MCP Standby server listening on http://0.0.0.0:{port}/mcp"
            )
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                while thread.is_alive():
                    await asyncio.sleep(1.0)
            finally:
                httpd.shutdown()
            return

        actor_input = await Actor.get_input() or {}
        result = await run_actor_payload(actor_input, charge_cb=_sdk_charge)
        await Actor.push_data(result)
        await Actor.set_value("OUTPUT", result)
        Actor.log.info(f"Completed {result['mode']} -> verdict={result['verdict']}: {result['summary']}")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="SEC EDGAR XBRL + CrossFoot Audit MCP — Apify Actor & MCP Server"
    )
    p.add_argument("--local", action="store_true", help="Run locally in batch CLI mode")
    p.add_argument("--input", type=str, default=None, help="Inline JSON input payload for --local")
    p.add_argument("--input-file", type=Path, default=None, help="JSON input file for --local")
    p.add_argument("--mcp-http", action="store_true", help="Run local MCP Standby HTTP server")
    p.add_argument("--mcp-stdio", action="store_true", help="Run local MCP stdio server")
    p.add_argument("--host", type=str, default="127.0.0.1", help="HTTP host for --mcp-http")
    p.add_argument("--port", type=int, default=8090, help="HTTP port for --mcp-http")
    return p


def cli_main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.mcp_stdio:
        return run_stdio_server()

    if args.mcp_http:
        httpd = create_standby_http_server(args.host, args.port)
        print(
            f"SEC EDGAR XBRL Audit MCP HTTP server listening on http://{args.host}:{args.port}/mcp",
            file=sys.stderr,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.shutdown()
        return 0

    if args.local:
        if args.input_file:
            payload = json.loads(args.input_file.read_text(encoding="utf-8"))
        elif args.input:
            payload = json.loads(args.input)
        else:
            raise SystemExit("Provide --input '<json>' or --input-file <path> with --local")
        result = asyncio.run(run_actor_payload(payload))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    asyncio.run(apify_main())
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
