import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "localagentsweeper", Path(__file__).resolve().parents[1] / "scripts" / "localagentsweeper.py")
sweeper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweeper)


@pytest.mark.parametrize("tool", ["sim_trade_input_order", "sim_trade_cancel_order", "sim_trade_modify_order"])
def test_broker_writes_are_refused_before_connect(tool, monkeypatch):
    monkeypatch.setattr(sweeper, "build_transport", lambda *args: pytest.fail("must not connect"))
    assert sweeper.main([tool]) == 2


def test_broker_probe_keeps_paper_account_pin(monkeypatch):
    calls = []
    client = SimpleNamespace(acc_id=5830191, market_id=100, connect=lambda: None,
                             close=lambda: None,
                             _mcp=SimpleNamespace(call=lambda tool, args: (
                                 calls.append((tool, args)), {})[1]))
    monkeypatch.setattr(sweeper, "ConfigManager", lambda: SimpleNamespace(current=lambda: None))
    monkeypatch.setattr(sweeper, "Secrets", lambda: None)
    monkeypatch.setattr(sweeper, "build_transport", lambda *args: client)
    assert sweeper.main(["sim_trade_position_list", '{"acc_id":5828025}']) == 0
    assert calls == [("sim_trade_position_list", {"acc_id": 5830191, "market": 100})]


def test_position_list_gets_integer_market_and_pinned_account():
    args = sweeper.tool_args("sim_trade_position_list", {},
                             acc_id="5827152", market_id=100)
    assert args == {"acc_id": "5827152", "market": 100}
    assert isinstance(args["market"], int)  # -5 when the market is missing


def test_history_orders_translate_dates_to_microseconds():
    args = sweeper.tool_args("sim_trade_history_order_list",
                             {"start": "2026-11-18", "end": "2026-11-18"},
                             acc_id="5827152", market_id=100)
    begin = int(datetime(2026, 11, 18, tzinfo=UTC).timestamp()) * 1_000_000
    assert args["time_begin"] == begin
    assert args["time_end"] == begin + 86_400_000_000 - 1
    assert args["page_size"] == 100 and "start" not in args


def test_quote_tools_are_not_account_scoped():
    args = sweeper.tool_args("quote_stock_quote", {"code_list": ["US.NVDA"]},
                             acc_id="5827152", market_id=100)
    assert args == {"code_list": ["US.NVDA"]}
