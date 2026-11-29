"""Discovery: whole-market screen → active pool → low/high-vol baskets.

The screener request/response shape is pinned here (it was recovered from the
MCP tool schema), and the writer must never disturb broad_etf, leveraged,
labels or ETF look-through holdings.
"""

from __future__ import annotations

import yaml

from moomoo_bot.broker.moomoo_mcp import MoomooMCPClient
from moomoo_bot.broker.types import ScreenRow
from moomoo_bot.discovery import DiscoveryResult, select, write_baskets

ROWS = [
    ScreenRow("AAA", turnover_usd=50e6, range_pct=1.0),
    ScreenRow("BBB", turnover_usd=40e6, range_pct=3.0),
    ScreenRow("CCC", turnover_usd=30e6, range_pct=2.0),
    ScreenRow("DDD", turnover_usd=20e6, range_pct=0.5),
]

BASKETS = {
    "version": 1,
    "baskets": {
        "broad_etf": {"label": "Broad", "tickers": ["SPY"]},
        "low_vol": {"label": "Low", "tickers": ["OLD_LOW"]},
        "high_vol": {"label": "High", "tickers": ["OLD_HIGH"]},
        "leveraged": {"label": "Lev", "tickers": ["TQQQ"]},
    },
    "labels": {"SPY": {"sector": "broad_market"}},
    "etf_holdings": {"SPY": {"as_of": "2026-11-17", "coverage": 0.4,
                             "weights": {"AAA": 0.05}}},
}


def test_select_ranks_by_dollar_volume_and_splits_volatility():
    result = select(ROWS, active_names=3, high_vol_share=0.5, min_candidates=3)
    assert result is not None
    assert result.screened == 4
    assert result.active == ("AAA", "BBB", "CCC")
    assert result.low_vol == ("AAA",)
    assert result.high_vol == ("BBB", "CCC")
    assert result.added == ("AAA", "BBB", "CCC")
    assert result.removed == ()


def test_select_fails_closed_below_min_candidates():
    assert select(ROWS[:2], active_names=3, high_vol_share=0.5, min_candidates=3) is None
    # a row without a dollar-volume value cannot be ranked, so it does not count
    blind = [ScreenRow("AAA", range_pct=1.0), ScreenRow("BBB", range_pct=1.0)]
    assert select(blind, active_names=2, high_vol_share=0.5, min_candidates=1) is None


def test_select_skips_fixed_baskets_and_keeps_held_names():
    result = select(
        [ScreenRow("SPY", turnover_usd=99e9, range_pct=1.0), *ROWS],
        active_names=2, high_vol_share=0.5, min_candidates=3,
        fixed={"SPY"}, held={"DDD", "ZZZ"}, current={"DDD": "low_vol", "ZZZ": "high_vol"})
    assert result is not None
    assert "SPY" not in result.active
    assert "CCC" not in result.active          # below the active cut
    assert result.low_vol == ("AAA", "DDD")   # held DDD is below the range boundary
    assert result.high_vol == ("BBB", "ZZZ")  # held with no row keeps high_vol


def test_write_baskets_touches_only_the_discovered_lists(tmp_path):
    path = tmp_path / "baskets.yaml"
    path.write_text("# header line\n\n" + yaml.safe_dump(BASKETS), encoding="utf-8")
    result = DiscoveryResult(screened=4, low_vol=("AAA",), high_vol=("BBB", "CCC"),
                             added=("AAA", "BBB", "CCC"), removed=("OLD_LOW", "OLD_HIGH"))
    assert write_baskets(path, BASKETS, result) is True

    text = path.read_text(encoding="utf-8")
    assert text.startswith("# header line")
    updated = yaml.safe_load(text)
    assert updated["baskets"]["low_vol"]["tickers"] == ["AAA"]
    assert updated["baskets"]["high_vol"]["tickers"] == ["BBB", "CCC"]
    assert updated["baskets"]["broad_etf"]["tickers"] == ["SPY"]
    assert updated["baskets"]["leveraged"]["tickers"] == ["TQQQ"]
    assert updated["labels"] == BASKETS["labels"]
    assert updated["etf_holdings"] == BASKETS["etf_holdings"]
    assert write_baskets(path, updated, result) is False


class StubMCP:
    def __init__(self, body):
        self.body = body
        self.calls: list[tuple[str, dict]] = []

    def call(self, name, args=None):
        self.calls.append((name, args or {}))
        return self.body


def _screener_item(symbol="US.AAPL", stock_type="STOCK"):
    def node(kind, value):
        return {kind: {"res": {"result_type": 2, "ival": str(value)}}}
    item = {"code": symbol,
            "results": [node("basic_property_result", 1101),
                        node("simple_property_result", 123450),
                        node("simple_property_result", 3_000_000_000_000),
                        node("cumulative_property_result", 25_000_000_000),
                        node("cumulative_property_result", 2100)]}
    if stock_type is not None:
        item["stock_type"] = stock_type
    return item


def test_screener_client_parses_the_openapi_envelope():
    mcp = StubMCP({"ret_code": 0, "s": "ok",
                   "data": {"items": [_screener_item(), {"results": []}]}})
    rows = MoomooMCPClient(mcp, acc_id=1).screen_us_stocks(
        min_price=1.0, min_market_cap=500_000_000.0, min_turnover_usd=20_000_000.0)
    assert rows == [ScreenRow("AAPL", price=123.45, market_cap=3e9,
                              turnover_usd=5e6, range_pct=2.1, stock_type="STOCK")]
    name, args = mcp.calls[0]
    assert name == "quote_stock_screen"
    assert {"simple_field_query": {"simple_field": 1, "screen_value_list": [2]}} \
        in args["screen_queries"]
    lowers = [q.get("simple_property_query", {}).get("lower") for q in args["screen_queries"]]
    lowers += [q.get("cumulative_property_query", {}).get("lower")
               for q in args["screen_queries"]]
    assert {"value": 1000, "includes": True} in lowers
    assert {"value": 500_000_000_000, "includes": True} in lowers
    assert {"value": 100_000_000_000, "includes": True} in lowers  # 5-day total
    assert [list(q)[0] for q in args["retrieve_queries"]] == \
        ["basic_property", "simple_property", "simple_property",
         "cumulative_property", "cumulative_property"]


def test_screener_client_accepts_a_bare_payload():
    mcp = StubMCP({"items": [_screener_item("NVDA")]})
    rows = MoomooMCPClient(mcp, acc_id=1).screen_us_stocks(
        min_price=1.0, min_market_cap=500_000_000.0, min_turnover_usd=20_000_000.0,
        limit=900)
    assert [r.ticker for r in rows] == ["NVDA"]
    assert mcp.calls[0][1]["limit"] == 300


def test_screener_client_drops_only_explicitly_reported_non_equity_types():
    # live backend reports no type at all (2026-11-23); untyped rows must pass
    items = [_screener_item("US.SONN", "BOND"),
             _screener_item("US.PREFX", "PREFERRED"),
             _screener_item("US.NOTYPE", None),
             _screener_item("US.SPY", "ETF"),
             _screener_item("US.AAPL")]
    mcp = StubMCP({"ret_code": 0, "s": "ok", "data": {"items": items}})
    rows = MoomooMCPClient(mcp, acc_id=1).screen_us_stocks(
        min_price=1.0, min_market_cap=500_000_000.0, min_turnover_usd=20_000_000.0)
    assert [(r.ticker, r.stock_type) for r in rows] == [
        ("NOTYPE", ""), ("SPY", "ETF"), ("AAPL", "STOCK")]
