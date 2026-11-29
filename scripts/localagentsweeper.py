"""Read-only pinned-paper broker probe for llmagentsweeper.

Calls the moomoo MCP proxy through the bot's pinned transport, but only a
whitelist of read-only tools. Trade tools (input/cancel/modify) are refused
outright, and every account-scoped call is forced onto broker.paper_acc_id —
this script cannot trade or touch another account.

Usage:
    uv run python scripts/localagentsweeper.py --list
    uv run python scripts/localagentsweeper.py sim_trade_position_list
    uv run python scripts/localagentsweeper.py sim_trade_history_order_list '{"start":"2026-11-18","end":"2026-11-18"}'
    uv run python scripts/localagentsweeper.py quote_stock_quote '{"code_list":["US.NVDA"]}'

Account-scoped calls get integer `market` (the broker rejects a missing/non-integer
one with ret_code -3/-5). History order queries translate `start`/`end` dates to
the microsecond epoch window the broker expects.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from moomoo_bot.broker import BrokerError, MCPAuthRequired, build_transport  # noqa: E402
from moomoo_bot.config import ConfigManager, Secrets  # noqa: E402

READ_ONLY_TOOLS = frozenset({
    "sim_trade_account_list",
    "sim_trade_cash_info",
    "sim_trade_position_list",
    "sim_trade_history_order_list",
    "quote_stock_quote",
    "quote_market_snapshot",
    "quote_cur_kline",
    "quote_history_kline",
    "quote_order_book",
    "quote_market_state",
})


def _micros(value, *, end_of_day: bool = False) -> int:
    """ISO date/datetime or epoch number → microseconds (broker time unit)."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    seconds = int(ts.timestamp())
    if end_of_day and len(text) == 10:  # date-only end includes that whole day
        return (seconds + 86_400) * 1_000_000 - 1
    return seconds * 1_000_000


def tool_args(tool: str, args: dict, *, acc_id: str, market_id: int) -> dict:
    """Force account scope and give the broker the parameter shapes it requires."""
    args = dict(args)
    if tool.startswith("sim_trade_") and tool != "sim_trade_account_list":
        args["acc_id"] = acc_id
        args["market"] = int(market_id)
        if tool == "sim_trade_history_order_list":
            for src, dst in (("start", "time_begin"), ("end", "time_end")):
                if src in args:
                    args[dst] = _micros(args.pop(src), end_of_day=(src == "end"))
            args.setdefault("page_size", 100)
    return args


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="read-only pinned-paper broker probe")
    parser.add_argument("tool", nargs="?", help="whitelisted MCP tool name")
    parser.add_argument("args", nargs="?", default="{}", help="tool arguments as JSON")
    parser.add_argument("--list", action="store_true", help="print the broker whitelist and exit")
    parser.add_argument("--config", default=None)
    parser.add_argument("--secrets", default=None)
    opts = parser.parse_args(argv)

    if opts.list:
        print("\n".join(sorted(READ_ONLY_TOOLS)))
        return 0
    if not opts.tool:
        parser.error("tool is required (or use --list)")
    if opts.tool not in READ_ONLY_TOOLS:
        print(f"REFUSED: {opts.tool!r} is not in the read-only whitelist", file=sys.stderr)
        return 2
    try:
        args = json.loads(opts.args)
    except json.JSONDecodeError as exc:
        print(f"bad JSON arguments: {exc}", file=sys.stderr)
        return 2
    if not isinstance(args, dict):
        print("arguments must be a JSON object", file=sys.stderr)
        return 2

    cfg = ConfigManager(opts.config) if opts.config else ConfigManager()
    secrets = Secrets(opts.secrets) if opts.secrets else Secrets()
    client = build_transport(cfg.current(), secrets)
    try:
        client.connect()  # fail-closed: verifies the pinned account and market
        args = tool_args(opts.tool, args, acc_id=client.acc_id,
                         market_id=client.market_id)
        data = client._mcp.call(opts.tool, args)
    except MCPAuthRequired as exc:
        print(f"operator OAuth consent pending: {exc}", file=sys.stderr)
        return 3
    except BrokerError as exc:
        print(f"broker fault: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(json.dumps(data, indent=2, default=str))
    # A tool-level failure must be visible to the calling agent, not exit 0.
    return 0 if data.get("ret_code") in (None, 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())