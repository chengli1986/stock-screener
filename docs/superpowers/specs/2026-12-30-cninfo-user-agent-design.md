# 巨潮（cninfo）请求补浏览器 User-Agent — 任务书

日期：2026-12-30 · 作者：Claude（EC2 会话 91f8cc36）· 用户同意走完整流程（任务书 → Codex 审 → 开发 → 审 → 合并）

## §0 状态
- 任务书 v2（按 Codex 首审改），进入开发。
- 审核轮次：任务书 1/3（首审 gpt-6.2-sol high，44,284 tok，阻断 2 → 已改），代码 1/3（首审 gpt-6.2-sol high，47,582 tok，e459861，**结论：通过**，非阻断 3 条：文档 → 已补；2 条测试缺口 → 记入 §7）。
- 代码首审后回任务书核对：无阻断，停审；验收 1、2 已过，3 待 12-31 17:00 BJT。
- 回任务书核对（首审后）：2 条阻断都只影响「怎么证明修好了」（§4 验收、§5 结构变化报错），不改方案；已按下表处理，剩余无影响核心功能的项。

| 意见 | 重判 | 处理 |
|---|---|---|
| 阻断1：akshare 若改用 Session，装上也绕过 | 只在升级 akshare 时出现；失败仍以 JSONDecodeError 报错、不静默，不算阻断 | 记录已验证版本 1.18.25，版本不同时打 WARN；列入 §7 |
| 阻断2：§4.2 探测进不了扩窗分支；peers 月度 cron 不带 --with-pdf | 属实（已核 update_research_peers.py:568） | §4.2 改为在新进程里直接调三个 helper；§2/§4 删掉「1-01 peers 验收」 |
| 非阻断：UA 键名大小写 | 便宜 | 用不区分大小写的判定，GET/POST 都测，且不改调用方传入的字典 |
| 非阻断：首次安装的并发 | 便宜 | 检查与替换放进同一把锁 |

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
- 同仓另外两个用巨潮公告检索的入口，下次运行时不再因 555 失败：
  - `update_research_peers.py`：只有手动 `--with-pdf` 时才查巨潮（月度 cron `research-peers` 不带它，`update_research_peers.py:568`）；
  - `update_research_report_data.py`（cron `research-report-data`，每年 5-05）。

## §3 范围
**做：**
1. 新增 `scripts/cninfo_http.py`：一个函数 `ensure_cninfo_headers()`，把 akshare 巨潮模块里的 `requests` 引用换成一个薄代理：
   - 只代理 `get` / `post`：调用方没给 `User-Agent`（键名不区分大小写）时补一个固定的桌面浏览器 UA，给了就不动；复制一份 headers 再改，不改调用方传入的字典；其余属性原样转发给真 `requests`。
   - 幂等：重复调用只装一次；检查与替换在同一把锁里（`call_with_timeout` 的 daemon 线程可能与下一次调用重叠）。
   - 记录已验证的 akshare 版本（1.18.25）；版本不同时向 stderr 打一行 WARN（不报错，避免无关升级把任务打断）。
   - 找不到该模块、或模块里没有 `requests` 属性 → 抛 `RuntimeError`（写清 akshare 版本与模块名），**不静默跳过**。
2. 三处巨潮调用前各调一次 `ensure_cninfo_headers()`：
   - `update_research_news.py` `fetch_cninfo_announcements._query`
   - `update_research_peers.py` `_find_annual_report_url`
   - `update_research_report_data.py` `_find_annual_report_url`
3. 测试（离线，不打网络）：
   - 代理在无 UA 时补 UA；已有 UA（含 `user-agent` 小写）不覆盖；其它 headers 保留；调用方字典不被修改；GET、POST 都测；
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
  2. 合并前在 EC2 用 cron 同一解释器（`~/stock-env/bin/python3`）从本分支起新进程，直接调各脚本自己的 helper（各自负责装代理，不在探测脚本里预先装）：
     - news `fetch_cninfo_announcements("300750")` 返回 >0 条；
     - news `fetch_cninfo_announcements("688825")`：若窄窗为空则走 KeyError→扩窗自检并返回 `[]`，不报 JSONDecodeError；若窄窗有公告则返回 >0 条（两种都算过，报告里写明走了哪条）；
     - peers 与 report_data 的 `_find_annual_report_url`，对一只已知有年报的标的（300308）返回 PDF 链接。
     **不跑整条 cron 命令**（会写并提交数据文件），也不下载 PDF、不调 LLM。
  3. 12-31 17:00 BJT `research-news` 退出 0、FAILED 列表为空（合并后第一次自然运行）。

## §5 要防的风险（举例）与不防的
**防：**
- 代理把调用方自带的 headers（如 Referer）冲掉 → 测试锁定「只补缺失的 UA」。
- akshare 以后改了模块路径或改用 Session → `ensure_cninfo_headers()` 抛错，任务以明确报错失败，而不是装了个空代理继续 555。
- 代理漏转发属性（akshare 若用 `requests.exceptions` 等）→ `__getattr__` 全部转发，测试覆盖。
- 线程：`call_with_timeout` 在 daemon 线程里跑 akshare，超时后旧线程可能与下一次调用重叠 → 安装在锁内、幂等，不会重复包装。

**不防：**
- 巨潮以后改成要 Cookie、签名或 JS 校验：UA 不够时任务照旧以 `JSONDecodeError` 报错（不会静默成 0 条），届时另开任务。
- akshare 别的模块（同花顺、东财等）的 UA 问题：不在本次范围。

## §6 发布与回退
- 分支 `fix/cninfo-user-agent` → PR → Codex 代码审（首审 1 + 复审 ≤2）→ 合并 main → `~/stock-screener` 即生产，无额外部署。
- 回退：`git revert` 该合并提交即可；不涉及数据迁移。

## §7 已知限制
- akshare 若保留模块与 `requests` 属性、但改用 `requests.Session()` 发请求，代理会被绕过：届时任务照旧以 `JSONDecodeError` 报错（不静默），版本 WARN 会提示是升级引起的，需另开任务（Codex 首审阻断1，重判为非阻断）。
- peers 的巨潮路径只在手动 `--with-pdf` 时走，月度 cron 不覆盖，验收只靠 §4.2 的直接调用。
- 测试没锁「缺 UA 时其他请求头（如 Referer）被保留」：现有代码是复制后只加 UA，三处入口都不传 headers（akshare 不传），正常使用碰不到（代码首审非阻断）。
- 并发测试只断言最终只包一层，没断言代理只构造一次：实现是锁内检查＋替换，单进程定时任务正常使用碰不到（代码首审非阻断）。
