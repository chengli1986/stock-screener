#!/usr/bin/env python3
"""
update_research_financials.py — 季度财务快照更新脚本

每个在 config/research_stocks.json 中注册的研究股票：
1. 通过 akshare stock_financial_abstract 获取近 6 年年报财务数据
2. 通过东方财富 RPT_F10_EH_HOLDERNUM 获取最新股东人数
3. 通过 akshare stock_circulate_stock_holder 获取前十大流通股东
4. 写出 docs-site/data/{key}-financials.json
5. 发布 JSON 到 /var/www/overview/data/

建议：每季报披露后手动运行一次，或每月 1 日定时运行。
脚本任意股票失败都 exit(1)，由 cron-wrapper 触发告警邮件。
港股（exchange=HK）财务不走 akshare（该接口只支持 A 股），跳过，招股书人工半年更新一次。
"""

import json
import math
import os
import pathlib
import shutil
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone

import akshare as ak
import requests

warnings.filterwarnings("ignore")

# ── paths ──────────────────────────────────────────────────────────────────────
REPO_DIR = pathlib.Path(__file__).resolve().parents[1]
CONFIG_FILE = REPO_DIR / "config" / "research_stocks.json"

DOCS_SITE_DIR = pathlib.Path(os.path.expanduser("~/docs-site"))
DATA_DIR = DOCS_SITE_DIR / "data"
# Live site data dir. Tests point RESEARCH_DEPLOY_DATA_DIR at a temp dir (tests/conftest.py)
# so no test run can copy fixture data over the live files (2026-11-20 incident).
DEPLOY_DATA_DIR = pathlib.Path(os.environ.get("RESEARCH_DEPLOY_DATA_DIR", "/var/www/overview/data"))

BJT = timezone(timedelta(hours=8))

# 取近 N 个年报（不含预测）
MAX_ANNUAL_YEARS = 6


# ── helper ─────────────────────────────────────────────────────────────────────
def _safe(v) -> float | None:
    """将 pandas/float NaN 规整为 None。"""
    if v is None:
        return None
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def _get(df, indicator: str, selection: str, col: str) -> float | None:
    rows = df[(df["指标"] == indicator) & (df["选项"] == selection)]
    if rows.empty:
        return None
    return _safe(rows.iloc[0][col])


# ── financial statements ───────────────────────────────────────────────────────
def fetch_financials(symbol: str) -> dict:
    """拉取 akshare 财务摘要，返回年度列表 + 最近季报。"""
    df = ak.stock_financial_abstract(symbol=symbol)

    # 年度列：YYYYMMDD 以 1231 结尾，降序取前 N 年
    all_date_cols = [c for c in df.columns if c.isdigit() and len(c) == 8]
    annual_cols = sorted([c for c in all_date_cols if c.endswith("1231")], reverse=True)[:MAX_ANNUAL_YEARS]

    # 最新季报列（非年报，取最新一期）
    non_annual = [c for c in sorted(all_date_cols, reverse=True) if not c.endswith("1231")]
    latest_q_col = non_annual[0] if non_annual else None

    def build_annual_entry(col: str) -> dict:
        revenue = _get(df, "营业总收入", "常用指标", col)
        profit = _get(df, "归母净利润", "常用指标", col)
        cfo = _get(df, "经营现金流量净额", "常用指标", col)
        gross_margin = _get(df, "毛利率", "常用指标", col)
        net_margin = _get(df, "销售净利率", "常用指标", col)
        roe = _get(df, "净资产收益率(ROE)", "常用指标", col)
        debt_ratio = _get(df, "资产负债率", "常用指标", col)
        revenue_yoy = _get(df, "营业总收入增长率", "成长能力", col)
        profit_yoy = _get(df, "归属母公司净利润增长率", "成长能力", col)

        entry: dict = {
            "year": col[:4] + "A",
            "revenue_yi": round(revenue / 1e8, 2) if revenue else None,
            "revenue_yoy_pct": round(revenue_yoy, 1) if revenue_yoy is not None else None,
            "profit_yi": round(profit / 1e8, 2) if profit else None,
            "profit_yoy_pct": round(profit_yoy, 1) if profit_yoy is not None else None,
            "gross_margin_pct": round(gross_margin, 1) if gross_margin is not None else None,
            "net_margin_pct": round(net_margin, 1) if net_margin is not None else None,
            "roe_pct": round(roe, 2) if roe is not None else None,
            "debt_ratio_pct": round(debt_ratio, 2) if debt_ratio is not None else None,
        }
        if cfo is not None:
            entry["cfo_yi"] = round(cfo / 1e8, 1)
        if cfo is not None and profit:
            entry["cfo_quality"] = round(cfo / profit, 2)
        return entry

    annual = [build_annual_entry(c) for c in reversed(annual_cols)]

    # 最新季报
    latest_q = None
    if latest_q_col:
        col = latest_q_col
        month = int(col[4:6])
        q_num = {3: "Q1", 6: "Q2", 9: "Q3"}.get(month, f"Q{month // 3}")
        label = col[:4] + q_num + "A"

        revenue = _get(df, "营业总收入", "常用指标", col)
        profit = _get(df, "归母净利润", "常用指标", col)
        gross_margin = _get(df, "毛利率", "常用指标", col)
        net_margin = _get(df, "销售净利率", "常用指标", col)
        revenue_yoy = _get(df, "营业总收入增长率", "成长能力", col)
        profit_yoy = _get(df, "归属母公司净利润增长率", "成长能力", col)

        latest_q = {
            "label": label,
            "end_date": f"{col[:4]}-{col[4:6]}-{col[6:8]}",
            "revenue_yi": round(revenue / 1e8, 2) if revenue else None,
            "revenue_yoy_pct": round(revenue_yoy, 1) if revenue_yoy is not None else None,
            "profit_yi": round(profit / 1e8, 2) if profit else None,
            "profit_yoy_pct": round(profit_yoy, 1) if profit_yoy is not None else None,
            "gross_margin_pct": round(gross_margin, 1) if gross_margin is not None else None,
            "net_margin_pct": round(net_margin, 1) if net_margin is not None else None,
        }

    return {"annual": annual, "latest_quarter": latest_q}


# ── shareholders ───────────────────────────────────────────────────────────────
_EM_HOLDERNUM_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


_TOP10_COLS = ("截止日期", "编号", "股东名称", "占流通股比例", "持股数量", "股本性质")


def parse_top10(df) -> list[dict]:
    """akshare 十大流通股东表 → 最新一期的前十大。

    次新股（如长鑫科技 688825，2026-07-27 上市）首份定期报告尚未发布，akshare 返回
    空表且列名不符，原实现直接取 ``df["截止日期"].max()`` 会抛 KeyError 并让整只股票
    失败。**「还没到披露时点」是正常状态，不是错误** —— 一律返回空列表。
    """
    if df is None or getattr(df, "empty", True):
        return []
    if any(col not in df.columns for col in _TOP10_COLS):
        return []

    latest_period = df["截止日期"].max()
    rows = df[df["截止日期"] == latest_period].head(10)
    return [
        {
            "rank": int(row["编号"]),
            "name": row["股东名称"],
            "pct": float(row["占流通股比例"]),
            "shares": int(row["持股数量"]),
            "type": row["股本性质"],
        }
        for _, row in rows.iterrows()
    ]


def fetch_shareholders(symbol: str, exchange: str) -> dict:
    """拉取股东人数历史（近12期）+ 前十大流通股东。"""
    # 股东人数（东方财富），取近12期季度数据
    params = {
        "reportName": "RPT_F10_EH_HOLDERNUM",
        "columns": "ALL",
        "filter": f'(SECURITY_CODE="{symbol}")',
        "pageSize": 12,
        "sortColumns": "END_DATE",
        "sortTypes": "-1",
        "source": "WEB",
        "client": "WEB",
    }
    r = requests.get(
        _EM_HOLDERNUM_URL,
        params=params,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=15,
    )
    r.raise_for_status()
    d = r.json()
    if not d.get("success") or not (d.get("result") or {}).get("data"):
        raise ValueError(f"RPT_F10_EH_HOLDERNUM returned no data for {symbol}")

    rows = d["result"]["data"]
    latest = rows[0]
    report_date = latest["END_DATE"][:10]
    total_count = int(latest["HOLDER_TOTAL_NUM"])
    count_change_pct = _safe(latest.get("TOTAL_NUM_RATIO"))
    if count_change_pct is not None:
        count_change_pct = round(count_change_pct, 1)

    # 近12期历史（升序，旧→新）
    holder_history = []
    for row in reversed(rows):
        cnt = _safe(row.get("HOLDER_TOTAL_NUM"))
        if cnt is None:
            continue
        chg = _safe(row.get("TOTAL_NUM_RATIO"))
        entry: dict = {
            "date": row["END_DATE"][:10],
            "count": int(cnt),
        }
        if chg is not None:
            entry["change_pct"] = round(chg, 1)
        holder_history.append(entry)

    # 前十大流通股东（akshare）——次新股尚未披露时降级为空，不影响股东户数
    try:
        top10 = parse_top10(ak.stock_circulate_stock_holder(symbol=symbol))
    except Exception as e:
        print(
            f"WARN: [{symbol}] 十大流通股东获取失败（{type(e).__name__}），"
            f"按未披露处理，股东户数不受影响",
            file=sys.stderr,
        )
        top10 = []

    return {
        "report_date": report_date,
        "total_count": total_count,
        "count_change_pct": count_change_pct,
        "holder_history": holder_history,
        "top10": top10,
    }


# ── 港股财务（yfinance）────────────────────────────────────────────────────────
#
# akshare `stock_financial_abstract` 只支持 A 股，港股原本跳过 → 智谱的 financials.json
# 自 2026-06-24 冻结，2026-08-04 触发 research-data-health 告警。
# 真问题比告警更严重：latest_annual 停在 2024A，而 2025 年报早已发布。
# yfinance 实测可给 2022–2025 四年、七个字段全覆盖。

_HK_TIMEOUT_S = 60


def _pick(table: dict, *keys):
    """按候选键名取一行（yfinance 行名在不同标的间会变体）。"""
    lowered = {str(k).lower(): k for k in (table or {})}
    for k in keys:
        hit = lowered.get(k.lower())
        if hit is not None:
            return table[hit]
    return {}


def _yi(v):
    return round(v / 1e8, 2) if v is not None else None


def _pct(num, den):
    """比率转百分比。分母为 0/None 时返回 None——不返回 0。"""
    if num is None or not den:
        return None
    return round(num / den * 100, 2)


def build_hk_annual(income: dict, balance: dict, cashflow: dict, years: list[str]) -> list[dict]:
    """yfinance 三张表 → 与 A 股同构的 annual 列表（旧→新）。

    ★**负权益时 ROE 必须留空**：智谱 2025 年 Stockholders Equity = -80.93 亿
    （优先股/可转换工具上市前计入负债，港股新经济公司常见）。
    ROE = -47.18 / -80.93 = **+58.3%**，负负得正后看起来像高盈利——是假象。
    另置 `equity_negative` 让页面能说明「为什么没有 ROE」。
    """
    # 2027-01 起 Yahoo 不再给 "Total Revenue" 行，只剩 "Operating Revenue"（实测 2513.HK/COHR/NVDA）
    rev = _pick(income, "Total Revenue", "Operating Revenue")
    gp = _pick(income, "Gross Profit")
    ni = _pick(income, "Net Income Common Stockholders", "Net Income")
    eq = _pick(balance, "Stockholders Equity", "Common Stock Equity")
    ta = _pick(balance, "Total Assets")
    tl = _pick(balance, "Total Liabilities Net Minority Interest", "Total Liabilities")
    cfo = _pick(cashflow, "Operating Cash Flow")

    out: list[dict] = []
    for i, y in enumerate(years):
        r, p = rev.get(y), ni.get(y)
        prev_r = rev.get(years[i - 1]) if i > 0 else None
        prev_p = ni.get(years[i - 1]) if i > 0 else None
        equity = eq.get(y)
        row = {
            "year": f"{y}A",
            "revenue_yi": _yi(r),
            "revenue_yoy_pct": _pct(r - prev_r, prev_r) if (r is not None and prev_r) else None,
            "profit_yi": _yi(p),
            "profit_yoy_pct": _pct(p - prev_p, abs(prev_p)) if (p is not None and prev_p) else None,
            "gross_margin_pct": _pct(gp.get(y), r),
            "net_margin_pct": _pct(p, r),
            "debt_ratio_pct": _pct(tl.get(y), ta.get(y)),
            "cfo_yi": _yi(cfo.get(y)),
            # 负权益下 ROE 会负负得正、看起来像盈利 —— 留空并标记
            "roe_pct": _pct(p, equity) if (equity is not None and equity > 0) else None,
        }
        if equity is not None and equity <= 0:
            row["equity_negative"] = True
        out.append(row)
    return out


def fetch_hk_financials(symbol: str) -> list[dict]:
    """拉港股年度财务（yfinance）。带硬超时——yfinance 爬 Yahoo 会挂起。"""
    def _work():
        import yfinance as yf

        t = yf.Ticker(yf_hk_ticker(symbol))
        def to_map(df):
            if df is None or df.empty:
                return {}
            return {str(idx): {str(c)[:4]: (df.loc[idx, c] if df.loc[idx, c] == df.loc[idx, c] else None)
                               for c in df.columns}
                    for idx in df.index}
        inc, bs, cf = to_map(t.income_stmt), to_map(t.balance_sheet), to_map(t.cashflow)
        years = sorted({y for row in inc.values() for y in row})
        return build_hk_annual(inc, bs, cf, years)

    return call_with_timeout(_work, _HK_TIMEOUT_S, label=f"yfinance-fin[{symbol}]")


def yf_hk_ticker(symbol: str) -> str:
    """港股代码 → yfinance 格式（4 位零填充）。与 consensus 脚本同规则。"""
    digits = str(symbol).strip()
    if not digits.isdigit():
        raise ValueError(f"港股代码应为纯数字，得到 {symbol!r}")
    return f"{int(digits):04d}.HK"


def call_with_timeout(fn, timeout_s: int, label: str = ""):
    """daemon 线程 + join 硬超时。yfinance/akshare 内部 requests 普遍不带 timeout。"""
    import threading

    box: dict = {}

    def _worker() -> None:
        try:
            box["value"] = fn()
        except Exception as e:  # noqa: BLE001
            box["error"] = e

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        raise TimeoutError(f"{label or 'call'} 超过 {timeout_s}s 未返回（上游疑似挂起）")
    if "error" in box:
        raise box["error"]
    return box.get("value")


# ── main builder ───────────────────────────────────────────────────────────────
def build_financials(stock: dict) -> dict:
    symbol = stock["symbol"]
    exchange = stock["exchange"]

    print(f"  [{symbol}] 拉取财务报表...", flush=True)
    fin = fetch_financials(symbol)
    time.sleep(0.5)

    print(f"  [{symbol}] 拉取股东数据...", flush=True)
    shareholders = fetch_shareholders(symbol, exchange)

    latest_annual = fin["annual"][-1] if fin["annual"] else {}

    return {
        "symbol": symbol,
        "name": stock["name"],
        "updated_at": datetime.now(BJT).isoformat(),
        "annual": fin["annual"],
        "latest_quarter": fin["latest_quarter"],
        "latest_annual": latest_annual,
        "shareholders": shareholders,
    }


def write_and_deploy(key: str, data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DEPLOY_DATA_DIR.mkdir(parents=True, exist_ok=True)

    json_str = json.dumps(data, ensure_ascii=False, indent=2)
    src = DATA_DIR / f"{key}-financials.json"
    src.write_text(json_str, encoding="utf-8")

    dst = DEPLOY_DATA_DIR / f"{key}-financials.json"
    shutil.copy2(src, dst)
    print(f"  [{key}] financials 写出: {src} → {dst}", flush=True)


# ── entry point ────────────────────────────────────────────────────────────────
def main() -> int:
    print(f"=== update_research_financials ({datetime.now(BJT):%Y-%m-%d %H:%M} BJT) ===")

    if not CONFIG_FILE.exists():
        print(f"ERROR: config not found: {CONFIG_FILE}", file=sys.stderr)
        return 1

    stocks = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    if not stocks:
        print("WARNING: research_stocks.json is empty — nothing to do")
        return 0

    errors: list[str] = []

    for stock in stocks:
        symbol = stock["symbol"]
        if stock.get("exchange") == "HK":
            # 2026-08-05 起走 yfinance（akshare 只支持 A 股）。失败不中断其余标的。
            try:
                annual = fetch_hk_financials(symbol)
                if not annual:
                    raise ValueError("yfinance 未返回年度财务")
                data = {
                    "symbol": symbol,
                    "name": stock["name"],
                    "currency": stock.get("consensus_currency", "CNY"),
                    "source": "yfinance",
                    "_note": ("港股财务取自 yfinance（akshare 不支持港股）。"
                              "股东数据不可得（东财/akshare 均只覆盖 A 股）。"
                              "权益为负时 ROE 留空——负负得正会显示成高盈利。"),
                    "updated_at": datetime.now(BJT).isoformat(timespec="seconds"),
                    "annual": annual,
                    "latest_quarter": None,
                    "latest_annual": annual[-1],
                }
                write_and_deploy(stock["snapshot_key"], data)
                la = annual[-1]
                print(f"  [{symbol}] ✓（港股/yfinance）最新年报={la.get('year')} "
                      f"营收={la.get('revenue_yi')}亿  净利={la.get('profit_yi')}亿  "
                      f"ROE={la.get('roe_pct') if la.get('roe_pct') is not None else '—(负权益)'}")
            except Exception as e:
                msg = f"[{symbol}] {stock['name']} FAILED(yfinance): {type(e).__name__}: {e}"
                print(f"ERROR: {msg}", file=sys.stderr)
                errors.append(msg)
            time.sleep(0.5)
            continue
        try:
            data = build_financials(stock)
            write_and_deploy(stock["snapshot_key"], data)
            la = data["latest_annual"]
            q = data["latest_quarter"] or {}
            print(
                f"  [{symbol}] ✓  最新年报={la.get('year')} "
                f"营收={la.get('revenue_yi')}亿  利润={la.get('profit_yi')}亿  "
                f"ROE={la.get('roe_pct')}%  "
                f"最近季报={q.get('label')} 营收={q.get('revenue_yi')}亿"
            )
        except Exception as e:
            msg = f"[{symbol}] FAILED: {e}"
            print(f"ERROR: {msg}", file=sys.stderr)
            errors.append(msg)
        time.sleep(0.5)

    if errors:
        print(f"\n=== FAILED ({len(errors)}/{len(stocks)}) ===", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1

    print(f"\n=== done ({len(stocks)} stocks updated) ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
