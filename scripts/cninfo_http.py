"""巨潮（cninfo）请求补浏览器 User-Agent。

2026-12-29 起 www.cninfo.com.cn 对非浏览器 UA 返回 HTTP 555、空正文
（python-requests / curl 默认 UA 都是 555，`Mozilla/5.0` 是 200）。
akshare 1.18.25 的 `stock_zh_a_disclosure_report_cninfo` 在
`akshare/stock_feature/stock_disclosure_cninfo.py` 里直接 `requests.get/post`，
不带 headers，于是 `r.json()` 抛 `JSONDecodeError`。

`ensure_cninfo_headers()` 只把**那一个模块**的 `requests` 换成薄代理：
`get`/`post` 在调用方没给 User-Agent 时补一个，其余原样转发。全局
`requests` 不动，别的模块不受影响。任务书：
docs/superpowers/specs/2026-12-30-cninfo-user-agent-design.md
"""
from __future__ import annotations

import importlib
import sys
import threading
from typing import Any


CNINFO_MODULE = "akshare.stock_feature.stock_disclosure_cninfo"
VERIFIED_AKSHARE_VERSION = "1.18.25"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_lock = threading.Lock()


def _with_ua(kwargs: dict) -> dict:
    """返回补好 UA 的 kwargs 副本；调用方的 dict 不改，已有 UA（任意大小写）不覆盖。"""
    out = dict(kwargs)
    headers = dict(out.get("headers") or {})
    if not any(str(k).lower() == "user-agent" for k in headers):
        headers["User-Agent"] = BROWSER_UA
    out["headers"] = headers
    return out


class _UARequests:
    """代替 akshare 巨潮模块里的 `requests`：只改 get/post，其余转发给真模块。"""

    _cninfo_ua_proxy = True

    def __init__(self, real: Any) -> None:
        self._real = real

    def get(self, url, **kwargs):
        return self._real.get(url, **_with_ua(kwargs))

    def post(self, url, **kwargs):
        return self._real.post(url, **_with_ua(kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def ensure_cninfo_headers() -> None:
    """装代理（幂等、线程安全）。akshare 结构对不上时抛 RuntimeError，不静默跳过。"""
    with _lock:
        try:
            mod = importlib.import_module(CNINFO_MODULE)
        except ImportError as e:
            raise RuntimeError(
                f"cninfo_http: 找不到 {CNINFO_MODULE}（akshare {_ak_version()}），"
                f"巨潮 UA 修复装不上") from e
        cur = getattr(mod, "requests", None)
        if cur is None:
            raise RuntimeError(
                f"cninfo_http: {CNINFO_MODULE} 里没有 requests 属性"
                f"（akshare {_ak_version()}），巨潮 UA 修复装不上")
        if getattr(cur, "_cninfo_ua_proxy", False):
            return
        version = _ak_version()
        if version != VERIFIED_AKSHARE_VERSION:
            print(f"WARN: cninfo_http 只在 akshare {VERIFIED_AKSHARE_VERSION} 上验证过，"
                  f"当前 {version}；若巨潮又报 JSONDecodeError，先查 akshare 是否改了请求方式",
                  file=sys.stderr)
        mod.requests = _UARequests(cur)


def _ak_version() -> str:
    try:
        import akshare
        return str(getattr(akshare, "__version__", "?"))
    except Exception:  # noqa: BLE001 — 只用于报错文案
        return "?"


__all__ = ["ensure_cninfo_headers", "BROWSER_UA", "CNINFO_MODULE"]
