"""长桥 OAuth 登录子进程入口: python -m tracker.longport_oauth.

独立进程运行 SDK 的 OAuthBuilder.build() — 它会持有 GIL 阻塞整个解释器,
不能嵌入 Streamlit 主进程/线程; 放在子进程里则互不干扰。

状态协议: 全程写 JSON 状态文件 var/longport_oauth_state.json,
  {"status": "waiting"|"ok"|"error", "url": ..., "message": ..., "ts": ...}
UI 侧 (longport_login.py) 用 subprocess.Popen 启动本模块, 轮询状态文件渲染。
token 由 SDK 持久化到 ~/.longbridge/openapi/tokens/<client_id> (新 SDK)
或 ~/.longport/openapi/tokens/<client_id> (旧 SDK) 并自动刷新。
"""

from __future__ import annotations

import os
import sys
import threading

from . import longport
from .oauth_state import STATE_FILENAME, write_state
from .paths import var_dir

_STATE_PATH = var_dir() / STATE_FILENAME
#: 授权等待上限: 用户关掉页面/不再完成授权时, 子进程不能永久占着回调端口.
_OAUTH_WAIT_SECONDS = 600.0


def _write_state(payload: dict) -> None:
    write_state(_STATE_PATH, payload)


def _cancel_alarm() -> None:
    try:
        import signal

        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    except Exception:  # noqa: BLE001 - 平台不支持/测试环境
        pass


def main() -> int:
    cfg = longport.load_config()

    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id or "填入" in client_id:
        _write_state({"status": "error", "message": "longport.json 缺少有效 client_id"})
        print("❌ longport.json 缺少有效 client_id", file=sys.stderr)
        return 2

    def on_open(url: str) -> None:
        _write_state({"status": "waiting", "url": url})
        print(f"请在浏览器中打开以下链接完成长桥授权:\n  {url}", flush=True)
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:  # noqa: BLE001 - 无桌面环境
            pass

    done = threading.Event()

    def _watchdog() -> None:
        if done.wait(_OAUTH_WAIT_SECONDS):
            return
        _write_state(
            {
                "status": "error",
                "message": f"授权等待超过 {int(_OAUTH_WAIT_SECONDS)}s, 已自动取消; 请重新发起登录",
            }
        )
        os._exit(3)

    threading.Thread(target=_watchdog, name="lp-oauth-watchdog", daemon=True).start()
    # OAuthBuilder.build() 可能长期持有 GIL 阻塞 Python 线程, 上面的 watchdog
    # 未必有机会运行; Unix 下再用 SIGALRM 由内核强制结束子进程, 保证不会
    # 永久占着回调端口。默认动作即终止进程。
    try:
        import signal

        if hasattr(signal, "SIGALRM"):
            signal.alarm(int(_OAUTH_WAIT_SECONDS))
    except Exception:  # noqa: BLE001 - 平台不支持时依赖 watchdog 线程
        pass

    try:
        api = longport._sdk()
        port = cfg.get("callback_port")
        builder = (
            api.OAuthBuilder(client_id, int(port))
            if port
            else api.OAuthBuilder(client_id)
        )
        oauth = builder.build(on_open)
        lang = longport._language(api, cfg)
        kwargs = {"language": lang} if lang is not None else {}
        api.Config.from_oauth(oauth, **kwargs)  # 验证凭据真实可用
    except Exception as e:  # noqa: BLE001 - 失败透出
        done.set()
        _cancel_alarm()
        _write_state({"status": "error", "message": str(e)[:300]})
        print(f"❌ 登录失败: {e}", file=sys.stderr)
        return 1
    done.set()
    _cancel_alarm()
    _write_state({"status": "ok"})
    print("✅ 长桥登录成功, token 已缓存 (SDK 自动刷新)。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
