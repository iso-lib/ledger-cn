# 小企业账务系统（AI-Agent-Ready Ledger）

一套**面向 AI Agent 的轻量小企业账务系统**：Agent 负责从文字 / 图片 / 表格 / 附件生成凭证草稿，但**每一张凭证都必须由人工复核批准后过账**。后端 Flask + SQLite 单进程，前端中文单页，口径按《小企业会计准则》（财会〔2011〕17 号），内置 66 个一级会计科目、多账套、三大报表、法定表式导出与 append-only 审计哈希链。

> 定位：**自部署的合规账内核 + Agent 接入层**，不是一个"AI 自动记账"的黑盒，也不是 SaaS 财务软件。设计目标是让机器做取数和整理，让人做确认和负责。

---

## ⚠️ 先看这一条：安全边界

**当前版本没有登录鉴权，也没有 API Token。** 任何能访问服务端口的人都能读写全部账套、改配置、结账与导出。

- 只建议在**内网 / 本机 / 反向代理加认证之后**使用，切勿直接把 `0.0.0.0:8080` 暴露到公网；
- `actor`（制单人、复核人）由请求报文自称，因此 G09「职责分离」目前只是流程约束，不具备真实身份证据力；
- 生产使用前请自行加一层认证（反向代理 Basic Auth / OAuth / VPN），或等待后续鉴权版本。

---

## 核心特性

### 1. 合规账内核
- 金额一律以**「分」整数**存储与计算，拒绝超过两位小数，杜绝浮点误差；对外金额单位为元。
- 凭证状态机 `draft → reviewed → posted`，已过账凭证禁改删，撤销过账只能退回"已审核"。
- 默认**账簿与报表只统计 `posted`**，草稿与待审核凭证不进报表。
- 66 个一级科目（可按需增设末级明细科目），科目白名单由系统掌握，**不允许模型自造科目**。
- 期初余额、期末结转、期间结账 / 反结账（反结账强制填理由并记入审计链），结账期间禁止一切凭证写入。
- 6 条「合规红线」默认全开，且是**真实接线到业务代码的开关**（不是展示用的摆设）：借贷平衡强制、已过账禁改删、只统计已过账、全量人工复核、确定性闸门、审计链 append-only。

### 2. AI Agent 接入层（`/api/agent`）
- **机器可读取数契约**：`GET /api/agent/data-catalog` 一次性给出 27 个只读端点、字段字典、区间参数规则、报表口径、错误码、导出形态与运行时快照；Agent 不必读源码就能取数。
- **提交契约**：`GET /api/agent/schema` 返回科目白名单、闸门定义、现金流项目与 payload 字段。
- **确定性闸门 G01–G10**：结构与日期、金额合法性、科目白名单、借贷平衡、期间锁、与原件对账、附件 SHA-256 证据存在、幂等键、职责分离、现金流标注（G10）。闸门是代码级校验，不依赖模型自觉。
- **幂等键**绑定真实业务事件（如发票号），同键同内容重放返回首次结果，同键异内容冲突，避免网络重试造成重复入账。
- **提议 → 人工复核**闭环：附件上传（SHA-256 内容寻址）→ 试校验 `/validate`（不落库）→ 提交 `/proposals`（只生成草稿）→ 人在复核台批准 / 驳回 → 过账。逐字段 diff、置信度提示、先例库（历史批准/拒绝记录）。
- **全量人工复核为默认红线**：开启时不存在自动过账通道，`auto-post` 直接返回 409 `HUMAN_REVIEW_REQUIRED`。

### 3. 现金流 21 项完整方案
- 会小企 03 表 **22 行法定表式**，16 个明细项目 `CF01–CF16` + 6 个自动计算行，三重勾稽（7=1-6、13=8-12、20=7+13+19、22=20+21）。
- 现金范围 `1001 / 1002 / 1012`（含明细）；`suggest_for()` 按对方科目给出项目建议，`unclassified()` 列出未标注现金分录。
- 未标注分录**不静默兜底进表**，报表给出 `complete / coverage / unclassified_amount / reconciliation` 自检字段。
- 支持提交时强制标注（G10）、结账时强制标注（可配置）、已过账凭证补标注（只改列报口径，不动科目/金额/借贷，写审计链并受期间锁约束）。
- 本期金额按自定义区间，本年累计按法定年初至结束月；双栏 / 单栏列示、单栏取数口径、隐藏全零行均可配置。

### 4. 账簿、报表与导出（传统格式）
- **三大报表**：资产负债表（会小企 01 表，左右双分栏）、利润表（会小企 02 表）、现金流量表（会小企 03 表，22 行）；科目余额表（双层借贷表头）；总账 / 明细账（三栏式，借 / 贷 / 借或贷 / 余额，含期初、本期合计、本年累计）。
- **Excel 法定表式复刻**：标题、表号、编制单位、所属期、单位：元、行次列、法定行次、黑色细全网格、`#,##0.00;[Red]-#,##0.00;` 金额格式、零值显示空白、模板列宽行高，可直接用 Excel / WPS 打开与打印。用标准库手写 OOXML，不依赖 openpyxl。
- **传统记账凭证**：按《会计基础工作规范》财会字〔1996〕19 号第五十一条要素逐张列示（日期、凭证字号、摘要、会计科目、金额栏、人民币大写合计、附单据张数、签字栏），11 位金额数位格为**可选设置项，默认关闭**。
- **11 类导出**：会计科目表、期初余额表、科目余额表、总账、明细账、三大报表、现金流未标注清单、记账凭证清单、记账凭证（传统格式）。
- **机读通道**：`/api/export/<kind>?format=json|csv`（10 类，与 xlsx 共用同一取数函数，JSON 含 `columns / rows / rows_keyed / range / meta`），ZIP 打包可加 `include_machine=json|csv|both` 附带机读目录。
- 报表与导出**统一按起止月份区间 `[from, to]` 取数**，与界面筛选、汇总、展示口径一致。

### 5. 多账套与配置中心
- 每账套独立 SQLite 库与附件目录，账套删除进回收站不真删；元数据变更写 `books_audit.jsonl` 哈希链；兼容旧单账套迁移。
- 账套解析优先级：`X-Book-Id` 请求头 > `?book=` > `ledger_book` cookie > `default`。
- 37 项配置 / 6 分组（现金流、凭证与复核、期间与结账、报表与导出、界面与个性化、合规红线），schema 驱动 UI，生效优先级 `账套级 → 全局 → 默认值`；配置变更写 `settings_change` 审计链，风险项变更需二次确认。

### 6. 界面
中文单页、橙红晨报风设计令牌、15 个视图（工作台 / 待复核 / 记账凭证 / 科目 / 账簿 / 报表 / 现金流 / 期间 / 账套 / 设置 / 导出等），传统记账凭证录入界面、三栏式账簿展示、8pt 栅格、统一 32px 控件。

---

## 技术栈与架构

| 项 | 说明 |
|---|---|
| 后端 | Python 3.9+ / Flask 3.x / Cheroot（生产 WSGI），标准库 + SQLite |
| 前端 | 单文件 HTML + 原生 JS/CSS，无构建步骤、无 npm 依赖 |
| 存储 | SQLite（每账套一库）+ 文件系统附件（内容寻址）+ JSON/JSONL 元数据与审计链 |
| Excel | 标准库手写 OOXML（`zipfile` + XML），无第三方 Excel 库 |
| 部署 | 任意 Linux / macOS；Alpine 可 `apk` 安装并使用 OpenRC 服务脚本 |

```
app.py          主程序：账务内核、凭证、账簿、报表、导出、路由、启动
agent.py        AI Agent 接入层 Blueprint（/api/agent）：闸门、提议、先例、审计链
books.py        多账套：注册表、独立库、附件、回收站、元数据哈希链（/api/books）
settings.py     配置中心：37 项定义、生效优先级、变更审计（/api/settings）
cashflow.py     会小企 03 表：22 行 / 16 项目、建议、未标注、归集与勾稽
catalog.py      纯描述层：data-catalog 契约（端点/字段/口径/错误码/运行时快照）
report_form.py  法定表式 Excel 版式（会小企 01/02/03 表、科目余额表、三栏式账簿）
index.html      中文单页前端
accounts.csv    《小企业会计准则》66 个一级科目初始表
deploy/         OpenRC 服务脚本与配置示例
```

**关键设计约定**

- 内部金额 = 分（int），对外金额 = 元（字符串两位小数）；部分接口同时给数值字段与同名 `_str` 字段。
- 上级科目金额已包含下级明细汇总；科目余额表合计仅按一级科目求和，避免重复计入。
- 审计链：`hash = SHA256(prev_hash + 规范化本条内容)`，append-only，可经 `/api/agent/audit/verify` 逐条重算校验。
- 所有导出复用账务计算与报表引擎函数，**不另立取数口径**。

---

## 快速开始

### 方式 A：通用（venv + pip）

```bash
git clone https://github.com/iso-lib/small-business-ledger.git
cd small-business-ledger

python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# LEDGER_BASE 指定数据目录（源码与数据分离）；不设则默认 /srv/ledger
export LEDGER_BASE="$PWD/data"
export LEDGER_HOST="127.0.0.1" LEDGER_PORT="8080"
mkdir -p "$LEDGER_BASE"
cp accounts.csv index.html "$LEDGER_BASE/"   # 服务运行时从数据目录读取这两份文件

python3 app.py
# 浏览器打开 http://127.0.0.1:8080/
```

首次启动会自动：建立账套注册表（含旧单账套迁移）→ 初始化 `default` 账套 → 从 `accounts.csv` 导入 66 个科目 → 建表。数据库、附件、配置、审计链全部生成在 `LEDGER_BASE` 下。

### 方式 B：Alpine Linux（apk + OpenRC）

```bash
apk add python3 py3-flask py3-cheroot py3-werkzeug py3-jinja2 sqlite-libs
mkdir -p /srv/ledger
# 把 app.py agent.py books.py settings.py cashflow.py catalog.py report_form.py
# index.html accounts.csv 复制到 /srv/ledger/
cp deploy/ledger /etc/init.d/ledger
cp deploy/ledger.conf /etc/conf.d/ledger
chmod +x /etc/init.d/ledger
rc-update add ledger default
rc-service ledger start
```

`deploy/ledger.conf` 可设置 `LEDGER_BASE` / `LEDGER_HOST` / `LEDGER_PORT`，日志写入 `/var/log/ledger.log`。示例配置默认只绑定 `127.0.0.1`；若改为 `0.0.0.0:8080`（app.py 的默认值），**请务必配合防火墙或带认证的反向代理使用**。

### 环境变量

| 变量 | 默认值 | 含义 |
|---|---|---|
| `LEDGER_BASE` | `/srv/ledger` | 数据根目录（库、附件、配置、审计链、账套注册表） |
| `LEDGER_HOST` | `0.0.0.0` | 监听地址 |
| `LEDGER_PORT` | `8080` | 监听端口 |

---

## 配置

界面「设置」页 or API：

```bash
curl http://127.0.0.1:8080/api/settings          # 当前生效配置（含 value / source / label / risk）
curl http://127.0.0.1:8080/api/settings/schema   # 定义 schema（分组、类型、选项、风险级别）
```

**6 条合规红线**（`policy.*`，全局级，默认 `true`，关闭会真实降低合规强度、需二次确认并写审计链）：

| 键 | 作用 |
|---|---|
| `policy.strict_balance` | 保存凭证强制借方合计 = 贷方合计 |
| `policy.posted_immutable` | 已过账凭证禁改删 |
| `policy.posted_only` | 账簿报表只统计已过账凭证 |
| `policy.full_human_review` | 全量人工复核，禁用自动过账通道 |
| `policy.gates` | 确定性闸门 G01–G10 不可绕过 |
| `policy.audit_chain` | 审计链 append-only |

> 关闭 `policy.audit_chain` 后哈希链会停止写入、不再连续，属于**不易回退的降级**，请谨慎。

---

## 给 AI Agent 的接入指南

推荐流程（契约 → 取数 → 校验 → 提交 → 人工复核）：

```bash
BASE=http://127.0.0.1:8080

# 1) 先拿契约：端点清单、字段字典、区间规则、报表口径、错误码
curl "$BASE/api/agent/data-catalog"

# 2) 拿提交契约：科目白名单、闸门、现金流项目、payload 字段
curl "$BASE/api/agent/schema"

# 3) 取数：区间参数 from/to 必须同时显式传，否则退化为「年初至结束月」
curl "$BASE/api/reports/trial-balance?from=2025-01&to=2025-12"
curl "$BASE/api/export/income-statement?format=json&from=2025-01&to=2025-12"

# 4) 上传原件（可选，返回 SHA-256），再试校验（G01-G10，不落库）
curl -X POST "$BASE/api/agent/attachments" -F 'file=@invoice.pdf'
curl -X POST "$BASE/api/agent/validate" -H 'Content-Type: application/json' -d @payload.json

# 5) 提交提议（只生成 draft 凭证）
curl -X POST "$BASE/api/agent/proposals" -H 'Content-Type: application/json' -d @payload.json

# 6) 人在复核台批准 / 驳回，之后才过账
```

`payload.json` 关键字段：`idempotency_key`、`vdate`、`voucher_no`、`entries[]`（`account` / `summary` / `debit` / `credit`，元字符串两位小数）、`source_total`（可选，与原件对账）、`attachment_sha256[]`（可选）、`cashflow_item`（含现金分录时）、`actor`。字段以 `/api/agent/schema` 实际返回为准。

**区间取数规则**：`to` = `?to` 或 `?period` 或当前月；`from` = `?from` 或 `to` 所在年份的 1 月；`period` 仅影响时点/期末字段。响应回带 `from_period / to_period`，Agent 应以返回值复核实际区间。

**账套选择**：`X-Book-Id` 头 > `?book=` > cookie > `default`；显式指定的账套不存在时报 `BOOK_NOT_FOUND`，**不静默回退**。

**错误约定**：主程序 `{ok:false, error:"中文说明"}`，HTTP 400/404/409；Agent 层额外带 `code`（见 catalog 的 `error_codes`）。

> 当前未设置 CORS 响应头，浏览器跨源调用会被拦截；服务端 / 命令行 Agent 不受影响。

---

## API 概览

| 组 | 主要端点 |
|---|---|
| 契约 | `GET /api/agent/data-catalog`、`GET /api/agent/schema` |
| 总览 | `GET /api/status`、`GET /api/dashboard` |
| 基础资料 | `GET/POST /api/accounts`、`DELETE /api/accounts/<code>`、`GET/POST /api/openings` |
| 凭证 | `GET/POST /api/vouchers`、`GET/PUT/DELETE /api/vouchers/<vid>`、`POST /api/vouchers/<vid>/status` |
| 报表 | `GET /api/reports/{trial-balance,general-ledger,subsidiary,balance-sheet,income-statement,cash-flow}` |
| 现金流 | `GET /api/cashflow/items`、`/unclassified`、`POST /api/cashflow/suggest`、`PUT /api/vouchers/<vid>/cashflow` |
| 期末 | `GET/POST /api/periods`、`POST /api/periods/<period>/close`、`/reopen`、`POST /api/carryover` |
| 账套 | `GET/POST /api/books`、`GET /api/books/current`、`PUT/DELETE /api/books/<id>`、`POST /api/books/<id>/switch` |
| 配置 | `GET /api/settings`、`GET /api/settings/schema` |
| Agent | `POST /api/agent/validate`、`/attachments`、`/proposals`、`/proposals/<id>/approve`、`/reject`、`/auto-post`；`GET /api/agent/precedents`、`/audit`、`/audit/verify` |
| 导出 | `GET /api/export/<kind>[?format=xlsx\|json\|csv]`、`GET /api/export/all[?include_machine=json\|csv\|both]` |

完整字段级说明见 `GET /api/agent/data-catalog`（27 个只读端点 + `returns` 字典 + `range_rule` + `reporting_policy` + `error_codes` + `policy_switches`）。

**导出类型**：`accounts`、`openings`、`trial-balance`、`general-ledger`、`subsidiary`、`balance-sheet`、`income-statement`、`cash-flow`、`cashflow-unclassified`、`vouchers`、`voucher-forms`。其中 `balance-sheet / income-statement / cash-flow / trial-balance` 走法定表式版式；`voucher-forms` 为传统凭证纯文本（不支持 csv）。

---

## 数据文件与备份

`LEDGER_BASE` 下会生成：

| 文件/目录 | 说明 |
|---|---|
| `accounts.csv` | 初始科目表（需从仓库复制一份到数据目录） |
| `books.json` / `books/` | 账套注册表 / 每账套独立 `.db` 与附件 |
| `settings.json` | 全局配置覆盖（账套级配置在各自的库内） |
| `books_audit.jsonl` | 账套元数据变更哈希链 |
| `trash/` | 删除账套的回收站（不真删） |
| `index.html` | 前端页面（服务从数据目录读取） |

> 因此 `index.html` 与 `accounts.csv` **既在仓库里也在数据目录里**：仓库里是源码，运行时读的是 `LEDGER_BASE` 下那份。部署或升级时记得同步。

备份建议：停止服务后整体复制 `LEDGER_BASE`，并单独留存审计链文件；不要只备份 `.db`，否则哈希链无法自证完整。

---

## 已知限制与路线图

- ❗ **无登录鉴权 / 无 API Token**，不可直接暴露公网；`actor` 自填，职责分离不具备真实身份证据力。
- 无财务报表附注、无固定资产/存货/工资等辅助核算模块、无发票与税务申报直连。
- 凭证清单硬上限 500 行，无分页与字段裁剪参数；未设置 CORS。
- 单进程 Cheroot + SQLite，适合小微企业 / 单机自部署，不做高并发与多写者场景。
- 界面与说明目前仅中文（`ui.language` 项预留，未做完整 i18n）。
- 关闭 `policy.*` 红线是真实的合规降级，其中 `audit_chain` 停写后哈希链不连续。

---

## 合规与免责声明

- 报表口径参照《小企业会计准则》（财会〔2011〕17 号）会小企 01 / 02 / 03 表及会计科目表；传统凭证格式参照《会计基础工作规范》（财会字〔1996〕19 号）第五十一条。
- 本项目是**技术实现与自部署工具**，不构成会计、审计或税务鉴证意见，也不能替代法定财务软件与具备资质的会计人员。用于真实记账、结账与纳税申报前，请由专业人员复核，并遵守《中华人民共和国会计法》及当地税务规定。
- 使用者对部署安全、数据备份与账务合规性自行负责。

---

## 许可证

[MIT](LICENSE) © 2026 iso-lib

欢迎 Issue 与 PR。提交代码请保持"闸门不可绕过、全量人工复核、审计链可校验"这三条底线不被削弱；涉及合规红线的改动请附明确理由与验证方式。
