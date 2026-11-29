#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每小时判活：/api/pelican/server 是否恢复。

只做两件事：
  1. 挂了 → 一天最多一条告警。
  2. 恢复了，且还没补过证据 → dispatch 一轮 renew.yml 且 CLICK=1，然后落 flag，永不再点。

状态存在 .state/liveness.json，由 workflow 提交回仓库。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

REPO = os.environ.get("GITHUB_REPOSITORY", "jardanlau2020/coalbyte-renew")
GH = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
EMAIL = os.environ.get("EMAIL", "")
SID = (os.environ.get("SERVER_IDS") or "").split(",")[0].strip()
TG_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT = os.environ.get("TG_CHAT_ID") or ""
STATE = os.environ.get("STATE_PATH") or ".state/liveness.json"


def log(m):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {m}", flush=True)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            return d
    except FileNotFoundError:
        log(f"状态文件不存在，按初始值处理: {STATE}")
    except Exception as exc:
        log(f"状态文件读取失败 {type(exc).__name__}: {exc}")
    return {"evidence_done": False, "last_alert_date": ""}


def save_state(d):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def tg(text):
    if not TG_TOKEN or not TG_CHAT:
        log("Telegram 未配置，跳过")
        return
    try:
        body = json.dumps({"chat_id": TG_CHAT, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                     data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()
        log("TG 已发送")
    except Exception as exc:
        log(f"TG 发送失败 {type(exc).__name__}: {exc}")


def gh(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method, headers={
        "Authorization": "Bearer " + GH, "Accept": "application/vnd.github+json",
        "User-Agent": "xl", "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            t = r.read().decode()
            return r.status, (json.loads(t) if t.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:200]


def api_alive(tries=5, wait=8):
    """任意一次 200 且 body 含 renewal 就算恢复。

    实测这个接口三态交替（同一分钟内 200 / curl(28) 超时 / 404 Server not found），
    所以「连续成功」是错的判据——它会把真恢复误判成没恢复。
    判活只回答一个问题：现在这一刻能不能读到数据。读到一次就是能。
    """
    from curl_cffi import requests
    url = "https://coalbyte.com/api/pelican/server"
    attempts = []
    last = "no attempt"
    for i in range(1, tries + 1):
        t0 = time.time()
        try:
            r = requests.get(url, params={"id": SID, "email": EMAIL},
                             impersonate="chrome", timeout=45)
            dt = time.time() - t0
            if r.status_code == 200 and "renewal" in r.text:
                try:
                    ren = (r.json().get("server") or {}).get("renewal") or {}
                    detail = (f"HTTP 200 {dt:.1f}s expiresAt={ren.get('expiresAt')} "
                              f"remaining={ren.get('remainingSeconds')}")
                except Exception as exc:
                    detail = f"HTTP 200 {dt:.1f}s（renewal 解析失败 {type(exc).__name__}: {exc}）"
                attempts.append(f"#{i} 200")
                log(f"判活第 {i}/{tries} 次：{detail} -> 判定已恢复")
                return True, detail, attempts
            last = f"HTTP {r.status_code} {dt:.1f}s {r.text[:120]}"
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:100]}"
        attempts.append(f"#{i} {'HTTP' if last.startswith('HTTP') else 'ERR'}")
        log(f"判活第 {i}/{tries} 次失败：{last}")
        if i < tries:
            time.sleep(wait)
    return False, last, attempts


def main():
    st = load_state()
    alive, detail, attempts = api_alive(tries=5, wait=8)
    log(f"alive={alive} detail={detail} attempts={attempts}")

    if not alive:
        today = date.today().isoformat()
        if st.get("last_alert_date") == today:
            log("今天已告警过，静默")
            return 0
        tg(f"⚠️ CoalByte 只读接口仍不可用\n"
           f"5 次尝试：{' / '.join(attempts)}\n"
           f"最后一次：{detail}\n"
           f"接口恢复后会自动补一次续期验证，不需要你做任何事。\n"
           f"今天只发这一条。")
        st["last_alert_date"] = today
        save_state(st)
        return 0

    if st.get("evidence_done"):
        log("接口已恢复，但补证据那一轮已经跑过，不再重复触发")
        tg(f"✅ CoalByte 只读接口已恢复\n{detail}\n补证据那一轮之前已跑过，不再触发。")
        return 0

    log("接口恢复，dispatch 一轮 CLICK=1 补证据")
    code, b = gh("POST", f"/repos/{REPO}/actions/workflows/renew.yml/dispatches",
                 {"ref": "main", "inputs": {"click": "1"}})
    log(f"dispatch -> {code}")
    if code not in (204, 201):
        tg(f"❌ CoalByte 接口恢复了，但 dispatch 失败：{code} {str(b)[:200]}")
        return 1

    st["evidence_done"] = True
    st["evidence_dispatched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(st)
    tg(f"🔔 CoalByte 接口恢复，已触发一轮点击验证（CLICK=1）\n"
       f"{detail}\n尝试序列：{' / '.join(attempts)}\n"
       f"去 Actions 看 CoalByte Renewal Probe 最新一次运行。只跑这一轮。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
