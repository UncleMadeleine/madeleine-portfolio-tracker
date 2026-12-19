"""走势对比搜索接口集成验证 (AppTest, 不联网): 搜索 → 选中 → 追加进对比代码."""

from __future__ import annotations

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import tracker.prices as prices
import tracker.search as search_mod
import tracker.ui.kline_page as kline_page

_SCRIPT = """
import tracker.ui.kline_page as kp
kp.set_quick_symbols(["AAPL"])
kp.render_kline_page(False)
"""


def _fake_ohlc(symbol, months=12, prefer_akshare=False, **kw):
    idx = pd.date_range("2024-01-01", periods=30, freq="D")
    return pd.DataFrame(
        {
            "date": idx,
            "open": 1.0,
            "high": 1.2,
            "low": 0.9,
            "close": [1.0 + i * 0.01 for i in range(30)],
            "volume": 100.0,
        }
    )


def _fake_grouped(query, limit_per_domain=8):
    return {
        "cn": [{"code": "600519.SS", "name": "贵州茅台", "market": "A", "type": "cn"}],
        "global": [
            {"code": "NVDA", "name": "NVIDIA", "market": "US", "type": "global"}
        ],
        "crypto": [],
    }


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(prices, "get_ohlc", _fake_ohlc)
    monkeypatch.setattr(search_mod, "search_grouped", _fake_grouped)
    monkeypatch.setattr(kline_page, "_KLINE_CHART", lambda **kw: None)
    kline_page.cached_kline.clear()
    return AppTest.from_string(_SCRIPT, default_timeout=30).run()


def _compare_view(app):
    """切到「走势对比」子功能并返回 app (懒加载: 仅激活时才渲染其控件)."""
    next(
        s for s in app.segmented_control if s.key == "kline_subview"
    ).set_value("走势对比").run()
    return app


def test_search_pick_appends_to_compare(app):
    """走势对比子功能: 搜索下拉选中 NVDA → 自动追加进对比代码并取数渲染."""
    app = _compare_view(app)
    app.text_input("cmp_search_query").set_value("NVIDIA").run()
    glb = next(s for s in app.selectbox if any("NVDA" in o for o in s.options))
    glb.set_value(next(o for o in glb.options if "NVDA" in o)).run()
    ms = app.multiselect[0]
    assert "NVDA" in ms.value
    assert any("NVDA" in m.value for m in app.markdown)


def test_repick_same_result_no_dup(app):
    """同一搜索结果二次选中: 不产生重复代码."""
    app = _compare_view(app)
    app.text_input("cmp_search_query").set_value("NVIDIA").run()
    glb = next(s for s in app.selectbox if any("NVDA" in o for o in s.options))
    glb.set_value(next(o for o in glb.options if "NVDA" in o)).run()
    app.text_input("cmp_search_query").set_value("NVIDIA").run()
    glb = next(s for s in app.selectbox if any("NVDA" in o for o in s.options))
    if glb.value is not None:
        glb.set_value(next(o for o in glb.options if "NVDA" in o)).run()
    ms = app.multiselect[0]
    assert ms.value.count("NVDA") == 1


def test_single_tab_search_unchanged(app):
    """单只查询子功能搜索行为不变: 选中回填代码输入框 (kline_symbol)."""
    app.text_input("kline_search_query").set_value("NVIDIA").run()
    glb = next(s for s in app.selectbox if any("NVDA" in o for o in s.options))
    glb.set_value(next(o for o in glb.options if "NVDA" in o)).run()
    ti = [t for t in app.text_input if t.key == "kline_symbol"][0]
    assert ti.value == "NVDA"


def test_consecutive_search_rebuilds_selectbox(app, monkeypatch):
    """连续搜索: 选中结果/更换查询词后下拉必须重建, 不能残留旧选择."""
    def _by_query(query, limit_per_domain=8):
        if query == "nu":
            return {
                "cn": [],
                "global": [
                    {"code": "NU", "name": "Nu Holdings", "market": "US", "type": "global"},
                    {"code": "NUE", "name": "Nucor", "market": "US", "type": "global"},
                ],
                "crypto": [],
            }
        if query == "axiay":
            return {
                "cn": [],
                "global": [
                    {"code": "AXIAY", "name": "Axia", "market": "US", "type": "global"}
                ],
                "crypto": [],
            }
        return {"cn": [], "global": [], "crypto": []}

    monkeypatch.setattr(search_mod, "search_grouped", _by_query)
    app.text_input("kline_search_query").set_value("nu").run()
    first = next(s for s in app.selectbox if any(o.startswith("NU ") for o in s.options))
    assert first.value is None
    first.set_value("NU · Nu Holdings").run()
    assert app.text_input("kline_symbol").value == "NU"
    # 选中后旧 key 必须消失, 新下拉重置为空
    rebuilt = next(s for s in app.selectbox if any(o.startswith("NU ") for o in s.options))
    assert rebuilt.key != first.key
    assert rebuilt.value is None
    # 换查询词再搜: 必须出现 AXIAY 新结果, 且 not 残留旧 NU 选择
    app.text_input("kline_search_query").set_value("axiay").run()
    second = next(
        s for s in app.selectbox if any(o.startswith("AXIAY ") for o in s.options)
    )
    assert second.key not in (first.key, rebuilt.key)
    assert second.value is None
    second.set_value("AXIAY · Axia").run()
    assert app.text_input("kline_symbol").value == "AXIAY"
