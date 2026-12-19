#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""集中配置中心：全局 settings.json + 账套级 books.json.settings。

生效优先级：账套覆盖 > 全局 > 代码默认值。
schema 驱动前端 UI，新增配置项无需改前端；配置变更写入审计哈希链。
"""
import json
import os

from flask import Blueprint, jsonify, request

import books
import auth

BASE = os.environ.get("LEDGER_BASE", "/srv/ledger")
FILE = os.path.join(BASE, "settings.json")

bp = Blueprint("settings", __name__, url_prefix="/api/settings")


def D(key, group, label, type_, default, scope="global", options=None,
      risk=False, locked=False, desc="", restart=False, labels=None):
    """labels: 内部枚举值 -> 界面中文文案。options 仍是稳定的存储值，不参与展示。"""
    return dict(key=key, group=group, label=label, type=type_, default=default,
                scope=scope, options=options or [], option_labels=labels or {},
                risk=risk, locked=locked, desc=desc, restart=restart)


DEFS = [
    # ---------------- 现金流（会小企 03 表） ----------------
    D("cashflow.strict_annotation", "现金流", "未标注现金分录禁止结账", "bool", False, "book",
      risk=True, desc="控制结账是否把「现金流标注完整」当硬门槛。默认关闭：有未标注分录时报表与工作台只提示「不完整」，仍可结账；开启后结账接口会先查本期未标注清单，有即返回 409 拒绝。与提交闸门 require_annotation 是两道独立关口。"),
    D("cashflow.allow_posted_annotation", "现金流", "允许已过账凭证补标注", "bool", True, "book",
      risk=True, desc="允许对已过账凭证的现金分录补标项目。补标只改列报口径（entries.cashflow_item），不动科目、金额与借贷，仍写 cashflow_annotate 审计链并受期间锁约束；关闭后补标注接口直接拒绝，只能先撤销过账。"),
    D("cashflow.report_columns", "现金流", "报表栏数", "select", "dual", "book",
      options=["dual", "single"],
      labels={"dual": "双栏", "single": "单栏"},
      desc="现金流量表的列数。双栏为法定月报表式，同时列本月与本年累计；单栏只列一栏，由下方「单栏取数口径」决定取哪一栏。同时作用于报表接口与现金流 CSV 导出的表头，不改变取数口径与 22 行勾稽。"),
    D("cashflow.single_column", "现金流", "单栏取数口径", "select", "current", "book",
      options=["current", "ytd"],
      labels={"current": "本月金额", "ytd": "本年累计金额"},
      desc="仅在「报表栏数=单栏」时生效：本月金额取当期发生额，本年累计金额取年初至当期累计额。双栏模式下本项不参与展示，但配置值仍保留。"),
    D("cashflow.suggest_on_submit", "现金流", "提交时自动给出项目建议", "bool", True, "book",
      desc="Agent 提交提议时，按现金分录的对方科目预填建议的现金流项目，供复核台或未标注清单页采纳。建议只作提示，不写入凭证、不自动过账；人工确认后才会落到分录标注。全量人工复核路线不变。"),
    D("cashflow.require_annotation", "现金流", "含现金分录必须标注或带建议", "bool", True, "book",
      risk=True, desc="对应闸门 G10：含现金科目（1001/1002/1012 及明细）分录的提议，须带 cashflow_item 标注或至少一条建议，否则提交被拒；开启且开启建议时，未标注会由系统给建议并提示「仍需人工确认」。关闭后允许无标注提交，报表标不完整并列入未标注清单。"),
    D("cashflow.show_net_negative", "现金流", "净额为负时标注提示", "bool", True, "global",
      desc="CF09 等净额项目为负时（如处置收款小于相关税费），数值始终按法定勾稽如实列示、不截断为 0；本项只控制是否在该行额外显示「净额为负」提示徽标，便于复核留意。关闭仅隐藏徽标，金额不变。"),
    D("cashflow.hide_zero_lines", "现金流", "隐藏全零项目行", "bool", False, "global",
      desc="现金流量表页面与现金流 CSV 导出中，隐藏本期与本年累计均为 0 的明细项目行（行 1–6、8–12、14–18），净额行与期初/期末行始终保留。默认关闭=完整列示 22 行；开启后行次不连续，导出完整表式前建议先关闭本项。"),

    # ---------------- 凭证与复核 ----------------
    D("voucher.auto_number", "凭证与复核", "凭证号自动编号", "bool", True, "book",
      desc="新增凭证不填凭证号时，按「同一期间 + 同一凭证字」取当前最大号加 1 自动编号（如 记-001）。关闭后留空凭证号会报错要求手填；无论哪种方式都受 (期间,凭证字,号) 唯一约束，重复会拒绝保存。"),
    D("voucher.digit_cells", "凭证与复核", "凭证金额显示数位格", "bool", False, "book",
      desc="控制记账凭证是否显示 11 位金额数位格（亿千百十万千百十元角分）。默认关闭：新增/编辑凭证弹窗不列表头位名行与每行竖线格，金额与合计按普通右对齐数字显示；开启后恢复传统纸质凭证版式（位名行 + 竖线格 + 合计 11 格）。同时作用于 /api/export/voucher-forms 与导出全部 ZIP 内的「记账凭证（传统格式）.txt」，关闭时该文本金额改用两位小数、不列位名行。仅版式开关，金额始终以分整数存储，人民币大写合计、借贷平衡、签字栏、附单据张数等凭证要素及账簿报表取数均不变。"),
    D("voucher.require_review", "凭证与复核", "必须审核后才能过账", "bool", True, "book",
      risk=True, desc="控制状态机 draft→reviewed→posted 的流转。默认开启时草稿只能先「审核」再「过账」，不能跳过；关闭后允许草稿直接过账。已过账凭证始终只能「撤销过账」退回已审核，不受本项影响。"),
    D("review.approver_separation", "凭证与复核", "批准人不得为制单人", "bool", True, "book",
      risk=True, desc="对应闸门 G09 职责分离：批准提议时复核人不得等于制单人，相同即拒绝。注意当前尚无登录鉴权，复核人仍是自填字符串，需配合真实身份才能形成完整证据力；关闭后允许自提自批，仅宜单人测试。"),
    D("review.keep_rejected_draft", "凭证与复核", "驳回后保留草稿凭证", "bool", True, "book",
      risk=True, desc="驳回提议时如何处理关联草稿凭证。默认开启=保留草稿，需人工到「记账凭证」清理；关闭=驳回时自动删除该草稿及其分录，避免遗留待办挡住结账前置校验。只删草稿状态凭证，已过账凭证不受影响。"),
    D("agent.idempotency_required", "凭证与复核", "Agent 提议必须带幂等键", "bool", True, "global",
      risk=True, desc="Agent 提交提议必须带 idempotency_key（应绑定真实业务事件，如发票号）；同键重复提交返回首次结果而不重复建提议或草稿，防止网络重试造成重复入账。开启时缺键由闸门 G01 直接拒绝；关闭后允许无键提交，重试可能产生重复草稿。全局级，对所有账套生效。"),
    D("agent.confidence_hint", "凭证与复核", "复核台显示置信度与理由", "bool", True, "global",
      desc="复核台提议卡片是否显示 AI 置信度（高/中/低）与「AI 理由」文本。默认开启；关闭后卡片只保留金额、业务类型、来源、闸门结论与逐字段差异，界面更紧凑。只改显示，不影响提议数据与闸门判定。"),

    # ---------------- 期间与结账 ----------------
    D("period.strict_close", "期间与结账", "结账前置校验", "bool", True, "book",
      risk=True, desc="结账接口的前置校验：检查该期是否还有未过账凭证、以及已过账凭证借方合计是否等于贷方合计，任一不满足返回 409 拒绝结账。开启保证结账时账已清、借贷平；关闭跳过这两项，仍受已结账不可重复结账与期间锁约束。"),
    D("period.reopen_require_reason", "期间与结账", "反结账必须填写理由", "bool", True, "book",
      risk=True, desc="反结账接口是否强制填写 reason。默认开启，缺理由直接拒绝；理由会随 period_reopen 动作写入审计哈希链备查。关闭后允许空理由反结账，但审计链仍会记录一次无理由的开启操作。"),
    D("period.auto_create", "期间与结账", "列出隐式期间", "bool", True, "book",
      desc="期间列表是否列出「隐式期间」：已有凭证但 periods 表尚无记录的月份，自动补列并标注「（有凭证，未建期）」，避免有账却漏结账。关闭后只显示显式建期记录；隐式期间仍可被结账接口处理。"),

    # ---------------- 报表与导出 ----------------
    D("report.show_zero_lines", "报表与导出", "报表显示零值行", "bool", False, "global",
      desc="全局零值行开关。默认关闭时，现金流量表按「隐藏全零项目行」决定是否列示全零明细行；开启后强制列示全零明细行（覆盖隐藏设置），便于打印完整法定表式。当前作用于现金流量表及其 CSV 导出，金额与勾稽不受影响。"),
    D("report.unit", "报表与导出", "金额单位", "select", "yuan", "global",
      options=["yuan", "cent"], labels={"yuan": "元", "cent": "分"},
      desc="金额展示单位。系统内部一律以「分」整数存储与计算，本项只影响金额字符串格式：元=两位小数，分=整数分。不影响任何取数、勾稽与导出 CSV 的数值口径。"),
    D("export.csv_bom", "报表与导出", "CSV 写入 UTF-8 BOM", "bool", True, "global",
      desc="所有导出接口生成的 CSV 是否在文件头写入 UTF-8 BOM。默认开启，Excel 双击打开中文不乱码；关闭后为无 BOM 纯 UTF-8，适合程序读取或导入其他系统，但 Excel 可能显示乱码。"),
    D("export.zip_readme", "报表与导出", "ZIP 内含说明.txt", "bool", True, "global",
      desc="导出全部（/api/export/all）的 ZIP 内是否附带说明.txt，内容含账套/企业名称、税号、导出期间与范围、已结账期间、现金流标注完整率与勾稽状态。关闭后 ZIP 只含 CSV 账簿与报表文件。"),
    D("export.default_scope", "报表与导出", "凭证清单导出默认范围", "select", "period", "book",
      options=["period", "all"], labels={"period": "本期", "all": "全部"},
      desc="凭证清单导出未显式传 scope 参数时的默认范围：本期=只导出所选期间的凭证，全部=导出全部期间。调用 /api/export/vouchers?scope=period|all 可覆盖；不影响 /api/export/all 的打包范围。"),

    # ---------------- 界面与个性化 ----------------
    D("ui.theme", "界面与个性化", "主题", "select", "light", "global",
      options=["light", "dark", "auto"],
      labels={"light": "浅色", "dark": "深色", "auto": "跟随系统"},
      desc="界面主题：浅色为默认橙红晨报风，深色启用暗色令牌，跟随系统按浏览器 prefers-color-scheme 自动切换。切换即时生效，不影响账套数据与打印。"),
    D("ui.density", "界面与个性化", "表格密度", "select", "comfortable", "global",
      options=["comfortable", "compact"],
      labels={"comfortable": "宽松", "compact": "紧凑"},
      desc="表格行高与留白：宽松为默认内边距，紧凑会压减单元格、卡片与导航项的内边距以便一屏看更多行。仅影响页面渲染，导出 CSV 与打印不受影响。"),
    D("ui.default_view", "界面与个性化", "默认落地视图", "select", "dashboard", "global",
      options=["dashboard", "review", "vouchers", "trial", "bs", "is", "cf", "cashflow", "settings"],
      labels={"dashboard": "总览首页", "review": "待复核", "vouchers": "记账凭证",
              "trial": "科目余额表", "bs": "资产负债表", "is": "利润表",
              "cf": "现金流量表", "cashflow": "现金流标注", "settings": "系统设置"},
      desc="打开系统时首先进入的视图，默认总览首页；可选待复核、记账凭证、科目余额表、三大报表、现金流标注、系统设置等。下次加载页面生效，左侧导航仍可随时切换，不改变任何账套数据。"),
    D("ui.page_size", "界面与个性化", "列表分页大小", "int", 50, "global",
      desc="列表类视图的每页条数，取值 1–500。当前版本为预留项：前端表格仍一次性渲染全部记录、暂不分页；配置值已登记并可用于后续接入，不影响现有显示与导出。"),
    D("ui.account_indent", "界面与个性化", "科目层级缩进", "bool", True, "global",
      desc="科目下拉与科目表中，明细科目是否按层级加全角空格前缀。默认开启便于区分一级/二级/三级科目；关闭后全部左对齐，科目编码前缀仍完整保留。不影响记账、汇总与导出口径。"),
    D("ui.date_format", "界面与个性化", "日期格式", "select", "YYYY-MM-DD", "global",
      options=["YYYY-MM-DD", "YYYY/MM/DD", "YYYY年MM月DD日"],
      desc="日期显示格式模板。当前版本为预留项：日期一律按 YYYY-MM-DD 原样输出（与数据库存储格式一致），选择其他格式暂不改变界面；配置值已登记，待后续统一格式化接入。"),
    D("ui.red_rise_green_fall", "界面与个性化", "红涨绿跌", "bool", True, "global",
      desc="涨跌配色习惯：开启=红涨绿跌（中国习惯），关闭=绿涨红跌，通过切换语义色令牌实现。当前版本暂无涨跌展示场景，为后续行情/对比视图预留，不改变现有报表配色。"),
    D("ui.language", "界面与个性化", "界面语言", "select", "zh_CN", "global",
      options=["zh_CN", "en"],
      labels={"zh_CN": "简体中文", "en": "English（暂未提供）"},
      desc="界面语言。当前仅提供简体中文包，选择 English 时仍显示中文；此项为多语言扩展预留，配置值可正常写入与审计。"),

    # ---------------- 合规红线（默认全开，可配置；关闭后对应校验放开） ----------------
    D("policy.strict_balance", "合规红线", "借贷平衡强制校验", "bool", True, "global",
      risk=True, desc="保存凭证时强制借方合计=贷方合计，不平直接拒绝写入。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链；与结账前置里的借贷平衡检查是两处独立校验。"),
    D("policy.posted_immutable", "合规红线", "已过账凭证禁改删", "bool", True, "global",
      risk=True, desc="已过账凭证禁止修改与删除，只能先「撤销过账」退回已审核再改；补现金流标注属列报口径标注，走审计链与期间锁，不视为改账。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链。"),
    D("policy.posted_only", "合规红线", "账簿报表只统计已过账凭证", "bool", True, "global",
      risk=True, desc="总账、明细账、科目余额表、三大报表及全部账簿导出，只统计 status=posted 的分录；草稿与已审核未过账凭证不进报表。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链。"),
    D("policy.full_human_review", "合规红线", "全量人工复核（无自动过账）", "bool", True, "global",
      risk=True, desc="AI/Agent 只生成提议与凭证草稿，批准必须由人工在复核台完成；开启时系统不提供任何自动过账通道（关闭后 /api/agent/proposals/<id>/auto-post 可用）。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链；voucher.require_review 只限制状态流转，不等同本红线。"),
    D("policy.gates", "合规红线", "确定性闸门 G01-G10", "bool", True, "global",
      risk=True, desc="Agent 接入层的确定性闸门（幂等、结构、附件哈希、科目合法性、期间锁、现金流标注、职责分离等）开启时不可绕过，未过的提议不能进入待复核队列。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链。"),
    D("policy.audit_chain", "合规红线", "审计链 append-only", "bool", True, "global",
      risk=True, desc="提议提交/批准/驳回、附件上传、人工更正先例、补标注、结账/反结账、配置变更均写入只能追加的哈希链（每条带前一条哈希），可经 /api/agent/audit/verify 逐条重算校验。合规强度开关，关闭后对应校验放开；变更需二次确认并写入审计链。"),
]
BY_KEY = {x["key"]: x for x in DEFS}
GROUPS = []
for x in DEFS:
    if x["group"] not in GROUPS:
        GROUPS.append(x["group"])


def defaults():
    return {k: v["default"] for k, v in BY_KEY.items()}


def load_global():
    try:
        with open(FILE, encoding="utf-8") as f:
            d = json.load(f)
        return (d or {}).get("settings") or {}
    except (OSError, ValueError, TypeError):
        return {}


def save_global(d):
    os.makedirs(BASE, exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(version=1, settings=d), f, ensure_ascii=False, indent=2)
    os.replace(tmp, FILE)


def effective(bid=None):
    """返回生效配置（含默认值）。"""
    d = defaults()
    d.update(load_global())
    try:
        b = books.get_book(bid or books.resolve_book()) or {}
        d.update(b.get("settings") or {})
    except Exception:
        pass
    return d


def get(key, bid=None):
    return effective(bid).get(key, BY_KEY[key]["default"] if key in BY_KEY else None)


def validate(key, value):
    d = BY_KEY.get(key)
    if not d:
        raise ValueError("未知配置项: %s" % key)
    t = d["type"]
    if t == "bool":
        if isinstance(value, str):
            value = value.lower() in ("1", "true", "yes", "on")
        value = bool(value)
    elif t == "int":
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError("%s 必须是整数" % key)
        if value < 1 or value > 500:
            raise ValueError("%s 取值范围 1-500" % key)
    elif t == "select":
        if value not in d["options"]:
            raise ValueError("%s 允许值: %s" % (key, "/".join(d["options"])))
    else:
        raise ValueError("未知配置类型")
    return value


def write(key, value, scope, bid, actor):
    """写入配置 + 审计链；返回 (生效值, audit_hash, 旧值)。"""
    import agent
    value = validate(key, value)
    scope = scope or BY_KEY[key]["scope"]
    old = get(key, bid)
    if scope == "book":
        books.set_book_settings(bid, {key: value})
    else:
        g = load_global()
        g[key] = value
        save_global(g)
    c = books.conn(bid)
    h = agent.audit(c, actor, "settings_change", "settings", key,
                    dict(key=key, scope=scope, book=bid, old=old, new=value,
                         risk=bool(BY_KEY[key]["risk"])))
    c.commit()
    c.close()
    return value, h, old


def schema_payload():
    return dict(groups=GROUPS, defs=DEFS,
                note="生效优先级：账套覆盖 > 全局 > 默认值；合规红线默认全开且可配置，"
                     "关闭后对应校验真正放开；风险项变更需二次确认并写入审计链；"
                     "下拉选项的 option_labels 为显示文案，options 为内部存储值")


@bp.route("/schema")
def api_schema():
    return jsonify(ok=True, data=schema_payload())


@bp.route("")
def api_get():
    bid = books.resolve_book()
    eff = effective(bid)
    g, b = load_global(), (books.get_book(bid) or {}).get("settings") or {}
    out = {}
    for k in BY_KEY:
        src = "default"
        if k in b:
            src = "book"
        elif k in g:
            src = "global"
        out[k] = dict(value=eff[k], source=src, **{x: BY_KEY[k][x] for x in
                      ("group", "label", "type", "options", "option_labels",
                       "scope", "risk", "locked", "desc")})
    return jsonify(ok=True, data=out, book=bid, schema=schema_payload())


@bp.route("", methods=["PUT"])
def api_put():
    body = request.get_json(force=True) or {}
    key = str(body.get("key") or "")
    if key not in BY_KEY:
        return jsonify(ok=False, error="未知配置项: %s" % key), 400
    bid = books.resolve_book()
    try:
        v, h, old = write(key, body.get("value"), body.get("scope"), bid,
                          auth.actor(str(body.get("actor") or "管理员")))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return jsonify(ok=True, data=dict(key=key, value=v, old=old, book=bid),
                   audit_hash=h, note="配置已热生效；本次变更已写入审计链")


@bp.route("/reset", methods=["POST"])
def api_reset():
    body = request.get_json(force=True) or {}
    key = str(body.get("key") or "")
    if key not in BY_KEY:
        return jsonify(ok=False, error="未知配置项"), 400
    bid = books.resolve_book()
    scope = body.get("scope") or BY_KEY[key]["scope"]
    if scope == "book":
        books.set_book_settings(bid, {key: None})
    else:
        g = load_global()
        g.pop(key, None)
        save_global(g)
    return jsonify(ok=True, data=dict(key=key, value=get(key, bid), book=bid),
                   note="已恢复为继承值/默认值")
