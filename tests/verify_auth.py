#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""登录鉴权与 AI Agent 接入的自动化验证。

自包含：在临时数据目录启动一份独立服务，不触碰任何现网账套：

  python3 tests/verify_auth.py

覆盖：登录页/登录/登出、鉴权失败提示、API Token 非交互取数与提议、
权限边界（read/propose/write/admin）、审计链主体注入、契约兼容与回滚开关。
"""
import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
ADMIN_PW = "Admin#Verify2026"
TOKEN = "TokAgent#Verify2026"
TOKEN_NAME = "agent-01"

PASS = []
FAIL = []


def check(cond, msg):
    (PASS if cond else FAIL).append(msg)
    print(("  PASS  " if cond else "  FAIL  ") + msg)
    return bool(cond)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def opener(jar=None):
    handlers = [urllib.request.ProxyHandler({})]
    if jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(jar))
    return urllib.request.build_opener(*handlers)


def call(op, url, method="GET", body=None, headers=None, raw=False):
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with op.open(req, timeout=15) as r:
            b = r.read()
            return r.status, (b if raw else json_or_text(b)), dict(r.headers)
    except urllib.error.HTTPError as e:
        b = e.read()
        return e.code, (b if raw else json_or_text(b)), dict(e.headers)


def json_or_text(b):
    try:
        return json.loads(b.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return b.decode("utf-8", "replace")


def start(port, data_dir, env_extra=None):
    env = dict(os.environ)
    env.update(LEDGER_BASE=data_dir, LEDGER_HOST="127.0.0.1", LEDGER_PORT=str(port),
               LEDGER_ADMIN_PASSWORD=ADMIN_PW,
               LEDGER_API_TOKENS="%s:%s" % (TOKEN_NAME, TOKEN),
               LEDGER_AUTH_REQUIRED="true", PYTHONIOENCODING="utf-8")
    if env_extra:
        env.update(env_extra)
    log = open(os.path.join(data_dir, "server.log"), "w", encoding="utf-8")
    p = subprocess.Popen([PY, "app.py"], cwd=ROOT, env=env,
                         stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    for _ in range(60):
        if p.poll() is not None:
            raise RuntimeError("服务提前退出，日志：%s" % log.name)
        try:
            s, _, _ = call(opener(), base + "/api/auth/status")
            if s == 200:
                return p, base
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("服务启动超时，日志：%s" % log.name)


def payload():
    return dict(
        idempotency_key="AUTH-VERIFY-001", vdate="2026-12-19", word="记",
        maker="forged-maker",  # 故意与凭证主体不同，用于验证主体覆盖
        entries=[
            dict(summary="鉴权验证收款", account_code="1001",
                 debit="100.00", credit="0.00", cashflow_item="CF02"),
            dict(summary="鉴权验证收款", account_code="3001",
                 debit="0.00", credit="100.00"),
        ])


def main():
    data = tempfile.mkdtemp(prefix="ledger-auth-test-")
    # 服务运行时从数据目录读取这两份文件
    for f in ("accounts.csv", "index.html"):
        open(os.path.join(data, f), "wb").write(open(os.path.join(ROOT, f), "rb").read())
    port = free_port()
    print("临时数据目录:", data, "| 端口:", port)
    p, base = start(port, data)
    anon = opener()                       # 无 cookie、无 Token
    agent = opener()                      # 纯 Token 通道（非交互）
    browser = opener(http.cookiejar.CookieJar())  # 浏览器会话
    AH = {"Authorization": "Bearer " + TOKEN}
    XK = {"X-API-Key": TOKEN}

    try:
        print("\n[A] 未登录 / 无凭证的入口保护")
        s, body, _ = call(anon, base + "/")
        check(s == 200 and "登录" in str(body) and 'id="main"' not in str(body),
              "GET / 返回登录页而非 SPA 首页")
        for path in ("/api/status", "/api/agent/data-catalog", "/api/export/accounts",
                     "/api/reports/balance-sheet", "/api/vouchers"):
            s, body, _ = call(anon, base + path)
            check(s == 401 and isinstance(body, dict) and body.get("code") == "AUTH_REQUIRED",
                  "无凭证 GET %s → 401 AUTH_REQUIRED" % path)
        s, body, _ = call(anon, base + "/api/auth/status")
        d = (body or {}).get("data", {}) if isinstance(body, dict) else {}
        check(s == 200 and d.get("auth_required") is True and d.get("authenticated") is False,
              "GET /api/auth/status 公开自检：需鉴权、未登录")
        s, body, _ = call(anon, base + "/api/auth/status", "POST")
        check((s == 401 and isinstance(body, dict)
               and body.get("code") == "AUTH_REQUIRED") or s == 405,
              "公开端点不误开写方法（POST 需鉴权或 405）")

        print("\n[B] 登录失败提示")
        for name, pw in (("admin", "wrong-password"), ("ghost", ADMIN_PW)):
            s, body, _ = call(anon, base + "/api/auth/login", "POST",
                              dict(username=name, password=pw))
            check(s == 401 and isinstance(body, dict) and body.get("code") == "AUTH_INVALID",
                  "错误凭证 %s → 401 AUTH_INVALID" % name)

        print("\n[C] 浏览器登录流程")
        s, body, hdrs = call(browser, base + "/api/auth/login", "POST",
                             dict(username="admin", password=ADMIN_PW))
        check(s == 200 and isinstance(body, dict) and body.get("ok") is True,
              "正确密码登录成功")
        check("ledger_session" in (hdrs.get("Set-Cookie") or ""),
              "下发 ledger_session cookie")
        s, body, _ = call(browser, base + "/api/auth/status")
        d = (body or {}).get("data", {}) if isinstance(body, dict) else {}
        check(d.get("authenticated") is True and d.get("name") == "admin"
              and d.get("principal_type") == "user"
              and set(d.get("scopes") or []) == {"read", "propose", "write", "admin"},
              "status 显示管理员主体与 4 项 scope")
        s, body, _ = call(browser, base + "/")
        check(s == 200 and 'id="main"' in str(body), "登录后 GET / 返回 SPA 首页")
        s, body, _ = call(browser, base + "/api/status")
        check(s == 200 and isinstance(body, dict) and body.get("ok") is True,
              "登录后只读接口可访问")
        s, body, _ = call(browser, base + "/api/export/balance-sheet", raw=False)
        check(s == 200, "登录后导出通道可访问")
        s, body, _ = call(browser, base + "/api/agent/proposals/99999/approve", "POST", {})
        check(s == 404, "管理员 admin scope 通过（不存在提议 → 404 而非 403）")

        print("\n[D] 契约与端点清单兼容")
        s, body, _ = call(agent, base + "/api/agent/data-catalog", headers=AH)
        cat = (body or {}).get("data", {}) if isinstance(body, dict) else {}
        check(s == 200 and cat.get("schema_version") == "1.3",
              "Token 可取契约，schema_version=1.3")
        paths = [e["path"] for e in cat.get("endpoints", [])]
        check(len(paths) == 28, "契约端点共 28 个（既有 27 + 新增 /api/auth/status）")
        legacy = [
            "/api/agent/data-catalog", "/api/agent/schema", "/api/status", "/api/dashboard",
            "/api/accounts", "/api/openings", "/api/books", "/api/books/current", "/api/periods",
            "/api/settings", "/api/settings/schema", "/api/reports/trial-balance",
            "/api/reports/general-ledger", "/api/reports/subsidiary", "/api/reports/balance-sheet",
            "/api/reports/income-statement", "/api/reports/cash-flow", "/api/vouchers",
            "/api/vouchers/<vid>", "/api/cashflow/items", "/api/cashflow/unclassified",
            "/api/agent/audit", "/api/agent/audit/verify", "/api/agent/precedents",
            "/api/agent/proposals", "/api/export/<kind>", "/api/export/all",
        ]
        check(all(x in paths for x in legacy), "既有 27 条端点路径未改动")
        check("/api/auth/status" in paths, "新增公开自检端点已登记")
        codes = cat.get("error_codes", {})
        check(all(x in codes.get("other_codes", []) for x in
                  ("AUTH_REQUIRED", "AUTH_INVALID", "FORBIDDEN")),
              "error_codes 增加三个鉴权码")
        ac = cat.get("auth", {})
        check(bool(ac) and "credential_config" in ac and "scopes" in ac
              and "boundaries" in ac and "failures" in ac,
              "契约含 auth 段（凭证配置/权限边界/失败提示）")
        check("LEDGER_API_TOKENS" in json.dumps(ac, ensure_ascii=False),
              "auth 段给出凭证配置环境变量")
        check(cat.get("runtime", {}).get("auth", {}).get("principal_type") == "token",
              "runtime.auth 快照反映 Token 主体")
        check("Authorization: Bearer" in cat.get("conventions", {}).get("auth", ""),
              "conventions.auth 描述双通道与 Token 用法")
        check("鉴权" in (cat.get("write_workflow", {}).get("steps") or [""])[0],
              "write_workflow 首步为鉴权说明")

        print("\n[E] AI Agent 非交互接入（无 cookie，纯 Token）")
        s, body, _ = call(agent, base + "/api/auth/status", headers=AH)
        d = (body or {}).get("data", {}) if isinstance(body, dict) else {}
        check(d.get("authenticated") is True and d.get("name") == TOKEN_NAME
              and d.get("principal_type") == "token"
              and set(d.get("scopes") or []) == {"read", "propose"},
              "Bearer Token 自检：agent 主体，read+propose")
        s, body, _ = call(agent, base + "/api/agent/schema", headers=XK)
        check(s == 200 and isinstance(body, dict) and body.get("ok") is True,
              "X-API-Key 同样可非交互取提交契约")
        readonly = [
            "/api/status", "/api/dashboard", "/api/accounts", "/api/openings",
            "/api/books", "/api/books/current", "/api/settings", "/api/settings/schema",
            "/api/periods", "/api/reports/trial-balance", "/api/reports/general-ledger",
            "/api/reports/subsidiary", "/api/reports/balance-sheet",
            "/api/reports/income-statement", "/api/reports/cash-flow",
            "/api/cashflow/items", "/api/cashflow/unclassified", "/api/vouchers",
            "/api/agent/precedents", "/api/agent/audit", "/api/agent/audit/verify",
        ]
        ok_all = True
        for i, path in enumerate(readonly):
            s, body, _ = call(agent, base + path, headers=AH if i % 2 == 0 else XK)
            if s != 200:
                ok_all = False
                print("       ", path, "->", s)
        check(ok_all, "21 个既有只读端点用 Token 全部 200（Bearer/X-API-Key 交替）")
        s, body, _ = call(agent, base + "/api/export/trial-balance?format=json", headers=AH)
        check(s == 200 and isinstance(body, dict) and body.get("ok") is True
              and body.get("format") == "json",
              "机读导出通道 ?format=json 用 Token 可访问")
        s, body, _ = call(agent, base + "/api/export/all?include_machine=csv",
                          headers=AH, raw=True)
        check(s == 200 and isinstance(body, bytes) and body[:2] == b"PK",
              "ZIP 打包导出用 Token 可访问")

        print("\n[F] 权限边界：propose 可写、write/admin 拒绝")
        s, body, _ = call(agent, base + "/api/agent/validate", "POST", {}, headers=AH)
        check(s in (200, 422), "POST /api/agent/validate 通过 propose（非 401/403）")
        s, body, _ = call(agent, base + "/api/agent/proposals", "POST", payload(), headers=AH)
        check(s in (201, 422), "POST /api/agent/proposals 通过 propose（非 401/403）")
        created = s == 201
        forbidden = [
            ("PUT", "/api/settings"),
            ("POST", "/api/periods/2026-12/close"),
            ("POST", "/api/agent/proposals/1/approve"),
            ("POST", "/api/agent/proposals/1/reject"),
            ("POST", "/api/accounts"),
            ("POST", "/api/books/default/switch"),
        ]
        for m, path in forbidden:
            s, body, _ = call(agent, base + path, m, {}, headers=AH)
            check(s == 403 and isinstance(body, dict) and body.get("code") == "FORBIDDEN"
                  and body.get("required_scope") in ("write", "admin"),
                  "Token 越权 %s %s → 403 FORBIDDEN(带 required_scope)" % (m, path))
        for hdr_name, hdr in (("无效 Bearer", {"Authorization": "Bearer not-a-real-token"}),
                              ("无效 X-API-Key", {"X-API-Key": "not-a-real-token"})):
            s, body, _ = call(agent, base + "/api/status", headers=hdr)
            check(s == 401 and isinstance(body, dict) and body.get("code") == "AUTH_INVALID",
                  "%s → 401 AUTH_INVALID" % hdr_name)

        print("\n[G] 审计链主体注入与真实身份职责分离")
        if created:
            s, body, _ = call(agent, base + "/api/agent/audit", headers=AH)
            rows = (body or {}).get("data", []) if isinstance(body, dict) else []
            check(any(r.get("action") == "submit" and r.get("actor") == TOKEN_NAME
                      for r in rows),
                  "submit 审计链 actor = Token 主体（不是报文里的 forged-maker）")
            s, body, _ = call(agent, base + "/api/agent/proposals", headers=AH)
            rows = (body or {}).get("data", []) if isinstance(body, dict) else []
            check(any(r.get("agent") == TOKEN_NAME for r in rows),
                  "提议制单人 agent = Token 主体")
            s, body, _ = call(browser, base + "/api/agent/proposals", headers={})
            rows = (body or {}).get("data", []) if isinstance(body, dict) else []
            pid = rows[0]["id"] if rows else None
            if pid:
                s, body, _ = call(browser, base + "/api/agent/proposals/%d/approve" % pid,
                                  "POST", dict(reviewer="forged-reviewer"))
                check(s == 200 and isinstance(body, dict) and body.get("ok") is True,
                      "管理员批准通过：reviewer=admin 与 maker=agent-01 分离（G09 真实生效）")
                s, body, _ = call(browser, base + "/api/agent/audit")
                rows = (body or {}).get("data", []) if isinstance(body, dict) else []
                check(any(r.get("action") in ("approve+post", "approve")
                          and r.get("actor") == "admin" for r in rows),
                      "approve 审计链 actor = 登录管理员")
        else:
            check(False, "提议未创建，跳过主体注入验证（见上方闸门失败原因）")

        print("\n[H] 登出")
        s, body, _ = call(browser, base + "/api/auth/logout", "POST", {})
        check(s == 200, "POST /api/auth/logout 成功")
        s, body, _ = call(browser, base + "/api/status")
        check(s == 401 and isinstance(body, dict) and body.get("code") == "AUTH_REQUIRED",
              "登出后接口回到 401 AUTH_REQUIRED")
        s, body, _ = call(agent, base + "/api/status", headers=AH)
        check(s == 200, "登出不影响 Token 通道")

        print("\n[I] 凭证管理工具 authctl.py")
        r = subprocess.run([PY, "authctl.py", "status"], cwd=ROOT,
                           env=dict(os.environ, LEDGER_BASE=data),
                           capture_output=True, text=True, timeout=30)
        out = (r.stdout or "") + (r.stderr or "")
        check(r.returncode == 0 and TOKEN_NAME in out and "admin" in out and TOKEN not in out,
              "authctl status 列出凭证且不泄露 Token 明文")

        print("\n[J] 回滚开关 LEDGER_AUTH_REQUIRED=false")
        data2 = tempfile.mkdtemp(prefix="ledger-auth-off-")
        for f in ("accounts.csv", "index.html"):
            open(os.path.join(data2, f), "wb").write(open(os.path.join(ROOT, f), "rb").read())
        p2, base2 = start(free_port(), data2, dict(LEDGER_AUTH_REQUIRED="false"))
        try:
            off = opener()
            s, body, _ = call(off, base2 + "/api/status")
            check(s == 200 and isinstance(body, dict) and body.get("ok") is True,
                  "关闭鉴权后无凭证可访问接口（旧版行为）")
            s, body, _ = call(off, base2 + "/")
            check(s == 200 and 'id="main"' in str(body),
                  "关闭鉴权后 GET / 直接返回 SPA 首页")
            s, body, _ = call(off, base2 + "/api/auth/status")
            d = (body or {}).get("data", {}) if isinstance(body, dict) else {}
            check(d.get("auth_required") is False, "status 反映鉴权已关闭")
        finally:
            p2.terminate()
            try:
                p2.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p2.kill()
    finally:
        p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()

    print("\n" + "=" * 62)
    print("结果: %d PASS / %d FAIL" % (len(PASS), len(FAIL)))
    if FAIL:
        for x in FAIL:
            print("  FAIL:", x)
        print("服务日志:", os.path.join(data, "server.log"))
        return 1
    print("登录流程与 AI Agent 非交互接入均正常 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
