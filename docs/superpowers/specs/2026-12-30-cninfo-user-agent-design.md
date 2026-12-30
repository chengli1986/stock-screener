# 巨潮（cninfo）请求补浏览器 User-Agent — 任务书

日期：2026-12-30 · 作者：Claude（EC2 会话 91f8cc36）· 用户同意走完整流程（任务书 → Codex 审 → 开发 → 审 → 合并）

## §0 状态
- 任务书 v1，待 Codex 首审。
- 审核轮次：任务书 0/3，代码 0/3。

## §1 背景与根因（已实测）
- 12-29、12-30 两天 17:00 BJT 的 `research-news` 失败：10 只 A 股的公告全部报 `JSONDecodeError: Expecting value: line 1 column 1`；新闻部分正常；公告文件按设计保留旧版、不覆盖。
- 12-30 在 EC2 实测：同一地址 `http://www.cninfo.com.cn/new/data/szse_stock.json`（https 也一样）
  - `User-Agent: Mozilla/5.0` → 200，594 KB JSON；
  - python-requests 默认 UA、curl 默认 UA → **HTTP 555，空正文**。
  - `POST /new/hisAnnouncement/query` 不带 UA 同样 555。
- akshare 1.18.25 的 `stock_zh_a_disclosure_report_cninfo` 在模块 `akshare/stock_feature/stock_disclosure_cninfo.py` 里直接用 `requests.get/post`（模块级 `import requests`），不带任何 headers，于是第一步拿股票列表就是 555 空体 → `r.json()` 抛 `JSONDecodeError`。
- 原型验证：把该模块的 `requests` 换成「补 UA 的代理」后，同一函数恢复正常（300750 一年 267 条；`keyword="年度报告"` 4 条；600519 近一月 1 条），列名不变（代码/简称/公告标题/公告时间/公告链接）。
- 判断：巨潮 12-28～12-29 之间开始拒绝非浏览器 UA，不是临时故障。

## §2 目标与用户看得到的结果
- 研报页面的「公告」数据恢复每日更新：明天（12-31）17:00 BJT 的 `research-news` 10 只公告全部成功、退出 0。
- 同仓另外两个用巨潮公告检索的任务，下次运行时不再因 555 失败：
  - `update_research_peers.py`（cron `research-peers`，每月 1 日 00:30 UTC，**下一次 2027-01-01 08:30 BJT**）；
  - `update_research_report_data.py`（cron `research-report-data`，每年 5-05）。

## §3 范围
**做：**
1. 新增 `scripts/cninfo_http.py`：一个函数 `ensure_cninfo_headers()`，把 akshare 巨潮模块里的 `requests` 引用换成一个薄代理：
   - 只代理 `get` / `post`：调用方没给 `User-Agent` 时补一个固定的桌面浏览器 UA（调用方给了就不动）；其余属性原样转发给真 `requests`。
   - 幂等：重复调用只装一次。
   - 找不到该模块、或模块里没有 `requests` 属性 → 抛 `RuntimeError`（写清 akshare 版本与模块名），**不静默跳过**。
2. 三处巨潮调用前各调一次 `ensure_cninfo_headers()`：
   - `update_research_news.py` `fetch_cninfo_announcements._query`
   - `update_research_peers.py` `_find_annual_report_url`
   - `update_research_report_data.py` `_find_annual_report_url`
3. 测试（离线，不打网络）：
   - 代理在无 UA 时补 UA、有 UA 时不覆盖、其它 headers 保留；
   - 幂等；
   - 模块缺失 / 无 `requests` 属性 → `RuntimeError`；
   - 装上后不影响全局 `requests.get`（别的模块拿到的仍是原 `requests`）；
   - 三个脚本的巨潮调用路径确实先调了 `ensure_cninfo_headers()`（mock 断言调用顺序）。
4. 文档：README 与项目 CLAUDE.md「Key Facts / Gotchas」加一行。

**不做（写进已知限制）：**
- 不升级 akshare（1.18.25 → 1.21.3 跨度大，另需兼容性验证；全局规则「升级生产依赖前先验兼容性」）。
- 不全局改 `requests` 默认 headers（会改变本进程里所有 HTTP 请求的指纹，影响面无法预估）。
- 不自己重写巨潮检索（会脱离 akshare 的返回结构，风险与代码量都更大）。
- 不给 akshare 的巨潮请求加 timeout（news 已有 `call_with_timeout`；peers/report_data 没有，是旧问题，本次不扩大范围）。
- 不改「失败保留旧文件、不覆盖」与 KeyError 扩窗自检的既有语义。

## §4 最小可交付与验收
- **最小可交付**：上述 1–3 项合并到 main（cron 直接跑 `~/stock-screener` main）。
- **验收条件**：
  1. 全套测试通过（现 706）＋新增用例通过。
  2. 合并前在 EC2 手动真跑一次只读探测：用 `ensure_cninfo_headers()` 后对 300750、688825（长鑫，已知近 30 天 0 条走 KeyError 扩窗路径）各调一次 `stock_zh_a_disclosure_report_cninfo`，前者返回 >0 行，后者走原有扩窗逻辑不报 555。**不跑整条 cron 命令**（会提交数据文件）。
  3. 12-31 17:00 BJT `research-news` 退出 0、FAILED 列表为空（合并后第一次自然运行）。
  4. 2027-01-01 08:30 BJT `research-peers` 不出现 `JSONDecodeError`/555（届时核对日志）。

## §5 要防的风险（举例）与不防的
**防：**
- 代理把调用方自带的 headers（如 Referer）冲掉 → 测试锁定「只补缺失的 UA」。
- akshare 以后改了模块路径或改用 Session → `ensure_cninfo_headers()` 抛错，任务以明确报错失败，而不是装了个空代理继续 555。
- 代理漏转发属性（akshare 若用 `requests.exceptions` 等）→ `__getattr__` 全部转发，测试覆盖。
- 线程：`call_with_timeout` 在 daemon 线程里跑 akshare；替换发生在模块属性上、在调用前完成且幂等，不存在先后竞争。

**不防：**
- 巨潮以后改成要 Cookie、签名或 JS 校验：UA 不够时任务照旧以 `JSONDecodeError` 报错（不会静默成 0 条），届时另开任务。
- akshare 别的模块（同花顺、东财等）的 UA 问题：不在本次范围。

## §6 发布与回退
- 分支 `fix/cninfo-user-agent` → PR → Codex 代码审（首审 1 + 复审 ≤2）→ 合并 main → `~/stock-screener` 即生产，无额外部署。
- 回退：`git revert` 该合并提交即可；不涉及数据迁移。

## §7 已知限制
（审核后补）
