#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""《小企业会计准则》会小企 03 表：16 个明细现金流项目 + 22 行法定表式。

依据：财会〔2011〕17号附录《小企业会计准则——会计科目、主要账务处理和财务报表》
现金流量表编制说明及勾稽关系：
  7=1+2-3-4-5-6; 13=8+9+10-11-12; 19=14+15-16-17-18;
  20=7+13+19; 22=20+21。
取数原则：分析填列 —— 逐笔现金分录按人工/Agent 标注的项目归集，
          不从科目余额倒推；未标注部分绝不静默进表。
"""
import json

_APP = None  # 由 app.py 注入主模块，避免以 __main__ 启动时重复加载


def bind(mod):
    global _APP
    _APP = mod


EXCLUDE = "X"  # 现金内部划转，不列报

ITEMS = [
    dict(code="CF01", line=1, name="销售产成品、商品、提供劳务收到的现金",
         category="operate", direction="in", basis="1001 1002 5001"),
    dict(code="CF02", line=2, name="收到其他与经营活动有关的现金",
         category="operate", direction="in", basis="1001 1002"),
    dict(code="CF03", line=3, name="购买原材料、商品、接受劳务支付的现金",
         category="operate", direction="out", basis="1001 1002 1012 1403 1405"),
    dict(code="CF04", line=4, name="支付的职工薪酬",
         category="operate", direction="out", basis="1001 1002 2211"),
    dict(code="CF05", line=5, name="支付的税费",
         category="operate", direction="out", basis="1001 1002 2221"),
    dict(code="CF06", line=6, name="支付其他与经营活动有关的现金",
         category="operate", direction="out", basis="1001 1002"),
    dict(code="CF07", line=8, name="收回短期投资、长期债券投资和长期股权投资收到的现金",
         category="invest", direction="in", basis="1101 1501 1511"),
    dict(code="CF08", line=9, name="取得投资收益收到的现金",
         category="invest", direction="in", basis="5111"),
    dict(code="CF09", line=10, name="处置固定资产、无形资产和其他非流动资产收回的现金净额",
         category="invest", direction="in", basis="1606 1701 1621", net=True),
    dict(code="CF10", line=11, name="短期投资、长期债券投资和长期股权投资支付的现金",
         category="invest", direction="out", basis="1101 1501 1511"),
    dict(code="CF11", line=12, name="购建固定资产、无形资产和其他非流动资产支付的现金",
         category="invest", direction="out", basis="1601 1604 1701 4301 1621"),
    dict(code="CF12", line=14, name="取得借款收到的现金",
         category="finance", direction="in", basis="2001 2501"),
    dict(code="CF13", line=15, name="吸收投资者投资收到的现金",
         category="finance", direction="in", basis="3001 3002"),
    dict(code="CF14", line=16, name="偿还借款本金支付的现金",
         category="finance", direction="out", basis="2001 2501"),
    dict(code="CF15", line=17, name="偿还借款利息支付的现金",
         category="finance", direction="out", basis="2231"),
    dict(code="CF16", line=18, name="分配利润支付的现金",
         category="finance", direction="out", basis="2232"),
]
BY_CODE = {x["code"]: x for x in ITEMS}
BY_LINE = {x["line"]: x for x in ITEMS}
CAT_LABELS = (("operate", "经营活动"), ("invest", "投资活动"), ("finance", "筹资活动"))
CALC_LINES = {
    7: ("经营活动产生的现金流量净额", "operate"),
    13: ("投资活动产生的现金流量净额", "invest"),
    19: ("筹资活动产生的现金流量净额", "finance"),
    20: ("四、现金净增加额", None),
    21: ("加：期初现金余额", None),
    22: ("五、期末现金余额", None),
}


def valid(code):
    return code == EXCLUDE or code in BY_CODE


def is_cash(code):
    app = _APP
    return str(code)[:4] in app.CASH_CODES


def _fmt(v, cfg=None):
    app = _APP
    if cfg and cfg.get("report.unit") == "cent":
        return str(int(v or 0))
    return app.fmt(v)


# ---------------------------------------------------------------- 建议规则
INVEST = {"1101", "1501", "1511", "1601", "1602", "1604", "1605", "1606",
          "1621", "1622", "1701", "1702", "1801", "5111", "4301", "4401", "4403"}
FINANCE = {"2001", "2501", "2701", "2231", "2232", "3001", "3002", "3101", "3103", "3104"}


def suggest_for(c, row, others):
    """按对方科目给出建议项目（只建议、不落库）。返回 (code, reason)。"""
    inflow = row["debit"] > 0
    oc = [o for o in others if not is_cash(o["account_code"])]
    if not oc:
        return EXCLUDE, "纯现金内部划转，不列报"
    a = oc[0]["account_code"][:4]
    cat = "invest" if a in INVEST else ("finance" if a in FINANCE else "operate")
    if cat == "invest":
        if a == "5111":
            return ("CF08" if inflow else "CF06"), "投资收益/其他"
        if a in ("1101", "1501", "1511"):
            return ("CF07" if inflow else "CF10"), "短期/长期投资收回或支付"
        return ("CF09" if inflow else "CF11"), "处置或购建长期资产"
    if cat == "finance":
        if a in ("2001", "2501", "2701"):
            return ("CF12" if inflow else "CF14"), "取得或偿还借款"
        if a == "2231":
            return "CF15", "支付借款利息"
        if a in ("3001", "3002"):
            return "CF13", "吸收投资者投资"
        return ("CF02" if inflow else "CF16"), "分配利润/其他筹资"
    if a in ("5001", "5051", "1121", "1122", "2203", "5301"):
        return ("CF01" if inflow else "CF03"), "销售收款/销售退回"
    if a == "2211":
        return ("CF02" if inflow else "CF04"), "职工薪酬"
    if a in ("2221", "5801"):
        return ("CF02" if inflow else "CF05"), "税费"
    if a.startswith("14") or a in ("1401", "1123", "2201", "2202", "5401", "5402"):
        return ("CF01" if inflow else "CF03"), "采购/存货相关"
    return ("CF02" if inflow else "CF06"), "其他经营活动"


def cash_rows(c, p1, p2, only_unclassified=False):
    sql = ("SELECT e.id AS entry_id, e.voucher_id, e.account_code, e.debit, e.credit, "
           "e.cashflow_item, e.cashflow_source, v.vdate, v.period, v.word, v.no, v.status "
           "FROM entries e JOIN vouchers v ON v.id=e.voucher_id "
           "WHERE v.status='posted' AND v.is_carryover=0 AND v.period>=? AND v.period<=? "
           "ORDER BY v.period, v.vdate, v.id, e.line_no")
    rows = [dict(r) for r in c.execute(sql, (p1, p2))]
    out = []
    for r in rows:
        if not is_cash(r["account_code"]):
            continue
        if only_unclassified and (r["cashflow_item"] or ""):
            continue
        out.append(r)
    return out, rows


def enrich(c, rows, all_rows, with_suggest=True):
    by_v = {}
    for r in all_rows:
        by_v.setdefault(r["voucher_id"], []).append(r)
    names = {x["code"]: x["name"] for x in ITEMS}
    out = []
    for r in rows:
        d = dict(r)
        d["amount"] = r["debit"] - r["credit"]
        d["amount_str"] = _fmt(abs(r["debit"] - r["credit"]))
        d["direction"] = "in" if r["debit"] > 0 else "out"
        d["item_name"] = names.get(r["cashflow_item"], "" if not r["cashflow_item"] else "未知项目")
        if with_suggest and not r["cashflow_item"]:
            s, why = suggest_for(c, r, by_v.get(r["voucher_id"], []))
            d["suggest"] = s
            d["suggest_name"] = names.get(s, "不列报（现金内部划转）")
            d["suggest_reason"] = why
        d["voucher_no"] = "%s-%03d" % (r["word"], r["no"])
        out.append(d)
    return out


def unclassified(c, period, cfg=None, only_period=False, from_period=None):
    app = _APP
    y = app.year_of(period)
    p1 = from_period or (period if only_period else y + "-01")
    rows, all_rows = cash_rows(c, p1, period, only_unclassified=True)
    return enrich(c, rows, all_rows)


def annotate(c, vid, items, actor, reason, cfg):
    """补标注：不改金额/科目，只写 cashflow_item + source，并写审计链。"""
    app = _APP
    import agent
    if not cfg.get("cashflow.allow_posted_annotation", True):
        raise ValueError("配置已关闭「允许已过账凭证补标注」")
    v = c.execute("SELECT * FROM vouchers WHERE id=?", (vid,)).fetchone()
    if not v:
        raise ValueError("凭证不存在")
    app.assert_period_open(c, v["period"])
    rows = [dict(r) for r in c.execute(
        "SELECT id,account_code,debit,credit,cashflow_item FROM entries WHERE voucher_id=? "
        "ORDER BY line_no", (vid,))]
    ids = {r["id"]: r for r in rows}
    changes = []
    for x in items or []:
        eid = int(x.get("entry_id") or 0)
        code = str(x.get("cashflow_item") or "").strip()
        r = ids.get(eid)
        if not r:
            raise ValueError("分录 %d 不属于凭证 %d" % (eid, vid))
        if not is_cash(r["account_code"]):
            raise ValueError("只有现金科目分录可标注现金流项目")
        if code and not valid(code):
            raise ValueError("非法现金流项目: %s" % code)
        if code and code != EXCLUDE:
            it = BY_CODE[code]
            if it["direction"] == "in" and r["credit"] and not it.get("net"):
                raise ValueError("第 %d 行为现金流出，不能标注流入项目 %s（CF09 净额项除外）" % (eid, code))
            if it["direction"] == "out" and r["debit"]:
                raise ValueError("第 %d 行为现金流入，不能标注流出项目 %s" % (eid, code))
        old = r["cashflow_item"] or ""
        if old == code:
            continue
        c.execute("UPDATE entries SET cashflow_item=?,cashflow_source=? WHERE id=?",
                  (code or None, "manual" if code else None, eid))
        changes.append(dict(entry_id=eid, old=old, new=code,
                            code_name=BY_CODE[code]["name"] if code in BY_CODE else
                                     ("不列报" if code == EXCLUDE else "未标注")))
    h = agent.audit(c, actor, "cashflow_annotate", "voucher", vid,
                    dict(voucher_id=vid, period=v["period"], actor=actor,
                         reason=reason, changes=changes))
    c.commit()
    return dict(voucher_id=vid, changes=changes, audit_hash=h,
                note="标注已写入并记入审计链；凭证金额与科目未改动")


def report(c, period, cfg=None, from_period=None):
    """生成 22 行法定表式；本期=所选区间，本年累计=法定年初至结束月。"""
    app = _APP
    cfg = cfg or {}
    y = app.year_of(period)
    ys = y + "-01"                       # 法定本年累计起点
    fp = from_period or period           # 本期起点（区间起始月）
    p1 = min(ys, fp)                     # 取数覆盖两段区间的并集
    in_cur = lambda p: fp <= p <= period
    in_ytd = lambda p: p >= ys
    cur_rows, all_rows = cash_rows(c, p1, period)
    vals = {code: dict(cur=0, ytd=0) for code in BY_CODE}
    excluded = dict(cur=0, ytd=0)
    unmarked = []
    names = {x["code"]: x["name"] for x in ITEMS}
    by_v = {}
    for r in all_rows:
        by_v.setdefault(r["voucher_id"], []).append(r)
    for r in cur_rows:
        delta = r["debit"] - r["credit"]
        code = r["cashflow_item"] or ""
        bucket = "cur" if in_cur(r["period"]) else None
        yt = "ytd" if in_ytd(r["period"]) else None
        if code == EXCLUDE:
            if yt: excluded["ytd"] += delta
            if bucket: excluded["cur"] += delta
            continue
        if code not in BY_CODE:
            sg, why = suggest_for(c, r, by_v.get(r["voucher_id"], []))
            unmarked.append(dict(entry_id=r["entry_id"], voucher_id=r["voucher_id"],
                                 voucher_no="%s-%03d" % (r["word"], r["no"]),
                                 vdate=r["vdate"], period=r["period"],
                                 account_code=r["account_code"],
                                 amount=delta, amount_str=_fmt(abs(delta), cfg),
                                 suggest=sg,
                                 suggest_name=names.get(sg, "不列报（现金内部划转）"),
                                 suggest_reason=why))
            continue
        sign = 1 if BY_CODE[code]["direction"] == "in" else -1
        v = delta * sign
        if yt: vals[code]["ytd"] += v
        if bucket: vals[code]["cur"] += v

    def s(v):
        return _fmt(v, cfg)

    lines = []
    for ln in range(1, 23):
        if ln in BY_LINE:
            it = BY_LINE[ln]
            v = vals[it["code"]]
            lines.append(dict(line=ln, code=it["code"], name=it["name"],
                              category=it["category"], direction=it["direction"],
                              kind="item", basis=it["basis"], net=bool(it.get("net")),
                              current=v["cur"], current_str=s(v["cur"]),
                              ytd=v["ytd"], ytd_str=s(v["ytd"])))
        else:
            nm, cat = CALC_LINES[ln]
            lines.append(dict(line=ln, code="", name=nm, category=cat,
                              direction="", kind="calc", basis="", net=False,
                              current=0, current_str=s(0), ytd=0, ytd_str=s(0)))
    L = {x["line"]: x for x in lines}

    def calc(key, expr):
        for ln, (a, b, c) in expr.items():
            cur = L[a]["current"] + L[b]["current"] - L[c]["current"]
            ytd = L[a]["ytd"] + L[b]["ytd"] - L[c]["ytd"]
            L[ln].update(current=cur, current_str=s(cur), ytd=ytd, ytd_str=s(ytd))

    # 7=1+2-3-4-5-6 / 13=8+9+10-11-12 / 19=14+15-16-17-18
    for ln, ins, outs in ((7, (1, 2), (3, 4, 5, 6)),
                          (13, (8, 9, 10), (11, 12)),
                          (19, (14, 15), (16, 17, 18))):
        cur = sum(L[n]["current"] for n in ins) - sum(L[n]["current"] for n in outs)
        ytd = sum(L[n]["ytd"] for n in ins) - sum(L[n]["ytd"] for n in outs)
        L[ln].update(current=cur, current_str=s(cur), ytd=ytd, ytd_str=s(ytd))
    for f in ("current", "ytd"):
        L[20][f] = L[7][f] + L[13][f] + L[19][f]
        L[20][f + "_str"] = s(L[20][f])
    cash_begin_period = sum(app.signed_balance(c, x, app.previous_period(fp))
                            for x in app.CASH_CODES)
    cash_begin_year = sum(app.signed_balance(c, x, app.previous_period(ys))
                          for x in app.CASH_CODES)
    cash_end = sum(app.signed_balance(c, x, period) for x in app.CASH_CODES)
    for f, v in (("current", cash_begin_period), ("ytd", cash_begin_year)):
        L[21][f] = v
        L[21][f + "_str"] = s(v)
        L[22][f] = cash_end
        L[22][f + "_str"] = s(cash_end)

    cash_delta_cur = sum(r["debit"] - r["credit"] for r in cur_rows
                         if in_cur(r["period"]))
    cash_delta_ytd = sum(r["debit"] - r["credit"] for r in cur_rows
                         if in_ytd(r["period"]))
    unmarked_cur_amt = sum(x["amount"] for x in unmarked if in_cur(x["period"]))
    unmarked_ytd_amt = sum(x["amount"] for x in unmarked if in_ytd(x["period"]))
    unclassified_cur = cash_delta_cur - excluded["cur"] - L[20]["current"]
    unclassified_ytd = cash_delta_ytd - excluded["ytd"] - L[20]["ytd"]

    formulas = {
        "line7": L[7]["current"] == (L[1]["current"] + L[2]["current"] - L[3]["current"]
                                     - L[4]["current"] - L[5]["current"] - L[6]["current"]),
        "line13": L[13]["current"] == (L[8]["current"] + L[9]["current"] + L[10]["current"]
                                       - L[11]["current"] - L[12]["current"]),
        "line19": L[19]["current"] == (L[14]["current"] + L[15]["current"]
                                       - L[16]["current"] - L[17]["current"] - L[18]["current"]),
        "line20": L[20]["current"] == L[7]["current"] + L[13]["current"] + L[19]["current"],
        "line22": L[22]["current"] == L[20]["current"] + L[21]["current"],
        "line22_ytd": L[22]["ytd"] == L[20]["ytd"] + L[21]["ytd"],
        "cash_delta_current": unclassified_cur == unmarked_cur_amt,
        "cash_delta_ytd": unclassified_ytd == unmarked_ytd_amt,
    }
    total_cur = sum(abs(r["debit"] - r["credit"]) for r in cur_rows
                    if in_cur(r["period"]))
    marked_cur = sum(abs(r["debit"] - r["credit"]) for r in cur_rows
                     if in_cur(r["period"]) and (r["cashflow_item"] or ""))
    coverage = 1.0 if not total_cur else round(marked_cur / total_cur, 4)
    unmarked_in_scope = [x for x in unmarked if in_cur(x["period"])]
    complete = (not unmarked_in_scope) and all(formulas.values())
    net_all = L[20]["ytd"]
    cash_begin = cash_begin_year

    # 兼容旧前端 / 旧导出：categories 结构
    cats = []
    for code, label in CAT_LABELS:
        tin = sum(L[x["line"]]["ytd"] for x in ITEMS
                  if x["category"] == code and x["direction"] == "in")
        tout = sum(L[x["line"]]["ytd"] for x in ITEMS
                   if x["category"] == code and x["direction"] == "out")
        inflow = [dict(name=x["name"], value=L[x["line"]]["ytd"],
                       value_str=s(L[x["line"]]["ytd"]))
                  for x in ITEMS if x["category"] == code and x["direction"] == "in"]
        outflow = [dict(name=x["name"], value=L[x["line"]]["ytd"],
                        value_str=s(L[x["line"]]["ytd"]))
                   for x in ITEMS if x["category"] == code and x["direction"] == "out"]
        cats.append(dict(name=label, inflow=inflow, outflow=outflow,
                         total_in=tin, total_in_str=s(tin), total_out=tout,
                         total_out_str=s(tout), net=tin - tout, net_str=s(tin - tout)))

    d = dict(period=period, categories=cats, lines=lines,
             net_all=net_all, net_all_str=s(net_all),
             cash_begin=cash_begin, cash_begin_str=s(cash_begin),
             cash_end=cash_end, cash_end_str=s(cash_end),
             checked=(cash_end - cash_begin == net_all),
             columns=cfg.get("cashflow.report_columns", "dual"),
             single_column=cfg.get("cashflow.single_column", "current"),
             coverage=coverage, complete=complete,
             unmarked_count=len(unmarked),
             unmarked_amount=unclassified_ytd, unmarked_amount_str=s(unclassified_ytd),
             unclassified_amount=unclassified_ytd,
             unclassified_amount_str=s(unclassified_ytd),
             unclassified_current=unclassified_cur,
             unclassified_current_str=s(unclassified_cur),
             excluded_amount=excluded["ytd"],
             cash_delta_ytd=cash_delta_ytd,
             reconciliation=formulas,
             unmarked=unmarked[:200],
             show_zero=bool(cfg.get("report.show_zero_lines", False)),
             hide_zero_lines=(bool(cfg.get("cashflow.hide_zero_lines", False))
                              and not bool(cfg.get("report.show_zero_lines", False))),
             note=("按《小企业会计准则》会小企03表 22 行法定表式，逐笔现金流标注归集；"
                   "未标注部分不进表" if complete else
                   "存在未标注现金分录，报表不完整：%d 笔 / 差额 %s，请到「现金流标注」处理"
                   % (len(unmarked_in_scope), s(unclassified_cur))))
    d.update(from_period=fp, to_period=period)
    return d


def items_payload():
    return dict(items=ITEMS, exclude=EXCLUDE, categories=[dict(code=k, name=v) for k, v in CAT_LABELS],
                formulas=["7=1+2-3-4-5-6", "13=8+9+10-11-12", "19=14+15-16-17-18",
                          "20=7+13+19", "22=20+21"],
                basis="财会〔2011〕17号附录 会小企03表编制说明",
                note="现金范围 1001/1002/1012 及其明细科目；标注记在现金科目分录行上；"
                     "金额不另存，符号由项目方向决定；X=现金内部划转不列报")
