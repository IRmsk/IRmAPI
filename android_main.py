"""IRmAPI Android 版主程序（Kivy）—— 供 buildozer 打包成 APK。

功能与桌面版一致：
  1) 启动时后台拉起 FastAPI 网关（端口 5005）
  2) Kivy 原生界面：显示服务状态 + 三个按钮
     - 打开控制台：用 Android WebView 内嵌显示 http://127.0.0.1:5005/console
     - 一键登录豆包 / DeepSeek / 千问：Android WebView 打开登录页，
       登录成功后经 CookieManager 自动读取 Cookie 写入 .env 并热生效
  3) 关掉窗口即退出（网关随进程结束）

打包：`buildozer android debug`（详见 buildozer.spec 与 README）。
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

log = logging.getLogger("irmapi.android")

# Kivy 中文字体：用 LabelBase.register 注册系统中文字体，再设为默认
from kivy.config import Config
from kivy.core.text import LabelBase
_CJK_FONT_CANDIDATES = [
    "/system/fonts/NotoSansCJK-Regular.ttc",
    "/system/fonts/NotoSansSC-Regular.otf",
    "/system/fonts/NotoSansMonoCJKsc-Regular.otf",
    "/system/fonts/DroidSansFallback.ttf",
    "/system/fonts/NotoSerifCJK-Regular.ttc",
]
for _f in _CJK_FONT_CANDIDATES:
    if os.path.exists(_f):
        try:
            LabelBase.register(name="IRmCJK", fn_regular=_f)
            Config.set("kivy", "default_font", "IRmCJK")
        except Exception:
            log.warning("中文字体注册失败: %s", _f, exc_info=True)
        break

from kivy.app import App
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.clock import Clock, mainthread

os.environ.setdefault("HOST", "127.0.0.1")
os.environ.setdefault("PORT", "5005")

_PORT = int(os.environ.get("PORT", "5005"))
_BASE_DIR = Path(__file__).resolve().parent


def _data_dir() -> Path:
    """Android 应用可写目录（APK 内 assets 只读）；非 Android 回退到项目目录。"""
    try:
        from jnius import autoclass
        PythonActivity = autoclass("org.kivy.android.PythonActivity")
        ctx = PythonActivity.mActivity.getApplicationContext()
        return Path(ctx.getFilesDir().getAbsolutePath())
    except Exception:
        return _BASE_DIR


def _error_log() -> Path:
    return _data_dir() / "gateway_error.log"


def run_gateway() -> None:
    try:
        import uvicorn
        from server import app
        # Android 上 uvloop 不可用，显式用 asyncio
        uvicorn.run(app, host="127.0.0.1", port=_PORT, log_level="warning", loop="asyncio")
    except Exception:
        log.exception("网关启动失败")
        try:
            _error_log().write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            log.error("错误日志写入失败: %s", _error_log(), exc_info=True)


def wait_port(port: int, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=1)
            return True
        except Exception:
            time.sleep(0.2)
    return False


def reload_gateway() -> None:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{_PORT}/api/reload", method="POST"
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        log.warning("配置热重载失败，网关可能尚未就绪", exc_info=True)


def save_cookie(env_var: str, cookie_str: str) -> str:
    """把抓到的 Cookie 写入 .env（双引号包裹防截断），返回提示。"""
    env = _data_dir() / ".env"
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    val = '"' + cookie_str.replace('"', '\\"') + '"'
    out: list[str] = []
    replaced = False
    for ln in lines:
        if ln.lstrip().startswith(env_var + "="):
            out.append(f"{env_var}={val}")
            replaced = True
        else:
            out.append(ln)
    if not replaced:
        out.append(f"{env_var}={val}")
    env.write_text("\n".join(out) + "\n", encoding="utf-8")
    return f"{env_var} 已保存"


# ---------- Android WebView 登录（pyjnius） ----------
_LOGIN_SPECS = {
    "豆包": ("https://www.doubao.com/chat/", ("sessionid", "sessionid_ss"), "DOUBAO_COOKIE_1"),
    "DeepSeek": ("https://chat.deepseek.com/", ("token",), "DEEPSEEK_COOKIE_1"),
    "通义千问": ("https://tongyi.aliyun.com/", ("tongyi_sso_ticket", "login_aliyunid_ticket"), "QWEN_COOKIE_1"),
}


def android_webview_login(name: str) -> str:
    """在 Android 上用原生 WebView 打开登录页，登录后自动读 Cookie 存 .env。

    用 Kivy 的 @mainthread 调度 UI 操作（不依赖 p4a 的 run_on_ui_thread）。
    """
    url, success_keys, env_var = _LOGIN_SPECS[name]
    _state = {"layout": None, "wv": None, "act": None, "old_view": None}

    @mainthread
    def _show_webview():
        from jnius import autoclass
        PythonActivity = autoclass("org.kivy.android.PythonActivity")
        WebView = autoclass("android.webkit.WebView")
        WebViewClient = autoclass("android.webkit.WebViewClient")
        CookieManager = autoclass("android.webkit.CookieManager")
        LayoutParams = autoclass("android.view.ViewGroup$LayoutParams")
        LinearLayout = autoclass("android.widget.LinearLayout")
        Color = autoclass("android.graphics.Color")

        act = PythonActivity.mActivity
        old_view = act.getDecorView().getRootView()
        layout = LinearLayout(act)
        layout.setBackgroundColor(Color.parseColor("#0b0e14"))
        wv = WebView(act)
        settings = wv.getSettings()
        settings.setJavaScriptEnabled(True)
        settings.setDomStorageEnabled(True)
        settings.setDefaultTextEncodingName("utf-8")
        wv.setWebViewClient(WebViewClient())
        CookieManager.getInstance().setAcceptCookie(True)
        CookieManager.getInstance().setAcceptThirdPartyCookies(wv, True)
        wv.loadUrl(url)
        layout.addView(wv, LayoutParams(-1, -1))
        act.setContentView(layout)
        _state.update(layout=layout, wv=wv, act=act, old_view=old_view)

    @mainthread
    def _restore_view():
        act = _state.get("act")
        old_view = _state.get("old_view")
        if act is not None and old_view is not None:
            try:
                act.setContentView(old_view)
            except Exception:
                log.warning("恢复 WebView 前的界面失败", exc_info=True)

    def _poll():
        from jnius import autoclass
        CookieManager = autoclass("android.webkit.CookieManager")
        deadline = time.time() + 600
        while time.time() < deadline:
            time.sleep(2)
            try:
                cookie = CookieManager.getInstance().getCookie(url) or ""
            except Exception:
                continue
            keys = {k.strip() for k, _v in [p.split("=", 1) for p in cookie.split(";") if "=" in p]}
            if not any(k in success_keys for k in keys):
                continue
            save_cookie(env_var, cookie)
            reload_gateway()
            _restore_view()
            return
    try:
        _show_webview()
    except Exception as e:
        return f"打开登录窗口失败: {e}"
    threading.Thread(target=_poll, daemon=True).start()
    return f"已打开{name}登录窗口，登录成功后自动保存 Cookie 并生效"




class IrmUi(BoxLayout):
    def __init__(self, **kw):
        super().__init__(orientation="vertical", padding=24, spacing=16, **kw)
        self.status = Label(
            text="IRmAPI 网关启动中…",
            font_size="20sp",
            size_hint_y=None,
            height=48,
            color=(0.75, 0.95, 0.93, 1),
        )
        self.add_widget(self.status)
        self.info = Label(
            text=f"端口 {_PORT} · 控制台 /console",
            font_size="14sp",
            size_hint_y=None,
            height=32,
            color=(0.5, 0.65, 0.7, 1),
        )
        self.add_widget(self.info)
        self.add_widget(Button(text="打开控制台", on_press=lambda *a: self.open_console()))
        self.add_widget(Button(text="一键登录豆包（自动抓 Cookie）", on_press=lambda *a: self.do_login("豆包")))
        self.add_widget(Button(text="一键登录 DeepSeek（自动抓 Cookie）", on_press=lambda *a: self.do_login("DeepSeek")))
        self.add_widget(Button(text="一键登录通义千问（自动抓 Cookie）", on_press=lambda *a: self.do_login("通义千问")))
        self.add_widget(Button(text="退出", on_press=lambda *a: App.get_running_app().stop()))
        Clock.schedule_once(self._tick, 0.5)

    def _tick(self, dt):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{_PORT}/ping", timeout=1)
            self.status.text = "IRmAPI 网关运行中 ✓"
        except Exception:
            msg = "网关未就绪"
            try:
                if _error_log().exists():
                    err = _error_log().read_text(encoding="utf-8")
                    last = err.strip().splitlines()[-1] if err.strip() else ""
                    msg = f"网关启动失败: {last[:60]}"
            except Exception:
                log.warning("读取网关错误日志失败", exc_info=True)
            self.status.text = msg
        Clock.schedule_once(self._tick, 3)

    def open_console(self):
        try:
            from jnius import autoclass

            PythonActivity = autoclass("org.kivy.android.PythonActivity")
            WebView = autoclass("android.webkit.WebView")
            WebViewClient = autoclass("android.webkit.WebViewClient")
            LayoutParams = autoclass("android.view.ViewGroup$LayoutParams")

            act = PythonActivity.mActivity
            wv = WebView(act)
            wv.getSettings().setJavaScriptEnabled(True)
            wv.getSettings().setDomStorageEnabled(True)
            wv.getSettings().setDefaultTextEncodingName("utf-8")
            wv.setWebViewClient(WebViewClient())
            wv.loadUrl(f"http://127.0.0.1:{_PORT}/console")
            act.setContentView(wv)
        except Exception:
            import webbrowser

            webbrowser.open(f"http://127.0.0.1:{_PORT}/console")

    def do_login(self, name):
        msg = android_webview_login(name)
        self.status.text = msg


class IrmApiApp(App):
    def build(self):
        self.title = "IRmAPI"
        # 让网关从 Android 可写目录读 .env（APK 内 assets 只读）
        os.environ["IRMAPI_ENV_FILE"] = str(_data_dir() / ".env")
        threading.Thread(target=run_gateway, daemon=True).start()
        threading.Thread(target=self._wait_and_report, daemon=True).start()
        return IrmUi()

    def _wait_and_report(self):
        ok = wait_port(_PORT)
        time.sleep(0.5)


if __name__ == "__main__":
    IrmApiApp().run()
