#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Agent 取数契约（data catalog）：机器可读地描述本系统的只读数据通道。

设计边界：
  * 纯描述层，不新增取数口径、不改写任何账务计算，只读现有模块与账套库；
  * 与 /api/agent/schema（提交凭证用的契约）分工：schema 管「写入」，本模块管「取数」；
  * 静态契约 + 轻量 runtime 快照，Agent 一次调用即可自描述并完成口径核对。
"""
import copy
import sys

import books
import cashflow
import settings
import auth

SCHEMA_VERSION = "1.3"

# ---------------------------------------------------------------- 通用约定
RANGE_PARAMS = {
    "from": "起始月份 YYYY-MM（月份 01-12）。缺省 = to 所在年份的 1 月；"
            "建议 Agent 始终显式传入，否则会拿到「年初至结束月」而非界面所选区间",
    "to": "结束月份 YYYY-MM（月份 01-12）。缺省 = period 或当前月份",
    "period": "兼容旧单月口径，只影响时点/期末字段；区间取数一律以 from/to 为准。缺省 = to",
}

RANGE_RULE = {
    "format": "YYYY-MM，月份必须 01-12（正则 ^\\d{4}-(0[1-9]|1[0-2])$）",
    "resolution_order": ["to = ?to 或 ?period 或 当前月份",
                         "from = ?from 或 to 所在年份的 1 月",
                         "period = ?period 或 to"],
    "validation": "from 不得晚于 to；任一月份格式非法或顺序颠倒均返回 HTTP 400",
    "returned_meta": "响应中回带 from_period / to_period（部分接口另有 period），"
                     "Agent 应以返回的 from_period / to_period 复核实际取数区间",
    "advisory": "要保证与界面口径一致，必须同时传 from 与 to；只传 period 会退化为年初至该月",
}

CONVENTIONS = {
    "transport": "HTTP/1.1，服务监听 0.0.0.0:8080；只读端点均为 GET，返回 application/json; charset=utf-8",
    "envelope_ok": "成功响应含 ok=true；业务数据在 data 字段或按接口约定直接铺在顶层（见各端点 returns）",
    "envelope_error": "主程序错误为 {ok:false, error:'中文说明'}，无稳定错误码，HTTP 状态为 400/404/409；"
                      "Agent 层错误另带 code 字段（见 error_codes）",
    "auth": "双通道鉴权，默认开启（LEDGER_AUTH_REQUIRED=false 可整体关闭）："
            "① 浏览器人工：POST /api/auth/login {username,password} 取得 HttpOnly 签名 cookie "
            "ledger_session（HMAC-SHA256，默认 12 小时），POST /api/auth/logout 退出；"
            "② AI Agent 非交互：请求头 Authorization: Bearer <token> 或 X-API-Key: <token>，"
            "不需要 cookie、不需要登录交互、不需要改任何 payload 字段。"
            "端点路径/方法/请求体/响应体与鉴权前完全兼容，仅新增请求头要求。"
            "凭证与权限边界见 auth 段；鉴权失败码 AUTH_REQUIRED / AUTH_INVALID / FORBIDDEN 见 error_codes。"
            "鉴权主体名会注入审计链与 maker/reviewer，使 G09 职责分离具备真实证据力"
            "（报文里的 actor/maker/reviewer 字段仍兼容，但有凭证时以凭证主体为准）",
    "book_selection": "账套解析优先级：X-Book-Id 请求头 > ?book= 查询参数 > ledger_book cookie > default。"
                      "显式指定的账套不存在时抛 BOOK_NOT_FOUND，不静默回退到 default",
    "amount_unit": "对外金额单位为元，字符串形式的保留两位小数；系统内部一律以「分」整数存储与计算",
    "amount_fields": "数值字段（如 debit/credit/value/current/ytd/opening/ending）为数字，"
                     "同名 _str 字段为格式化字符串；部分账簿接口仅返回 _str 形式（见 returns）",
    "period_format": "会计期间为 YYYY-MM（月份 01-12）",
    "posted_only": "默认账簿与报表只统计 status='posted' 的已过账凭证；"
                   "policy.posted_only 关闭后纳入草稿/已审核凭证（见 policy_switches）",
    "hierarchy": "上级科目金额已包含其下级明细汇总；科目余额表 total 仅按一级科目求和以避免重复计入",
    "idempotency": "无分页、无字段裁剪参数；凭证清单硬上限 500 行（ORDER BY vdate DESC, id DESC）",
    "cors": "未设置 CORS 响应头，浏览器跨源调用会被拦截；服务端/命令行 Agent 不受影响",
}

REPORTING_POLICY = {
    "trial-balance": "按 [from,to] 区间：期初取 to 的前一月末，本期借/贷为区间合计，期末取 to 月末；逐级展示",
    "general-ledger": "按 [from,to] 逐月列「本期合计」行，三栏式（借/贷/借或贷/余额），含期初与期末余额；account 缺省 1001",
    "subsidiary": "按 [from,to] 逐笔分录列示，逐笔结出余额与借贷方向；account 缺省 1001",
    "balance-sheet": "时点表：按结束月 to 的月末余额取数（准则口径），与起始月 from 无关；"
                     "assets/liabilities 两侧列示，balanced+diff 可自检",
    "income-statement": "items 每行含 current（区间合计）与 ytd（法定年初至结束月）；"
                        "本年累计不随自定义起始月改变",
    "cash-flow": "会小企03表 22 行法定表式（16 明细 + 6 自动），本期金额=区间合计、"
                 "本年累计=法定年初至结束月；行21 期初现金改为区间期初；"
                 "complete/coverage/unclassified_amount/reconciliation 为完整性自检字段；"
                 "未标注现金分录不静默兜底进表",
    "vouchers": "按 [from,to] 过滤 period；可用 status 精确筛选；返回含草稿（清单含状态列可自行过滤）",
    "dashboard": "工作台聚合：凭证数/已过账/待复核提议/近期凭证/现金期初与期末，均按 [from,to] 区间",
    "period_close": "结账期间禁止一切凭证写入；反结账需填理由并记入审计哈希链",
}

# ---------------------------------------------------------------- 只读端点清单
def _ep(path, group, summary, returns, params=None, meta=None, policy=None):
    d = dict(path=path, method="GET", group=group, summary=summary,
             params=params or {}, returns=returns)
    if meta: d["meta"] = meta
    if policy: d["policy"] = policy
    return d

R = RANGE_PARAMS
ENDPOINTS = [
    _ep("/api/agent/data-catalog", "契约", "本取数契约（机器可读接口清单、口径与 runtime 快照）",
        {"data": "本契约对象；含 schema_version / conventions / reporting_policy / endpoints / "
                 "error_codes / auth（凭证配置·权限边界·失败提示） / export / write_workflow / runtime"}),
    _ep("/api/auth/status", "契约", "鉴权状态自检（公开端点；返回是否需要鉴权、当前主体与 scope）",
        {"data.auth_required": "bool，鉴权是否启用", "data.authenticated": "bool",
         "data.name": "主体名", "data.role": "admin / agent", "data.scopes": "当前凭证的 scope 列表",
         "data.principal_type": "user / token", "data.session_hours": "会话时长",
         "data.hint": "Agent 请求头用法提示"},
        meta="无需鉴权；Agent 可用它确认 Token 是否生效及权限范围"),
    _ep("/api/agent/schema", "契约", "提交凭证用的契约（科目白名单、闸门、现金流项目、payload 字段）",
        {"data.accounts": "科目白名单 list，含 code/name/category/root/normal_balance/statement/"
                          "cash_flow_role/parent_code/is_leaf",
         "data.gate": "G01-G10 闸门元数据", "data.cashflow_items": "现金流项目与公式",
         "data.payload": "必需/可选字段与分录字段", "data.workflow": "draft→reviewed→posted",
         "data.policy": "全量人工复核说明"}),
    _ep("/api/status", "总览", "系统状态快照（不分期间）",
        {"data.vouchers": "凭证总数", "data.posted": "已过账数", "data.accounts": "科目数",
         "data.closed_periods": "已结账期间 list", "data.current_book": "当前账套 id",
         "data.book": "当前账套对象", "data.book_count": "账套数"}),
    _ep("/api/dashboard", "总览", "工作台聚合",
        {"data.period_label": "区间展示文案", "data.vouchers": "区间内凭证数",
         "data.posted": "区间内已过账数", "data.unreviewed": "区间内未审核数",
         "data.pending_proposals": "待复核提议数", "data.coverage": "现金流标注覆盖率",
         "data.complete": "现金流表是否完整", "data.unmarked_count": "未标注笔数",
         "data.cash_begin_str": "区间现金期初", "data.cash_end_str": "区间现金期末",
         "data.recent_vouchers": "区间内最近 8 张凭证", "data.recent_proposals": "最近 5 条待复核提议",
         "data.closed_periods": "已结账期间 list", "data.closed_count": "已结账期间数",
         "data.period": "结束月", "data.from_period": "区间起始月", "data.to_period": "区间结束月"},
        params=R, policy=REPORTING_POLICY["dashboard"]),
    _ep("/api/accounts", "基础资料", "会计科目表（66 个一级科目 + 明细）",
        {"data": "list，每行 code/name/category/normal_balance/is_leaf/parent_code/level/"
                 "root/statement/cash_flow_role/path/note"}),
    _ep("/api/openings", "基础资料", "期初余额表（GET 读 / POST 写）",
        {"data": "list[66]，每行 code/name/category/normal_balance/is_leaf/level/parent_code/"
                 "debit/debit_str/credit/credit_str"}),
    _ep("/api/books", "账套", "账套列表与当前账套",
        {"data": "账套对象 list（id/name/company/standard/start_period/current 等）",
         "current": "当前账套 id",
         "audit": "账套变更审计链状态（count/note/ok）"}),
    _ep("/api/books/current", "账套", "当前账套详情与统计",
        {"data.book": "账套对象", "data.stats": "该账套统计"}),
    _ep("/api/periods", "期末", "期间与结账状态列表（GET 读 / POST 写）",
        {"data": "期间行 list，含 closed 标志"}),
    _ep("/api/settings", "配置", "当前生效配置（37 项，含 value/source/label/risk）",
        {"data": "dict，key 为配置键，value 含 value/source/label/desc/type/options 等"}),
    _ep("/api/settings/schema", "配置", "配置定义 schema（分组、类型、选项、风险级别）",
        {"data.defs": "配置项定义", "data.groups": "分组", "data.note": "说明"}),
    _ep("/api/reports/trial-balance", "报表", "科目余额表",
        {"data": "list，每行 code/name/category/parent_code/is_leaf/level/"
                 "opening/opening_str/debit/debit_str/credit/credit_str/ending/ending_str",
         "total": "一级科目合计（字符串两位小数）", "debit_eq_credit": "借贷合计是否相等"},
        params=R, meta=["period", "from_period", "to_period"], policy=REPORTING_POLICY["trial-balance"]),
    _ep("/api/reports/general-ledger", "报表", "总账（三栏式）",
        {"data": "list，每行 period/summary('本期合计')/debit/credit/balance/"
                 "debit_str/credit_str/balance_str/direction('借'|'贷')",
         "opening": "期初余额（字符串）", "ending": "期末余额（字符串）",
         "account": "科目编码", "name": "科目名称"},
        params=dict(R, account="科目编码，缺省 1001；科目不存在返回 404"),
        meta=["from_period", "to_period"], policy=REPORTING_POLICY["general-ledger"]),
    _ep("/api/reports/subsidiary", "报表", "明细账（逐笔）",
        {"data": "list，每行 vdate/word/no/summary/account_code/debit/credit/balance/direction"
                 "（金额均为字符串两位小数）", "opening": "期初余额（字符串）", "ending": "期末余额（字符串）"},
        params=dict(R, account="科目编码，缺省 1001；科目不存在返回 404"),
        meta=["from_period", "to_period"], policy=REPORTING_POLICY["subsidiary"]),
    _ep("/api/reports/balance-sheet", "报表", "资产负债表（会小企01表）",
        {"assets": "资产侧 list，每项 kind/name/value/value_str",
         "liabilities": "负债与所有者权益侧 list",
         "total_assets": "资产合计", "total_liab_equity": "负债与所有者权益合计",
         "balanced": "是否平衡", "diff": "平衡差额"},
        params=R, meta=["period", "from_period", "to_period"], policy=REPORTING_POLICY["balance-sheet"]),
    _ep("/api/reports/income-statement", "报表", "利润表（会小企02表）",
        {"items": "list[13]，每行 kind/name/current/current_str/ytd/ytd_str"},
        params=R, meta=["period", "from_period", "to_period"], policy=REPORTING_POLICY["income-statement"]),
    _ep("/api/reports/cash-flow", "报表", "现金流量表（会小企03表 22 行）",
        {"lines": "list[22]，每行 code(CF01-CF16)/line/name/category/direction/kind/basis/"
                  "current/current_str/ytd/ytd_str/net",
         "categories": "三大活动分组汇总", "cash_begin": "区间期初现金", "cash_end": "期末现金", "cash_delta_ytd": "本年累计净增加额",
         "complete": "表式是否完整", "coverage": "标注覆盖率",
         "unclassified_amount": "未标注金额", "reconciliation": "行7/13/19/20/22 勾稽结果 dict",
         "checked": "勾稽是否通过", "columns": "双栏/单栏", "single_column": "单栏取值口径",
         "note": "表式说明"},
        params=R, meta=["period", "from_period", "to_period"], policy=REPORTING_POLICY["cash-flow"]),
    _ep("/api/vouchers", "凭证", "凭证清单（含草稿）",
        {"data": "list，每行凭证字段 + amount/amount_str（借方合计）；上限 500 行"},
        params=dict(R, status="按 draft/reviewed/posted 精确筛选"),
        policy=REPORTING_POLICY["vouchers"]),
    _ep("/api/vouchers/<vid>", "凭证", "单张凭证详情（GET）",
        {"data": "凭证对象，含 entries 分录明细"}),
    _ep("/api/cashflow/items", "现金流", "现金流 16 项目定义与公式",
        {"data.items": "项目 list", "data.categories": "分组",
         "data.formulas": "自动行公式", "data.basis": "取数基础",
         "data.exclude": "排除项 X", "data.note": "说明"}),
    _ep("/api/cashflow/unclassified", "现金流", "现金流未标注清单",
        {"data": "未标注明细与汇总", "scope": "实际生效的取数范围（ytd/period）"},
        params=dict(R, scope="ytd 缺省（年初至结束月）；period 仅本期"),
        meta=["period", "from_period", "to_period", "scope"]),
    _ep("/api/agent/audit", "审计", "append-only 审计哈希链",
        {"data": "审计条目 list，含 ts/actor/action/entity/entity_id/detail/payload_hash/prev_hash/hash"}),
    _ep("/api/agent/audit/verify", "审计", "审计哈希链完整性校验",
        {"ok": "是否完整", "count": "条目数", "broken": "断裂条目 list", "note": "说明"}),
    _ep("/api/agent/precedents", "审计", "先例库（历史批准/拒绝记录）",
        {"data": "先例条目 list"}),
    _ep("/api/agent/proposals", "审计", "AI 提议队列（GET 读 / POST 提交草稿）",
        {"data": "提议条目 list"}),
    _ep("/api/export/<kind>", "导出",
        "单类账簿/报表导出（format=xlsx 版式 / json / csv 三态，4 类为法定表式）",
        {"binary": "format=xlsx 为 OOXML 工作簿、format=csv 为 UTF-8 BOM CSV、"
                   "voucher-forms 为 text/plain; charset=utf-8",
         "ok": "format=json 固定 true",
         "kind": "format=json 的导出类型键", "kind_name": "format=json 的中文类型名",
         "format": "format=json 时为 \"json\"",
         "range": "format=json 区间 dict（from_period/to_period/period）",
         "account": "format=json 的科目参数（无则 null）", "scope": "format=json 的导出范围",
         "columns": "format=json 列名数组（与 xlsx/CSV 表头一致，可能重复）",
         "keyed_columns": "format=json 唯一化列名数组（重名加 _2）",
         "column_count": "format=json 列数", "row_count": "format=json 数据行数",
         "rows": "format=json 二维数据行（与 xlsx/CSV 一致）",
         "rows_keyed": "format=json 对象数组（键为 keyed_columns）",
         "meta": "format=json 口径元数据 dict（amount_unit/posted_only/range_policy/legal_form 等）",
         "text": "仅 voucher-forms 且 format=json：传统凭证文本全文"},
        params=dict(R, account="general-ledger/subsidiary 的科目编码",
                    scope="导出范围，缺省取 export.default_scope 配置",
                    format="输出形态 xlsx(缺省)/json/csv；非法值返回 HTTP 400"),
        policy="format=xlsx(缺省)/json/csv 三态，json/csv 与 xlsx 共用 export_data() 同一取数仅换包装；"
               "json 为原生 UTF-8 中文、含 columns/rows/rows_keyed/range/meta 可自检区间与口径，"
               "csv 为 UTF-8 BOM 二维表。资产负债表表头有重复列名（行次/期末余额/年初余额 各 2 次），"
               "rows_keyed 以 _2 后缀唯一化。voucher-forms 无二维表结构：format=csv 返回 400，"
               "format=json 给文本包装，默认返回 text/plain"),
    _ep("/api/export/all", "导出", "全部账簿报表打包 ZIP（可附带机读文件）",
        {"binary": "application/zip；含 10 个 xlsx（其中 4 个为法定表式）+ "
                   "记账凭证（传统格式）.txt + 说明.txt；include_machine 时另有「机读/」目录"},
        params=dict(R, include_machine="可选 json/csv/both；缺省不附带机读文件，"
                                       "附带时置于 ZIP 内「机读/」目录，内容与单类 ?format= 一致",
                    scope="导出范围，缺省取 export.default_scope 配置；影响 vouchers 与机读文件的 scope 字段")),
]

# ---------------------------------------------------------------- 错误码 / 导出 / 写入
ERROR_CODES = {
    "agent_layer": ["G01", "G02", "G03", "G04", "G05", "G06", "G07", "G08", "G09", "G10"],
    "gate_meaning": {
        "G01": "结构与日期", "G02": "金额合法性", "G03": "科目白名单", "G04": "借贷平衡",
        "G05": "期间锁", "G06": "与原件对账", "G07": "证据存在", "G08": "幂等键",
        "G09": "职责分离", "G10": "现金流标注",
    },
    "other_codes": ["BOOK_NOT_FOUND", "G08_IDEMPOTENCY_CONFLICT", "G09_SEGREGATION_OF_DUTIES",
                    "AUTH_REQUIRED", "AUTH_INVALID", "FORBIDDEN"],
    "auth_codes": {
        "AUTH_REQUIRED": "HTTP 401；未登录/会话过期且未提供凭证。error 中给出登录入口与 "
                         "Authorization: Bearer / X-API-Key 用法提示",
        "AUTH_INVALID": "HTTP 401；用户名或密码错误、API Token 不正确或已撤销、签名 cookie 失效",
        "FORBIDDEN": "HTTP 403；凭证有效但 scope 不足。响应另带 required_scope / principal / role / scopes",
    },
    "note": "主程序 err() 只返回中文 error 文本、无稳定 code；Agent 层校验失败会带 code 与 checks 明细。"
            "鉴权失败统一返回 {ok:false, error:'中文说明', code:'AUTH_*|FORBIDDEN'}，"
            "FORBIDDEN 另带 required_scope、principal、role、scopes 便于 Agent 自检权限边界。",
}

EXPORT_KINDS_FALLBACK = {
    "accounts": "会计科目表", "openings": "期初余额表", "trial-balance": "科目余额表",
    "general-ledger": "总账", "subsidiary": "明细账", "balance-sheet": "资产负债表",
    "income-statement": "利润表", "cash-flow": "现金流量表",
    "cashflow-unclassified": "现金流未标注清单", "vouchers": "记账凭证清单",
    "voucher-forms": "记账凭证（传统格式）",
}

WRITE_WORKFLOW = {
    "policy": "全量人工复核（policy.full_human_review 默认开启）：AI 只提议，永不直接写账；"
              "每张草稿必须经人批准才过账。关闭后 /api/agent/proposals/<id>/auto-post 可用（见 policy_switches）",
    "contract_endpoint": "/api/agent/schema",
    "auth": "Agent 侧全程非交互：只需在请求头带 Authorization: Bearer <token> 或 X-API-Key: <token>；"
            "该 Token 默认仅 read+propose，可提交草稿但不能批准/驳回/过账、不能改账改配置。"
            "批准等人工动作必须由浏览器登录的管理员完成（admin scope），与 policy.full_human_review 一致。"
            "鉴权主体名写入审计链，G09 职责分离由真实身份生效；凭证配置见 auth 段。",
    "steps": [
        "（鉴权）所有请求带 Authorization: Bearer <token> 或 X-API-Key: <token>；"
        "GET /api/auth/status 可自检 Token 与 scope",
        "GET /api/agent/schema 取科目白名单、闸门与 payload 契约",
        "POST /api/agent/attachments 上传原件（可选，返回 SHA-256）",
        "POST /api/agent/validate 试校验（G01-G10，不落库）",
        "POST /api/agent/proposals 提交草稿（draft）",
        "人工 GET /api/agent/proposals/<id> 逐字段 diff 复核",
        "人工 POST /api/agent/proposals/<id>/approve 批准（G09 职责分离）",
        "过账后不可编辑，只能红字冲销",
    ],
    "idempotency": "idempotency_key 同键同内容重放返回 replayed:true；同键异内容冲突 G08_IDEMPOTENCY_CONFLICT(409)",
    "audit": "默认所有写入动作进 append-only 审计哈希链，可用 /api/agent/audit/verify 校验；"
             "policy.audit_chain 关闭后停止写入（见 policy_switches）",
}

# ---------------------------------------------------------------- 合规红线开关接线
POLICY_SWITCHES = dict(
    unlock_note="合规红线 6 项原为 locked 只读声明、业务代码零读取；现已解除锁定并逐项接线到"
                "真实校验点。默认全 True 时行为与解锁前完全一致；关闭某项后对应红线真正放开。"
                "6 项均为 risk 项：前端变更需二次确认，并写入 settings_change 审计链。"
                "读取统一走 settings.effective().get(key, True)。",
    keys=["policy.strict_balance", "policy.posted_immutable", "policy.posted_only",
          "policy.full_human_review", "policy.gates", "policy.audit_chain"],
    items=[
        dict(key="policy.strict_balance", default=True,
             wiring="app.save_voucher() 借贷平衡校验 (td != tc)",
             when_off="允许保存借贷不平衡的凭证"),
        dict(key="policy.posted_immutable", default=True,
             wiring="app.save_voucher() 已过账禁改 + api_voucher 删除接口",
             when_off="已过账凭证可直接修改与删除"),
        dict(key="policy.posted_only", default=True,
             wiring="app.voucher_filter_sql() 及总账/明细账/导出的取数过滤",
             when_off="账簿、报表与导出纳入 draft/reviewed 未过账分录"),
        dict(key="policy.full_human_review", default=True,
             wiring="agent.api_auto_post() 端点闸门",
             when_off="POST /api/agent/proposals/<id>/auto-post 可跳过人工复核直接过账"),
        dict(key="policy.gates", default=True,
             wiring="agent.gate() 内 add() 的 errors 拦截",
             when_off="G01-G10 照常计算并记录 checks，但不拦截提议提交"),
        dict(key="policy.audit_chain", default=True,
             wiring="agent.audit() 写入入口",
             when_off="写入动作不再追加审计哈希链（/api/agent/audit/verify 仅校验存量链）"),
    ],
    auto_post_endpoint="/api/agent/proposals/<id>/auto-post",
    auto_post_note="POST；仅 policy.full_human_review=false 时可用，否则返回 409 "
                   "HUMAN_REVIEW_REQUIRED。可用时跳过人工复核与职责分离，直接把关联草稿置为 "
                   "posted、提议置 approved，并写 auto_post 审计链（受 policy.audit_chain 控制）。",
)


# ---------------------------------------------------------------- 鉴权契约
AUTH_CONTRACT = dict(
    enabled_default=True,
    disable="LEDGER_AUTH_REQUIRED=false 可整体关闭（不推荐生产使用）；关闭后行为与鉴权前完全一致",
    channels=dict(
        browser="POST /api/auth/login {username,password} → HttpOnly 签名 cookie ledger_session"
                "（HMAC-SHA256，默认 12 小时）；POST /api/auth/logout 退出；未登录访问 / 返回登录页",
        agent="Authorization: Bearer <token> 或 X-API-Key: <token>；无 cookie、无交互登录、"
              "无需修改 payload。Token 优先于 cookie 解析，便于同时携带时明确主体",
    ),
    credential_config=dict(
        file="LEDGER_BASE/auth.json：只存 PBKDF2-SHA256 密码哈希、Token 的 SHA-256 哈希与"
             "session_secret，不存任何明文；权限 0600",
        env=dict(LEDGER_ADMIN_PASSWORD="声明式设置/更新 admin 密码（重启幂等）",
                 LEDGER_API_TOKENS="name:token[,name2:token2]，声明式 Token 列表（重启幂等）",
                 LEDGER_AGENT_SCOPES="声明式 Token 的默认 scope，逗号分隔，缺省 read,propose",
                 LEDGER_SESSION_HOURS="会话时长小时数，缺省 12",
                 LEDGER_COOKIE_SECURE="true 时 cookie 加 Secure（HTTPS 环境）"),
        cli="python3 authctl.py status | set-password <name> <pw> | "
            "add-token <name> [--scopes read,propose] | revoke-token <name>；"
            "Token 明文只在生成时打印一次",
        first_run="首次启动且无任何凭证时，自动生成随机初始管理员密码写入 "
                  "LEDGER_BASE/auth_initial.txt（0600）并在启动日志提示，避免系统锁死",
    ),
    scopes=dict(
        read="GET/HEAD 全部只读端点与导出；浏览器管理员与 Agent Token 均具备",
        propose="Agent 提议链路的写：/api/agent/validate、/api/agent/attachments(POST)、"
                "/api/agent/proposals(POST)、/api/cashflow/suggest",
        write="凭证 CRUD、期初/科目维护、现金流标注、期间结账/反结账、账套与配置变更等写操作；"
              "浏览器管理员默认具备",
        admin="人工复核与处置动作：/api/agent/proposals/<id>/approve、/reject、/auto-post；"
              "浏览器管理员默认具备，Agent Token 默认不具备",
    ),
    boundaries=[
        "默认 Agent Token = read + propose：可取数、取契约、校验、传原件、提交草稿，"
        "但不能批准/驳回/过账、不能改账、不能结账、不能改配置与合规红线、不能删除账套",
        "人工复核（approve/reject）只能由浏览器登录的管理员完成，与 policy.full_human_review 一致",
        "鉴权主体名注入审计哈希链与 maker/reviewer，G09 职责分离由真实身份生效；"
        "报文里 actor/maker/reviewer 字段仍兼容，有凭证时以凭证主体为准",
        "权限边界可用 LEDGER_AGENT_SCOPES 或 authctl.py add-token --scopes 调整；"
        "给 Token 加 write/admin 会实质放大 Agent 权限，请谨慎",
    ],
    failures=dict(
        AUTH_REQUIRED="HTTP 401，未登录/会话过期且未提供凭证；error 内含登录入口与 Bearer/X-API-Key 用法",
        AUTH_INVALID="HTTP 401，用户名或密码错误、Token 无效或已撤销、签名 cookie 失效",
        FORBIDDEN="HTTP 403，凭证有效但 scope 不足；响应带 required_scope/principal/role/scopes",
        envelope="{ok:false, error:'中文说明', code:'...'}；页面入口未登录返回登录页 HTML",
    ),
    compatibility="所有既有 API 的路径、方法、请求体、响应体、错误码与 catalog 端点清单保持兼容；"
                  "Agent 唯一新增要求是请求头凭证。/api/auth/status 为新增的公开自检端点。",
)


# ---------------------------------------------------------------- 构建
def _export_kinds():
    """优先读取运行中主模块的真实清单，避免契约漂移；取不到时用静态回退。"""
    m = sys.modules.get("__main__")
    kinds = getattr(m, "EXPORT_KINDS", None) if m else None
    return dict(kinds) if isinstance(kinds, dict) and kinds else dict(EXPORT_KINDS_FALLBACK)


def _runtime(gates, kinds):
    """只读快照：账套、科目、结账期间、配置与闸门数量。"""
    bid = books.resolve_book()
    m = sys.modules.get("__main__")
    fmts = getattr(m, "EXPORT_FORMATS", None) if m else None
    mk = getattr(m, "MACHINE_KINDS", None) if m else None
    p = auth.principal() or {}
    out = dict(current_book=bid, book_count=len(books.list_books()),
               auth=dict(required=auth.enabled(), principal=p.get("name"),
                         principal_type=p.get("type"), scopes=sorted(p.get("scopes", []))),
               books=[dict(id=b.get("id"), name=b.get("name")) for b in books.list_books()],
               settings_count=len(settings.DEFS),
               cashflow_item_count=len(cashflow.BY_CODE),
               gate_count=len(gates or []), export_kind_count=len(kinds),
               export_format_count=len(fmts) if fmts else 3,
               machine_kind_count=len(mk) if mk else len(kinds) - 1)
    c = books.conn()
    try:
        out["accounts"] = c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        out["vouchers"] = c.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0]
        out["posted"] = c.execute("SELECT COUNT(*) FROM vouchers WHERE status='posted'").fetchone()[0]
        out["closed_periods"] = [r[0] for r in c.execute(
            "SELECT period FROM periods WHERE closed=1 ORDER BY period")]
    finally:
        c.close()
    return out


def build(gates=None):
    kinds = _export_kinds()
    return dict(
        schema_version=SCHEMA_VERSION,
        title="小企业账务系统 Agent 取数契约",
        conventions=copy.deepcopy(CONVENTIONS),
        range_params=copy.deepcopy(RANGE_PARAMS),
        range_rule=copy.deepcopy(RANGE_RULE),
        reporting_policy=copy.deepcopy(REPORTING_POLICY),
        endpoints=copy.deepcopy(ENDPOINTS),
        error_codes=copy.deepcopy(ERROR_CODES),
        auth=copy.deepcopy(AUTH_CONTRACT),
        policy_switches=copy.deepcopy(POLICY_SWITCHES),
        export=dict(
            endpoint="/api/export/<kind>", bundle="/api/export/all",
            formats={
                "xlsx": "10 类带版式 Excel 工作簿：标题、编制单位、期间、表头、金额两位小数、边框与对齐；"
                        "其中 4 张法定报表按真实报税表式复刻，全表不加粗",
                "json": "单类 ?format=json：原生 UTF-8 JSON，含 ok/kind/kind_name/format/range/account/"
                        "scope/columns/keyed_columns/column_count/row_count/rows/rows_keyed/meta",
                "csv": "单类 ?format=csv：UTF-8 BOM 二维表，表头与数据行和 xlsx 完全一致",
                "txt": "记账凭证（传统格式）文本，按财会字〔1996〕19号第五十一条要素逐张列示",
                "zip": "全部账簿报表打包，含说明.txt",
            },
            format_spec=dict(
                default="xlsx", allowed=["xlsx", "json", "csv"],
                invalid_format="HTTP 400 {ok:false, error:'中文说明'}",
                machine_kinds=[k for k in kinds if k != "voucher-forms"],
                voucher_forms="传统凭证纯文本：format=csv 返回 400；format=json 返回含 text 的文本包装；"
                              "默认/xlsx 返回 text/plain; charset=utf-8",
                json_note="ensure_ascii=False 原生 UTF-8 中文；rows 为二维数组无歧义，"
                          "rows_keyed 用 keyed_columns 唯一化列名（资产负债表重名列加 _2）；"
                          "range/meta 供 Agent 自检区间与口径",
                csv_note="UTF-8 BOM，csv.writer 转义逗号/引号/换行，lineterminator CRLF",
                bundle_param="include_machine=json|csv|both，缺省关闭；机读文件置于 ZIP「机读/」目录，"
                             "内容与单类 ?format= 完全一致",
            ),
            kinds=kinds,
            legal_kinds=["balance-sheet", "income-statement", "cash-flow", "trial-balance"],
            legal_form_note="四张法定报表按武汉开祺 2025.12 真实模板复刻：标题 / 会小企0X表 / "
                           "编制单位·所属期·单位：元 / 栏位表头四行表头带；行次列与法定行次"
                           "（资产负债表 1-53 左右双分栏、利润表 1-32、现金流量表 1-22、"
                           "科目余额表双层借贷表头无行次）；黑色 SOLID 细全网格；"
                           "金额 #,##0.00;[Red]-#,##0.00;（科余额表无红色）、行次 0;-0;，"
                           "第三段为空故零值显示空白；全表无加粗（科余额表仅第4行加粗）；"
                           "模板列宽行高与 Arial 字号层级",
            machine_readable_channel="已具备：/api/export/<kind>?format=json|csv（与 xlsx 共用 "
                                    "export_data() 同一取数，仅换包装）；ZIP 可用 "
                                    "/api/export/all?include_machine=json|csv|both 附带 10 类机读文件。"
                                    "按字段精确取数仍可直接使用本契约 endpoints 中的 JSON 只读接口",
        ),
        write_workflow=copy.deepcopy(WRITE_WORKFLOW),
        runtime=_runtime(gates, kinds),
    )
