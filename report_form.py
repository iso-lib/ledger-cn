#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""法定报表版式渲染：按武汉开祺 2025.12 四张真实模板复刻会小企01/02/03表与科目余额表。

职责边界：
  * 只做「版式 + 渲染」，不做任何账务计算；数据由 app.py 算好后以 layout 数据传入；
  * 标准库手写 OOXML，服务器零新依赖；
  * 四张模板的共性骨架：标题 / 表号 / 编制单位·所属期·单位：元 / 栏位表头 /
    行次列 / 黑色细全网格 / 零值空白 / 红色负号 / 全表无加粗 / Arial。
"""
import calendar
import datetime
import io
import zipfile

# ---------------------------------------------------------------- 样式表
# 字体
FONTS = [
    '<font><sz val="9"/><name val="Arial"/></font>',                    # 0 数据区
    '<font><sz val="16"/><name val="Arial"/></font>',                   # 1 标题
    '<font><sz val="10"/><name val="Arial"/></font>',                    # 2 表号/编制单位/单位/表头10
    '<font><sz val="13"/><name val="Arial"/></font>',                    # 3 表头13
    '<font><sz val="15"/><name val="Arial"/></font>',                    # 4 科余额标题
    '<font><b/><sz val="10"/><name val="Arial"/></font>',                # 5 科余额第4行加粗
    '<font><sz val="10"/><name val="Calibri"/></font>',                  # 6 科余额数据区默认字体
]
NUMFMTS = [
    (164, '#,##0.00;[Red]-#,##0.00;'),   # 金额（前三表，负数红色，0 空白）
    (165, '#,##0.00;-#,##0.00;'),        # 金额（科余额，负数负号，0 空白）
    (166, '0;-0;'),                      # 行次（0 空白）
]
BORDERS = [
    '<border><left/><right/><top/><bottom/><diagonal/></border>',
    '<border><left style="thin"><color rgb="FF000000"/></left>'
    '<right style="thin"><color rgb="FF000000"/></right>'
    '<top style="thin"><color rgb="FF000000"/></top>'
    '<bottom style="thin"><color rgb="FF000000"/></bottom><diagonal/></border>',
    '<border><left/><right/><top/><bottom style="thin"><color rgb="FF000000"/></bottom><diagonal/></border>',
]

# cellXfs：(fontId, numFmtId, borderId, horizontal, vertical, wrap)
XFS = [
    (0, 0, 0, None, "center", False),      # 0 常规无边框
    (1, 0, 0, "center", "center", False),  # 1 标题 16
    (2, 0, 0, "center", "center", False),  # 2 表号/所属期 10 center
    (2, 0, 0, "left", "center", False),    # 3 编制单位 10 left
    (2, 0, 2, "right", "center", False),   # 4 单位：元 10 right + 底边
    (2, 0, 1, "center", "center", False),  # 5 栏位表头 10 + 边框
    (3, 0, 1, "center", "center", False),  # 6 栏位表头 13 + 边框
    (0, 0, 1, "left", "center", True),     # 7 项目名 9 left + 边框 + wrap
    (0, 166, 1, "center", "center", True), # 8 行次 9 center + 边框
    (0, 164, 1, "right", "center", True),  # 9 金额 9 right + 边框
    (4, 0, 0, "center", "center", False),  # 10 科余额标题 15
    (2, 0, 1, "center", "center", False),  # 11 科余额上层表头 + 边框
    (5, 0, 1, "center", "bottom", True),   # 12 科余额下层表头 加粗 + 边框 + wrap
    (6, 0, 1, "left", "bottom", False),    # 13 科余额文本列 + 边框
    (6, 165, 1, "right", "bottom", False), # 14 科余额金额列 + 边框
    (2, 0, 0, "center", "center", False),  # 15 空格占位行
]

# 样式别名（供版式组装使用，避免散落数字）
S = dict(normal=0, title=1, center10=2, left10=3, unit=4, head10=5, head13=6,
         item=7, lineno=8, amount=9, tb_title=10, tb_head=11, tb_bold=12,
         tb_text=13, tb_amount=14, blank=15)


def _styles_xml():
    xfs = []
    for f, nf, b, h, v, wrap in XFS:
        al = '<alignment %svertical="%s"%s/>' % (
            ('horizontal="%s" ' % h) if h else '', v, ' wrapText="1"' if wrap else '')
        xfs.append('<xf numFmtId="%d" fontId="%d" fillId="0" borderId="%d" xfId="0" '
                   'applyFont="1" applyNumberFormat="1" applyBorder="1" applyAlignment="1">%s</xf>'
                   % (nf, f, b, al))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<numFmts count="%d">%s</numFmts>'
            '<fonts count="%d">%s</fonts>'
            '<fills count="3"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFFFFFFF"/><bgColor indexed="64"/></patternFill></fill></fills>'
            '<borders count="%d">%s</borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="%d">%s</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            '</styleSheet>') % (
        len(NUMFMTS), "".join('<numFmt numFmtId="%d" formatCode="%s"/>' % x for x in NUMFMTS),
        len(FONTS), "".join(FONTS), len(BORDERS), "".join(BORDERS), len(xfs), "".join(xfs))


# ---------------------------------------------------------------- OOXML 渲染
def _col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _esc(v):
    return (str(v).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _num(v):
    """金额/行次一律写数值单元格，0 交由数字格式第三段（空）显示为空白。"""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return v
    s = str(v).strip().replace(",", "")
    try:
        return float(s) if s else None
    except ValueError:
        return None


def xlsx_bytes(sheet):
    """sheet: dict(ncols, cells, merges, widths_px, heights_px, grid_from, grid_to, sheet_name)
    cells[r][c] = (value, style_id) 或 None；r/c 均为 0 基。
    """
    nc = sheet["ncols"]
    cells = sheet["cells"]
    nr = len(cells)
    last = _col(nc)

    def cell(ref, v, sid):
        if v is None or v == "":
            return '<c r="%s" s="%d"/>' % (ref, sid)
        if sid in (S["lineno"], S["amount"], S["tb_amount"]):
            n = _num(v)
            if n is not None:
                return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, sid, n)
        return ('<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
                % (ref, sid, _esc(v)))

    cols = "".join('<col min="%d" max="%d" width="%.2f" customWidth="1"/>'
                   % (i + 1, i + 1, w / 7.0) for i, w in enumerate(sheet["widths_px"][:nc]))
    sd = []
    for r, row in enumerate(cells, 1):
        h = sheet.get("heights_px", {}).get(r)
        ht = (' ht="%.2f" customHeight="1"' % (h * 0.75)) if h else ""
        parts = ['<row r="%d"%s>' % (r, ht)]
        for c in range(nc):
            it = row[c] if c < len(row) else None
            v, sid = (it if it else (None, S["normal"]))
            parts.append(cell("%s%d" % (_col(c + 1), r), v, sid))
        parts.append('</row>')
        sd.append("".join(parts))
    merges = sheet.get("merges", [])
    mc = ('<mergeCells count="%d">%s</mergeCells>'
          % (len(merges), "".join('<mergeCell ref="%s"/>' % m for m in merges))) if merges else ""
    xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<dimension ref="A1:%s%d"/>' % (last, nr) +
           '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
           '<sheetFormatPr defaultRowHeight="18"/><cols>' + cols + '</cols>'
           '<sheetData>' + "".join(sd) + '</sheetData>' + mc +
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
        "xl/workbook.xml": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets></workbook>' % _esc(sheet["sheet_name"])),
        "xl/_rels/workbook.xml.rels": '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>''',
        "xl/styles.xml": _styles_xml(),
        "xl/worksheets/sheet1.xml": xml,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in parts.items():
            z.writestr(k, v.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------- 法定行次表
# 每行：(行次, 项目名, 前缀半角空格数, 系统取数名或 None)
# None 表示系统无对应取数项，金额留 0（由数字格式显示为空白），与模板一致。
BS_LEFT = [
    (0, "流动资产", 0, None),
    (1, "货币资金", 3, "货币资金"),
    (2, "短期投资", 3, "短期投资"),
    (3, "应收票据", 3, "应收票据"),
    (4, "应收账款", 3, "应收账款"),
    (5, "预付账款", 3, "预付账款"),
    (6, "应收股利", 3, "应收股利"),
    (7, "应收利息", 3, "应收利息"),
    (8, "其他应收款", 3, "其他应收款"),
    (9, "存货", 3, "存货"),
    (10, "其中：原材料", 6, None),
    (11, "在产品", 6, None),
    (12, "库存商品", 6, None),
    (13, "周转材料", 6, None),
    (14, "其他流动资产", 3, "其他流动资产"),
    (15, "流动资产合计", 3, "流动资产合计"),
    (0, "非流动资产", 0, None),
    (16, "长期债券投资", 3, "长期债券投资"),
    (17, "长期股权投资", 3, "长期股权投资"),
    (18, "固定资产原价", 3, "固定资产原价"),
    (19, "减：累计折旧", 3, "减：累计折旧"),
    (20, "固定资产账面价值", 3, "固定资产账面价值"),
    (21, "在建工程", 3, "在建工程"),
    (22, "工程物资", 3, "工程物资"),
    (23, "固定资产清理", 3, "固定资产清理"),
    (24, "生产性生物资产", 3, "生产性生物资产"),
    (25, "无形资产", 3, "无形资产"),
    (26, "开发支出", 3, None),
    (27, "长期待摊费用", 3, "长期待摊费用"),
    (28, "其他非流动资产", 3, "其他非流动资产"),
    (29, "非流动资产合计", 3, "非流动资产合计"),
    (30, "资产合计", 0, "资产合计"),
]
BS_RIGHT = [
    (0, "流动负债", 0, None),
    (31, "短期借款", 5, "短期借款"),
    (32, "应付票据", 5, "应付票据"),
    (33, "应付账款", 5, "应付账款"),
    (34, "预收账款", 5, "预收账款"),
    (35, "应付职工薪酬", 5, "应付职工薪酬"),
    (36, "应交税费", 5, "应交税费"),
    (37, "应付利息", 5, "应付利息"),
    (38, "应付利润", 5, "应付利润"),
    (39, "其他应付款", 5, "其他应付款"),
    (40, "其他流动负债", 5, "递延收益"),
    (41, "流动负债合计", 5, "流动负债合计"),
    (0, "非流动负债", 0, None),
    (42, "长期借款", 5, "长期借款"),
    (43, "长期应付款", 5, "长期应付款"),
    (44, "递延收益", 5, None),
    (45, "其他非流动负债", 5, "其他非流动负债"),
    (46, "非流动负债合计", 5, "非流动负债合计"),
    (47, "负债合计", 0, "负债合计"),
    (0, "所有者权益（或股东权益）", 0, None),
    (48, "实收资本（或股本）", 5, "实收资本"),
    (49, "资本公积", 5, "资本公积"),
    (50, "盈余公积", 5, "盈余公积"),
    (51, "未分配利润", 5, "未分配利润"),
    (52, "所有者权益（或股东权益）合计", 5, "所有者权益合计"),
    (53, "负债和所有者权益（或股东权益）", 0, "负债和所有者权益总计"),
]
# 模板左右各 32 行，右侧不足处补空行
BS_RIGHT += [(0, "", 0, None)] * (len(BS_LEFT) - len(BS_RIGHT))

IS_ROWS = [
    (1, "一、营业收入", 0, "一、营业收入"),
    (2, "减：营业成本", 0, "减：营业成本"),
    (3, "税金及附加", 0, "营业税金及附加"),
    (4, "其中：消费税", 4, None),
    (5, "营业税", 6, None),
    (6, "城市维护建设税", 6, None),
    (7, "资源税", 6, None),
    (8, "土地增值税", 6, None),
    (9, "城镇土地使用税、房产税、车船税、印花税", 7, None),
    (10, "教育费附加、矿产资源补偿费、排污费", 6, None),
    (11, "销售费用", 0, "销售费用"),
    (12, "其中：商品维修费", 4, None),
    (13, "广告费和业务宣传费", 6, None),
    (14, "管理费用", 0, "管理费用"),
    (15, "其中：开办费", 4, None),
    (16, "业务招待费", 6, None),
    (17, "研究费用", 6, None),
    (18, "财务费用", 0, "财务费用"),
    (19, '其中：利息费用（收入以"-"号填列）', 4, None),
    (20, '加：投资收益（亏损以"-"号填列）', 0, "加：投资收益"),
    (21, '二、营业利润（亏损以"-"号填列）', 0, "二、营业利润"),
    (22, "加：营业外收入", 0, "加：营业外收入"),
    (23, "其中：政府补助", 4, None),
    (24, "减：营业外支出", 0, "减：营业外支出"),
    (25, "其中：坏账损失", 4, None),
    (26, "无法收回的长期债券投资损失", 6, None),
    (27, "无法收回的长期股权投资损失", 6, None),
    (28, "自然灾害等不可抗力因素造成的损失", 6, None),
    (29, "税收滞纳金", 6, None),
    (30, '三、利润总额（亏损总额以"-"号填列）', 0, "三、利润总额"),
    (31, "减：所得税费用", 0, "减：所得税费用"),
    (32, '四、净利润（净亏损以"-"号填列）', 0, "四、净利润"),
]
CF_HEADINGS = {1: "一、经营活动产生的现金流量：",
               8: "二、投资活动产生的现金流量：",
               14: "三、筹资活动产生的现金流量："}


def _period_cn(p):
    return "%s年%s月" % (p[:4], int(p[5:7]))


def _period_span(p1, p2):
    return _period_cn(p1) + "至" + _period_cn(p2)


def _month_end(p):
    y, m = int(p[:4]), int(p[5:7])
    return "%04d-%02d-%02d" % (y, m, calendar.monthrange(y, m)[1])


def _lookup(rows, name, key="value_str"):
    for x in rows:
        if x["name"] == name:
            return x.get(key, 0)
    return 0


def _find(rows, name):
    for x in rows:
        if x["name"] == name:
            return x
    return None


def _blank(nc):
    return [None] * nc


def _head_band(nc, title, table_no, company, period_text, head_style, col_heads,
               period_col, unit_col):
    """前三张法定报表共用的 4 行表头带；合并区文字一律落在左上角单元格。"""
    cells = []
    r = _blank(nc); r[0] = (title, S["title"]); cells.append(r)
    r = _blank(nc); r[0] = (table_no, S["center10"]); cells.append(r)
    r = _blank(nc)
    r[0] = ("编制单位：" + company, S["left10"])
    r[period_col] = (period_text, S["center10"])
    r[unit_col] = ("单位：元", S["unit"])
    cells.append(r)
    r = _blank(nc)
    for j, h in enumerate(col_heads):
        r[j] = (h, head_style)
    cells.append(r)
    return cells


# ---------------------------------------------------------------- 各表版式
def layout_balance_sheet(p1, p2, company, cur, prev):
    nc = 8
    heads = ["资产", "行次", "期末余额", "年初余额",
             "负债和所有者权益", "行次", "期末余额", "年初余额"]
    cells = _head_band(nc, "资产负债表", "会小企01表", company,
                       _month_end(p2), S["head10"], heads, 3, 5)
    A, B = cur["assets"], prev["assets"]
    L, M = cur["liabilities"], prev["liabilities"]
    for (ln, name, sp, key), (rln, rname, rsp, rkey) in zip(BS_LEFT, BS_RIGHT):
        r = _blank(nc)
        r[0] = (" " * sp + name, S["item"])
        r[1] = (ln, S["lineno"])
        r[2] = (_lookup(A, key) if key else 0, S["amount"])
        r[3] = (_lookup(B, key) if key else 0, S["amount"])
        r[4] = (" " * rsp + rname if rname else "", S["item"])
        r[5] = (rln, S["lineno"])
        r[6] = (_lookup(L, rkey) if rkey else 0, S["amount"])
        r[7] = (_lookup(M, rkey) if rkey else 0, S["amount"])
        cells.append(r)
    return dict(sheet_name="资产负债表", ncols=nc, cells=cells,
                merges=["A1:H1", "A2:H2", "A3:C3", "D3:E3", "F3:H3"],
                widths_px=[123, 27, 96, 96, 123, 27, 96, 96],
                heights_px={1: 32, **{i: 29.33 for i in range(2, 5 + len(BS_LEFT))}},
                grid_from=4, grid_to=4 + len(BS_LEFT))


def layout_income_statement(p1, p2, company, items):
    nc = 4
    heads = ["项目", "行次", "本年累计金额", "本期金额"]
    cells = _head_band(nc, "利润表", "会小企02表", company,
                       _period_cn(p2) if p1 == p2 else _period_span(p1, p2),
                       S["head13"], heads, 1, 3)
    for ln, name, sp, key in IS_ROWS:
        r = _blank(nc)
        r[0] = (" " * sp + name, S["item"])
        r[1] = (ln, S["lineno"])
        x = _find(items, key) if key else None
        r[2] = (x["ytd_str"] if x else 0, S["amount"])
        r[3] = (x["current_str"] if x else 0, S["amount"])
        cells.append(r)
    h = {1: 32, 4: 24}
    for i in (2, 3):
        h[i] = 29.33
    for i in range(5, 5 + len(IS_ROWS)):
        h[i] = 29.33
    return dict(sheet_name="利润表", ncols=nc, cells=cells,
                merges=["A1:D1", "A2:D2", "B3:C3"],
                widths_px=[328, 55, 164, 164], heights_px=h,
                grid_from=4, grid_to=4 + len(IS_ROWS))


def layout_cash_flow(p1, p2, company, lines):
    nc = 4
    heads = ["项目", "行次", "本年累计金额", "本期金额"]
    cells = _head_band(nc, "现金流量表", "会小企03表", company,
                       _period_cn(p2) if p1 == p2 else _period_span(p1, p2),
                       S["head13"], heads, 1, 3)
    by_line = {int(x["line"]): x for x in lines}
    for ln in range(1, 23):
        if ln in CF_HEADINGS:
            r = _blank(nc)
            r[0] = (CF_HEADINGS[ln], S["item"])
            r[1] = (0, S["lineno"])
            r[2] = (0, S["amount"]); r[3] = (0, S["amount"])
            cells.append(r)
        x = by_line.get(ln)
        r = _blank(nc)
        r[0] = ("    " + x["name"] if x else "", S["item"])
        r[1] = (ln, S["lineno"])
        r[2] = (x["ytd_str"] if x else 0, S["amount"])
        r[3] = (x["current_str"] if x else 0, S["amount"])
        cells.append(r)
    nrows = len(cells)
    return dict(sheet_name="现金流量表", ncols=nc, cells=cells,
                merges=["A1:D1", "A2:D2", "B3:C3"],
                widths_px=[328, 55, 164, 164],
                heights_px={1: 32, 4: 24, **{i: 29.33 for i in (2, 3)},
                            **{i: 26.67 for i in range(5, nrows + 1)}},
                grid_from=4, grid_to=nrows)


def layout_trial_balance(p1, p2, company, rows, total):
    """rows: 10 列 [编码,名称,期初借,期初贷,本期借,本期贷,本年累计借,本年累计贷,期末借,期末贷]"""
    nc = 10
    cells = []
    r = _blank(nc); r[0] = ("科目余额表", S["tb_title"]); cells.append(r)      # 1
    r = _blank(nc)
    r[0] = ("编制单位：  " + company, S["left10"])
    r[4] = (_period_span(p1, p2), S["center10"])
    r[8] = ("单位：元", S["left10"])
    cells.append(r)                                                          # 2
    r = _blank(nc)
    for j, h in enumerate(["科目编码", "科目名称", "期初余额", "", "本期发生额", "",
                           "本年累计发生额", "", "期末余额", ""]):
        r[j] = (h, S["tb_head"]) if h else None
    cells.append(r)                                                          # 3
    r = _blank(nc)
    for j, h in enumerate(["科目编码", "科目名称", "借方", "贷方", "借方", "贷方",
                           "借方", "贷方", "借方", "贷方"]):
        r[j] = (h, S["tb_bold"])
    cells.append(r)                                                          # 4
    for row in rows:
        r = _blank(nc)
        r[0] = (row[0], S["tb_text"]); r[1] = (row[1], S["tb_text"])
        for j in range(2, 10):
            r[j] = (row[j], S["tb_amount"])
        cells.append(r)
    r = _blank(nc)
    r[1] = ("合  计", S["tb_text"])
    for j in range(2, 10):
        r[j] = (total[j - 2], S["tb_amount"])
    cells.append(r)
    r = _blank(nc); r[0] = (" ", S["blank"]); cells.append(r)                  # 占位行
    nrows = len(cells)
    h = {1: 66.67, 2: 20, 3: 29.33, 4: 29.33, nrows: 20}
    for i in range(5, nrows):
        h[i] = 26.67
    return dict(sheet_name="科目余额表", ncols=nc, cells=cells,
                merges=["A1:J1", "A2:D2", "E2:H2", "I2:J2",
                        "A3:A4", "B3:B4", "C3:D3", "E3:F3", "G3:H3", "I3:J3",
                        "A%d:J%d" % (nrows, nrows)],
                widths_px=[142] + [96] * 9, heights_px=h,
                grid_from=3, grid_to=nrows - 1)


LEGAL_KINDS = ("balance-sheet", "income-statement", "cash-flow", "trial-balance")
