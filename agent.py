#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Agent 接入层：多模态资料 -> 结构化凭证草稿 -> 确定性闸门 -> 人工复核。

信任边界：
  * 生成侧（WorkBuddy）只提议，永不直接写账；
  * 服务端确定性闸门裁决算术/科目/期间/幂等/证据；
  * 全量人工复核：每张草稿进待复核队列，人批准才过账。
金额一律以「分」为整数存储；已过账凭证不可编辑，只能红字冲销。
"""
import datetime
import hashlib
import json
import os
import re
import sqlite3
from decimal import Decimal, InvalidOperation

from flask import Blueprint, jsonify, request, send_file

import books
import cashflow
import settings
import catalog
import auth

BASE = os.environ.get("LEDGER_BASE", "/srv/ledger")

bp = Blueprint("agent", __name__, url_prefix="/api/agent")


def conn(bid=None):
    """连接到当前账套（或显式指定的账套）的独立 SQLite 库。"""
    return books.conn(bid)


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def to_cents(v):
    if v is None or v == "":
        return 0
    try:
        d = Decimal(str(v)) * 100
        if d != d.to_integral_value():
            raise ValueError("金额最多两位小数: %r" % (v,))
        return int(d)
    except (InvalidOperation, ValueError):
        raise ValueError("金额格式非法: %r" % (v,))


def fmt(cents):
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return "%s%d.%02d" % (sign, cents // 100, cents % 100)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS attachments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sha256 TEXT UNIQUE NOT NULL,
  filename TEXT NOT NULL,
  mime TEXT,
  size INTEGER,
  path TEXT NOT NULL,
  note TEXT DEFAULT '',
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT UNIQUE NOT NULL,
  payload_hash TEXT NOT NULL,
  raw_payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  confidence TEXT DEFAULT 'medium',
  reasoning TEXT DEFAULT '',
  agent TEXT DEFAULT 'workbuddy',
  business_type TEXT DEFAULT '',
  source_type TEXT DEFAULT '',
  source_ref TEXT DEFAULT '',
  source_total INTEGER,
  checks TEXT DEFAULT '[]',
  attachment_sha256 TEXT DEFAULT '[]',
  voucher_id INTEGER,
  reviewer TEXT DEFAULT '',
  reviewed_at TEXT,
  override_reason TEXT DEFAULT '',
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS precedents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  proposal_id INTEGER,
  feature TEXT,
  suggested_account TEXT,
  final_account TEXT,
  reason TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  entity TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  detail TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
"""


def init_agent(bid=None):
    """在指定账套内建立 Agent 四张表；由 app.init_book() 统一调用。"""
    c = books.conn(bid)
    c.executescript(SCHEMA)
    c.commit()
    c.close()


# ---------------------------------------------------------------- 审计哈希链
def audit(c, actor, action, entity, entity_id, detail):
    if not settings.effective().get("policy.audit_chain", True):
        return None
    row = c.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev = row["hash"] if row else "0" * 64
    ts = now()
    body = json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
    ph = sha(body)
    h = sha("|".join([prev, ts, actor, action, entity, str(entity_id), ph]))
    c.execute("INSERT INTO audit_log(ts,actor,action,entity,entity_id,detail,"
              "payload_hash,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
              (ts, actor, action, entity, str(entity_id), body, ph, prev, h))
    return h


def bad(msg, code="BAD_REQUEST", status=400, **extra):
    d = dict(ok=False, error=msg, code=code)
    d.update(extra)
    return jsonify(d), status


GATE_META = [
    dict(code="G01", name="结构与日期", desc="幂等键、凭证日期、凭证字、至少两条分录"),
    dict(code="G02", name="金额合法性", desc="两位小数、非负、借贷不同时、不得为空"),
    dict(code="G03", name="科目白名单", desc="科目必须存在于科目表且为末级(is_leaf=1)，模型不得创造科目，也不得记到已设明细的上级科目"),
    dict(code="G04", name="借贷平衡", desc="借方合计 == 贷方合计且大于零"),
    dict(code="G05", name="期间锁", desc="目标会计期间未结账（由 /api/periods/<YYYY-MM>/close 设置；结账期间禁止一切凭证写入，反结账需填理由并记入审计链）"),
    dict(code="G06", name="与原件对账", desc="提供 source_total 时，分录借方合计必须等于原件总额"),
    dict(code="G07", name="证据存在", desc="声明的附件 SHA-256 必须已入库"),
    dict(code="G08", name="幂等键", desc="同键同内容重放、同键异内容冲突"),
    dict(code="G09", name="职责分离", desc="批准人不得为制单人（批准阶段）"),
    dict(code="G10", name="现金流标注", desc="现金科目分录的现金流项目必须在会小企03表 16 项白名单内（或 X 不列报），方向与借贷一致；require_annotation 开启时缺标注且无建议则拒绝"),
]


def canonical(p):
    """会计实质规范化，用于同键异内容判定。"""
    d = dict(vdate=p.get("vdate", ""), word=p.get("word") or "记",
             source_total=str(p.get("source_total") or ""),
             attachment_sha256=sorted(p.get("attachment_sha256") or []),
             entries=[dict(summary=e.get("summary", ""),
                           account_code=str(e.get("account_code", "")),
                           debit=str(e.get("debit") or ""),
                           credit=str(e.get("credit") or ""),
                           cashflow_item=str(e.get("cashflow_item") or ""))
                      for e in (p.get("entries") or [])])
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def gate(c, p, check_idem=True):
    """确定性闸门：纯校验、无副作用。返回 (errors, checks, parsed)。"""
    errors, checks, parsed = [], [], []
    gates_on = settings.effective().get("policy.gates", True)

    def add(code, name, ok, detail, hint="修正后重新提交"):
        # 红线关闭时闸门照常计算并记录 checks（保留真实校验结果），但不拦截提交
        passed = bool(ok) or not gates_on
        checks.append(dict(code=code, name=name, passed=passed, detail=detail))
        if not passed:
            errors.append(dict(code=code, name=name, message=detail, hint=hint))

    key = str(p.get("idempotency_key") or "").strip()
    vdate = str(p.get("vdate") or "")
    word = p.get("word") or "记"
    entries = p.get("entries") or []
    ok1, d1 = True, "结构合法"
    if not key and settings.effective().get("agent.idempotency_required", True):
        ok1, d1 = False, "缺少 idempotency_key（须绑定真实业务事件，如发票号）"
    try:
        datetime.date.fromisoformat(vdate)
    except ValueError:
        ok1, d1 = False, "vdate 必须为 YYYY-MM-DD: %r" % vdate
    if word not in ("记", "收", "付", "转"):
        ok1, d1 = False, "凭证字非法: %r" % word
    if not isinstance(entries, list) or len(entries) < 2:
        ok1, d1 = False, "凭证至少需要两条分录"
    add("G01", "结构与日期", ok1, d1, "补齐 idempotency_key / vdate / entries 后重新提交")

    ok2, d2 = True, "金额合法"
    for i, e in enumerate(entries if isinstance(entries, list) else [], 1):
        try:
            d, cr = to_cents(e.get("debit", 0)), to_cents(e.get("credit", 0))
        except ValueError as ex:
            ok2, d2 = False, "第 %d 行 %s" % (i, ex)
            break
        if d < 0 or cr < 0:
            ok2, d2 = False, "第 %d 行金额不能为负" % i
            break
        if d and cr:
            ok2, d2 = False, "第 %d 行同一分录不能同时有借方和贷方金额" % i
            break
        if not d and not cr:
            ok2, d2 = False, "第 %d 行金额为空" % i
            break
        parsed.append(dict(summary=str(e.get("summary", "")),
                           account_code=str(e.get("account_code", "")).strip(),
                           debit=d, credit=cr,
                           cashflow_item=str(e.get("cashflow_item") or "").strip(),
                           source_ref=str(e.get("source_ref", ""))))
    add("G02", "金额合法性", ok2, d2, "金额用字符串形式的元，最多两位小数，借贷分列")

    accts = {r["code"]: r["is_leaf"] for r in c.execute("SELECT code,is_leaf FROM accounts")}
    wrong = [x["account_code"] for x in parsed if x["account_code"] not in accts]
    notleaf = [x["account_code"] for x in parsed
               if x["account_code"] in accts and not accts[x["account_code"]]]
    ok3 = not wrong and not notleaf
    d3 = ("科目全部有效且为末级" if ok3 else
          ("科目不存在: %s" % ", ".join(wrong)) if wrong else
          "科目已设置明细，必须选用末级明细科目: %s" % ", ".join(notleaf))
    add("G03", "科目白名单", ok3, d3,
        "调用 /api/agent/schema 取真实科目表，只选择 is_leaf=1 的 code")

    td = sum(x["debit"] for x in parsed)
    tc = sum(x["credit"] for x in parsed)
    add("G04", "借贷平衡", td == tc and td > 0,
        "借贷合计 %s 元，平衡" % fmt(td) if td == tc and td > 0
        else "借贷不平衡或金额为零：借方 %s 元，贷方 %s 元" % (fmt(td), fmt(tc)),
        "调整分录金额使借方合计等于贷方合计，且不为零")

    period = vdate[:7] if vdate else ""
    locked = c.execute("SELECT closed FROM periods WHERE period=?", (period,)).fetchone()
    add("G05", "期间锁", not (locked and locked["closed"]),
        "期间 %s 未结账" % period if not (locked and locked["closed"])
        else "期间 %s 已结账，禁止写入" % period,
        "改用未结账期间的日期，或由管理员反结账")

    st = p.get("source_total")
    if st in (None, ""):
        add("G06", "与原件对账", True, "未提供 source_total，跳过语义对账（建议补充）")
    else:
        try:
            stc = to_cents(st)
            add("G06", "与原件对账", stc == td,
                "原件总额 %s 元 = 借方合计" % fmt(stc) if stc == td
                else "原件总额 %s 元 ≠ 借方合计 %s 元，可能为错科目或错金额" % (fmt(stc), fmt(td)),
                "核对原件价税合计与分录金额，语义不符不得提交")
        except ValueError as ex:
            add("G06", "与原件对账", False, str(ex))

    shas = sorted(set(p.get("attachment_sha256") or []))
    missing = [s for s in shas if not c.execute(
        "SELECT 1 FROM attachments WHERE sha256=?", (s,)).fetchone()]
    add("G07", "证据存在", not missing,
        "证据齐备（%d 份）" % len(shas) if not missing else "附件未入库: %s" % ", ".join(missing),
        "先 POST /api/agent/attachments 上传原件取得 sha256")

    if check_idem and key:
        old = c.execute("SELECT payload_hash FROM proposals WHERE idempotency_key=?",
                        (key,)).fetchone()
        if old and old["payload_hash"] != sha(canonical(p)):
            add("G08", "幂等键", False, "同一业务事件已用不同内容提交过",
                "换用新的 idempotency_key，或先驳回原提议")
        else:
            add("G08", "幂等键", True, "幂等键可用" if not old else "重复提交将返回 replayed:true")
    else:
        add("G08", "幂等键", True, "批准阶段重校验，跳过幂等检查")

    cfg = settings.effective()
    cash_lines = [dict(line_no=i + 1, **x) for i, x in enumerate(parsed)
                  if cashflow.is_cash(x["account_code"])]
    bad_cf, missing = [], []
    for x in cash_lines:
        code = x.get("cashflow_item") or ""
        if code and not cashflow.valid(code):
            bad_cf.append("第%d行 非法项目 %s" % (x["line_no"], code))
            continue
        if code and code != cashflow.EXCLUDE:
            it = cashflow.BY_CODE[code]
            if it["direction"] == "in" and x["credit"] and not it.get("net"):
                bad_cf.append("第%d行 现金流出不能标流入项目 %s" % (x["line_no"], code))
            if it["direction"] == "out" and x["debit"]:
                bad_cf.append("第%d行 现金流入不能标流出项目 %s" % (x["line_no"], code))
        if not code:
            missing.append(x)
    strict = cfg.get("cashflow.require_annotation", True)
    autosuggest = cfg.get("cashflow.suggest_on_submit", True)
    ok10 = not bad_cf and (not strict or not missing or autosuggest or
                           bool(p.get("cashflow_suggest")))
    if bad_cf:
        d10 = "现金流标注不合法：" + "；".join(bad_cf)
    elif missing and strict and autosuggest:
        d10 = "%d 笔现金分录未标注，系统已按对方科目给出建议，仍需人工确认" % len(missing)
    elif missing and strict:
        d10 = "%d 笔现金分录缺少现金流标注或建议" % len(missing)
    elif missing:
        d10 = "%d 笔现金分录未标注（配置允许），报表将标记不完整" % len(missing)
    else:
        d10 = "%d 笔现金分录标注合法" % len(cash_lines)
    add("G10", "现金流标注", ok10, d10,
        "调用 /api/cashflow/items 取 16 项契约，在 entries[].cashflow_item 填写；"
        "现金内部划转填 X；CF09 净额项可承接处置税费")

    return errors, checks, parsed


# ---------------------------------------------------------------- 凭证读取
def voucher_dict(c, vid):
    v = c.execute("SELECT * FROM vouchers WHERE id=?", (vid,)).fetchone()
    if not v:
        return None
    d = dict(v)
    es = [dict(r) for r in c.execute(
        "SELECT * FROM entries WHERE voucher_id=? ORDER BY line_no", (vid,))]
    for e in es:
        e["debit_str"], e["credit_str"] = fmt(e["debit"]), fmt(e["credit"])
    d["entries"] = es
    d["debit_total"] = sum(e["debit"] for e in es)
    d["credit_total"] = sum(e["credit"] for e in es)
    d["debit_total_str"] = fmt(d["debit_total"])
    d["credit_total_str"] = fmt(d["credit_total"])
    return d


def create_voucher(c, p, parsed):
    period = p["vdate"][:7]
    word = p.get("word") or "记"
    no = c.execute("SELECT COALESCE(MAX(no),0)+1 FROM vouchers WHERE period=? AND word=?",
                   (period, word)).fetchone()[0]
    cur = c.execute(
        "INSERT INTO vouchers(period,vdate,word,no,attachments,maker,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (period, p["vdate"], word, no, len(p.get("attachment_sha256") or []),
         auth.actor(p.get("maker") or "workbuddy"), "draft", now(), now()))
    vid = cur.lastrowid
    c.executemany(
        "INSERT INTO entries(voucher_id,line_no,summary,account_code,debit,credit,"
        "cashflow_item,cashflow_source) VALUES(?,?,?,?,?,?,?,?)",
        [(vid, i, x["summary"], x["account_code"], x["debit"], x["credit"],
          x.get("cashflow_item") or None, "agent" if x.get("cashflow_item") else None)
         for i, x in enumerate(parsed, 1)])
    return vid


def diff_payload(raw, v):
    """逐字段比对 AI 建议与人工最终值，供复核台展示与先例沉淀。"""
    out = []
    if not v:
        return out
    out.append(dict(field="vdate", label="凭证日期", suggested=str(raw.get("vdate") or ""),
                    final=v["vdate"], changed=str(raw.get("vdate") or "") != v["vdate"],
                    source_ref=str(raw.get("source_ref") or "")))
    raw_es = raw.get("entries") or []
    cur_es = v["entries"]
    for i in range(max(len(raw_es), len(cur_es))):
        re_ = raw_es[i] if i < len(raw_es) else {}
        ce = cur_es[i] if i < len(cur_es) else {}
        sr = str(re_.get("source_ref") or "")
        pairs = [
            ("summary", "摘要", str(re_.get("summary") or ""), ce.get("summary", "")),
            ("account_code", "会计科目", str(re_.get("account_code") or ""), ce.get("account_code", "")),
            ("debit", "借方金额", str(re_.get("debit") or ""), ce.get("debit_str", "") if ce.get("debit") else ""),
            ("credit", "贷方金额", str(re_.get("credit") or ""), ce.get("credit_str", "") if ce.get("credit") else ""),
            ("cashflow_item", "现金流项目", str(re_.get("cashflow_item") or ""), ce.get("cashflow_item") or ""),
        ]
        for f, label, s, f_ in pairs:
            out.append(dict(field="entry.%d.%s" % (i + 1, f), label="第%d行 %s" % (i + 1, label),
                            suggested=s, final=f_, changed=s != f_, source_ref=sr))
    return out


def proposal_detail(c, pid):
    p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
    if not p:
        return None
    d = dict(p)
    d["checks"] = json.loads(p["checks"] or "[]")
    shas = json.loads(p["attachment_sha256"] or "[]")
    d["attachment_sha256"] = shas
    d["raw_payload"] = json.loads(p["raw_payload"])
    d["source_total_str"] = fmt(p["source_total"]) if p["source_total"] is not None else None
    d["attachments"] = [dict(r) for r in c.execute(
        "SELECT id,sha256,filename,mime,size,note,created_at FROM attachments "
        "WHERE sha256 IN (%s)" % (",".join("?" * len(shas)) or "''"), shas)] if shas else []
    d["voucher"] = voucher_dict(c, p["voucher_id"]) if p["voucher_id"] else None
    d["diff"] = diff_payload(d["raw_payload"], d["voucher"])
    d["changed_fields"] = [x["field"] for x in d["diff"] if x["changed"]]
    return d


# ---------------------------------------------------------------- 契约 / 自检
@bp.route("/data-catalog")
def api_data_catalog():
    """Agent 取数契约：机器可读的只读接口清单、区间与报表口径、错误码、runtime 快照。

    与 /api/agent/schema 分工：schema 描述「如何写入凭证」，本端点描述「如何取数」。
    纯只读，不产生审计链条目，不改变任何取数口径。
    """
    return jsonify(ok=True, data=catalog.build(GATE_META))


@bp.route("/schema")
def api_schema():
    c = conn()
    accts = [dict(r) for r in c.execute(
        "SELECT code,name,category,root,normal_balance,statement,cash_flow_role,"
        "parent_code,is_leaf FROM accounts ORDER BY code")]
    c.close()
    return jsonify(ok=True, data=dict(
        accounts=accts, gate=GATE_META,
        cashflow_items=cashflow.items_payload(),
        cashflow_policy=dict(require_annotation=settings.effective().get("cashflow.require_annotation", True),
                             suggest_on_submit=settings.effective().get("cashflow.suggest_on_submit", True),
                             entry_field="cashflow_item",
                             note="16 项会小企03表项目；X=现金内部划转不列报；CF09 为净额项"),
        account_policy="明细科目已开放：entries.account_code 只能使用 is_leaf=1 的末级科目；"
                       "parent_code 标识上级，一级科目自动汇总其明细，无需重复记账",
        payload=dict(
            required=["idempotency_key", "vdate", "entries"],
            optional=["word", "maker", "source_type", "source_ref", "source_total",
                      "attachment_sha256", "confidence", "reasoning", "business_type"],
            entry=["summary", "account_code", "debit", "credit", "source_ref"],
            note="金额用字符串形式的元，最多两位小数；借贷分列，不可同时有值"),
        workflow="AI 草稿(draft) → 人工批准(reviewed) → 过账(posted)；已过账不可编辑，只能红冲",
        policy="全量人工复核：任何 AI 提议都必须由人批准，无自动过账通道",
        data_catalog="/api/agent/data-catalog（取数用契约：只读接口清单、区间规则、报表口径、字段字典）"))


@bp.route("/validate", methods=["POST"])
def api_validate():
    p = request.get_json(force=True) or {}
    c = conn()
    errors, checks, parsed = gate(c, p)
    c.close()
    return jsonify(ok=not errors, errors=errors, checks=checks,
                   debit_total=fmt(sum(x["debit"] for x in parsed)),
                   credit_total=fmt(sum(x["credit"] for x in parsed)),
                   note="dry_run 仅为预览，不构成写入许可")


# ---------------------------------------------------------------- 附件存证
@bp.route("/attachments", methods=["GET", "POST"])
def api_attachments():
    c = conn()
    if request.method == "GET":
        rows = [dict(r) for r in c.execute(
            "SELECT id,sha256,filename,mime,size,note,created_at FROM attachments "
            "ORDER BY id DESC LIMIT 200")]
        c.close()
        return jsonify(ok=True, data=rows)
    f = request.files.get("file")
    if not f:
        c.close()
        return bad("缺少 file 字段（multipart/form-data）")
    data = f.read()
    s = hashlib.sha256(data).hexdigest()
    sub = os.path.join(books.att_dir(books.resolve_book()), s[:2])
    os.makedirs(sub, exist_ok=True)
    path = os.path.join(sub, s)
    if not os.path.exists(path):
        with open(path, "wb") as o:
            o.write(data)
    c.execute("INSERT OR IGNORE INTO attachments(sha256,filename,mime,size,path,note,created_at) "
              "VALUES(?,?,?,?,?,?,?)",
              (s, f.filename or "unknown", f.mimetype or "application/octet-stream",
               len(data), path, request.form.get("note", ""), now()))
    audit(c, request.form.get("uploader") or "workbuddy", "attach", "attachment", s,
          dict(filename=f.filename, size=len(data), sha256=s))
    c.commit()
    rec = dict(c.execute("SELECT id,sha256,filename,mime,size,note,created_at "
                         "FROM attachments WHERE sha256=?", (s,)).fetchone())
    c.close()
    return jsonify(ok=True, data=rec, dedup=True, note="内容寻址：相同文件只占一份")


@bp.route("/attachments/<sha256>")
def api_attachment(sha256):
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return bad("非法 SHA-256", "BAD_SHA", 400)
    c = conn()
    a = c.execute("SELECT * FROM attachments WHERE sha256=?", (sha256,)).fetchone()
    c.close()
    if not a or not os.path.exists(a["path"]):
        return bad("附件不存在", "NOT_FOUND", 404)
    return send_file(a["path"], mimetype=a["mime"], download_name=a["filename"],
                     conditional=True)


# ---------------------------------------------------------------- 提议
@bp.route("/proposals", methods=["GET", "POST"])
def api_proposals():
    c = conn()
    if request.method == "GET":
        status = request.args.get("status", "")
        sql = "SELECT * FROM proposals WHERE 1=1"
        args = []
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT 200"
        out = []
        for r in c.execute(sql, args):
            d = dict(r)
            d["checks"] = json.loads(r["checks"] or "[]")
            d["attachment_sha256"] = json.loads(r["attachment_sha256"] or "[]")
            d["source_total_str"] = fmt(r["source_total"]) if r["source_total"] is not None else None
            v = voucher_dict(c, r["voucher_id"]) if r["voucher_id"] else None
            d["vdate"] = v["vdate"] if v else ""
            d["amount_str"] = v["debit_total_str"] if v else ""
            d["voucher_status"] = v["status"] if v else ""
            out.append(d)
        c.close()
        return jsonify(ok=True, data=out)

    p = request.get_json(force=True) or {}
    key = str(p.get("idempotency_key") or "").strip()
    ph = sha(canonical(p))
    if key:
        old = c.execute("SELECT * FROM proposals WHERE idempotency_key=?", (key,)).fetchone()
        if old:
            if old["payload_hash"] == ph:
                d = proposal_detail(c, old["id"])
                audit(c, auth.actor(p.get("maker") or "workbuddy"), "replay", "proposal", old["id"],
                      dict(idempotency_key=key))
                c.commit()
                c.close()
                return jsonify(ok=True, replayed=True, data=d,
                               note="幂等重放：未产生新凭证")
            c.close()
            return bad("幂等键冲突：同一业务事件已用不同内容提交过",
                       "G08_IDEMPOTENCY_CONFLICT", 409)
    errors, checks, parsed = gate(c, p)
    if errors:
        c.close()
        return jsonify(ok=False, code="GATE_REJECTED",
                       error="确定性闸门拒绝：" + "；".join(x["message"] for x in errors),
                       errors=errors, checks=checks), 422
    try:
        vid = create_voucher(c, p, parsed)
        st = p.get("source_total")
        cur = c.execute(
            "INSERT INTO proposals(idempotency_key,payload_hash,raw_payload,status,"
            "confidence,reasoning,agent,business_type,source_type,source_ref,source_total,"
            "checks,attachment_sha256,voucher_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, ph, json.dumps(p, ensure_ascii=False), "pending",
             str(p.get("confidence") or "medium"), str(p.get("reasoning") or ""),
             str(auth.actor(p.get("maker") or "workbuddy")), str(p.get("business_type") or ""),
             str(p.get("source_type") or ""), str(p.get("source_ref") or ""),
             to_cents(st) if st not in (None, "") else None,
             json.dumps(checks, ensure_ascii=False),
             json.dumps(sorted(set(p.get("attachment_sha256") or []))), vid, now()))
        pid = cur.lastrowid
        audit(c, auth.actor(p.get("maker") or "workbuddy"), "submit", "proposal", pid,
              dict(idempotency_key=key, voucher_id=vid, confidence=p.get("confidence"),
                   checks=[x["code"] for x in checks], source_total=str(st or "")))
        c.commit()
        d = proposal_detail(c, pid)
        c.close()
        return jsonify(ok=True, replayed=False, data=d,
                       note="草稿已进入待复核队列，需人工批准后才过账"), 201
    except (ValueError, KeyError, sqlite3.IntegrityError) as e:
        c.close()
        return bad(str(e), "WRITE_FAILED", 400)


@bp.route("/proposals/<int:pid>")
def api_proposal(pid):
    c = conn()
    d = proposal_detail(c, pid)
    c.close()
    return jsonify(ok=True, data=d) if d else bad("提议不存在", "NOT_FOUND", 404)


def current_payload(p, v):
    return dict(idempotency_key=p["idempotency_key"], vdate=v["vdate"], word=v["word"],
                source_total=fmt(p["source_total"]) if p["source_total"] is not None else None,
                attachment_sha256=json.loads(p["attachment_sha256"] or "[]"),
                entries=[dict(summary=e["summary"], account_code=e["account_code"],
                              debit=e["debit_str"] if e["debit"] else "",
                              credit=e["credit_str"] if e["credit"] else "",
                              cashflow_item=e.get("cashflow_item") or "")
                         for e in v["entries"]])


@bp.route("/proposals/<int:pid>/approve", methods=["POST"])
def api_approve(pid):
    body = request.get_json(force=True) or {}
    reviewer = auth.actor(str(body.get("reviewer") or "").strip() or "管理员")
    post = body.get("post", True)
    note = str(body.get("note") or "")
    c = conn()
    p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
    if not p:
        c.close()
        return bad("提议不存在", "NOT_FOUND", 404)
    if p["status"] != "pending":
        c.close()
        return bad("该提议已处理（%s），不可重复批准" % p["status"], "ALREADY_RESOLVED")
    v = voucher_dict(c, p["voucher_id"]) if p["voucher_id"] else None
    if not v:
        c.close()
        return bad("关联凭证不存在", "VOUCHER_MISSING")
    if v["status"] != "draft":
        c.close()
        return bad("凭证已非草稿（%s），不可批准" % v["status"], "NOT_DRAFT")
    maker = v["maker"] or "workbuddy"
    if reviewer == maker and settings.effective().get("review.approver_separation", True):
        c.close()
        return bad("职责分离：批准人不得与制单人相同（%s）" % maker,
                   "G09_SEGREGATION_OF_DUTIES")

    cur = current_payload(p, v)
    errors, checks, parsed = gate(c, cur, check_idem=False)
    errors = [x for x in errors if x["code"] != "G09"]
    if errors:
        c.close()
        return jsonify(ok=False, code="GATE_REJECTED_ON_APPROVAL",
                       error="人工修改后的凭证未通过确定性闸门：" +
                             "；".join(x["message"] for x in errors),
                       errors=errors, checks=checks), 422

    diff = diff_payload(json.loads(p["raw_payload"]), v)
    changed = [x for x in diff if x["changed"]]
    feature = "%s/%s" % (p["business_type"] or "未分类",
                         (json.loads(p["raw_payload"]).get("entries") or [{}])[0].get("summary", ""))
    for x in changed:
        if x["field"].endswith("account_code") or x["field"].endswith("cashflow_item"):
            iscf = x["field"].endswith("cashflow_item")
            c.execute("INSERT INTO precedents(proposal_id,feature,suggested_account,"
                      "final_account,reason,created_at) VALUES(?,?,?,?,?,?)",
                      (pid, feature, x["suggested"], x["final"],
                       note or ("人工复核更正现金流项目" if iscf else "人工复核更正科目"), now()))
    c.execute("UPDATE vouchers SET status='reviewed', reviewer=?, updated_at=? WHERE id=?",
              (reviewer, now(), v["id"]))
    action = "approve"
    if post:
        c.execute("UPDATE vouchers SET status='posted', updated_at=? WHERE id=?",
                  (now(), v["id"]))
        action = "approve+post"
    c.execute("UPDATE proposals SET status='approved', reviewer=?, reviewed_at=?, "
              "override_reason=?, checks=? WHERE id=?",
              (reviewer, now(), note, json.dumps(checks, ensure_ascii=False), pid))
    audit(c, reviewer, action, "proposal", pid,
          dict(idempotency_key=p["idempotency_key"], voucher_id=v["id"],
               changed_fields=[x["field"] for x in changed], post=bool(post), note=note,
               checks=[x["code"] for x in checks]))
    if post:
        audit(c, reviewer, "post", "voucher", v["id"],
              dict(word=v["word"], no=v["no"], amount=v["debit_total_str"]))
    c.commit()
    d = proposal_detail(c, pid)
    c.close()
    return jsonify(ok=True, data=d,
                   note="已批准" + ("并过账" if post else "（待人工过账）"))


@bp.route("/proposals/<int:pid>/auto-post", methods=["POST"])
def api_auto_post(pid):
    """合规红线关闭后的自动过账通道：跳过人工复核直接置 posted。

    policy.full_human_review=True（默认）时一律 409，系统不提供自动过账能力。
    """
    if settings.effective().get("policy.full_human_review", True):
        return bad("合规红线：全量人工复核已开启，禁止自动过账；"
                   "请走 /api/agent/proposals/<id>/approve 由人工批准",
                   "HUMAN_REVIEW_REQUIRED", 409)
    body = request.get_json(force=True) or {}
    actor = auth.actor(str(body.get("actor") or "agent-auto"))
    c = conn()
    p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
    if not p:
        c.close()
        return bad("提议不存在", "NOT_FOUND", 404)
    if p["status"] != "pending":
        c.close()
        return bad("该提议已处理（%s），不可重复过账" % p["status"], "ALREADY_RESOLVED")
    v = voucher_dict(c, p["voucher_id"]) if p["voucher_id"] else None
    if not v:
        c.close()
        return bad("关联凭证不存在", "VOUCHER_MISSING")
    if v["status"] != "draft":
        c.close()
        return bad("凭证已非草稿（%s），不可自动过账" % v["status"], "NOT_DRAFT")
    c.execute("UPDATE vouchers SET status='posted', updated_at=? WHERE id=?",
              (now(), v["id"]))
    c.execute("UPDATE proposals SET status='approved', reviewer=?, reviewed_at=? WHERE id=?",
              (actor, now(), pid))
    audit(c, actor, "auto_post", "proposal", pid,
          dict(idempotency_key=p["idempotency_key"], voucher_id=v["id"], reviewer=actor))
    c.commit()
    d = proposal_detail(c, pid)
    c.close()
    return jsonify(ok=True, data=d,
                   note="合规红线已关闭：跳过人工复核直接过账，本次动作已写入审计链")


@bp.route("/proposals/<int:pid>/reject", methods=["POST"])
def api_reject(pid):
    body = request.get_json(force=True) or {}
    reviewer = auth.actor(str(body.get("reviewer") or "").strip() or "管理员")
    reason = str(body.get("reason") or "")
    c = conn()
    p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
    if not p:
        c.close()
        return bad("提议不存在", "NOT_FOUND", 404)
    if p["status"] != "pending":
        c.close()
        return bad("该提议已处理（%s）" % p["status"], "ALREADY_RESOLVED")
    c.execute("UPDATE proposals SET status='rejected', reviewer=?, reviewed_at=?, "
              "override_reason=? WHERE id=?", (reviewer, now(), reason, pid))
    audit(c, reviewer, "reject", "proposal", pid,
          dict(idempotency_key=p["idempotency_key"], reason=reason))
    keep = settings.effective().get("review.keep_rejected_draft", True)
    if not keep and p["voucher_id"]:
        c.execute("DELETE FROM entries WHERE voucher_id=?", (p["voucher_id"],))
        c.execute("DELETE FROM vouchers WHERE id=?", (p["voucher_id"],))
    c.commit()
    d = proposal_detail(c, pid)
    c.close()
    return jsonify(ok=True, data=d,
                   note="已驳回；草稿凭证保留，可修改后重新提交或删除" if keep
                        else "已驳回；关联草稿凭证已按配置自动清理")


# ---------------------------------------------------------------- 先例 / 审计
@bp.route("/precedents")
def api_precedents():
    c = conn()
    rows = [dict(r) for r in c.execute("SELECT * FROM precedents ORDER BY id DESC LIMIT 200")]
    c.close()
    return jsonify(ok=True, data=rows)


@bp.route("/audit")
def api_audit():
    c = conn()
    rows = [dict(r) for r in c.execute(
        "SELECT id,ts,actor,action,entity,entity_id,detail,payload_hash,prev_hash,hash "
        "FROM audit_log ORDER BY id DESC LIMIT 200")]
    c.close()
    return jsonify(ok=True, data=rows)


@bp.route("/audit/verify")
def api_audit_verify():
    c = conn()
    rows = c.execute("SELECT * FROM audit_log ORDER BY id ASC").fetchall()
    prev, broken = "0" * 64, []
    for r in rows:
        expect = sha("|".join([prev, r["ts"], r["actor"], r["action"], r["entity"],
                               r["entity_id"], r["payload_hash"]]))
        if r["prev_hash"] != prev or r["hash"] != expect or sha(r["detail"]) != r["payload_hash"]:
            broken.append(r["id"])
        prev = r["hash"]
    c.close()
    return jsonify(ok=not broken, count=len(rows), broken=broken,
                   note="哈希链完整" if not broken else "链断裂，日志可能被篡改")
