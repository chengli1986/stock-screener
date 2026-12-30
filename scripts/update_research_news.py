#!/usr/bin/env python3
"""update_research_news.py — 研报页「相关新闻」章节的数据采集

设计见 docs-site/docs/superpowers/specs/2026-08-11-research-news-section-design.md

## 两层数据，两种取法（这是本脚本唯一的结构性决定）

公告   巨潮/披露易支持日期区间  → 每次重拉近 30 天，无历史包袱
新闻   东财固定只给 10 条       → 每日抓、按 url 去重追加 jsonl，回读近 30 天

实测盛科通信 10 条新闻只覆盖 4 天——不攒历史就拼不出用户要的「近一个月」。
而公告不必攒：日期区间接口一次就给全，攒反而会积累一份可能已经歪掉的副本。
"""

import html
import json
import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

BJT = timezone(timedelta(hours=8))
REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config" / "research_stocks.json"
DATA_DIR = REPO.parent / "docs-site" / "data"
# Live site data dir. Tests point RESEARCH_DEPLOY_DATA_DIR at a temp dir (tests/conftest.py)
# so no test run can copy fixture data over the live files (2026-11-20 incident).
DEPLOY_DATA_DIR = Path(os.environ.get("RESEARCH_DEPLOY_DATA_DIR", "/var/www/overview/data"))
WINDOW_DAYS = 30
EMPTY_RESULT_PROBE_DAYS = 365
PROBE_RETRY_DELAY_S = 2

# 扩窗自检遇到这些异常＝**瞬时**故障（非 JSON 响应/限流网关页、硬超时、连接层
# 错误），重试一次再定性。⚠KeyError 刻意不在此列：扩窗 KeyError 才是 schema
# 真变了的信号，重试无意义，把它当瞬时错误会重犯「静默报 0 条」那条 Critical。
# `json.JSONDecodeError` 同时覆盖 requests 的同名子类；`OSError` 覆盖
# `requests.exceptions.RequestException`（继承自 IOError）与 ConnectionError。
_TRANSIENT_PROBE_ERRORS = (json.JSONDecodeError, TimeoutError, OSError)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from news_rules import LAYER_LABEL, LAYER_ORDER, classify, group_events  # noqa: E402
from cninfo_http import ensure_cninfo_headers  # noqa: E402


def call_with_timeout(fn, timeout_s: int, label: str = ""):
    """daemon 线程 + join 硬超时。akshare/yfinance 内部 requests 普遍不带 timeout。"""
    import threading

    box: dict = {}

    def runner():
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001
            box["e"] = e

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        raise TimeoutError(f"{label} exceeded {timeout_s}s")
    if "e" in box:
        raise box["e"]
    return box.get("v")


# ── 采集 ─────────────────────────────────────────────────────────────────────

# ★实测（Fix A，2026-08-12 全量审计）：巨潮公告链接把 announcementTime 拼在
# query string 里、日期和时间之间是个原样未编码的空格——
#   .../detail?stockCode=300308&...&announcementTime=2026-07-29 00:00:00
# 浏览器导航会自动编码成 %20、照样能打开，但任何非浏览器消费者（curl / 链接
# 检查器 / 部分下游客户端）会直接拒绝：`curl: (3) URL rejected: Malformed
# input to a URL function`。实测 245 条链接里 70 条中招（29%），全部集中在
# 300308/300408/300750 这三只创业板股——巧合地正是池子里全部 300xxx 标的。
#
# safe 字符集覆盖 URL 里本就该保留原样的分隔符（? & = : / 等），只让空格
# 这类真正的非法字符被编码——`.` `-` `_` `~` 和字母数字本来就是 quote() 的
# 默认安全字符，不需要显式列出。
_URL_SAFE_CHARS = "%:/?&=#@+,;~"


def _clean_url(u: str) -> str:
    """百分号编码 URL 里的非法字符（目前已知的唯一肇因：巨潮公告链接里未编码
    的空格），保持其余部分逐字节不变。

    ★必须幂等，绝不能把已经合法的 URL 二次编码——`%20` 若被当成待编码内容，
    会变成 `%2520`。做法是把 `%` 本身也放进 safe 集合：quote() 因此完全不碰
    任何已经存在的 `%XX` 序列（那本就是字母/数字，quote() 默认就不编码），
    只有裸露的非法字符（如空格）才会被转成 `%XX`。

    ``{key}-news-raw.jsonl`` 用 url 做去重键（见 `merge_news_history`）：
    实测现存 119 条历史新闻 url 里 0 条含空格，所以这次改动不会让存量记录
    变形；但若这里破了幂等性，将来任何一次改动都可能让同一条新闻因为 url
    变了形而被误判成新条目，反复追加。
    """
    if not u:
        return u
    return quote(u, safe=_URL_SAFE_CHARS)


def fetch_cninfo_announcements(code: str, days: int = WINDOW_DAYS) -> list[dict]:
    """巨潮按代码 + 日期区间拉公告。港股不覆盖（巨潮 market='沪深京'）。

    ★akshare 对**结果集为空**的窗口会抛 `KeyError`（内部试图对空 DataFrame
    选列），而不是老老实实返回空 df——这与「函数本身坏了」在异常层面完全
    无法区分。实测长光华芯近 30 天真的 0 条公告，遇到的正是这个 KeyError，
    若直接当异常处理会被上层置为 `announcements_error=True`，从此再也不会
    被判定为「确认 0 条」，`688048-news.json` 冻结在故障发生前那一版。

    窄窗 KeyError 时用 `EMPTY_RESULT_PROBE_DAYS`（一年）扩窗自检一次：
    - 扩窗**成功**（不抛异常，无论返回多少行）→ 函数对这只股票工作正常，
      窄窗口确实是真·0 条 → 返回 `[]`
    - 扩窗**也抛异常** → 是真的故障，原样把窄窗那个 `KeyError` 抛出，交给
      上层置 `None` 哨兵

    ★2026-08-26 生产告警补强：扩窗自检本身是「多打一次请求」的判据，第二发
    被上游限流（巨潮返回非 JSON → `JSONDecodeError`）就会把真·0 条误判成真实
    故障，产生假告警且当日该股公告不更新。所以**网络类**异常重试一次
    （`_TRANSIENT_PROBE_ERRORS`），两发都失败才定性；扩窗 KeyError 仍然立刻
    定性，不重试。

    ⚠不要图省事把「捕获 KeyError」直接当「0 条」——那样一旦 akshare 真的
    改了 schema（不是空结果这个已知怪癖），会静默报告 0 条，页面又开始说
    假话，等于把这条 Critical 换个方向再犯一次。扩窗只在 KeyError 时才多
    花一次请求，正常路径零开销。
    """
    def _query(window_days: int):
        import akshare as ak

        ensure_cninfo_headers()  # 巨潮拒绝非浏览器 UA（HTTP 555），见 cninfo_http.py
        end = date.today()
        start = end - timedelta(days=window_days)
        return ak.stock_zh_a_disclosure_report_cninfo(
            symbol=code, market="沪深京",
            start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))

    try:
        df = call_with_timeout(lambda: _query(days), 60, label=f"cninfo[{code}]")
    except KeyError as e:
        print(f"WARN: [{code}] cninfo 近{days}天空结果触发 akshare KeyError"
              f"（{e}），扩窗到 {EMPTY_RESULT_PROBE_DAYS} 天自检...", file=sys.stderr)
        for attempt in (1, 2):
            try:
                call_with_timeout(lambda: _query(EMPTY_RESULT_PROBE_DAYS), 60,
                                  label=f"cninfo-probe[{code}]")
                break
            except _TRANSIENT_PROBE_ERRORS as probe_err:
                if attempt == 2:
                    print(f"WARN: [{code}] 扩窗自检两发都失败"
                          f"（{type(probe_err).__name__}: {probe_err}），"
                          f"判定为真实故障，原样抛出", file=sys.stderr)
                    raise e from probe_err
                print(f"WARN: [{code}] 扩窗自检遇瞬时故障"
                      f"（{type(probe_err).__name__}: {probe_err}），"
                      f"{PROBE_RETRY_DELAY_S}s 后重试一次", file=sys.stderr)
                time.sleep(PROBE_RETRY_DELAY_S)
            except Exception as probe_err:  # noqa: BLE001
                print(f"WARN: [{code}] 扩窗自检也失败（{type(probe_err).__name__}: "
                      f"{probe_err}），判定为真实故障，原样抛出", file=sys.stderr)
                raise e from probe_err
        print(f"[{code}] 扩窗自检成功，确认近{days}天真·0条公告", file=sys.stderr)
        return []

    if df is None or df.empty:
        return []
    return [{"kind": "announcement",
             "title": str(r["公告标题"]).strip(),
             "date": str(r["公告时间"])[:10],
             "url": _clean_url(str(r["公告链接"]).strip()),
             "category": None}
            for _, r in df.iterrows()]


def fetch_em_news(code: str) -> list[dict]:
    """东财个股新闻，固定返回最新 10 条。"""
    def _work():
        import akshare as ak

        return ak.stock_news_em(symbol=code)

    df = call_with_timeout(_work, 60, label=f"em-news[{code}]")
    if df is None or df.empty:
        return []
    return [{"kind": "news",
             "title": str(r["新闻标题"]).strip(),
             "date": str(r["发布时间"])[:10],
             "url": _clean_url(str(r["新闻链接"]).strip()),
             "source": str(r.get("文章来源") or "").strip()}
            for _, r in df.iterrows()]


# ── 港股 ─────────────────────────────────────────────────────────────────────
#
# 巨潮 market='沪深京' 不含港股，港股走港交所披露易官方查询接口。
# 需先把股票代码换成内部 stockId（智谱 02513 → 1000286748），该映射写进
# config/research_stocks.json 的 hkex_stock_id 缓存，避免每次多一次请求。

_HKEX_BASE = "https://www1.hkexnews.hk"
_HKEX_SEARCH = _HKEX_BASE + "/search/titleSearchServlet.do"
_HKEX_HEADERS = {"User-Agent": "Mozilla/5.0"}


def parse_hkex_rows(rows: list[dict]) -> list[dict]:
    """披露易返回行 → 统一结构。

    ★日期是 DD/MM/YYYY。弄反会让全部条目掉出 30 天窗口——静默失败，页面只是空着。
    ★SHORT_TEXT 是官方分类（月報表 / 公告及通告 - [配售]），比猜标题可靠，
      带进 category 供 classify() 优先使用；它还带 HTML 实体（如 `&#x2f;` 表示
      `/`），不 unescape 会原样落盘，Task 5 若直接渲染就会露出乱码。
    ★日期解析失败的行直接丢弃会让公告数「悄悄变少」——与「窗口内真的只有这些」
      不可区分（Task 3 那条 Critical 的同类问题）。丢弃条数 >0 时打 WARN。
    """
    out = []
    dropped = 0
    sample = None
    for r in rows or []:
        raw_date = str(r.get("DATE_TIME") or "").strip()
        try:
            d = datetime.strptime(raw_date.split()[0], "%d/%m/%Y").strftime("%Y-%m-%d")
        except (ValueError, IndexError):
            dropped += 1
            if sample is None:
                sample = raw_date
            continue
        link = str(r.get("FILE_LINK") or "").strip()
        category = html.unescape(str(r.get("SHORT_TEXT") or "").replace("<br/>", "")).strip()
        out.append({
            "kind": "announcement",
            "title": str(r.get("TITLE") or "").strip(),
            "date": d,
            "url": _clean_url((_HKEX_BASE + link) if link.startswith("/") else link),
            "category": category,
        })
    if dropped:
        print(f"WARN: hkex 日期解析失败，丢弃 {dropped} 条（样例 DATE_TIME={sample!r}）",
              file=sys.stderr)
    return out


def _hkex_truncated(outer: dict) -> bool:
    """`hasNextRow` 为真表示 rowRange=100 截断了结果，近 30 天实际条数可能更多。"""
    return outer.get("hasNextRow") in (True, "true", "True", "Y", "y", "1", 1)


def fetch_hkex_announcements(stock_id: str, days: int = WINDOW_DAYS) -> list[dict]:
    """按港交所内部 stockId 拉近 N 天公告。自带 timeout，不走 call_with_timeout。"""
    import requests

    end = date.today()
    start = end - timedelta(days=days)
    params = {"sortDir": "0", "sortByOptions": "DateTime", "category": "0",
              "market": "SEHK", "stockId": str(stock_id), "documentType": "-1",
              "fromDate": start.strftime("%Y%m%d"), "toDate": end.strftime("%Y%m%d"),
              "title": "", "searchType": "1", "t1code": "-2", "t2Gcode": "-2",
              "t2code": "-2", "rowRange": "100", "lang": "ZH"}
    r = requests.get(_HKEX_SEARCH, params=params, headers=_HKEX_HEADERS, timeout=30)
    r.raise_for_status()
    outer = json.loads(r.text)
    if _hkex_truncated(outer):
        print(f"WARN: hkex[{stock_id}] rowRange=100 已截断（recordCnt="
              f"{outer.get('recordCnt')!r}），实际条数可能更多", file=sys.stderr)
    return parse_hkex_rows(json.loads(outer["result"]))


def hk_yf_ticker(symbol: str) -> str:
    """港股代码 → yfinance ticker。必须补足到 4 位前导零。

    ★`symbol.lstrip('0')` 只在「去零后仍 ≥4 位」时碰巧对（如智谱 02513 →
    2513.HK）。对腾讯 00700 会推导成 700.HK，汇丰 00005 会推导成 5.HK——
    都是错的（正确是 0700.HK / 0005.HK）。yfinance 对错误 ticker **不抛异常，
    静默返回空 news**，池子里将来加入这类代码只会得到一个空新闻层，没有任何
    告警可查。用 `int()` 往返 + 补零，对任意位数代码都稳。
    """
    return f"{int(symbol):04d}.HK"


def fetch_yf_news(ticker: str) -> list[dict]:
    """yfinance 的 news 字段。⚠ 它按标签松散关联，会有话题漂移
    （实测智谱的结果里混进过 BNB 币），分层时靠 classify 兜不住——
    这是港股新闻层质量明显低于 A 股的已知代价。"""
    def _work():
        import yfinance as yf

        return yf.Ticker(ticker).news or []

    raw = call_with_timeout(_work, 60, label=f"yf-news[{ticker}]") or []
    out = []
    for x in raw:
        c = x.get("content") or x
        pub = str(c.get("pubDate") or "")[:10]
        if not pub:
            continue
        out.append({"kind": "news",
                    "title": str(c.get("title") or "").strip(),
                    "date": pub,
                    "url": _clean_url(str((c.get("canonicalUrl") or {}).get("url")
                                          or c.get("link") or "").strip()),
                    "source": str((c.get("provider") or {}).get("displayName") or "")})
    return out


# ── 新闻攒历史 ───────────────────────────────────────────────────────────────


def merge_news_history(key: str, fresh: list[dict], data_dir: Path,
                       now: str | None = None, days: int = WINDOW_DAYS) -> list[dict]:
    """按 url 去重追加进 `{key}-news-raw.jsonl`，回读窗口内的条目。

    ★窗口只影响返回值，**不删磁盘上的历史**——删了就再也拼不回更长的时间线。
    ★这份 jsonl 全系统唯一不可重建（东财只给最新 10 条），因此写盘用
      「写临时文件 + `os.replace()`」原子替换，绝不半路截断成坏文件。
    ★损坏的单行只丢它自己，不静默——打 WARN 到 stderr，其余好数据全保留。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / f"{key}-news-raw.jsonl"
    if path.is_symlink():
        # os.replace 会把符号链接整个换成普通文件；先解析到真实路径，
        # 后续读写都对真实文件操作，不破坏链接本身。
        path = Path(os.path.realpath(path))

    rows: list[dict] = []
    seen: set = set()
    if path.exists():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"WARN: [{key}] news-raw.jsonl 第{lineno}行 JSON 解析失败，跳过: {e}",
                      file=sys.stderr)
                continue
            if not isinstance(r, dict):
                print(f"WARN: [{key}] news-raw.jsonl 第{lineno}行不是对象，跳过: {r!r}",
                      file=sys.stderr)
                continue
            rows.append(r)
            seen.add(r.get("url"))

    added = 0
    for it in fresh:
        if not it.get("url") or it["url"] in seen:
            continue
        seen.add(it["url"])
        rows.append(it)
        added += 1
    if added:
        rows.sort(key=lambda r: str(r.get("date") or ""))
        tmp = path.parent / f"{path.name}.tmp{os.getpid()}"
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                       encoding="utf-8")
        os.replace(tmp, path)

    cutoff = _cutoff(now, days)
    return [r for r in rows if str(r.get("date") or "") >= cutoff]


def _cutoff(now: str | None, days: int) -> str:
    base = (datetime.strptime(now, "%Y-%m-%d").date() if now
            else datetime.now(BJT).date())
    return (base - timedelta(days=days)).strftime("%Y-%m-%d")


# ── 合成 ─────────────────────────────────────────────────────────────────────


def build_payload(key: str, name: str, announcements: list[dict] | None,
                  news: list[dict], now: str | None = None,
                  news_aliases: list[str] | None = None) -> dict:
    """分层 + 聚合 + 排序，产出页面直接消费的结构。

    ``announcements=None`` 是「本次抓取失败，公告状况未知」的哨兵，与
    ``announcements=[]``（抓取成功、确认窗口内 0 条）**语义不同**：前者绝不能
    写成 `announcements_empty=True`，那会让页面打印「近 30 天无公告披露」这句
    假话——真相是我们根本没拿到数据，不是公司真的没有公告。

    ``news_aliases``：sector 层（板块与市场）的相关性判定用。**默认 None**
    时不构造 company 信息、不传给 `classify()`，行为与新增 sector 层之前
    完全一致——这样既有测试（大量调用本函数、从不传这个参数）一条不用改。
    传入（哪怕是空列表 `[]`）才会启用相关性判定：新闻标题不含公司名/代码/
    别名任一个，就会被降权到 sector。
    """
    cutoff = _cutoff(now, WINDOW_DAYS)
    announcements_error = announcements is None
    ann_list = announcements if announcements is not None else []
    items = [x for x in (list(ann_list) + list(news))
             if str(x.get("date") or "") >= cutoff]

    company = ({"name": name, "symbol": key, "aliases": list(news_aliases)}
               if news_aliases is not None else None)

    buckets: dict = {layer: [] for layer in LAYER_ORDER}
    for it in items:
        buckets[classify(it, company)].append(it)

    groups = []
    for layer in LAYER_ORDER:
        rows = buckets[layer]
        if not rows:
            continue
        rows = group_events(sorted(rows, key=lambda x: str(x.get("date") or ""), reverse=True))
        groups.append({"layer": layer, "label": LAYER_LABEL[layer], "items": rows})

    ann_in_window = [a for a in ann_list if str(a.get("date") or "") >= cutoff]
    return {
        "symbol": key,
        "name": name,
        "window_days": WINDOW_DAYS,
        "as_of": now or datetime.now(BJT).strftime("%Y-%m-%d"),
        "groups": groups,
        # ★空态要显式标出来：实测长光华芯近 30 天 0 条公告。
        # 页面据此说明「近 30 天无公告披露」，而不是留白。
        # 但只在抓取**成功**的前提下才成立——见 announcements_error。
        "announcements_empty": (not announcements_error) and len(ann_in_window) == 0,
        "announcements_error": announcements_error,
        "is_empty": len(groups) == 0,
    }


# ── 落盘 ─────────────────────────────────────────────────────────────────────


def write_and_deploy(key: str, payload: dict, data_dir: Path,
                     deploy_dir: Path | None) -> Path | None:
    """写 `{key}-news.json` 并部署。

    两条「不覆盖」守卫：
    ★ 空 payload 不覆盖已有文件——抓取失败时照常写盘，会把昨天好的数据换成空壳。
    ★ `announcements_error` 为真也不覆盖——哪怕新闻抓取成功、payload 整体不算
      「空」，写出去也会把 `announcements_empty` 定死成一句假话，还顺手抹掉
      昨天那份真实的公告数据。设计文档第 6 节：「某一层抓取失败 → 不覆盖已有
      数据」，这里补的正是「公告空但新闻不空」这个比全空常见得多的场景。
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / f"{key}-news.json"
    if (payload.get("is_empty") or payload.get("announcements_error")) and path.exists():
        reason = "本次无内容" if payload.get("is_empty") else "公告抓取失败"
        print(f"  [{key}] {reason}，保留既有文件（不覆盖）")
        return None
    # ★原子写（2026-10-17）：cron 现在 exit 1 也提交，写到一半出错的半截文件
    #   会被提交进 git，所以同 news-raw.jsonl 一样「写临时文件 + os.replace()」。
    #   符号链接先解析到真实路径，否则 os.replace 会把链接换成普通文件。
    if path.is_symlink():
        path = Path(os.path.realpath(path))
    tmp = path.parent / f"{path.name}.tmp{os.getpid()}"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    if deploy_dir and Path(deploy_dir).is_dir():
        shutil.copy2(path, Path(deploy_dir) / path.name)
    return path


# ── main ─────────────────────────────────────────────────────────────────────


def write_alert_summary(errors: list[str], labels: dict[str, str]) -> None:
    """把失败明细写进 cron-wrapper 提供的 `$CRON_ALERT_SUMMARY`，告警邮件带出来。

    errors 的元素是 `key:层:异常名`（整只失败时是 `key:异常名`）；每项写一行
    `代码 名称  层：异常名`。没有这个环境变量（手动运行）就什么都不做；
    写不进去只打 WARN——告警明细是锦上添花，不能改变退出码。
    """
    path = os.environ.get("CRON_ALERT_SUMMARY")
    if not path or not errors:
        return
    lines = []
    for msg in errors:
        key, _, detail = msg.partition(":")
        lines.append(f"{key} {labels.get(key, '')}  {detail.replace(':', '：')}")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:  # noqa: BLE001
        print(f"WARN: 告警明细写入失败 {path}: {type(e).__name__}: {e}", file=sys.stderr)


def main() -> int:
    stocks = json.loads(CONFIG.read_text(encoding="utf-8"))
    errors = []
    labels: dict[str, str] = {}
    for s in stocks:
        key = s.get("snapshot_key") or s["symbol"]
        name = s.get("name")
        is_hk = s.get("exchange") == "HK"
        labels[key] = f"{name}（港股）" if is_hk else f"{name}"
        # ★整只股票包一层 try/except：一只失败不该拖垮其余——实测过历史
        # jsonl 里一行合法 JSON 但非 dict（如裸数字 123）会让 `.get()` 抛
        # AttributeError，若不隔离，后面的股票全部不处理。
        try:
            if is_hk:
                sid = s.get("hkex_stock_id")
                if not sid:
                    # 缺映射＝公告层不可用，与抓取失败同样处理：哨兵 None，
                    # 绝不是 []（那会让 build_payload 断言「确认 0 条」）。
                    print(f"WARN: [{key}] 缺 hkex_stock_id，公告层标记为失败",
                          file=sys.stderr)
                    anns = None
                    errors.append(f"{key}:公告:缺hkex_stock_id")
                else:
                    try:
                        anns = fetch_hkex_announcements(sid)
                    except Exception as e:  # noqa: BLE001
                        print(f"WARN: [{key}] 披露易抓取失败: {type(e).__name__}: {e}",
                              file=sys.stderr)
                        anns = None
                        errors.append(f"{key}:公告:{type(e).__name__}")
                try:
                    fresh = fetch_yf_news(s.get("yf_ticker") or hk_yf_ticker(s["symbol"]))
                except Exception as e:  # noqa: BLE001
                    print(f"WARN: [{key}] yfinance 新闻失败: {type(e).__name__}: {e}",
                          file=sys.stderr)
                    fresh = []
                    errors.append(f"{key}:新闻:{type(e).__name__}")
            else:
                try:
                    anns = fetch_cninfo_announcements(s["symbol"])
                except Exception as e:  # noqa: BLE001
                    print(f"WARN: [{key}] 公告抓取失败: {type(e).__name__}: {e}", file=sys.stderr)
                    # 哨兵 None：与「抓取成功、确认 0 条」区分，见 build_payload。
                    anns = None
                    errors.append(f"{key}:公告:{type(e).__name__}")
                try:
                    fresh = fetch_em_news(s["symbol"])
                except Exception as e:  # noqa: BLE001
                    print(f"WARN: [{key}] 新闻抓取失败: {type(e).__name__}: {e}", file=sys.stderr)
                    fresh = []     # 新闻走 merge_news_history 回读历史，不会说谎
                    errors.append(f"{key}:新闻:{type(e).__name__}")
            news = merge_news_history(key, fresh, DATA_DIR)
            if "news_aliases" not in s:
                # 2026-08-11 二审「顺带」项：新股票忘配 news_aliases 时，
                # 相关性判定会静默启用（退化成只按公司名+代码匹配），一旦
                # 公司名/代码在真实新闻标题里出现率低，整页可能塌成
                # sector-only 且没有任何告警——打 WARN，不改变行为（仍然
                # 启用判定，只是配置缺项不该悄悄发生）。
                print(f"WARN: [{key}] config 未配置 news_aliases，"
                      f"相关性判定退化为只按公司名+代码匹配", file=sys.stderr)
            payload = build_payload(key, name, anns, news,
                                    news_aliases=s.get("news_aliases") or [])
            write_and_deploy(key, payload, DATA_DIR, DEPLOY_DATA_DIR)
            ann_str = "抓取失败" if anns is None else f"{len(anns)} 条"
            tag = "（港股）" if is_hk else ""
            print(f"  [{key}] ✓ {name}{tag}  公告 {ann_str} / 新闻 {len(news)} 条"
                  f"  分 {len(payload['groups'])} 层")
        except Exception as e:  # noqa: BLE001
            msg = f"{key}:{type(e).__name__}"
            print(f"ERROR: [{key}] {name} FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            errors.append(msg)
            continue

    if errors:
        print(f"\n=== FAILED ({len(errors)}) ===", file=sys.stderr)
        for msg in errors:
            print(f"  {msg}", file=sys.stderr)
        write_alert_summary(errors, labels)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
