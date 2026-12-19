#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""轻量小企业账务系统 —— 《小企业会计准则》口径
Flask + SQLite 单进程；金额一律以「分」为整数存储，避免浮点误差。
"""
import csv
import datetime
import io
import json
import os
import re
import sqlite3
import sys
import zipfile
from decimal import Decimal, InvalidOperation
from urllib.parse import quote as urlquote

from flask import Flask, Response, jsonify, request, render_template

import books
import cashflow
import settings
import report_form
import auth

BASE = os.environ.get("LEDGER_BASE", "/srv/ledger")
cashflow.bind(sys.modules[__name__])
ACCOUNTS_CSV = os.path.join(BASE, "accounts.csv")

CASH_CODES = ("1001", "1002", "1012")
INCOME_CODES = ("5001", "5051", "5111", "5301")
EXPENSE_CODES = ("5401", "5402", "5403", "5601", "5602", "5603", "5711", "5801")
PNL_CODES = INCOME_CODES + EXPENSE_CODES

app = Flask(__name__, template_folder=BASE)


# ---------------------------------------------------------------- 基础工具
def conn(bid=None):
    """连接到当前账套（或显式指定的账套）的独立 SQLite 库。"""
    return books.conn(bid)


def to_cents(v):
    """元(字符串/数字) -> 分(整数)。拒绝超过两位小数，避免静默舍入。"""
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
    """分 -> 元字符串(两位小数)。"""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return "%s%d.%02d" % (sign, cents // 100, cents % 100)


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def period_of(datestr):
    return datestr[:7]


def year_of(period):
    return period[:4]


def err(msg, code=400):
    return jsonify(ok=False, error=msg), code


MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def period_range(args=None):
    """解析并校验起止月份，返回 (period, p1, p2)；period 为结束月（兼容旧单月口径）。"""
    a = args if args is not None else request.args
    p2 = a.get("to") or a.get("period") or datetime.date.today().strftime("%Y-%m")
    if not MONTH_RE.fullmatch(str(p2)):
        raise ValueError("结束月份格式应为 YYYY-MM，月份范围 01-12：%r" % (p2,))
    p1 = a.get("from") or (p2[:4] + "-01")
    if not MONTH_RE.fullmatch(str(p1)):
        raise ValueError("起始月份格式应为 YYYY-MM，月份范围 01-12：%r" % (p1,))
    if p1 > p2:
        raise ValueError("起始月份不能晚于结束月份：%s > %s" % (p1, p2))
    period = a.get("period") or p2
    if not MONTH_RE.fullmatch(str(period)):
        raise ValueError("期间格式应为 YYYY-MM，月份范围 01-12：%r" % (period,))
    return period, p1, p2


def range_args():
    """API 入口统一解析：返回 (错误响应, None) 或 (None, (period,p1,p2))。"""
    try:
        return None, period_range()
    except ValueError as e:
        return err(str(e), 400), None


# ---------------------------------------------------------------- 期间锁
def period_locked(c, period):
    r = c.execute("SELECT closed FROM periods WHERE period=?", (period,)).fetchone()
    return bool(r and r["closed"])


def assert_period_open(c, *periods):
    """凭证写入的统一闸门：任何涉及的会计期间都不得已结账。"""
    for p in periods:
        if p and period_locked(c, p):
            raise ValueError("期间 %s 已结账，禁止写入（请先反结账）" % p)


def assert_no_closed_period(c):
    """期初余额影响全部期间的报表取数，存在已结账期间时禁止改动。"""
    r = c.execute("SELECT period FROM periods WHERE closed=1 ORDER BY period LIMIT 1").fetchone()
    if r:
        raise ValueError("已存在结账期间 %s，期初余额不可修改（请先反结账）" % r["period"])


# ---------------------------------------------------------------- 初始化
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  code TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  root TEXT NOT NULL,
  normal_balance TEXT NOT NULL,
  statement TEXT NOT NULL,
  cash_flow_role TEXT,
  parent_code TEXT,
  is_leaf INTEGER NOT NULL DEFAULT 1,
  note TEXT
);
CREATE TABLE IF NOT EXISTS vouchers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period TEXT NOT NULL,
  vdate TEXT NOT NULL,
  word TEXT NOT NULL DEFAULT '记',
  no INTEGER NOT NULL,
  attachments INTEGER NOT NULL DEFAULT 0,
  maker TEXT DEFAULT '',
  reviewer TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft',
  is_carryover INTEGER NOT NULL DEFAULT 0,
  created_at TEXT,
  updated_at TEXT,
  UNIQUE(period, word, no)
);
CREATE TABLE IF NOT EXISTS entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  voucher_id INTEGER NOT NULL REFERENCES vouchers(id) ON DELETE CASCADE,
  line_no INTEGER NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  account_code TEXT NOT NULL REFERENCES accounts(code),
  debit INTEGER NOT NULL DEFAULT 0,
  credit INTEGER NOT NULL DEFAULT 0,
  cashflow_item TEXT,
  cashflow_source TEXT
);
CREATE TABLE IF NOT EXISTS openings (
  account_code TEXT PRIMARY KEY REFERENCES accounts(code),
  debit INTEGER NOT NULL DEFAULT 0,
  credit INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS periods (
  period TEXT PRIMARY KEY,
  closed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_vouchers_period ON vouchers(period);
CREATE INDEX IF NOT EXISTS idx_entries_voucher ON entries(voucher_id);
CREATE INDEX IF NOT EXISTS idx_entries_account ON entries(account_code);
"""


def init_book(bid):
    """初始化单个账套：建表 + 66 个一级科目种子 + 期初行。"""
    c = books.conn(bid)
    c.executescript(SCHEMA)
    c.executescript(agent.SCHEMA)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(entries)")}
    if "cashflow_item" not in cols:
        c.execute("ALTER TABLE entries ADD COLUMN cashflow_item TEXT")
    if "cashflow_source" not in cols:
        c.execute("ALTER TABLE entries ADD COLUMN cashflow_source TEXT")
    c.execute("CREATE INDEX IF NOT EXISTS idx_entries_cashflow ON entries(cashflow_item)")
    if c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0:
        with open(ACCOUNTS_CSV, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                c.execute(
                    "INSERT INTO accounts(code,name,category,root,normal_balance,"
                    "statement,cash_flow_role,parent_code,is_leaf,note) "
                    "VALUES(?,?,?,?,?,?,?,NULL,1,?)",
                    (r["code"], r["name"], r["category"], r["root"],
                     r["normal_balance"], r["statement"],
                     r.get("cash_flow_role") or None, r.get("note") or ""),
                )
                c.execute("INSERT OR IGNORE INTO openings(account_code,debit,credit) VALUES(?,0,0)",
                          (r["code"],))
    c.commit()
    c.close()


# ---------------------------------------------------------------- 账务计算
def account_codes(c):
    return [r["code"] for r in c.execute("SELECT code FROM accounts ORDER BY code")]


def child_codes(c, code):
    """含自身及其所有下级科目（按 code 前缀 + 长度递增）。"""
    return [r["code"] for r in c.execute(
        "SELECT code FROM accounts WHERE code=? OR code LIKE ? ORDER BY code",
        (code, code + "%"))]


def voucher_filter_sql(include_draft=False, exclude_carryover=False):
    w = []
    if not include_draft and settings.effective().get("policy.posted_only", True):
        w.append("v.status='posted'")
    if exclude_carryover:
        w.append("v.is_carryover=0")
    return (" AND ".join(w)) if w else "1=1"


def signed_balance(c, code, upto_period=None, include_draft=False,
                   exclude_carryover=False, upto_date=None):
    """返回「借方净额」= 期初(借-贷) + Σ(借-贷)。
    负债/权益/收入类正常为负值(贷方余额)。子科目一并汇总。
    """
    codes = child_codes(c, code)
    ph = ",".join("?" * len(codes))
    row = c.execute(
        "SELECT COALESCE(SUM(debit-credit),0) FROM openings WHERE account_code IN (%s)" % ph,
        codes).fetchone()
    total = row[0]

    cond = ["e.account_code IN (%s)" % ph]
    args = list(codes)
    if upto_period:
        cond.append("v.period<=?")
        args.append(upto_period)
    if upto_date:
        cond.append("v.vdate<=?")
        args.append(upto_date)
    fw = voucher_filter_sql(include_draft, exclude_carryover)
    if fw != "1=1":
        cond.append(fw)
    row = c.execute(
        "SELECT COALESCE(SUM(e.debit-e.credit),0) FROM entries e "
        "JOIN vouchers v ON v.id=e.voucher_id WHERE " + " AND ".join(cond),
        args).fetchone()
    return total + row[0]


def period_dc(c, code, from_period, to_period, include_draft=False,
              exclude_carryover=False):
    """期间内借贷发生额合计（含子科目），返回 (debit, credit)。"""
    codes = child_codes(c, code)
    ph = ",".join("?" * len(codes))
    args = list(codes) + [from_period, to_period]
    fw = voucher_filter_sql(include_draft, exclude_carryover)
    extra = (" AND " + fw) if fw != "1=1" else ""
    row = c.execute(
        "SELECT COALESCE(SUM(e.debit),0), COALESCE(SUM(e.credit),0) "
        "FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
        "WHERE e.account_code IN (%s) AND v.period>=? AND v.period<=?" % ph + extra,
        args).fetchone()
    return row[0], row[1]


def bs_sum(c, codes, upto_period):
    """资产负债表资产类项目取数：借方净额合计。"""
    return sum(signed_balance(c, x, upto_period) for x in codes)


def bs_sum_liab(c, codes, upto_period):
    """负债/权益类项目取数：贷方净额合计 = -借方净额。"""
    return -sum(signed_balance(c, x, upto_period) for x in codes)


# ---------------------------------------------------------------- 报表映射
# (项目名称, 科目代码列表, 类型)  资产类=asset, 负债权益类=liab
BS_ASSETS = [
    ("货币资金", ["1001", "1002", "1012"], "asset"),
    ("短期投资", ["1101"], "asset"),
    ("应收票据", ["1121"], "asset"),
    ("应收账款", ["1122"], "asset"),
    ("预付账款", ["1123"], "asset"),
    ("应收股利", ["1131"], "asset"),
    ("应收利息", ["1132"], "asset"),
    ("其他应收款", ["1221"], "asset"),
    ("存货", ["1401", "1402", "1403", "1404", "1405", "1407", "1408",
              "1411", "1421", "4001", "4101"], "asset"),
    ("其他流动资产", ["1901"], "asset"),
    ("流动资产合计", None, "subtotal"),
    ("长期债券投资", ["1501"], "asset"),
    ("长期股权投资", ["1511"], "asset"),
    ("固定资产原价", ["1601"], "display"),
    ("减：累计折旧", ["1602"], "display"),
    ("固定资产账面价值", ["1601", "1602"], "asset"),
    ("在建工程", ["1604"], "asset"),
    ("工程物资", ["1605"], "asset"),
    ("固定资产清理", ["1606"], "asset"),
    ("生产性生物资产", ["1621", "1622"], "asset"),
    ("无形资产", ["1701", "1702"], "asset"),
    ("长期待摊费用", ["1801"], "asset"),
    ("其他非流动资产", ["4301", "4401", "4403"], "asset"),
    ("非流动资产合计", None, "subtotal"),
    ("资产合计", None, "total"),
]
BS_LIAB = [
    ("短期借款", ["2001"], "liab"),
    ("应付票据", ["2201"], "liab"),
    ("应付账款", ["2202"], "liab"),
    ("预收账款", ["2203"], "liab"),
    ("应付职工薪酬", ["2211"], "liab"),
    ("应交税费", ["2221"], "liab"),
    ("应付利息", ["2231"], "liab"),
    ("应付利润", ["2232"], "liab"),
    ("其他应付款", ["2241"], "liab"),
    ("递延收益", ["2401"], "liab"),
    ("流动负债合计", None, "subtotal"),
    ("长期借款", ["2501"], "liab"),
    ("长期应付款", ["2701"], "liab"),
    ("其他非流动负债", [], "liab"),
    ("非流动负债合计", None, "subtotal"),
    ("负债合计", None, "total"),
    ("实收资本", ["3001"], "liab"),
    ("资本公积", ["3002"], "liab"),
    ("盈余公积", ["3101"], "liab"),
    ("未分配利润", None, "retained"),
    ("所有者权益合计", None, "subtotal"),
    ("负债和所有者权益总计", None, "total"),
]
CURRENT_ASSET_ITEMS = 10
CURRENT_LIAB_ITEMS = 10


CURRENT_ASSET_NAMES = ("货币资金", "短期投资", "应收票据", "应收账款", "预付账款",
                       "应收股利", "应收利息", "其他应收款", "存货", "其他流动资产")
CURRENT_LIAB_NAMES = ("短期借款", "应付票据", "应付账款", "预收账款", "应付职工薪酬",
                      "应交税费", "应付利息", "应付利润", "其他应付款", "递延收益")
NONCURRENT_LIAB_NAMES = ("长期借款", "长期应付款", "其他非流动负债")
EQUITY_NAMES = ("实收资本", "资本公积", "盈余公积", "未分配利润")


def balance_sheet(c, period):
    def pick(rows, names):
        return sum(x["value"] for x in rows if x["name"] in names)

    a = []
    for name, codes, kind in BS_ASSETS:
        if name == "流动资产合计":
            v = pick(a, CURRENT_ASSET_NAMES)
        elif name == "非流动资产合计":
            v = sum(x["value"] for x in a if x["kind"] == "asset"
                    and x["name"] not in CURRENT_ASSET_NAMES)
        elif name == "资产合计":
            v = pick(a, ("流动资产合计", "非流动资产合计"))
        elif kind == "display":
            v = bs_sum(c, codes, period) if codes else 0
            # 累计折旧以贷方余额(负的借方净额)展示为正数
            if name.startswith("减："):
                v = -v
        else:
            v = bs_sum(c, codes, period) if codes else 0
        a.append(dict(name=name, value=v, value_str=fmt(v), kind=kind))

    l = []
    for name, codes, kind in BS_LIAB:
        if name == "流动负债合计":
            v = pick(l, CURRENT_LIAB_NAMES)
        elif name == "非流动负债合计":
            v = pick(l, NONCURRENT_LIAB_NAMES)
        elif name == "所有者权益合计":
            v = pick(l, EQUITY_NAMES)
        elif name == "负债合计":
            v = pick(l, ("流动负债合计", "非流动负债合计"))
        elif name == "负债和所有者权益总计":
            v = pick(l, ("负债合计", "所有者权益合计"))
        elif kind == "retained":
            # 未分配利润 = 3103/3104 贷方净额 + 损益类未结转贷方净额
            v = -sum(signed_balance(c, x, period) for x in ("3103", "3104"))
            v -= sum(signed_balance(c, x, period) for x in PNL_CODES)
        else:
            v = bs_sum_liab(c, codes, period) if codes else 0
        l.append(dict(name=name, value=v, value_str=fmt(v), kind=kind))

    total_assets = a[-1]["value"]
    total_le = l[-1]["value"]
    return dict(period=period, assets=a, liabilities=l,
                total_assets=fmt(total_assets), total_liab_equity=fmt(total_le),
                balanced=(total_assets == total_le), diff=fmt(total_assets - total_le))


def income_statement(c, period, from_period=None):
    """会小企02表：本期金额(所选区间) + 本年累计金额(法定年初至结束月，排除损益结转凭证)。"""
    y = year_of(period)
    p1 = from_period or period
    def amt(codes, p1, p2):
        s = 0
        for code in codes:
            d, cr = period_dc(c, code, p1, p2, exclude_carryover=True)
            # 收入/收益类取贷方净额，成本费用类取借方净额，均返回正数发生额
            s += (d - cr) if code in EXPENSE_CODES else (cr - d)
        return s
    cur = lambda codes: amt(codes, p1, period)
    ytd = lambda codes: amt(codes, y + "-01", period)

    items = [
        ("一、营业收入", ["5001", "5051"], "line"),
        ("减：营业成本", ["5401", "5402"], "line"),
        ("营业税金及附加", ["5403"], "line"),
        ("销售费用", ["5601"], "line"),
        ("管理费用", ["5602"], "line"),
        ("财务费用", ["5603"], "line"),
        ("加：投资收益", ["5111"], "line"),
        ("二、营业利润", None, "calc"),
        ("加：营业外收入", ["5301"], "line"),
        ("减：营业外支出", ["5711"], "line"),
        ("三、利润总额", None, "calc"),
        ("减：所得税费用", ["5801"], "line"),
        ("四、净利润", None, "calc"),
    ]
    out = []
    vals = {}
    for name, codes, kind in items:
        if kind == "line":
            v1, v2 = cur(codes), ytd(codes)
            vals[name] = (v1, v2)
        elif name == "二、营业利润":
            v1 = vals["一、营业收入"][0] - sum(vals[x][0] for x in
                 ("减：营业成本", "营业税金及附加", "销售费用", "管理费用", "财务费用")) + vals["加：投资收益"][0]
            v2 = vals["一、营业收入"][1] - sum(vals[x][1] for x in
                 ("减：营业成本", "营业税金及附加", "销售费用", "管理费用", "财务费用")) + vals["加：投资收益"][1]
        elif name == "三、利润总额":
            v1 = vals["二、营业利润"][0] + vals["加：营业外收入"][0] - vals["减：营业外支出"][0]
            v2 = vals["二、营业利润"][1] + vals["加：营业外收入"][1] - vals["减：营业外支出"][1]
        else:
            v1 = vals["三、利润总额"][0] - vals["减：所得税费用"][0]
            v2 = vals["三、利润总额"][1] - vals["减：所得税费用"][1]
        vals[name] = (v1, v2)
        out.append(dict(name=name, current=v1, current_str=fmt(v1),
                        ytd=v2, ytd_str=fmt(v2), kind=kind))
    return dict(period=period, items=out)


INVEST_CODES = {"1101", "1501", "1511", "1601", "1602", "1604", "1605", "1606",
               "1621", "1622", "1701", "1702", "1801", "5111", "4301", "4401", "4403"}
FINANCE_CODES = {"2001", "2501", "2701", "2231", "2232", "3001", "3002",
                 "3101", "3103", "3104"}


def cf_classify(code):
    if code in INVEST_CODES or code[:4] in INVEST_CODES:
        return "invest"
    if code in FINANCE_CODES or code[:4] in FINANCE_CODES:
        return "finance"
    return "operate"


def cf_item(code, category, inflow):
    """返回 (活动类别, 项目名称, 流入/流出)。io 严格跟随资金方向以保证勾稽。"""
    io = "in" if inflow else "out"
    c4 = code[:4]
    if category == "invest":
        name = "收回投资/取得投资收益/处置长期资产收到的现金" if inflow else \
               "购建固定资产、无形资产和对外投资支付的现金"
        return (category, name, io)
    if category == "finance":
        name = "取得借款/吸收投资收到的现金" if inflow else "偿还借款/分配利润支付的现金"
        return (category, name, io)
    if c4 in ("5001", "5051", "1121", "1122", "2203", "5301"):
        name = "销售产成品、商品、提供劳务收到的现金" if inflow else "销售退回支付的现金"
    elif c4 == "2211":
        name = "收到与职工相关的现金" if inflow else "支付给职工以及为职工支付的现金"
    elif c4 in ("2221", "5801"):
        name = "收到的税费返还" if inflow else "支付的税费"
    elif c4 in ("5401", "5402", "1123", "2201", "2202") or c4.startswith("14"):
        name = "收到与采购相关的现金" if inflow else "购买原材料、商品、接受劳务支付的现金"
    else:
        name = "收到其他与经营活动有关的现金" if inflow else "支付其他与经营活动有关的现金"
    return (category, name, io)


def cash_flow(c, period, from_period=None):
    """会小企03表 22 行法定表式；实现见 cashflow.report()。"""
    return cashflow.report(c, period, settings.effective(), from_period)


# ---------------------------------------------------------------- 现金流标注
@app.route("/api/cashflow/items")
def api_cf_items():
    return jsonify(ok=True, data=cashflow.items_payload())


@app.route("/api/cashflow/unclassified")
def api_cf_unclassified():
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    scope = request.args.get("scope") or "ytd"
    c = conn()
    d = cashflow.unclassified(c, p2, settings.effective(),
                              only_period=(scope == "period"), from_period=p1)
    c.close()
    return jsonify(ok=True, data=d, period=p2, from_period=p1, to_period=p2, scope=scope)


@app.route("/api/cashflow/suggest", methods=["POST"])
def api_cf_suggest():
    """只返回建议，不落库；人工确认后走 /api/vouchers/<id>/cashflow。"""
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    c = conn()
    d = cashflow.unclassified(c, p2, settings.effective(),
                              only_period=(request.args.get("scope") == "period"),
                              from_period=p1)
    c.close()
    return jsonify(ok=True, data=d, note="仅为建议，不落库、不自动采纳")


@app.route("/api/vouchers/<int:vid>/cashflow", methods=["PUT"])
def api_voucher_cashflow(vid):
    body = request.get_json(force=True) or {}
    c = conn()
    try:
        d = cashflow.annotate(c, vid, body.get("items"),
                              str(body.get("actor") or "管理员"),
                              str(body.get("reason") or ""), settings.effective())
    except ValueError as e:
        c.close()
        return err(str(e))
    c.close()
    return jsonify(ok=True, data=d, audit_hash=d["audit_hash"])


# ---------------------------------------------------------------- 页面
@app.route("/")
def index():
    # 直接返回静态文件：前端 JS 模板字符串含 {{ }}，不能经 Jinja2 渲染
    with open(os.path.join(BASE, "index.html"), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- 科目 / 期初
def account_rows(c):
    """返回全部科目并附加 level / path，供前端层级展示与导出复用。"""
    rows = [dict(r) for r in c.execute("SELECT * FROM accounts ORDER BY code")]
    by = {r["code"]: r for r in rows}
    for r in rows:
        lvl, path, cur = 1, [r["name"]], r
        seen = set()
        while cur.get("parent_code") and cur["parent_code"] in by and cur["code"] not in seen:
            seen.add(cur["code"])
            cur = by[cur["parent_code"]]
            lvl += 1
            path.insert(0, cur["name"])
        r["level"] = lvl
        r["path"] = " / ".join(path)
    return rows


@app.route("/api/accounts")
def api_accounts():
    c = conn()
    rows = account_rows(c)
    c.close()
    return jsonify(ok=True, data=rows)


@app.route("/api/accounts", methods=["POST"])
def api_account_add():
    """新增明细科目：编码继承上级前缀，属性继承上级，父科目自动转为非叶子。"""
    data = request.get_json(force=True) or {}
    parent = str(data.get("parent_code") or "").strip()
    name = str(data.get("name") or "").strip()
    c = conn()
    try:
        p = c.execute("SELECT * FROM accounts WHERE code=?", (parent,)).fetchone()
        if not p:
            return err("上级科目不存在: %s" % parent, 404)
        if not name:
            return err("科目名称不能为空")
        if c.execute("SELECT 1 FROM accounts WHERE parent_code=? AND name=?",
                     (parent, name)).fetchone():
            return err("同级下已存在同名科目: %s" % name)
        all_codes = [r[0] for r in c.execute("SELECT code FROM accounts")]
        code = str(data.get("code") or "").strip()
        if code:
            if not code.startswith(parent) or len(code) <= len(parent):
                return err("明细科目编码必须以 %s 开头且更长" % parent)
            if any(ch in code for ch in ("%", "_", " ", "\t", "/")):
                return err("编码不能包含 % _ 空格 / 等字符（会破坏科目树匹配）")
            if code in all_codes:
                return err("科目编码已存在: %s" % code)
            owner = max((x for x in all_codes if code.startswith(x)), key=len, default=None)
            if owner != parent:
                return err("编码层级与上级科目不符：应直接隶属于 %s" % parent)
        else:
            L = len(parent) + 2
            seqs = [int(x[len(parent):]) for x in all_codes
                    if len(x) == L and x.startswith(parent) and x[len(parent):].isdigit()]
            code = parent + ("%02d" % (max(seqs + [0]) + 1))
            if code in all_codes:
                return err("自动编号冲突，请手工指定编码")
        warn = ""
        if c.execute("SELECT 1 FROM entries WHERE account_code=?", (parent,)).fetchone():
            warn = "上级科目已有凭证分录；新增明细后旧凭证仍保留在上级科目，后续请统一使用明细科目"
        else:
            o = c.execute("SELECT debit,credit FROM openings WHERE account_code=?", (parent,)).fetchone()
            if o and (o["debit"] or o["credit"]):
                warn = "上级科目已录入期初余额；建议核对期初余额归属层级"
        c.execute(
            "INSERT INTO accounts(code,name,category,root,normal_balance,statement,"
            "cash_flow_role,parent_code,is_leaf,note) VALUES(?,?,?,?,?,?,?,?,1,?)",
            (code, name, p["category"], p["root"], p["normal_balance"], p["statement"],
             p["cash_flow_role"], parent, str(data.get("note") or "")))
        c.execute("UPDATE accounts SET is_leaf=0 WHERE code=?", (parent,))
        c.execute("INSERT OR IGNORE INTO openings(account_code,debit,credit) VALUES(?,0,0)", (code,))
        c.commit()
        row = dict(c.execute("SELECT * FROM accounts WHERE code=?", (code,)).fetchone())
        row["level"] = 1 + (0 if p["parent_code"] is None else 1)
        c.close()
        return jsonify(ok=True, data=row, warning=warn)
    finally:
        try:
            c.close()
        except Exception:
            pass


@app.route("/api/accounts/<code>", methods=["DELETE"])
def api_account_del(code):
    """删除自定义明细科目：受下级、凭证引用、期初余额三重保护。"""
    c = conn()
    a = c.execute("SELECT * FROM accounts WHERE code=?", (code,)).fetchone()
    if not a:
        c.close()
        return err("科目不存在: %s" % code, 404)
    if a["parent_code"] is None:
        c.close()
        return err("一级科目（《小企业会计准则》基准科目）不可删除")
    if c.execute("SELECT 1 FROM accounts WHERE parent_code=?", (code,)).fetchone():
        c.close()
        return err("该科目存在下级明细，请先删除下级")
    if c.execute("SELECT 1 FROM entries WHERE account_code=?", (code,)).fetchone():
        c.close()
        return err("该科目已被记账凭证引用，不可删除")
    o = c.execute("SELECT debit,credit FROM openings WHERE account_code=?", (code,)).fetchone()
    if o and (o["debit"] or o["credit"]):
        c.close()
        return err("该科目已录入期初余额，请先清零")
    parent = a["parent_code"]
    c.execute("DELETE FROM openings WHERE account_code=?", (code,))
    c.execute("DELETE FROM accounts WHERE code=?", (code,))
    c.execute("UPDATE accounts SET is_leaf=1 WHERE code=? AND NOT EXISTS "
              "(SELECT 1 FROM accounts x WHERE x.parent_code=accounts.code)", (parent,))
    c.commit()
    c.close()
    return jsonify(ok=True, deleted=code)


@app.route("/api/openings", methods=["GET", "POST"])
def api_openings():
    c = conn()
    if request.method == "POST":
        data = request.get_json(force=True)
        try:
            assert_no_closed_period(c)
            for k, v in data.items():
                if not c.execute("SELECT 1 FROM accounts WHERE code=?", (k,)).fetchone():
                    raise ValueError("科目不存在: %s" % k)
                c.execute("INSERT OR IGNORE INTO openings(account_code,debit,credit) VALUES(?,0,0)", (k,))
                c.execute("UPDATE openings SET debit=?, credit=? WHERE account_code=?",
                          (to_cents(v.get("debit", 0)), to_cents(v.get("credit", 0)), k))
            c.commit()
        except ValueError as e:
            c.close()
            return err(str(e))
    rows = [dict(r) for r in c.execute(
        "SELECT a.code,a.name,a.category,a.normal_balance,a.parent_code,a.is_leaf,"
        "o.debit,o.credit FROM accounts a LEFT JOIN openings o ON o.account_code=a.code "
        "ORDER BY a.code")]
    lv = {r["code"]: r["level"] for r in account_rows(c)}
    for r in rows:
        r["level"] = lv.get(r["code"], 1)
        r["debit_str"], r["credit_str"] = fmt(r["debit"]), fmt(r["credit"])
    c.close()
    return jsonify(ok=True, data=rows)


# ---------------------------------------------------------------- 凭证 CRUD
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


def save_voucher(c, data, vid=None):
    period = period_of(data["vdate"])
    old = c.execute("SELECT status,period FROM vouchers WHERE id=?", (vid,)).fetchone() if vid else None
    if vid and not old:
        raise ValueError("凭证不存在")
    # 改日期跨期时，原期间与新期间都必须未结账
    assert_period_open(c, period, old["period"] if old else None)
    word = data.get("word") or "记"
    if not data.get("no"):
        if not settings.effective().get("voucher.auto_number", True):
            raise ValueError("已关闭凭证号自动编号，请填写凭证号")
        row = c.execute("SELECT COALESCE(MAX(no),0)+1 FROM vouchers WHERE period=? AND word=?",
                        (period, word)).fetchone()
        no = row[0]
    else:
        no = int(data["no"])
    es = data.get("entries", [])
    if len(es) < 2:
        raise ValueError("凭证至少需要两条分录")
    parsed = []
    for i, e in enumerate(es, 1):
        d, cr = to_cents(e.get("debit", 0)), to_cents(e.get("credit", 0))
        if d < 0 or cr < 0:
            raise ValueError("金额不能为负")
        if d and cr:
            raise ValueError("同一分录不能同时有借方和贷方金额")
        if not d and not cr:
            raise ValueError("第 %d 行金额为空" % i)
        code = str(e.get("account_code", "")).strip()
        a = c.execute("SELECT is_leaf FROM accounts WHERE code=?", (code,)).fetchone()
        if not a:
            raise ValueError("科目不存在: %s" % code)
        if not a["is_leaf"]:
            raise ValueError("科目 %s 已设置明细科目，请选用最末级明细科目记账" % code)
        cf = str(e.get("cashflow_item") or "").strip()
        if cf and not cashflow.valid(cf):
            raise ValueError("第 %d 行非法现金流项目: %s" % (i, cf))
        if cf and code[:4] not in CASH_CODES:
            raise ValueError("第 %d 行现金流项目只能标在现金科目分录上" % i)
        if cf and cf != cashflow.EXCLUDE:
            it = cashflow.BY_CODE[cf]
            if it["direction"] == "in" and cr and not it.get("net"):
                raise ValueError("第 %d 行现金流出不能标流入项目 %s（CF09 净额项除外）" % (i, cf))
            if it["direction"] == "out" and d:
                raise ValueError("第 %d 行现金流入不能标流出项目 %s" % (i, cf))
        parsed.append((i, e.get("summary", ""), code, d, cr, cf or None))
    td, tc = sum(x[3] for x in parsed), sum(x[4] for x in parsed)
    if settings.effective().get("policy.strict_balance", True) and td != tc:
        raise ValueError("借贷不平衡：借方 %s 元，贷方 %s 元" % (fmt(td), fmt(tc)))
    if vid:
        if old["status"] == "posted" and settings.effective().get("policy.posted_immutable", True):
            raise ValueError("已过账凭证不可修改，请先撤销过账")
        c.execute("UPDATE vouchers SET period=?,vdate=?,word=?,no=?,attachments=?,"
                  "maker=?,updated_at=? WHERE id=?",
                  (period, data["vdate"], word, no, int(data.get("attachments") or 0),
                   data.get("maker", ""), now(), vid))
        c.execute("DELETE FROM entries WHERE voucher_id=?", (vid,))
    else:
        cur = c.execute(
            "INSERT INTO vouchers(period,vdate,word,no,attachments,maker,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (period, data["vdate"], word, no, int(data.get("attachments") or 0),
             data.get("maker", ""), "draft", now(), now()))
        vid = cur.lastrowid
    c.executemany(
        "INSERT INTO entries(voucher_id,line_no,summary,account_code,debit,credit,"
        "cashflow_item,cashflow_source) VALUES(?,?,?,?,?,?,?,?)",
        [(vid,) + x + ("manual" if x[5] else None,) for x in parsed])
    c.commit()
    return vid


@app.route("/api/vouchers", methods=["GET", "POST"])
def api_vouchers():
    c = conn()
    if request.method == "POST":
        try:
            vid = save_voucher(c, request.get_json(force=True))
            d = voucher_dict(c, vid)
            c.close()
            return jsonify(ok=True, id=vid, data=d)
        except (ValueError, KeyError, sqlite3.IntegrityError) as e:
            c.close()
            return err(str(e))
    period = request.args.get("period", "")
    status = request.args.get("status", "")
    sql = "SELECT * FROM vouchers WHERE 1=1"
    args = []
    if request.args.get("from") or request.args.get("to"):
        e, rng = range_args()
        if e: c.close(); return e
        _, rp1, rp2 = rng
        sql += " AND period>=? AND period<=?"
        args.extend([rp1, rp2])
    elif period:
        sql += " AND period=?"
        args.append(period)
    if status:
        sql += " AND status=?"
        args.append(status)
    sql += " ORDER BY vdate DESC, id DESC LIMIT 500"
    out = []
    for r in c.execute(sql, args):
        d = dict(r)
        t = c.execute("SELECT COALESCE(SUM(debit),0),COALESCE(SUM(credit),0) "
                      "FROM entries WHERE voucher_id=?", (d["id"],)).fetchone()
        d["amount"] = t[0]
        d["amount_str"] = fmt(t[0])
        out.append(d)
    c.close()
    return jsonify(ok=True, data=out)


@app.route("/api/vouchers/<int:vid>", methods=["GET", "PUT", "DELETE"])
def api_voucher(vid):
    c = conn()
    if request.method == "GET":
        d = voucher_dict(c, vid)
        c.close()
        return jsonify(ok=True, data=d) if d else err("凭证不存在", 404)
    if request.method == "DELETE":
        row = c.execute("SELECT status,period FROM vouchers WHERE id=?", (vid,)).fetchone()
        if not row:
            c.close()
            return err("凭证不存在", 404)
        try:
            assert_period_open(c, row["period"])
        except ValueError as e:
            c.close()
            return err(str(e))
        if row["status"] == "posted" and settings.effective().get("policy.posted_immutable", True):
            c.close()
            return err("已过账凭证不可删除，请先撤销过账")
        c.execute("DELETE FROM entries WHERE voucher_id=?", (vid,))
        c.execute("DELETE FROM vouchers WHERE id=?", (vid,))
        c.commit()
        c.close()
        return jsonify(ok=True)
    try:
        save_voucher(c, request.get_json(force=True), vid)
        d = voucher_dict(c, vid)
        c.close()
        return jsonify(ok=True, data=d)
    except (ValueError, KeyError, sqlite3.IntegrityError) as e:
        c.close()
        return err(str(e))


@app.route("/api/vouchers/<int:vid>/status", methods=["POST"])
def api_voucher_status(vid):
    c = conn()
    data = request.get_json(force=True)
    target = data.get("status")
    row = c.execute("SELECT status,period FROM vouchers WHERE id=?", (vid,)).fetchone()
    if not row:
        c.close()
        return err("凭证不存在", 404)
    try:
        assert_period_open(c, row["period"])
    except ValueError as e:
        c.close()
        return err(str(e))
    cur = row["status"]
    allowed = {"draft": ["reviewed"] + ([] if settings.effective().get("voucher.require_review", True) else ["posted"]),
               "reviewed": ["draft", "posted"],
               "posted": ["reviewed"]}
    if target not in allowed.get(cur, []):
        c.close()
        return err("不允许的状态流转: %s -> %s" % (cur, target))
    reviewer = data.get("reviewer", "") if target != "draft" else ""
    c.execute("UPDATE vouchers SET status=?,reviewer=?,updated_at=? WHERE id=?",
              (target, reviewer, now(), vid))
    c.commit()
    d = voucher_dict(c, vid)
    c.close()
    return jsonify(ok=True, data=d)


# ---------------------------------------------------------------- 账簿
@app.route("/api/reports/trial-balance")
def api_trial_balance():
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    c = conn()
    levels = {r["code"]: r["level"] for r in account_rows(c)}
    out = []
    for a in c.execute("SELECT * FROM accounts ORDER BY code"):
        code = a["code"]
        opening = signed_balance(c, code, previous_period(p1))
        d, cr = period_dc(c, code, p1, p2)
        ending = signed_balance(c, code, p2)
        # 逐级展示；上级科目已含下级汇总，故合计只按一级科目取数，避免重复计入
        out.append(dict(code=code, name=a["name"], category=a["category"],
                        parent_code=a["parent_code"], is_leaf=a["is_leaf"],
                        level=levels.get(code, 1),
                        opening=opening, opening_str=fmt(opening),
                        debit=d, debit_str=fmt(d), credit=cr, credit_str=fmt(cr),
                        ending=ending, ending_str=fmt(ending)))
    c.close()
    top = [x for x in out if x["parent_code"] is None]
    tot = dict(opening=sum(x["opening"] for x in top),
               debit=sum(x["debit"] for x in top),
               credit=sum(x["credit"] for x in top),
               ending=sum(x["ending"] for x in top))
    return jsonify(ok=True, period=p2, from_period=p1, to_period=p2, data=out,
                   total={k: fmt(v) for k, v in tot.items()},
                   debit_eq_credit=(tot["debit"] == tot["credit"]))


@app.route("/api/reports/general-ledger")
def api_general_ledger():
    code = request.args.get("account", "1001").strip()
    e, rng = range_args()
    if e: return e
    _, p1, p2 = rng
    c = conn()
    a = c.execute("SELECT * FROM accounts WHERE code=?", (code,)).fetchone()
    if not a:
        c.close()
        return err("科目不存在", 404)
    codes = child_codes(c, code)
    ph = ",".join("?" * len(codes))
    fw = voucher_filter_sql()
    sql = ("SELECT DISTINCT v.period FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
           "WHERE e.account_code IN (%s) AND " + fw + " AND v.period>=? AND v.period<=? "
           "ORDER BY v.period") % ph
    periods = [r[0] for r in c.execute(sql, codes + [p1, p2])]
    opening = signed_balance(c, code, previous_period(p1))
    rows = []
    bal = opening
    for p in periods:
        d, cr = period_dc(c, code, p, p)
        bal += d - cr
        rows.append(dict(period=p, summary="本期合计", debit=d, credit=cr,
                         balance=bal, debit_str=fmt(d), credit_str=fmt(cr),
                         balance_str=fmt(bal), direction="借" if bal >= 0 else "贷"))
    c.close()
    return jsonify(ok=True, account=code, name=a["name"], opening=fmt(opening),
                   from_period=p1, to_period=p2, data=rows, ending=fmt(bal))


def previous_period(p):
    y, m = int(p[:4]), int(p[5:7])
    m -= 1
    if m == 0:
        y, m = y - 1, 12
    return "%04d-%02d" % (y, m)


@app.route("/api/reports/subsidiary")
def api_subsidiary():
    code = request.args.get("account", "1001").strip()
    e, rng = range_args()
    if e: return e
    _, p1, p2 = rng
    c = conn()
    a = c.execute("SELECT * FROM accounts WHERE code=?", (code,)).fetchone()
    if not a:
        c.close()
        return err("科目不存在", 404)
    bal_start = signed_balance(c, code, previous_period(p1))
    bal = bal_start
    codes = child_codes(c, code)
    ph = ",".join("?" * len(codes))
    fw = voucher_filter_sql()
    sql = ("SELECT v.vdate,v.period,v.word,v.no,e.summary,e.debit,e.credit,e.account_code "
           "FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
           "WHERE e.account_code IN (%s) AND " + fw + " AND v.period>=? AND v.period<=? "
           "ORDER BY v.vdate,v.id,e.line_no") % ph
    rows = c.execute(sql, codes + [p1, p2]).fetchall()
    out = []
    for r in rows:
        bal += r["debit"] - r["credit"]
        out.append(dict(vdate=r["vdate"], word=r["word"], no=r["no"],
                        summary=r["summary"], account_code=r["account_code"],
                        debit=fmt(r["debit"]), credit=fmt(r["credit"]),
                        balance=fmt(bal), direction="借" if bal >= 0 else "贷"))
    c.close()
    return jsonify(ok=True, account=code, name=a["name"], opening=fmt(bal_start),
                   from_period=p1, to_period=p2, data=out, ending=fmt(bal))


# ---------------------------------------------------------------- 报表
@app.route("/api/reports/balance-sheet")
def api_bs():
    e, rng = range_args()
    if e: return e
    _, p1, p2 = rng
    c = conn()
    d = balance_sheet(c, p2)
    d.update(from_period=p1, to_period=p2)
    c.close()
    return jsonify(ok=True, **d)


@app.route("/api/reports/income-statement")
def api_is():
    e, rng = range_args()
    if e: return e
    _, p1, p2 = rng
    c = conn()
    d = income_statement(c, p2, p1)
    d.update(from_period=p1, to_period=p2)
    c.close()
    return jsonify(ok=True, **d)


@app.route("/api/reports/cash-flow")
def api_cf():
    e, rng = range_args()
    if e: return e
    _, p1, p2 = rng
    c = conn()
    d = cash_flow(c, p2, p1)
    d.update(from_period=p1, to_period=p2)
    c.close()
    return jsonify(ok=True, **d)


# ---------------------------------------------------------------- 期末
def period_stats(c, p, p2=None):
    p2 = p2 or p
    r = c.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(CASE WHEN status='posted' THEN 1 ELSE 0 END),0) AS posted,"
        " COALESCE(SUM(CASE WHEN status!='posted' THEN 1 ELSE 0 END),0) AS pending "
        "FROM vouchers WHERE period>=? AND period<=?", (p, p2)).fetchone()
    return dict(vouchers=r["total"], posted=r["posted"], pending=r["pending"])


@app.route("/api/periods", methods=["GET", "POST"])
def api_periods():
    c = conn()
    if request.method == "POST":
        p = str(request.get_json(force=True).get("period") or "")
        if not re.fullmatch(r"\d{4}-\d{2}", p):
            c.close()
            return err("期间格式应为 YYYY-MM")
        c.execute("INSERT OR IGNORE INTO periods(period,closed) VALUES(?,0)", (p,))
        c.commit()
    rows = [dict(r) for r in c.execute("SELECT * FROM periods ORDER BY period")]
    for r in rows:
        r["implicit"] = False
    seen = {r["period"] for r in rows}
    # 已有凭证但尚未显式建期的期间也要列出，避免结账盲区
    if settings.effective().get("period.auto_create", True):
        for (p,) in c.execute("SELECT DISTINCT period FROM vouchers ORDER BY period"):
            if p not in seen:
                rows.append(dict(period=p, closed=0, implicit=True))
    rows.sort(key=lambda x: x["period"])
    for r in rows:
        r.update(period_stats(c, r["period"]))
        r["can_close"] = (r["closed"] == 0 and r["pending"] == 0)
    c.close()
    return jsonify(ok=True, data=rows)


@app.route("/api/periods/<period>/close", methods=["POST"])
def api_period_close(period):
    """期末结账：锁定期间，之后该期间一切凭证写入均被服务端拒绝。"""
    import agent as agent_api
    if not re.fullmatch(r"\d{4}-\d{2}", period):
        return err("期间格式应为 YYYY-MM")
    body = request.get_json(force=True) or {}
    actor = str(body.get("actor") or "管理员")
    reason = str(body.get("reason") or "")
    c = conn()
    c.execute("INSERT OR IGNORE INTO periods(period,closed) VALUES(?,0)", (period,))
    row = c.execute("SELECT closed FROM periods WHERE period=?", (period,)).fetchone()
    if row["closed"]:
        c.close()
        return err("期间 %s 已结账" % period, 409)
    cfg = settings.effective()
    s = period_stats(c, period)
    if cfg.get("period.strict_close", True) and s["pending"]:
        c.close()
        return err("期间 %s 还有 %d 张未过账凭证，请先审核过账或删除后再结账"
                   % (period, s["pending"]), 409)
    if cfg.get("cashflow.strict_annotation", False):
        um = cashflow.unclassified(c, period, cfg, only_period=True)
        if um:
            c.close()
            return err("期间 %s 有 %d 笔现金分录未标注现金流项目（已开启强制标注），"
                       "请到「现金流标注」处理后再结账" % (period, len(um)), 409)
    bal = c.execute(
        "SELECT COALESCE(SUM(e.debit),0),COALESCE(SUM(e.credit),0) FROM entries e "
        "JOIN vouchers v ON v.id=e.voucher_id WHERE v.period=? AND v.status='posted'",
        (period,)).fetchone()
    if cfg.get("period.strict_close", True) and bal[0] != bal[1]:
        c.close()
        return err("期间 %s 已过账凭证借贷不平衡（借 %s / 贷 %s），拒绝结账"
                   % (period, fmt(bal[0]), fmt(bal[1])), 409)
    c.execute("UPDATE periods SET closed=1 WHERE period=?", (period,))
    h = agent_api.audit(c, actor, "period_close", "period", period,
                        dict(period=period, reason=reason, vouchers=s["vouchers"],
                             posted=s["posted"], debit=fmt(bal[0]), credit=fmt(bal[1])))
    c.commit()
    d = dict(period=period, closed=1, implicit=False, can_close=False, **s)
    c.close()
    return jsonify(ok=True, data=d, audit_hash=h,
                   note="期间已锁定：该期间凭证不可增删改、不可撤销过账、不可修改期初余额")


@app.route("/api/periods/<period>/reopen", methods=["POST"])
def api_period_reopen(period):
    """反结账：必须填写理由并写入审计哈希链。"""
    import agent as agent_api
    if not re.fullmatch(r"\d{4}-\d{2}", period):
        return err("期间格式应为 YYYY-MM")
    body = request.get_json(force=True) or {}
    actor = str(body.get("actor") or "管理员")
    reason = str(body.get("reason") or "").strip()
    if not reason and settings.effective().get("period.reopen_require_reason", True):
        return err("反结账必须填写理由（审计要求）")
    c = conn()
    row = c.execute("SELECT closed FROM periods WHERE period=?", (period,)).fetchone()
    if not row or not row["closed"]:
        c.close()
        return err("期间 %s 未结账，无需反结账" % period, 409)
    c.execute("UPDATE periods SET closed=0 WHERE period=?", (period,))
    h = agent_api.audit(c, actor, "period_reopen", "period", period,
                        dict(period=period, reason=reason,
                             vouchers=period_stats(c, period)))
    c.commit()
    d = dict(period=period, closed=0, **period_stats(c, period))
    d["can_close"] = d["pending"] == 0
    c.close()
    return jsonify(ok=True, data=d, audit_hash=h,
                   note="期间已解锁，写入恢复；本次反结账已记入审计链")


@app.route("/api/carryover", methods=["POST"])
def api_carryover():
    """一键结转损益：生成一张结转凭证(草稿)，人工审核过账后生效。"""
    period = request.get_json(force=True).get("period")
    if not period:
        return err("缺少 period")
    c = conn()
    try:
        assert_period_open(c, period)
    except ValueError as e:
        c.close()
        return err(str(e))
    lines = []
    net = 0
    for code in PNL_CODES:
        d, cr = period_dc(c, code, period, period, exclude_carryover=True)
        s = cr - d  # 贷方净额；>0 收入，<0 费用
        if s == 0:
            continue
        net += s
        if s > 0:
            lines.append(dict(summary="结转损益", account_code=code, debit=fmt(s), credit="0"))
        else:
            lines.append(dict(summary="结转损益", account_code=code, debit="0", credit=fmt(-s)))
    if not lines:
        c.close()
        return err("本期无损益发生额")
    if net > 0:
        lines.append(dict(summary="结转损益", account_code="3103", debit="0", credit=fmt(net)))
    else:
        lines.append(dict(summary="结转损益", account_code="3103", debit=fmt(-net), credit="0"))
    data = dict(vdate=period + "-01", word="转", attachments=0,
                maker="系统", entries=lines)
    try:
        vid = save_voucher(c, data)
        c.execute("UPDATE vouchers SET is_carryover=1 WHERE id=?", (vid,))
        c.commit()
        d = voucher_dict(c, vid)
        c.close()
        return jsonify(ok=True, data=d)
    except (ValueError, sqlite3.IntegrityError) as e:
        c.close()
        return err(str(e))


@app.route("/api/status")
def api_status():
    c = conn()
    d = dict(vouchers=c.execute("SELECT COUNT(*) FROM vouchers").fetchone()[0],
             posted=c.execute("SELECT COUNT(*) FROM vouchers WHERE status='posted'").fetchone()[0],
             accounts=c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
             closed_periods=[r[0] for r in c.execute(
                 "SELECT period FROM periods WHERE closed=1 ORDER BY period")],
             current_book=books.resolve_book(),
             book=books.get_book(books.resolve_book()),
             book_count=len(books.list_books()))
    c.close()
    return jsonify(ok=True, data=d)



# ---------------------------------------------------------------- 工作台总览
@app.route("/api/dashboard")
def api_dashboard():
    """工作台首页只读聚合：复用 period_stats / cash_flow / 现有账套解析，不另立取数口径。"""
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    c = conn()
    cfg = settings.effective()
    bid = books.resolve_book()
    book = books.get_book(bid) or {}
    stats = period_stats(c, p1, p2)
    pending = c.execute(
        "SELECT COUNT(*) FROM proposals WHERE status='pending'").fetchone()[0]
    closed = [r[0] for r in c.execute(
        "SELECT period FROM periods WHERE closed=1 ORDER BY period")]
    cf = cash_flow(c, p2, p1)
    recent = [dict(r) for r in c.execute(
        "SELECT v.id, v.vdate, v.word, v.no, v.status, v.maker,"
        " COALESCE((SELECT SUM(e.debit) FROM entries e WHERE e.voucher_id=v.id),0) AS amount"
        " FROM vouchers v WHERE v.is_carryover=0 AND v.period>=? AND v.period<=? "
        "ORDER BY v.id DESC LIMIT 8", (p1, p2))]
    for r in recent:
        r["amount_str"] = fmt(r["amount"])
        r["voucher_no"] = "%s-%03d" % (r["word"], r["no"])
        r["status_label"] = {"draft": "草稿", "reviewed": "已审核",
                             "posted": "已过账"}.get(r["status"], r["status"])
    proposal_recent = [dict(r) for r in c.execute(
        "SELECT id, created_at, confidence, source_type, voucher_id"
        " FROM proposals WHERE status='pending' ORDER BY id DESC LIMIT 5")]
    c.close()
    return jsonify(ok=True, data=dict(
        period=p2, from_period=p1, to_period=p2,
        period_label=(p2 if p1 == p2 else "%s ~ %s" % (p1, p2)),
        book=dict(id=bid, name=book.get("name", bid)),
        pending_proposals=pending,
        vouchers=stats["vouchers"], posted=stats["posted"],
        unreviewed=stats["pending"],
        closed_periods=closed, closed_count=len(closed),
        coverage=cf["coverage"], complete=cf["complete"],
        unmarked_count=cf["unmarked_count"],
        unmarked_amount=cf["unmarked_amount"],
        unmarked_amount_str=cf["unmarked_amount_str"],
        cash_begin_str=cf["lines"][20]["current_str"],  # 区间期初（本期口径）
        cash_end_str=cf["cash_end_str"],
        strict_annotation=bool(cfg.get("cashflow.strict_annotation", False)),
        recent_vouchers=recent, recent_proposals=proposal_recent))


# ---------------------------------------------------------------- 导出
# 全部导出复用上方账务计算与报表引擎函数，不另立取数口径。
EXPORT_KINDS = {
    "accounts": "会计科目表",
    "openings": "期初余额表",
    "trial-balance": "科目余额表",
    "general-ledger": "总账",
    "subsidiary": "明细账",
    "balance-sheet": "资产负债表",
    "income-statement": "利润表",
    "cash-flow": "现金流量表",
    "cashflow-unclassified": "现金流未标注清单",
    "vouchers": "记账凭证清单",
    "voucher-forms": "记账凭证（传统格式）",
}

# 单类导出支持的输出形态；xlsx 为默认（兼容既有版式导出），json/csv 为机读通道
EXPORT_FORMATS = ("xlsx", "json", "csv")
# 机读通道覆盖的导出类型（voucher-forms 为传统凭证纯文本，无二维表结构）
MACHINE_KINDS = tuple(k for k in EXPORT_KINDS if k != "voucher-forms")


# ---------------------------------------------------------------- Excel 报表版式
def _col_name(n):
    s = ""
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


def _xml_escape(v):
    return (str(v).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


AMOUNT_WORDS = ("金额", "借方", "贷方", "余额", "本月", "本期", "本年", "累计")


def _amount_cols(header):
    return [any(w in str(h) for w in AMOUNT_WORDS) for h in header]


STYLES_XML = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0.00"/></numFmts>
<fonts count="4">
<font><sz val="11"/><name val="Calibri"/></font>
<font><b/><sz val="16"/><name val="SimHei"/></font>
<font><b/><sz val="11"/><name val="Calibri"/></font>
<font><sz val="10"/><color rgb="FF6B7482"/><name val="Calibri"/></font>
</fonts>
<fills count="3">
<fill><patternFill patternType="none"/></fill>
<fill><patternFill patternType="gray125"/></fill>
<fill><patternFill patternType="solid"><fgColor rgb="FFF2EC"/><bgColor indexed="64"/></patternFill></fill>
</fills>
<borders count="2">
<border><left/><right/><top/><bottom/><diagonal/></border>
<border><left style="thin"><color rgb="FFC9CED6"/></left><right style="thin"><color rgb="FFC9CED6"/></right><top style="thin"><color rgb="FFC9CED6"/></top><bottom style="thin"><color rgb="FFC9CED6"/></bottom><diagonal/></border>
</borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="8">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
<xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
<xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="left" vertical="center"/></xf>
<xf numFmtId="164" fontId="2" fillId="2" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="right" vertical="center"/></xf>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''


def xlsx_bytes(title, period_label, company, header, rows):
    """标准库手写 OOXML：标题 / 期间 / 表头 / 金额格式 / 对齐 / 边框 / 合计加粗。"""
    n = max(1, len(header))
    last = _col_name(n)
    amt = _amount_cols(header)

    def cell(ref, val, style):
        val = "" if val is None else str(val)
        if style in (5, 7) and re.fullmatch(r"-?\d+(\.\d{1,2})?", val):
            return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, style, val)
        return ('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                % (ref, style, _xml_escape(val)))

    def is_total(cells):
        return any(any(k in str(x) for k in
                       ("合计", "总计", "平衡校验", "勾稽校验", "标注完整率", "未标注现金分录"))
                   for x in cells[:2] if x not in (None, ""))

    def row_body(idx, cells, style_of):
        out = ['<row r="%d" ht="20" customHeight="1">' % idx]
        for j in range(n):
            v = cells[j] if j < len(cells) else ""
            out.append(cell("%s%d" % (_col_name(j + 1), idx), v, style_of(j)))
        out.append('</row>')
        return "".join(out)

    widths = []
    for j, h in enumerate(header):
        w = (30 if any(k in str(h) for k in
                       ("项目", "摘要", "会计科目", "科目名称", "名称路径", "建议依据", "建议项目"))
             else (16 if amt[j] else 14))
        widths.append('<col min="%d" max="%d" width="%d" customWidth="1"/>' % (j + 1, j + 1, w))

    sd = ['<row r="1" ht="30" customHeight="1">' +
          cell("A1", title, 1) + '</row>',
          '<row r="2" ht="22" customHeight="1">' +
          cell("A2", "编制单位：%s ｜ 会计期间：%s ｜ 金额单位：元 ｜ 《小企业会计准则》"
               % (company, period_label), 2) + '</row>',
          row_body(3, header, lambda j: 3)]
    for i, row in enumerate(rows, 4):
        cells = list(row)
        tot = is_total(cells)
        sd.append(row_body(i, cells, lambda j, t=tot: (7 if amt[j] else 6) if t
                           else (5 if amt[j] else 4)))

    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<dimension ref="A1:%s%d"/>' % (last, 3 + len(rows)) +
             '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
             '<sheetFormatPr defaultRowHeight="18"/>'
             '<cols>' + "".join(widths) + '</cols>'
             '<sheetData>' + "".join(sd) + '</sheetData>'
             '<mergeCells count="2"><mergeCell ref="A1:%s1"/><mergeCell ref="A2:%s2"/></mergeCells>'
             % (last, last) +
             '<pageMargins left="0.4" right="0.4" top="0.6" bottom="0.6" header="0.2" footer="0.2"/>'
             '<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
             '</worksheet>')

    parts = {
        "[Content_Types].xml": '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>''',
        "_rels/.rels": '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>''',
        "xl/workbook.xml": '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets><sheet name="报表" sheetId="1" r:id="rId1"/></sheets>
</workbook>''',
        "xl/_rels/workbook.xml.rels": '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>''',
        "xl/styles.xml": STYLES_XML,
        "xl/worksheets/sheet1.xml": sheet,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in parts.items():
            z.writestr(name, body.encode("utf-8"))
    return buf.getvalue()


def _export_filename(kind, p1, p2, ext):
    span = p2 if p1 == p2 else "%s_%s" % (p1, p2)
    return "%s_%s.%s" % (EXPORT_KINDS.get(kind, kind), span, ext)


def _xlsx_download(filename, header, rows, title, p1, p2):
    bid = books.resolve_book()
    bk = books.get_book(bid) or {}
    company = bk.get("company") or bk.get("name") or bid
    label = p2 if p1 == p2 else "%s ~ %s" % (p1, p2)
    return Response(xlsx_bytes(title, label, company, header, rows),
                    content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" +
                             urlquote(filename)})


def _sec4_cn(k):
    D, P = "零壹贰叁肆伍陆柒捌玖", ["", "拾", "佰", "仟"]
    out, zero = "", False
    for i, d in enumerate([k // 1000 % 10, k // 100 % 10, k // 10 % 10, k % 10]):
        if d == 0:
            if out: zero = True
        else:
            if zero: out += "零"; zero = False
            out += D[d] + P[3 - i]
    return out


def rmb_upper(cents):
    """分 -> 人民币大写（合计行法定要素）。"""
    D = "零壹贰叁肆伍陆柒捌玖"
    cents = int(cents or 0)
    if cents <= 0: return "零元整"
    yuan, rem = divmod(cents, 100)
    jiao, fen = divmod(rem, 10)
    yi, wan, ge = yuan // 100000000, (yuan // 10000) % 10000, yuan % 10000
    out = ""
    if yi: out += _sec4_cn(yi) + "亿"
    if wan:
        if yi and wan < 1000: out += "零"
        out += _sec4_cn(wan) + "万"
    elif yi and ge: out += "零"
    if ge:
        if (yi or wan) and ge < 1000: out += "零"
        out += _sec4_cn(ge)
    if yuan == 0: out = "零"
    out += "元"
    if jiao == 0 and fen == 0:
        out += "整"
    else:
        out += D[jiao] + "角" if jiao else "零"
        if fen: out += D[fen] + "分"
    return out


DIGIT_POS = "亿千百十万千百十元角分"  # 11 位数位格位名


def _digit_cells(cents):
    return "|" + "|".join(str(max(0, int(cents))).rjust(11, "0")[-11:]) + "|"


def voucher_forms_text(c, period, p1, p2, scope=None, show_digits=False):
    """传统记账凭证式文本：每张凭证一个区块，含人民币大写合计与签字栏。
    show_digits 由 voucher.digit_cells 配置控制，决定是否列 11 位金额数位格；
    依据《会计基础工作规范》财会字〔1996〕19号第五十一条。"""
    def wid(x): return sum(2 if ord(ch) > 127 else 1 for ch in str(x))
    def pad(x, w):
        x = str(x); return x + " " * max(0, w - wid(x))
    def amt(cents):
        """分录金额：0 留空；开启数位格时按 11 位格列示，否则按两位小数。"""
        if not cents: return ""
        return _digit_cells(cents) if show_digits else fmt(cents)
    def total_amt(cents):
        """合计金额：始终列示。"""
        return _digit_cells(cents) if show_digits else fmt(cents)
    out = ["小企业账务系统 记账凭证（传统格式）",
           "编制期间：%s　金额单位：元　依据：《会计基础工作规范》财会字〔1996〕19号第五十一条" % period, ""]
    vsql, args = "SELECT * FROM vouchers", []
    if scope != "all":
        vsql += " WHERE period=?"; args.append(period)
    vsql += " ORDER BY vdate,no"
    line = "-" * 96
    for v in c.execute(vsql, args):
        es = c.execute("SELECT * FROM entries WHERE voucher_id=? ORDER BY line_no",
                       (v["id"],)).fetchall()
        td = sum(e["debit"] for e in es); tc = sum(e["credit"] for e in es)
        y, m, d = (v["vdate"] or "").split("-") if "-" in (v["vdate"] or "") else ("", "", "")
        out += [line, "记 账 凭 证".center(60),
                pad("%s 年 %s 月 %s 日" % (y, m, d), 48) + "%s字第 %03d 号" % (v["word"], v["no"]),
                pad("附单据 %d 张" % (v["attachments"] or 0), 48) + "制单：%s" % (v["maker"] or ""),
                pad("摘要", 20) + pad("会计科目", 30) + pad("借方金额", 24) + pad("贷方金额", 24)]
        if show_digits:
            out.append(pad("", 20) + pad("", 30) + pad(DIGIT_POS, 24) + pad(DIGIT_POS, 24))
        for e in es:
            nm = c.execute("SELECT name FROM accounts WHERE code=?", (e["account_code"],)).fetchone()
            acc = "%s %s" % (e["account_code"], nm["name"] if nm else "")
            out.append(pad(e["summary"] or "", 20) + pad(acc, 30) +
                       pad(amt(e["debit"]), 24) + pad(amt(e["credit"]), 24))
        out += [line,
                "合计　人民币（大写）%s" % rmb_upper(td),
                "　　　借方合计 %s　贷方合计 %s　借贷%s" %
                (total_amt(td), total_amt(tc), "平衡" if td == tc else "不平衡"),
                pad("会计主管：", 20) + pad("记账：", 20) + pad("审核：", 20) +
                pad("出纳：", 20) + "制单：%s" % (v["maker"] or ""), ""]
    if len(out) <= 3:
        out.append("本期无凭证。")
    return "\n".join(out) + "\n"


def _ledger_export(c, p1, p2, account=None, subsidiary=False):
    """三栏式总账 / 明细账：期初余额 + 逐笔(明细)或逐期(总账) + 本期合计 + 本年累计。"""
    accounts = [dict(r) for r in c.execute("SELECT * FROM accounts ORDER BY code")]
    names = {a["code"]: a["name"] for a in accounts}
    if account:
        if account not in names:
            raise ValueError("科目不存在: %s" % account)
        accounts = [a for a in accounts if a["code"] == account]
    rows = []
    cum_from = year_of(p1) + "-01"
    fw = voucher_filter_sql()
    def direction(bal): return "借" if bal > 0 else ("贷" if bal < 0 else "平")
    for a in accounts:
        code, name = a["code"], a["name"]
        codes = child_codes(c, code)
        ph = ",".join("?" * len(codes))
        op = signed_balance(c, code, previous_period(p1))
        td, tc = period_dc(c, code, p1, p2)
        cd, cc = period_dc(c, code, cum_from, p2)
        end = signed_balance(c, code, p2)
        def put(y, m, day, vno, summary, d, cr, bal):
            base = [code, name, y, m]
            if subsidiary: base += [day, vno]
            base += [summary, fmt(d), fmt(cr), direction(bal), fmt(abs(bal))]
            rows.append(base)
        put(p1[:4], p1[5:7], "", "", "期初余额", 0, 0, op)
        bal = op
        if subsidiary:
            es = c.execute(
                ("SELECT v.vdate,v.word,v.no,e.summary,e.debit,e.credit FROM entries e "
                 "JOIN vouchers v ON v.id=e.voucher_id WHERE e.account_code IN (%s) "
                 "AND " + fw + " AND v.period>=? AND v.period<=? "
                 "ORDER BY v.vdate,v.id,e.line_no") % ph, codes + [p1, p2]).fetchall()
            for r in es:
                bal += r["debit"] - r["credit"]
                put(r["vdate"][:4], r["vdate"][5:7], r["vdate"][8:10],
                    "%s-%03d" % (r["word"], r["no"]), r["summary"],
                    r["debit"], r["credit"], bal)
            put(p1[:4], p1[5:7], "", "", "本期合计", td, tc, op + td - tc)
        else:
            periods = [r[0] for r in c.execute(
                ("SELECT DISTINCT v.period FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
                 "WHERE e.account_code IN (%s) AND " + fw + " AND v.period>=? "
                 "AND v.period<=? ORDER BY v.period") % ph, codes + [p1, p2])]
            for p in periods:
                d, cr = period_dc(c, code, p, p)
                bal += d - cr
                put(p[:4], p[5:7], "", "", p + " 本期合计", d, cr, bal)
            put(p1[:4], p1[5:7], "", "", "本期合计", td, tc, op + td - tc)
        put(p1[:4], p1[5:7], "", "", "本年累计", cd, cc, end)
    hdr = (["科目编码", "科目名称", "年", "月", "日", "凭证字号", "摘要", "借方", "贷方", "借或贷", "余额"]
           if subsidiary else
           ["科目编码", "科目名称", "年", "月", "摘要", "借方", "贷方", "借或贷", "余额"])
    return hdr, rows


def export_data(kind, period, p1, p2, account=None, scope=None):
    """返回 (文件名, 表头, 数据行)，按所选区间取数；表头为传统账簿/报表栏位与法定行次。"""
    if kind not in EXPORT_KINDS:
        raise ValueError("未知导出类型: %s" % kind)
    if kind == "voucher-forms":
        return _export_filename(kind, p1, p2, "xlsx"), ["说明"], \
               [["传统凭证式文本请访问 /api/export/voucher-forms 或 ZIP 内 .txt 文件"]]
    c = conn()
    try:
        if kind == "accounts":
            hdr = ["科目编码", "科目名称", "类别", "余额方向", "是否末级", "上级编码",
                   "层级", "报表归属", "现金流角色", "名称路径", "备注"]
            rows = [[r["code"], r["name"], r["category"], r["normal_balance"],
                     "是" if r["is_leaf"] else "否", r["parent_code"] or "", r["level"],
                     r["statement"], r["cash_flow_role"] or "", r["path"], r["note"] or ""]
                    for r in account_rows(c)]
        elif kind == "openings":
            hdr = ["科目编码", "科目名称", "余额方向", "期初借方", "期初贷方"]
            rows = [[a["code"], a["name"], a["normal_balance"], fmt(a["od"]), fmt(a["oc"])]
                    for a in c.execute(
                        "SELECT a.*,COALESCE(o.debit,0) AS od,COALESCE(o.credit,0) AS oc "
                        "FROM accounts a LEFT JOIN openings o ON o.account_code=a.code ORDER BY a.code")]
        elif kind == "trial-balance":
            hdr = ["科目编码", "科目名称", "期初借方", "期初贷方", "本期借方",
                   "本期贷方", "期末借方", "期末贷方"]
            rows = []
            for a in c.execute("SELECT * FROM accounts ORDER BY code"):
                code = a["code"]
                op = signed_balance(c, code, previous_period(p1))
                d, cr = period_dc(c, code, p1, p2)
                en = signed_balance(c, code, p2)
                rows.append([code, a["name"], fmt(max(op, 0)), fmt(max(-op, 0)),
                             fmt(d), fmt(cr), fmt(max(en, 0)), fmt(max(-en, 0))])
            tot = [0] * 6
            for a in c.execute("SELECT * FROM accounts WHERE parent_code IS NULL"):
                code = a["code"]
                op = signed_balance(c, code, previous_period(p1))
                d, cr = period_dc(c, code, p1, p2)
                en = signed_balance(c, code, p2)
                tot[0] += max(op, 0); tot[1] += max(-op, 0)
                tot[2] += d; tot[3] += cr
                tot[4] += max(en, 0); tot[5] += max(-en, 0)
            rows.append(["合计（仅一级科目，上级已含明细汇总）", ""] + [fmt(x) for x in tot])
        elif kind in ("general-ledger", "subsidiary"):
            hdr, rows = _ledger_export(c, p1, p2, account, subsidiary=(kind == "subsidiary"))
        elif kind == "balance-sheet":
            d = balance_sheet(c, p2)
            prev = balance_sheet(c, "%04d-12" % (int(year_of(p2)) - 1))
            hdr = ["行次", "资产", "期末余额", "年初余额", "行次",
                   "负债和所有者权益", "期末余额", "年初余额"]
            n = max(len(d["assets"]), len(d["liabilities"]))
            rows = []
            for i in range(n):
                x = d["assets"][i] if i < len(d["assets"]) else None
                y = d["liabilities"][i] if i < len(d["liabilities"]) else None
                px = prev["assets"][i] if i < len(prev["assets"]) else None
                py = prev["liabilities"][i] if i < len(prev["liabilities"]) else None
                rows.append([str(i + 1) if x else "", x["name"] if x else "",
                             x["value_str"] if x else "", px["value_str"] if px else "",
                             str(i + 1) if y else "", y["name"] if y else "",
                             y["value_str"] if y else "", py["value_str"] if py else ""])
            rows.append(["", "资产合计", d["total_assets"], prev["total_assets"],
                         "", "负债和所有者权益总计", d["total_liab_equity"],
                         prev["total_liab_equity"]])
            rows.append(["平衡校验", "平衡" if d["balanced"] else "不平衡，差额 " + d["diff"]] +
                        [""] * (len(hdr) - 2))
        elif kind == "income-statement":
            d = income_statement(c, p2, p1)
            hdr = ["行次", "项目", "本期金额", "本年累计金额"]
            rows = [[str(i + 1), x["name"], x["current_str"], x["ytd_str"]]
                    for i, x in enumerate(d["items"])]
        elif kind == "cash-flow":
            d = cash_flow(c, p2, p1)
            dual = d["columns"] == "dual"
            colname = "本期金额" if d["single_column"] == "current" else "本年累计金额"
            hdr = ["行次", "项目"] + (["本期金额", "本年累计金额"] if dual else [colname])
            f = "current" if (dual or d["single_column"] == "current") else "ytd"
            rows = []
            for x in d["lines"]:
                if d["hide_zero_lines"] and x["kind"] == "item" and not x["current"] and not x["ytd"]:
                    continue
                v = [x["current_str"], x["ytd_str"]] if dual else [x[f + "_str"]]
                rows.append([x["line"], x["name"]] + v)
            tail = lambda label, value: [label, value] + [""] * (len(hdr) - 2)
            rows.append(tail("勾稽校验", "全部通过" if all(d["reconciliation"].values()) else "存在差异"))
            rows.append(tail("标注完整率", "%.2f%%" % (d["coverage"] * 100)))
            rows.append(tail("未标注现金分录", "%d 笔 / 差额 %s" % (d["unmarked_count"], d["unmarked_amount_str"])))
        elif kind == "cashflow-unclassified":
            d = cashflow.unclassified(c, p2, settings.effective(), from_period=p1)
            hdr = ["期间", "日期", "凭证字号", "现金科目", "方向", "金额", "建议项目", "建议依据"]
            rows = [[x["period"], x["vdate"], x["voucher_no"], x["account_code"],
                     "流入" if x["direction"] == "in" else "流出", x["amount_str"],
                     x.get("suggest_name", ""), x.get("suggest_reason", "")] for x in d]
        else:  # vouchers
            hdr = ["日期", "凭证字号", "摘要", "会计科目", "借方金额", "贷方金额",
                   "附单据张数", "制单", "审核", "记账标记", "状态"]
            rows = []
            vsql, vargs = "SELECT * FROM vouchers", []
            if scope != "all":
                vsql += " WHERE period>=? AND period<=?"; vargs.extend([p1, p2])
            vsql += " ORDER BY vdate,no"
            for v in c.execute(vsql, vargs):
                es = c.execute("SELECT * FROM entries WHERE voucher_id=? ORDER BY line_no",
                               (v["id"],)).fetchall()
                for e in es:
                    nm = c.execute("SELECT name FROM accounts WHERE code=?",
                                   (e["account_code"],)).fetchone()
                    rows.append([v["vdate"], "%s-%03d" % (v["word"], v["no"]),
                                 e["summary"], e["account_code"] + " " + (nm["name"] if nm else ""),
                                 fmt(e["debit"]), fmt(e["credit"]), v["attachments"],
                                 v["maker"], v["reviewer"],
                                 "已记账" if v["status"] == "posted" else "", v["status"]])
        return _export_filename(kind, p1, p2, "xlsx"), hdr, rows
    finally:
        c.close()


# ---------------------------------------------------------------- 机读导出通道
def _csv_bytes(header, rows):
    """UTF-8 BOM CSV，二维表与 xlsx 表头/数据行完全一致；csv.writer 负责转义逗号/引号/换行。"""
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def machine_payload(kind, period, p1, p2, account=None, scope=None):
    """机读导出的统一数据体：与 xlsx 版式共享 export_data() 的同一取数，仅换包装。

    columns/rows 保持与 xlsx、CSV 完全一致（二维数组，无歧义）；
    资产负债表表头存在重复列名（行次/期末余额/年初余额 各两次），
    故另给 keyed_columns（重名加 _2 后缀）与 rows_keyed 对象数组便于按名取值。
    """
    if kind not in EXPORT_KINDS:
        raise ValueError("未知导出类型: %s" % kind)
    if kind == "voucher-forms":
        raise ValueError("voucher-forms 为传统凭证纯文本，无二维表结构；请用默认 txt 或 /api/export/all")
    _, hdr, rows = export_data(kind, period, p1, p2, account, scope)
    seen, keys = {}, []
    for h in hdr:
        n = seen.get(h, 0) + 1
        seen[h] = n
        keys.append(h if n == 1 else "%s_%d" % (h, n))
    return dict(
        ok=True, kind=kind, kind_name=EXPORT_KINDS[kind],
        range=dict(from_period=p1, to_period=p2, period=period),
        account=account, scope=scope,
        columns=hdr, keyed_columns=keys,
        column_count=len(hdr), row_count=len(rows),
        rows=rows, rows_keyed=[dict(zip(keys, r)) for r in rows],
        meta=dict(
            amount_unit="元",
            amount_format="两位小数字符串；系统内部以「分」整数存储与计算",
            posted_only=True,
            parent_rollup="上级科目金额已含下级明细汇总；科目余额表合计仅按一级科目求和",
            range_policy="按 [from_period, to_period] 区间取数与汇总；资产负债表为时点表按 to_period 月末；"
                         "利润表/现金流量表本年累计金额为法定年初至 to_period",
            legal_form=kind in report_form.LEGAL_KINDS,
            source="export_data()（与 /api/export/<kind> 的 xlsx 版式共用同一取数）"))


def _json_response(payload):
    return Response(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    content_type="application/json; charset=utf-8")


def _trial_balance_legal(c, p1, p2):
    """科目余额表法定版式取数：10 列 = 编码/名称 + 4 组借贷（期初/本期/本年累计/期末）。"""
    ystart = "%04d-01" % int(p2[:4])
    rows = []

    def vals(code):
        op = signed_balance(c, code, previous_period(p1))
        d, cr = period_dc(c, code, p1, p2)
        yd, ycr = period_dc(c, code, ystart, p2)
        en = signed_balance(c, code, p2)
        return [max(op, 0), max(-op, 0), d, cr, yd, ycr, max(en, 0), max(-en, 0)]

    for a in c.execute("SELECT * FROM accounts ORDER BY code"):
        pre = "  " if a["parent_code"] else ""
        rows.append([pre + a["code"], pre + a["name"]] + [fmt(x) for x in vals(a["code"])])
    tot = [0] * 8
    for a in c.execute("SELECT * FROM accounts WHERE parent_code IS NULL"):
        for i, x in enumerate(vals(a["code"])):
            tot[i] += x
    return rows, [fmt(x) for x in tot]


def _legal_xlsx(kind, p1, p2):
    """四张法定报表按真实模板版式渲染；数据仍全部复用现有报表引擎。"""
    c = conn()
    try:
        bid = books.resolve_book()
        bk = books.get_book(bid) or {}
        company = bk.get("company") or bk.get("name") or bid
        if kind == "balance-sheet":
            cur = balance_sheet(c, p2)
            prev = balance_sheet(c, "%04d-12" % (int(year_of(p2)) - 1))
            lay = report_form.layout_balance_sheet(p1, p2, company, cur, prev)
        elif kind == "income-statement":
            lay = report_form.layout_income_statement(p1, p2, company,
                                                      income_statement(c, p2, p1)["items"])
        elif kind == "cash-flow":
            lay = report_form.layout_cash_flow(p1, p2, company, cash_flow(c, p2, p1)["lines"])
        else:
            rows, tot = _trial_balance_legal(c, p1, p2)
            lay = report_form.layout_trial_balance(p1, p2, company, rows, tot)
        return report_form.xlsx_bytes(lay)
    finally:
        c.close()


@app.route("/api/export/<kind>")
def api_export(kind):
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    out = (request.args.get("format") or "xlsx").lower()
    if out not in EXPORT_FORMATS:
        return err("format 仅支持 xlsx(默认)/json/csv：%r" % out, 400)
    scope = (request.args.get("scope") or
             settings.effective().get("export.default_scope", "period"))
    account = request.args.get("account") or None
    disp = lambda fn: {"Content-Disposition": "attachment; filename*=UTF-8''" + urlquote(fn)}

    # 传统凭证纯文本：无二维表结构，json 给文本包装，csv 明确拒绝
    if kind == "voucher-forms":
        if out == "csv":
            return err("voucher-forms 为传统凭证纯文本，无二维表结构；"
                       "仅支持默认 txt、format=xlsx 或 format=json 文本包装", 400)
        cc = conn()
        try:
            txt = voucher_forms_text(cc, p2, p1, p2, scope,
                                    show_digits=bool(settings.effective().get("voucher.digit_cells", False)))
        finally:
            cc.close()
        if out == "json":
            return _json_response(dict(
                ok=True, kind=kind, kind_name=EXPORT_KINDS[kind], format="json",
                range=dict(from_period=p1, to_period=p2, period=period), scope=scope,
                columns=["text"], text=txt,
                meta=dict(format_note="传统凭证式文本全文；按财会字〔1996〕19号第五十一条要素逐张列示",
                          digit_cells=bool(settings.effective().get("voucher.digit_cells", False)),
                          source="voucher_forms_text()（与 ZIP 内 .txt 完全一致）")))
        return Response(("\ufeff" + txt).encode("utf-8"),
                        content_type="text/plain; charset=utf-8",
                        headers=disp(_export_filename(kind, p1, p2, "txt")))

    # 机读通道：与 xlsx 版式共用 export_data() 的同一取数，仅换包装
    if out in ("json", "csv"):
        try:
            payload = machine_payload(kind, period, p1, p2, account, scope)
        except ValueError as ex:
            return err(str(ex), 404)
        if out == "json":
            return _json_response(dict(payload, format="json"))
        return Response(_csv_bytes(payload["columns"], payload["rows"]),
                        content_type="text/csv; charset=utf-8",
                        headers=disp(_export_filename(kind, p1, p2, "csv")))

    # 默认 xlsx 版式通道（零回归）
    if kind in report_form.LEGAL_KINDS:
        if kind not in EXPORT_KINDS:
            return err("未知导出类型: %s" % kind, 404)
        return Response(_legal_xlsx(kind, p1, p2),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers=disp(_export_filename(kind, p1, p2, "xlsx")))
    try:
        name, hdr, rows = export_data(kind, p2, p1, p2, account, scope)
    except ValueError as ex:
        return err(str(ex), 404)
    return _xlsx_download(name, hdr, rows, EXPORT_KINDS[kind], p1, p2)


@app.route("/api/export/all")
def api_export_all():
    e, rng = range_args()
    if e: return e
    period, p1, p2 = rng
    include = (request.args.get("include_machine") or "").lower()
    if include and include not in ("json", "csv", "both"):
        return err("include_machine 仅支持 json/csv/both（缺省不附带机读文件）：%r" % include, 400)
    scope = (request.args.get("scope") or
             settings.effective().get("export.default_scope", "period"))
    cc = conn()
    closed = [r[0] for r in cc.execute(
        "SELECT period FROM periods WHERE closed=1 ORDER BY period")]
    cfd = cash_flow(cc, p2, p1)
    cc.close()
    bid = books.resolve_book()
    bk = books.get_book(bid) or {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for kind in EXPORT_KINDS:
            if kind == "voucher-forms":
                continue
            name = _export_filename(kind, p1, p2, "xlsx")
            if kind in report_form.LEGAL_KINDS:
                z.writestr(name, _legal_xlsx(kind, p1, p2))
            else:
                _, hdr, rows = export_data(kind, p2, p1, p2)
                z.writestr(name, _xlsx_download(name, hdr, rows, EXPORT_KINDS[kind], p1, p2).get_data())
        if include:
            for kind in MACHINE_KINDS:
                p = machine_payload(kind, period, p1, p2, scope=scope)
                if include in ("json", "both"):
                    z.writestr("机读/" + _export_filename(kind, p1, p2, "json"),
                               json.dumps(dict(p, format="json"), ensure_ascii=False).encode("utf-8"))
                if include in ("csv", "both"):
                    z.writestr("机读/" + _export_filename(kind, p1, p2, "csv"),
                               _csv_bytes(p["columns"], p["rows"]))
        ccf = conn()
        try:
            z.writestr(_export_filename("voucher-forms", p1, p2, "txt"),
                       ("\ufeff" + voucher_forms_text(
                           ccf, p2, p1, p2,
                           show_digits=bool(settings.effective().get("voucher.digit_cells", False)))).encode("utf-8"))
        finally:
            ccf.close()
        note = (
            "小企业账务系统 账簿与报表导出\n"
            "账套：%s（标识 %s）｜企业：%s｜纳税识别号：%s\n"
            "导出区间：%s ~ %s（报表与账簿均按此区间取数、汇总）\n"
            "口径：《小企业会计准则》财会〔2011〕17号，金额单位：元\n"
            "表式依据：资产负债表 / 利润表 / 现金流量表 / 科目余额表按会小企01 / 02 / 03表及科目余额表"
            "法定表式复刻（标题、表号、编制单位、所属期、单位：元、行次列、法定行次、黑色细全网格、"
            "金额两位小数且零值显示空白、负数红色）；资产负债表左右双分栏，科目余额表为双层借贷表头。"
            "总账、明细账按三栏式账簿栏位（借 / 贷 / 借或贷 / 余额），含期初余额、本期合计、本年累计行。\n"
            "「记账凭证（传统格式）.txt」按《会计基础工作规范》财会字〔1996〕19号第五十一条要素逐张列示："
            "日期、凭证字号、摘要、会计科目、金额栏（按「凭证金额显示数位格」设置决定是否列 11 位数位格）、"
            "人民币大写合计、附单据张数、签字栏。\n"
            "已结账期间：%s（结账期间禁止凭证写入）\n"
            "账簿与报表只统计已过账凭证；上级科目金额已包含其下级明细汇总，"
            "科目余额表合计仅按一级科目取数以避免重复计入。\n"
            "现金流量表按会小企03表 22 行法定表式逐笔标注归集，未标注部分不进表。\n"
            "现金流标注：完整率 %s%% / 未标注 %d 笔 / 勾稽 %s\n"
            "凭证清单按导出期间筛选、逐分排列出，含草稿凭证（含状态列可自行筛选）。\n"
            "报表为 Excel 工作簿（.xlsx），含标题、编制单位与期间、表头、金额两位小数格式、"
            "边框与对齐；四张法定报表全表不加粗以贴合实际报税表式，其余账簿合计行加粗；"
            "可直接用 Excel/WPS 打开与打印。\n"
            "机读通道：单类导出用 /api/export/<kind>?format=json（原生 UTF-8 JSON，含 columns/rows/"
            "rows_keyed/range/meta，区间与口径可自检）或 ?format=csv（UTF-8 BOM 二维表），"
            "与 xlsx 共用 export_data() 同一取数；ZIP 缺省不附带机读文件，"
            "加 ?include_machine=json|csv|both 可在「机读/」目录附带 10 类机读文件。\n"
        ) % (bk.get("name", bid), bid, bk.get("company") or "未填写",
             bk.get("tax_no") or "未填写", p1, p2,
             "、".join(closed) if closed else "无",
             round(cfd["coverage"] * 100, 2), cfd["unmarked_count"],
             "通过" if all(cfd["reconciliation"].values()) else "存在差异")
        if settings.effective().get("export.zip_readme", True):
            z.writestr("说明.txt", note.encode("utf-8"))
    name = "账簿报表_" + bid + "_" + (p2 if p1 == p2 else p1 + "_" + p2) + ".zip"
    return Response(buf.getvalue(), content_type="application/zip", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + urlquote(name)})


# 先建立账套注册表（含旧单账套迁移），再加载依赖当前账套解析的 Agent 层
_start_books = books.bootstrap()

# 双通道鉴权：全局 before_request 拦截，Agent 用 API Token 非交互接入，端点契约不变
auth.install(app)

# Agent 接入层：独立 Blueprint，不改动上方账务计算与报表取数
import agent
app.register_blueprint(agent.bp)
app.register_blueprint(books.bp)
app.register_blueprint(settings.bp)
books.set_initializer(init_book)
for _b in _start_books:
    init_book(_b["id"])

if __name__ == "__main__":
    from cheroot.wsgi import Server as WSGIServer
    from cheroot.ssl import builtin
    host = os.environ.get("LEDGER_HOST", "0.0.0.0")
    port = int(os.environ.get("LEDGER_PORT", "8080"))
    server = WSGIServer((host, port), app, numthreads=4)
    print("ledger listening on %s:%d" % (host, port), flush=True)
    try:
        server.start()
    except KeyboardInterrupt:
        server.stop()
