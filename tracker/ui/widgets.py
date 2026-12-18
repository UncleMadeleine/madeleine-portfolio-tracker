"""跨页面复用的 Streamlit 控件参数.

页面上的 selectbox 选项都是固定的少量选项, 不需要输入过滤。Streamlit 默认
开启的可搜索下拉在移动端聚焦时会弹出虚拟键盘, 键盘压缩可视视口又让浏览器
把控件滚回视野、下拉层在上下之间重新定位, 表现就是整页上下闪动 (尤其 iOS
Safari / Android Chrome)。传 ``filter_mode=None`` 后 Streamlit 关闭输入
过滤并把内部输入框设为 ``inputmode="none"``, 点开下拉不再弹键盘。
"""

from __future__ import annotations

STATIC_SELECT_KW: dict[str, object] = {"filter_mode": None}
