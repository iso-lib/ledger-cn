#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""双通道鉴权：浏览器 Session（人工） + API Token（AI Agent 非交互）。

设计边界（务必保持）：
  * 不改动任何既有 API 的路径、方法、请求体与响应结构；
  * Agent 只需额外带 Authorization: Bearer <token> 或 X-API-Key: <token>，
    无需交互登录、无需 cookie、无需改 payload 字段；
  * 权限以 scope 表达：read / propose / write / admin；
  * 鉴权主体名注入审计链与制单/复核人，使 G09 职责分离具备真实证据力。

凭证存放：LEDGER_BASE/auth.json（只存 PBKDF2 密码哈希与 token 的 SHA-256 哈希，
不存明文）；首次启动若无任何凭证，生成随机初始管理员密码写入 auth_initial.txt。
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from flask import Blueprint, g, jsonify, make_response, redirect, request

BASE = os.environ.get("LEDGER_BASE", "/srv/ledger")
FILE = os.path.join(BASE, "auth.json")
INIT_FILE = os.path.join(BASE, "auth_initial.txt")
COOKIE = "ledger_session"
SCOPES = ("read", "propose", "write", "admin")
DEFAULT_AGENT_SCOPES = ("read", "propose")
PBKDF_ROUNDS = 200000

_lock = threading.Lock()
_state = None
_sig = None

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


# ---------------------------------------------------------------- 凭证工具
def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(pw).encode("utf-8"),
                             bytes.fromhex(salt), PBKDF_ROUNDS)
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF_ROUNDS, salt, dk.hex())


def verify_password(pw, stored):
    try:
        algo, rounds, salt, hexhash = str(stored).split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(pw).encode("utf-8"),
                                 bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(dk.hex(), hexhash)
    except (ValueError, TypeError):
        return False


def token_hash(tok):
    return "sha256$" + hashlib.sha256(str(tok).encode("utf-8")).hexdigest()


def _stat_sig():
    """auth.json 的文件签名，用于检测 authctl.py 等外部进程的凭证变更。"""
    try:
        s = os.stat(FILE)
        return (s.st_mtime_ns, s.st_size)
    except OSError:
        return None


def _save(st):
    global _sig
    os.makedirs(BASE, exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, FILE)
    _sig = _stat_sig()


def _env_scopes():
    raw = os.environ.get("LEDGER_AGENT_SCOPES", "")
    out = tuple(x.strip() for x in raw.split(",") if x.strip() in SCOPES)
    return out or DEFAULT_AGENT_SCOPES


def _apply_env(st):
    """环境变量是声明式凭证源，重启幂等；不覆盖 authctl.py 手工管理的凭证。"""
    changed = False
    pw = os.environ.get("LEDGER_ADMIN_PASSWORD")
    if pw:
        u = next((x for x in st["users"] if x.get("name") == "admin"), None)
        if u:
            # 用 verify_password 比较，避免每次 reload 都因随机 salt 重写文件
            if not verify_password(pw, u.get("hash", "")):
                u["hash"] = hash_password(pw)
                changed = True
        else:
            st["users"].append(dict(name="admin", role="admin",
                                    scopes=list(SCOPES), hash=hash_password(pw)))
            changed = True
    raw = os.environ.get("LEDGER_API_TOKENS")
    if raw is not None:
        env_tokens = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            name, tok = part.split(":", 1) if ":" in part else ("agent", part)
            env_tokens.append(dict(name=name, role="agent", hash=token_hash(tok),
                                   scopes=list(_env_scopes()), actor=name,
                                   managed="env"))
        keep = [t for t in st["tokens"] if t.get("managed") != "env"]
        if keep + env_tokens != st["tokens"]:
            st["tokens"] = keep + env_tokens
            changed = True
    return changed


def load(refresh=False):
    """凭证状态；auth.json 被外部进程（authctl.py）改动时自动重载，无需重启服务。"""
    global _state, _sig
    with _lock:
        sig = _stat_sig()
        if _state is not None and not refresh and sig == _sig:
            return _state
        st = None
        if os.path.exists(FILE):
            try:
                with open(FILE, encoding="utf-8") as f:
                    st = json.load(f)
            except (ValueError, OSError):
                st = None
        if not isinstance(st, dict) or not st.get("session_secret"):
            st = dict(version=1, session_secret=secrets.token_hex(32),
                      session_hours=float(os.environ.get("LEDGER_SESSION_HOURS", "12")),
                      users=[], tokens=[])
            _save(st)
        st.setdefault("users", [])
        st.setdefault("tokens", [])
        st.setdefault("session_hours", 12)
        if _apply_env(st):
            _save(st)
        # 首次启动：没有任何凭证时生成随机初始管理员密码，避免系统锁死
        if not st["users"] and not st["tokens"]:
            pw = secrets.token_urlsafe(12)
            st["users"].append(dict(name="admin", role="admin",
                                    scopes=list(SCOPES), hash=hash_password(pw)))
            _save(st)
            note = ("小企业账务系统 初始管理员凭证（首次启动自动生成，请妥善保存后删除本文件）\n"
                    "用户名：admin\n密码：%s\n"
                    "登录后可用 python3 authctl.py set-password admin <新密码> 修改。\n"
                    "AI Agent 请另用 python3 authctl.py add-token <名称> 生成 API Token。\n" % pw)
            with open(INIT_FILE, "w", encoding="utf-8") as f:
                f.write(note)
            try:
                os.chmod(INIT_FILE, 0o600)
            except OSError:
                pass
            print("[auth] 已生成初始管理员密码，见 %s" % INIT_FILE, flush=True)
        _state = st
        _sig = _stat_sig()
        return st


def save():
    with _lock:
        _save(_state)


def enabled():
    return os.environ.get("LEDGER_AUTH_REQUIRED", "true").strip().lower() \
        not in ("0", "false", "no", "off")


# ---------------------------------------------------------------- Session 签名
def _sign(name, exp):
    payload = ("%s|%d" % (name, exp)).encode("utf-8")
    key = bytes.fromhex(load()["session_secret"])
    sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload).decode("ascii") + "." + sig


def _unsign(tok):
    try:
        raw, sig = str(tok).split(".", 1)
        payload = base64.urlsafe_b64decode(raw.encode("ascii"))
        key = bytes.fromhex(load()["session_secret"])
        good = hmac.new(key, payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return None
        name, exp = payload.decode("utf-8").split("|", 1)
        return name if int(exp) >= time.time() else None
    except (ValueError, TypeError, UnicodeError):
        return None


def _cookie_secure():
    return os.environ.get("LEDGER_COOKIE_SECURE", "false").strip().lower() \
        in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- 主体解析
def resolve():
    """返回 (principal, invalid_credentials)。优先 API Token，便于 Agent 明确主体。"""
    st = load()
    tok = request.headers.get("X-API-Key")
    hdr = request.headers.get("Authorization", "")
    if hdr.lower().startswith("bearer "):
        tok = tok or hdr[7:].strip()
    if tok:
        h = token_hash(tok)
        for t in st["tokens"]:
            if hmac.compare_digest(h, t.get("hash", "")):
                return (dict(type="token", name=t["name"],
                             role=t.get("role", "agent"),
                             scopes=set(t.get("scopes") or DEFAULT_AGENT_SCOPES),
                             actor=t.get("actor") or t["name"]), False)
        return (None, True)
    name = _unsign(request.cookies.get(COOKIE, ""))
    if name:
        for u in st["users"]:
            if u.get("name") == name:
                return (dict(type="user", name=name,
                             role=u.get("role", "admin"),
                             scopes=set(u.get("scopes") or SCOPES),
                             actor=name), False)
        return (None, True)
    return (None, False)


def actor(default=""):
    """业务层取真实主体名；无鉴权时回退到请求自带的名字（契约兼容）。"""
    p = getattr(g, "principal", None)
    return (p or {}).get("actor") or default


def principal():
    return getattr(g, "principal", None)


# ---------------------------------------------------------------- 权限边界
# 无需鉴权的入口：仅登录/登出/状态自检与 favicon
PUBLIC = {
    ("GET", "/api/auth/status"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("GET", "/favicon.ico"),
}

# Agent Token 默认具备 propose：仅允许「取契约 + 校验 + 传原件 + 提交草稿」
AGENT_PROPOSE_WRITES = {
    "/api/agent/validate",
    "/api/agent/attachments",
    "/api/agent/proposals",
    "/api/cashflow/suggest",
}


def required_scope(method, path):
    if method in ("GET", "HEAD", "OPTIONS"):
        return "read"
    if path in AGENT_PROPOSE_WRITES:
        return "propose"
    # approve / reject / auto-post 等复核与处置动作属于人工管理员
    if path.startswith("/api/agent/"):
        return "admin"
    return "write"


AUTH_MESSAGES = {
    "AUTH_REQUIRED": "未登录或会话已过期，请先登录。浏览器请访问 / 登录；AI Agent 请在请求头带 "
                     "Authorization: Bearer <API Token> 或 X-API-Key: <API Token>"
                     "（凭证配置见 /api/agent/data-catalog 的 conventions.auth）",
    "AUTH_INVALID": "凭证无效：用户名/密码错误，或 API Token 不正确、已撤销",
    "FORBIDDEN": "当前凭证权限不足，无法执行此操作",
}


def auth_error(code, status=401, need=None):
    d = dict(ok=False, error=AUTH_MESSAGES[code], code=code)
    if need:
        p = principal() or {}
        d.update(required_scope=need, principal=p.get("name"),
                 role=p.get("role"), scopes=sorted(getattr(g, "scopes", set())))
    return jsonify(d), status


def guard():
    """app.before_request：统一拦截所有访问入口与接口。"""
    if not enabled():
        g.principal = None
        g.scopes = set(SCOPES)
        return None
    m, p = request.method, request.path
    if (m, p) in PUBLIC:
        g.principal, g.scopes = None, set()
        return None
    g.principal, bad = resolve()
    g.scopes = g.principal["scopes"] if g.principal else set()
    # 页面入口：未登录返回登录页；已登录放行到 app.index() 返回 index.html
    if m in ("GET", "HEAD") and (p == "/" or p == "/login"):
        if not g.principal:
            return login_page("AUTH_INVALID" if bad else "AUTH_REQUIRED")
        if p == "/login":
            return redirect("/")
        return None
    if not g.principal:
        return auth_error("AUTH_INVALID" if bad else "AUTH_REQUIRED", 401)
    need = required_scope(m, p)
    if need not in g.scopes:
        return auth_error("FORBIDDEN", 403, need)
    return None


def install(app):
    app.register_blueprint(bp)
    app.before_request(guard)


# ---------------------------------------------------------------- 鉴权接口
@bp.route("/status")
def api_status():
    p, bad = resolve() if enabled() else (None, False)
    st = load()
    return jsonify(ok=True, data=dict(
        auth_required=enabled(), authenticated=bool(p),
        name=(p or {}).get("name"), role=(p or {}).get("role"),
        principal_type=(p or {}).get("type"),
        scopes=sorted((p or {}).get("scopes", set())),
        session_hours=st["session_hours"],
        hint="Agent 请用 Authorization: Bearer <token> 或 X-API-Key: <token>；"
             "凭证配置见 /api/agent/data-catalog 的 conventions.auth"))


@bp.route("/login", methods=["POST"])
def api_login():
    body = request.get_json(force=True, silent=True) or {}
    name = str(body.get("username") or "").strip()
    pw = str(body.get("password") or "")
    st = load()
    u = next((x for x in st["users"] if x.get("name") == name), None)
    if not u or not verify_password(pw, u.get("hash", "")):
        return jsonify(ok=False, code="AUTH_INVALID",
                       error=AUTH_MESSAGES["AUTH_INVALID"]), 401
    exp = int(time.time()) + int(st["session_hours"] * 3600)
    resp = make_response(jsonify(ok=True, data=dict(
        name=name, role=u.get("role", "admin"),
        scopes=sorted(u.get("scopes") or SCOPES))))
    resp.set_cookie(COOKIE, _sign(name, exp),
                    max_age=int(st["session_hours"] * 3600),
                    httponly=True, samesite="Lax",
                    secure=_cookie_secure(), path="/")
    return resp


@bp.route("/logout", methods=["POST"])
def api_logout():
    resp = make_response(jsonify(ok=True, data=dict(logged_out=True)))
    resp.delete_cookie(COOKIE, path="/")
    return resp


# ---------------------------------------------------------------- 登录页
LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · 小企业账务系统</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:#2b3038;background:#f5f6f8}
.wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
.card{width:380px;background:#fff;border:1px solid #e8eaee;border-radius:12px;box-shadow:0 12px 40px rgba(30,40,60,.09);overflow:hidden}
.band{height:8px;background:linear-gradient(90deg,#ff7a45,#f0442c)}
.inner{padding:28px 30px 26px}
h1{margin:0;font-size:20px;letter-spacing:.5px}
.sub{color:#8b93a1;font-size:12px;margin-top:4px}
label{display:block;font-size:12px;color:#5b6472;margin:18px 0 6px}
input{width:100%;height:36px;padding:0 10px;border:1px solid #dfe3e9;border-radius:6px;font-size:14px;outline:none}
input:focus{border-color:#f3703c;box-shadow:0 0 0 3px rgba(243,112,60,.12)}
button{width:100%;height:38px;margin-top:22px;border:0;border-radius:6px;background:linear-gradient(90deg,#ff7a45,#f0442c);color:#fff;font-size:14px;font-weight:600;cursor:pointer}
button:hover{opacity:.92}.msg{display:none;margin-top:16px;padding:10px 12px;border-radius:6px;font-size:12px;line-height:1.6}
.msg.err{display:block;background:#fff2f0;color:#c0392b;border:1px solid #ffd6cf}
.msg.info{display:block;background:#f4f7fb;color:#5b6472;border:1px solid #e3e9f2}
.foot{margin-top:20px;padding-top:16px;border-top:1px solid #eef0f3;color:#98a0ad;font-size:11px;line-height:1.7}
code{background:#f3f5f8;padding:1px 4px;border-radius:3px}
</style></head><body><div class="wrap"><div class="card"><div class="band"></div><div class="inner">
<h1>小企业账务系统</h1><div class="sub">《小企业会计准则》口径 · 合规账内核 · 全量人工复核</div>
<form id="f"><label>用户名</label><input id="u" autocomplete="username" autofocus>
<label>密码</label><input id="p" type="password" autocomplete="current-password">
<button type="submit">登录</button></form>
<div class="msg" id="m"></div>
<div class="foot">AI Agent 无需登录：在请求头带 <code>Authorization: Bearer &lt;API Token&gt;</code>
或 <code>X-API-Key: &lt;API Token&gt;</code> 即可访问取数契约与提议接口。<br>
凭证配置与权限边界见 <code>/api/agent/data-catalog</code> 的 conventions.auth。</div>
</div></div></div>
<script>
var m=document.getElementById('m');
function show(t,c){m.textContent=t;m.className='msg '+c;}
var init='__CODE__';
if(init==='AUTH_INVALID')show('凭证无效：用户名/密码错误，或 API Token 不正确、已撤销','err');
else if(init==='AUTH_REQUIRED')show('未登录或会话已过期，请先登录','info');
document.getElementById('f').onsubmit=function(e){
  e.preventDefault();show('正在登录…','info');
  fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({username:document.getElementById('u').value,password:document.getElementById('p').value})})
  .then(function(r){return r.json().then(function(d){return {s:r.status,d:d};});})
  .then(function(x){if(x.s===200&&x.d.ok){location.href='/';}
    else{show((x.d&&x.d.error)||'登录失败','err');}})
  .catch(function(){show('无法连接服务，请稍后重试','err');});
};
</script></body></html>"""


def login_page(code="AUTH_REQUIRED"):
    return LOGIN_HTML.replace("__CODE__", code)
