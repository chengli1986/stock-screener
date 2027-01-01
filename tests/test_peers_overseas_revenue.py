"""fetch_overseas_peer 的营收取行：2027-01 起 Yahoo 只给 "Operating Revenue"。"""
import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_research_peers.py"
sys.path.insert(0, str(_SCRIPT.parent))
_spec = importlib.util.spec_from_file_location("update_research_peers_t", _SCRIPT)
urp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(urp)


class _FakeTicker:
    def __init__(self, rows):
        col = pd.Timestamp("2026-06-30")
        self.financials = pd.DataFrame({col: rows})


def _cfg():
    return {"ticker": "COHR", "symbol": "COHR", "key": "cohr", "name": "Coherent", "name_cn": "Coherent"}


def test_operating_revenue_fallback(monkeypatch):
    rows = {"Operating Revenue": 7.118e9, "Net Income": 8.05e8, "Gross Profit": 2.669e9}
    monkeypatch.setattr(urp.yf, "Ticker", lambda t: _FakeTicker(rows))
    try:
        p = urp.fetch_overseas_peer(_cfg())
    except KeyError as e:   # 配置字段缺了：说明测试桩不全，不是本修复的问题
        pytest.fail(f"cfg stub missing key {e}")
    assert p["revenue_usd_b"] == pytest.approx(7.12, abs=0.01)


def test_no_revenue_row_still_fails_loudly(monkeypatch):
    rows = {"Net Income": 8.05e8, "Gross Profit": 2.669e9}
    monkeypatch.setattr(urp.yf, "Ticker", lambda t: _FakeTicker(rows))
    with pytest.raises(ValueError, match="Total Revenue not found"):
        urp.fetch_overseas_peer(_cfg())
