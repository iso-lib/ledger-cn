#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""账套管理层：一套一库，完全隔离。

布局：
  /srv/ledger/books.json              账套注册表（轻量 JSON）
  /srv/ledger/books/<id>.db           每账套独立的 SQLite 账套库
  /srv/ledger/books/<id>/attachments/ 每账套独立的原件（内容寻址）
  /srv/ledger/books_audit.jsonl       账套元数据变更 append-only 哈希链
  /srv/ledger/trash/                 删除账套的回收站（不真删）

当前账套解析优先级：X-Book-Id 头 > ?book= 查询参数 > ledger_book cookie > default。
所有账务 SQL 不变，仅由 conn() 决定连哪个库，因此凭证/账簿/报表/期间锁/
Agent 闸门/审计链天然按账套隔离。
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading

from flask import Blueprint, has_request_context, jsonify, request, make_response

import auth

BASE = os.environ.get("LEDGER_BASE", "/srv/ledger")
BOOKS_DIR = os.path.join(BASE, "books")
REGISTRY = os.path.join(BASE, "books.json")
AUDIT = os.path.join(BASE, "books_audit.jsonl")
TRASH = os.path.join(BASE, "trash")
LEGACY_DB = os.path.join(BASE, "ledger.db")
LEGACY_ATT = os.path.join(BASE, "attachments")
COOKIE = "ledger_book"
DEFAULT_ID = "default"
STANDARD = "小企业会计准则"

_LOCK = threading.RLock()
_CACHE = None
_CACHE_MTIME = None
_INITIALIZER = None

bp = Blueprint("books", __name__, url_prefix="/api/books")


class BookNotFound(Exception):
    pass


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 注册表
def _read_raw():
    if not os.path.exists(REGISTRY):
        return None
    with open(REGISTRY, encoding="utf-8") as f:
        return json.load(f)


def _load():
    """带 mtime 缓存的注册表读取。"""
    global _CACHE, _CACHE_MTIME
    with _LOCK:
        try:
            mt = os.path.getmtime(REGISTRY) if os.path.exists(REGISTRY) else None
        except OSError:
            mt = None
        if _CACHE is not None and mt == _CACHE_MTIME:
            return [dict(x) for x in _CACHE]
        data = _read_raw()
        books = (data or {}).get("books", []) if isinstance(data, dict) else (data or [])
        _CACHE, _CACHE_MTIME = books, mt
        return [dict(x) for x in books]


def _save(books):
    global _CACHE, _CACHE_MTIME
    with _LOCK:
        os.makedirs(BASE, exist_ok=True)
        tmp = REGISTRY + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(version=1, default=DEFAULT_ID, books=books),
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, REGISTRY)
        _CACHE, _CACHE_MTIME = [dict(x) for x in books], os.path.getmtime(REGISTRY)


def list_books():
    return _load()


def ids():
    return {b["id"] for b in _load()}


def get_book(bid):
    for b in _load():
        if b["id"] == bid:
            return b
    return None


def db_path(bid):
    return os.path.join(BOOKS_DIR, bid + ".db")


def att_dir(bid):
    return os.path.join(BOOKS_DIR, bid, "attachments")


def resolve_book():
    """解析当前账套。

    显式指定（X-Book-Id 头 / ?book= 参数）的账套不存在时抛异常，绝不静默写错账套；
    cookie 残留（账套已被删除）时回退到默认账套，避免浏览器被锁死在 404。
    """
    explicit = None
    bid = DEFAULT_ID
    if has_request_context():
        explicit = request.headers.get("X-Book-Id") or request.args.get("book")
        bid = (explicit or request.cookies.get(COOKIE) or DEFAULT_ID)
    bid = str(bid or DEFAULT_ID).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", bid):
        raise BookNotFound("非法账套标识: %r" % bid)
    if bid not in ids():
        if explicit:
            raise BookNotFound("账套不存在: %s" % bid)
        pool = sorted(ids())
        bid = DEFAULT_ID if DEFAULT_ID in pool else (pool[0] if pool else DEFAULT_ID)
    return bid


def conn(bid=None):
    """连接到指定或当前账套的 SQLite 库。"""
    b = bid or resolve_book()
    c = sqlite3.connect(db_path(b), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def set_initializer(fn):
    """由 app.py 注册：新建账套时执行建表 + 66 科目种子。"""
    global _INITIALIZER
    _INITIALIZER = fn


def set_book_settings(bid, patch):
    """更新账套级配置覆盖；value=None 表示删除覆盖、回到继承值。"""
    with _LOCK:
        books = _load()
        hit = None
        for b in books:
            if b["id"] == bid:
                s = dict(b.get("settings") or {})
                for k, v in (patch or {}).items():
                    if v is None:
                        s.pop(k, None)
                    else:
                        s[k] = v
                b["settings"] = s
                hit = s
                break
        if hit is None:
            raise ValueError("账套不存在: %s" % bid)
        _save(books)
        return hit


# ---------------------------------------------------------------- 元数据审计链
def log(action, bid, detail=None):
    prev = ""
    if os.path.exists(AUDIT):
        with open(AUDIT, encoding="utf-8") as f:
            lines = [x for x in f if x.strip()]
        if lines:
            try:
                prev = json.loads(lines[-1]).get("hash", "")
            except (ValueError, TypeError):
                prev = ""
    rec = dict(ts=now(), action=action, book=bid, actor=(detail or {}).get("actor", ""),
               detail=detail or {}, prev_hash=prev)
    payload = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    rec["hash"] = _sha(prev + payload)
    with open(AUDIT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    return rec["hash"]


def verify_log():
    if not os.path.exists(AUDIT):
        return dict(ok=True, count=0, note="无账套变更记录")
    with open(AUDIT, encoding="utf-8") as f:
        lines = [x for x in f if x.strip()]
    prev, n = "", 0
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            return dict(ok=False, count=n, note="第 %d 行 JSON 损坏" % (n + 1))
        h = rec.pop("hash", "")
        if rec.get("prev_hash") != prev or _sha(prev + json.dumps(rec, ensure_ascii=False, sort_keys=True)) != h:
            return dict(ok=False, count=n, note="第 %d 行哈希链断裂" % (n + 1))
        prev, n = h, n + 1
    return dict(ok=True, count=n)


# ---------------------------------------------------------------- 启动迁移
def bootstrap():
    """首次启动：迁移旧单账套，建立默认账套，确保目录齐备。"""
    with _LOCK:
        os.makedirs(BOOKS_DIR, exist_ok=True)
        books = _load()
        if _read_raw() is not None:
            for b in books:
                os.makedirs(att_dir(b["id"]), exist_ok=True)
            return books
        migrated = False
        os.makedirs(att_dir(DEFAULT_ID), exist_ok=True)
        if os.path.exists(LEGACY_DB) and not os.path.exists(db_path(DEFAULT_ID)):
            shutil.copy2(LEGACY_DB, db_path(DEFAULT_ID))
            os.replace(LEGACY_DB, LEGACY_DB + ".legacy")
            migrated = True
        if os.path.isdir(LEGACY_ATT) and not os.listdir(att_dir(DEFAULT_ID)):
            for name in os.listdir(LEGACY_ATT):
                src = os.path.join(LEGACY_ATT, name)
                dst = os.path.join(att_dir(DEFAULT_ID), name)
                if not os.path.exists(dst):
                    shutil.move(src, dst)
            if not os.listdir(LEGACY_ATT):
                os.rmdir(LEGACY_ATT)
        books = [dict(id=DEFAULT_ID, name="默认账套", company="", tax_no="",
                     standard=STANDARD, start_period="", created_at=now(),
                     note="由原单账套 ledger.db 迁移（原件保留为 ledger.db.legacy）" if migrated
                          else "系统初始化")]
        _save(books)
        log("bootstrap", DEFAULT_ID, dict(migrated=migrated, actor="system"))
        return books


# ---------------------------------------------------------------- 统计
def stats(bid):
    """只读打开某账套，返回概览统计；库不存在时返回 None。"""
    p = db_path(bid)
    if not os.path.exists(p):
        return None
    c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    out = {}
    for key, sql in (
        ("vouchers", "SELECT COUNT(*) FROM vouchers"),
        ("posted", "SELECT COUNT(*) FROM vouchers WHERE status='posted'"),
        ("accounts", "SELECT COUNT(*) FROM accounts"),
        ("leaves", "SELECT COUNT(*) FROM accounts WHERE is_leaf=1"),
        ("periods", "SELECT COUNT(*) FROM periods"),
        ("closed", "SELECT COUNT(*) FROM periods WHERE closed=1"),
        ("proposals", "SELECT COUNT(*) FROM proposals"),
        ("audit", "SELECT COUNT(*) FROM audit_log"),
        ("attachments", "SELECT COUNT(*) FROM attachments"),
    ):
        try:
            out[key] = c.execute(sql).fetchone()[0]
        except sqlite3.Error:
            out[key] = 0
    c.close()
    d = att_dir(bid)
    out["att_bytes"] = sum(os.path.getsize(os.path.join(r, f))
                           for r, _, fs in os.walk(d) for f in fs) if os.path.isdir(d) else 0
    out["db_bytes"] = os.path.getsize(p)
    return out


# ---------------------------------------------------------------- API
def _bad(msg, code=400):
    return jsonify(ok=False, error=msg), code


@bp.app_errorhandler(BookNotFound)
def _not_found(e):
    return jsonify(ok=False, error=str(e), code="BOOK_NOT_FOUND"), 404


@bp.route("", methods=["GET"])
def api_books():
    cur = resolve_book()
    data = []
    for b in list_books():
        x = dict(b)
        x["current"] = (b["id"] == cur)
        x["stats"] = stats(b["id"])
        data.append(x)
    return jsonify(ok=True, data=data, current=cur, audit=verify_log())


@bp.route("/current", methods=["GET"])
def api_current():
    bid = resolve_book()
    b = get_book(bid)
    return jsonify(ok=True, data=dict(book=b, stats=stats(bid)))


@bp.route("", methods=["POST"])
def api_create():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    if not name:
        return _bad("账套名称必填")
    if len(name) > 60:
        return _bad("账套名称过长（≤60 字）")
    bid = str(d.get("id") or "").strip()
    if not bid:
        bid = "b" + datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", bid):
        return _bad("账套标识只允许字母/数字/下划线/连字符，≤40 位")
    with _LOCK:
        if bid in ids():
            return _bad("账套标识已存在: %s" % bid, 409)
        if os.path.exists(db_path(bid)):
            return _bad("账套数据库文件已存在: %s" % bid, 409)
        book = dict(id=bid, name=name, company=str(d.get("company") or "").strip(),
                    tax_no=str(d.get("tax_no") or "").strip(), standard=STANDARD,
                    start_period=str(d.get("start_period") or "").strip(),
                    created_at=now(), note=str(d.get("note") or "").strip())
        os.makedirs(att_dir(bid), exist_ok=True)
        try:
            if _INITIALIZER:
                _INITIALIZER(bid)
            else:
                c = conn(bid)
                c.close()
        except Exception as e:
            return _bad("账套初始化失败: %s" % e, 500)
        books = list_books()
        books.append(book)
        _save(books)
        h = log("create", bid, dict(name=name, company=book["company"],
                                    actor=auth.actor(str(d.get("actor") or "管理员"))))
    return jsonify(ok=True, data=dict(book=book, stats=stats(bid)), audit_hash=h), 201


@bp.route("/<bid>", methods=["PUT"])
def api_update(bid):
    if bid not in ids():
        raise BookNotFound("账套不存在: %s" % bid)
    d = request.get_json(force=True) or {}
    with _LOCK:
        books = list_books()
        for b in books:
            if b["id"] == bid:
                for k in ("name", "company", "tax_no", "start_period", "note"):
                    if k in d:
                        b[k] = str(d[k] or "").strip()
                if not b["name"]:
                    return _bad("账套名称不能为空")
                book = dict(b)
                break
        _save(books)
        h = log("update", bid, dict(changed=list(d.keys()), actor=auth.actor(str(d.get("actor") or "管理员"))))
    return jsonify(ok=True, data=book, audit_hash=h)


@bp.route("/<bid>/switch", methods=["POST"])
def api_switch(bid):
    if bid not in ids():
        raise BookNotFound("账套不存在: %s" % bid)
    resp = make_response(jsonify(ok=True, data=get_book(bid), current=bid))
    resp.set_cookie(COOKIE, bid, max_age=31536000, samesite="Lax", path="/")
    return resp


@bp.route("/<bid>", methods=["DELETE"])
def api_delete(bid):
    if bid not in ids():
        raise BookNotFound("账套不存在: %s" % bid)
    if len(list_books()) <= 1:
        return _bad("至少需要保留一个账套")
    d = request.get_json(force=True) if request.data else {}
    d = d or {}
    st = stats(bid) or {}
    if (st.get("vouchers") or st.get("proposals") or st.get("closed")) and not d.get("force"):
        return _bad("账套已有 %s 张凭证 / %s 条提议 / %s 个已结账期间，"
                    "确认删除请带 force=true（文件将移入回收站而非直接删除）"
                    % (st.get("vouchers", 0), st.get("proposals", 0), st.get("closed", 0)), 409)
    with _LOCK:
        os.makedirs(TRASH, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        dest = os.path.join(TRASH, "%s-%s" % (bid, stamp))
        os.makedirs(dest, exist_ok=True)
        if os.path.exists(db_path(bid)):
            shutil.move(db_path(bid), os.path.join(dest, bid + ".db"))
        if os.path.isdir(os.path.join(BOOKS_DIR, bid)):
            shutil.move(os.path.join(BOOKS_DIR, bid), os.path.join(dest, "attachments"))
        books = [b for b in list_books() if b["id"] != bid]
        _save(books)
        h = log("delete", bid, dict(force=bool(d.get("force")), trash=dest,
                                    stats=st, actor=auth.actor(str(d.get("actor") or "管理员"))))
    resp = make_response(jsonify(ok=True, trash=dest,
                                 next_book=DEFAULT_ID if DEFAULT_ID in ids() else books[0]["id"],
                                 audit_hash=h))
    if request.cookies.get(COOKIE) == bid:
        resp.delete_cookie(COOKIE, path="/")
    return resp
