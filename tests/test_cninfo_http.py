#!/usr/bin/env python3
"""test_cninfo_http.py — 巨潮 UA 代理（不打网络）

2026-12-29 起巨潮对非浏览器 UA 返回 HTTP 555 空体。任务书：
docs/superpowers/specs/2026-12-30-cninfo-user-agent-design.md
"""

import importlib
import importlib.util
import sys
import threading
import types
from pathlib import Path

import pytest
import requests

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "scripts"))
import cninfo_http  # noqa: E402


class _Recorder:
    """假 requests：记下收到的 kwargs，不发请求。"""

    class exceptions:  # noqa: N801 — 模拟 requests.exceptions 命名空间
        RequestException = requests.exceptions.RequestException

    def __init__(self):
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return "resp"

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return "resp"


@pytest.fixture
def fake_mod(monkeypatch):
    """一个假的 akshare 巨潮模块，带假 requests；装进 sys.modules 并让 import_module 拿到它。"""
    mod = types.ModuleType(cninfo_http.CNINFO_MODULE)
    mod.requests = _Recorder()
    monkeypatch.setitem(sys.modules, cninfo_http.CNINFO_MODULE, mod)
    return mod


def _ua(kw):
    return {k.lower(): v for k, v in kw["headers"].items()}["user-agent"]


@pytest.mark.parametrize("method", ["get", "post"])
def test_adds_ua_when_missing(fake_mod, method):
    real = fake_mod.requests
    cninfo_http.ensure_cninfo_headers()
    getattr(fake_mod.requests, method)("http://www.cninfo.com.cn/x", data={"a": 1})
    m, url, kw = real.calls[-1]
    assert m == method.upper() and url.endswith("/x")
    assert _ua(kw) == cninfo_http.BROWSER_UA
    assert kw["data"] == {"a": 1}


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("key", ["User-Agent", "user-agent", "USER-AGENT"])
def test_keeps_caller_ua_and_other_headers_without_mutating(fake_mod, method, key):
    real = fake_mod.requests
    cninfo_http.ensure_cninfo_headers()
    headers = {key: "mine/1.0", "Referer": "https://www.cninfo.com.cn/"}
    before = dict(headers)
    getattr(fake_mod.requests, method)("http://x", headers=headers)
    sent = real.calls[-1][2]["headers"]
    assert sent == before                     # UA 未被覆盖、未多出第二个 UA 键、Referer 保留
    assert headers == before                  # 调用方的字典没被改
    assert sent is not headers


def test_idempotent(fake_mod):
    cninfo_http.ensure_cninfo_headers()
    first = fake_mod.requests
    cninfo_http.ensure_cninfo_headers()
    assert fake_mod.requests is first
    assert not getattr(first._real, "_cninfo_ua_proxy", False)   # 没有包两层


def test_concurrent_install_wraps_once(fake_mod):
    real = fake_mod.requests
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        cninfo_http.ensure_cninfo_headers()

    ts = [threading.Thread(target=go) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert fake_mod.requests._real is real


def test_forwards_other_attributes(fake_mod):
    cninfo_http.ensure_cninfo_headers()
    assert fake_mod.requests.exceptions.RequestException is requests.exceptions.RequestException


def test_missing_module_raises(monkeypatch):
    def boom(name):
        raise ModuleNotFoundError(name)
    monkeypatch.setattr(cninfo_http.importlib, "import_module", boom)
    with pytest.raises(RuntimeError, match="找不到"):
        cninfo_http.ensure_cninfo_headers()


def test_module_without_requests_raises(fake_mod):
    del fake_mod.requests
    with pytest.raises(RuntimeError, match="没有 requests"):
        cninfo_http.ensure_cninfo_headers()


def test_version_mismatch_warns_but_installs(fake_mod, monkeypatch, capsys):
    monkeypatch.setattr(cninfo_http, "_ak_version", lambda: "9.9.9")
    cninfo_http.ensure_cninfo_headers()
    assert "9.9.9" in capsys.readouterr().err
    assert getattr(fake_mod.requests, "_cninfo_ua_proxy", False)


def test_global_requests_untouched(fake_mod):
    get_before = requests.get
    cninfo_http.ensure_cninfo_headers()
    assert requests.get is get_before
    assert sys.modules["requests"] is requests


def test_real_akshare_module_is_the_one_patched():
    """真 akshare：模块路径与 requests 属性都在，装后是代理、全局 requests 未变。"""
    mod = importlib.import_module(cninfo_http.CNINFO_MODULE)
    cninfo_http.ensure_cninfo_headers()
    assert getattr(mod.requests, "_cninfo_ua_proxy", False)
    assert mod.requests._real is requests


# ── 三个入口在调巨潮前都装了代理 ──────────────────────────────────────────

def _load(name):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _order_recorder(monkeypatch, mod):
    import akshare as ak
    order = []
    monkeypatch.setattr(mod, "ensure_cninfo_headers", lambda: order.append("install"))

    def fake(**kw):
        order.append("cninfo")
        import pandas as pd
        return pd.DataFrame()
    monkeypatch.setattr(ak, "stock_zh_a_disclosure_report_cninfo", fake)
    return order


def test_news_installs_before_cninfo(monkeypatch):
    urn = _load("update_research_news")
    order = _order_recorder(monkeypatch, urn)
    urn.fetch_cninfo_announcements("300750")
    assert order[:2] == ["install", "cninfo"]


@pytest.mark.parametrize("name,args", [
    ("update_research_peers", ("300308",)),
    ("update_research_report_data", ("300308", "SZ")),
])
def test_annual_report_lookups_install_before_cninfo(monkeypatch, name, args):
    m = _load(name)
    order = _order_recorder(monkeypatch, m)
    assert m._find_annual_report_url(*args) is None      # 空 df → None
    assert order[:2] == ["install", "cninfo"]
