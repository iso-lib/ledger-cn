#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""凭证管理工具：管理 LEDGER_BASE/auth.json 中的用户密码与 Agent API Token。

  python3 authctl.py status
  python3 authctl.py set-password admin '新密码'
  python3 authctl.py add-token agent-01 --scopes read,propose
  python3 authctl.py revoke-token agent-01

明文 Token 只在创建时打印一次；auth.json 中仅保存哈希。
"""
import argparse
import getpass
import os
import secrets
import sys

import auth


def cmd_status(a):
    st = auth.load()
    print("auth.json      :", auth.FILE)
    print("鉴权启用       :", "是" if auth.enabled() else "否 (LEDGER_AUTH_REQUIRED=false)")
    print("会话时长(小时) :", st["session_hours"])
    print("用户 (%d):" % len(st["users"]))
    for u in st["users"]:
        print("  - %s  role=%s  scopes=%s" % (u["name"], u.get("role"),
                                              ",".join(u.get("scopes") or [])))
    print("API Token (%d):" % len(st["tokens"]))
    for t in st["tokens"]:
        print("  - %s  role=%s  scopes=%s  actor=%s  source=%s" %
              (t["name"], t.get("role"), ",".join(t.get("scopes") or []),
               t.get("actor") or t["name"], t.get("managed") or "authctl"))
    if os.path.exists(auth.INIT_FILE):
        print("初始密码文件   :", auth.INIT_FILE, "（登录后建议删除）")
    return 0


def cmd_set_password(a):
    st = auth.load()
    pw = a.password
    if pw is None:
        pw = getpass.getpass("新密码: ")
        if getpass.getpass("再输一次: ") != pw:
            print("两次输入不一致", file=sys.stderr)
            return 1
    u = next((x for x in st["users"] if x.get("name") == a.name), None)
    if u:
        u["hash"] = auth.hash_password(pw)
        verb = "已更新"
    else:
        st["users"].append(dict(name=a.name, role=a.role,
                                scopes=list(auth.SCOPES), hash=auth.hash_password(pw)))
        verb = "已创建"
    auth.save()
    print("%s用户 %s 的密码" % (verb, a.name))
    return 0


def cmd_add_token(a):
    st = auth.load()
    if any(t.get("name") == a.name for t in st["tokens"]):
        print("同名 Token 已存在，请先 revoke-token", file=sys.stderr)
        return 1
    scopes = [x.strip() for x in a.scopes.split(",") if x.strip()]
    bad = [x for x in scopes if x not in auth.SCOPES]
    if bad:
        print("无效 scope: %s；可选 %s" % (",".join(bad), ",".join(auth.SCOPES)), file=sys.stderr)
        return 1
    tok = a.token or secrets.token_urlsafe(24)
    st["tokens"].append(dict(name=a.name, role="agent", hash=auth.token_hash(tok),
                             scopes=scopes or list(auth.DEFAULT_AGENT_SCOPES),
                             actor=a.actor or a.name, managed="authctl"))
    auth.save()
    print("已创建 API Token（明文只显示这一次，请妥善保存）")
    print("  name   :", a.name)
    print("  token  :", tok)
    print("  scopes :", ",".join(scopes or auth.DEFAULT_AGENT_SCOPES))
    print("  用法   : curl -H 'Authorization: Bearer %s' http://<host>:8080/api/agent/data-catalog" % tok)
    return 0


def cmd_revoke_token(a):
    st = auth.load()
    n = len(st["tokens"])
    st["tokens"] = [t for t in st["tokens"] if t.get("name") != a.name]
    if len(st["tokens"]) == n:
        print("未找到 Token:", a.name, file=sys.stderr)
        return 1
    auth.save()
    print("已撤销 Token:", a.name)
    return 0


def main():
    p = argparse.ArgumentParser(description="小企业账务系统凭证管理")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    q = sub.add_parser("set-password", help="创建/修改登录密码")
    q.add_argument("name")
    q.add_argument("password", nargs="?")
    q.add_argument("--role", default="admin")
    q.set_defaults(fn=cmd_set_password)
    q = sub.add_parser("add-token", help="生成 Agent API Token")
    q.add_argument("name")
    q.add_argument("--scopes", default="read,propose")
    q.add_argument("--actor", default=None)
    q.add_argument("--token", default=None, help="指定明文 Token（缺省随机生成）")
    q.set_defaults(fn=cmd_add_token)
    q = sub.add_parser("revoke-token", help="撤销 API Token")
    q.add_argument("name")
    q.set_defaults(fn=cmd_revoke_token)
    a = p.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
