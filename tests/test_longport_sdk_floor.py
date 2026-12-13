"""longbridge/longport SDK 版本下限护栏。

`tracker.events` 的长桥日历路径依赖 `CalendarCategory` / `CalendarContext`,
这两个符号自 4.3.0 才有。Madeleine 优先加载改名后的 longbridge SDK,
旧环境回退 longport; 本测试对实际选中的 SDK 检查版本与符号。
"""

from __future__ import annotations

import importlib.metadata as metadata

import pytest

from tracker import longport as lp

pytest.importorskip(
    lp.sdk_package_name(), reason="长桥 SDK 未安装 (可选依赖)"
)

REQUIRED_MAJOR_MINOR = (4, 3)
_REQUIRED_SYMBOLS = ("CalendarCategory", "CalendarContext")


def _package_name() -> str:
    return lp.sdk_package_name()


def test_longport_meets_declared_minimum():
    """实际选中的 SDK 版本必须满足声明的 >= 4.3.0."""
    from packaging.version import Version

    package = _package_name()
    installed = Version(metadata.version(package))
    required = Version(f"{REQUIRED_MAJOR_MINOR[0]}.{REQUIRED_MAJOR_MINOR[1]}")

    assert installed >= required, (
        f"{package} {installed} 低于声明下限 {required};\n"
        f"  升级: pip install '{package}>={required}'\n"
        f"  否则 tracker.events 的长桥日历会降级, "
        f"TestLongportBatchCache 的用例会因含义不明的 ImportError 失败"
    )


def test_calendar_symbols_exist():
    """events.py 用到的 CalendarCategory/CalendarContext 必须存在."""
    openapi = lp._sdk()
    missing = [s for s in _REQUIRED_SYMBOLS if not hasattr(openapi, s)]
    assert not missing, f"{_package_name()}.openapi 缺少 {missing}; 需要 >=4.3.0"


def test_calendar_category_members_used_by_events():
    """events.py 按名字取 CalendarCategory.<member>, 这些成员必须存在."""
    CalendarCategory = lp._sdk().CalendarCategory

    for member in ("Report", "Dividend", "Ipo", "Meeting", "Split"):
        assert hasattr(CalendarCategory, member), (
            f"CalendarCategory.{member} 不存在; events 的 {member} 类事件会失败"
        )


def test_calendar_context_has_finance_calendar():
    """CalendarContext.finance_calendar 是分页取日历的入口."""
    assert hasattr(lp._sdk().CalendarContext, "finance_calendar")
