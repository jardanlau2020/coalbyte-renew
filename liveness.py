#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每小时判活：/api/pelican/server 是否恢复。

只做两件事：
  1. 挂了 → 一天最多一条告警（last_alert_date）。
  2. 恢复了、且还在窗口内、且补证据次数没超 → dispatch 一轮 renew.yml 带 click=1。
     dispatch 成功那一刻发一条 TG，之后这个分支只写日志，不再发。

状态存在 .state/liveness.json，由 workflow 提交回仓库。
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone

REPO = os.environ.get("GITHUB_REPOSITORY", "jardanlau2020/coalbyte-renew")
GH = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
EMAIL = os.environ.get("EMAIL", "")
SID = (os.environ.get("SERVER_IDS") or "").split(",")[0].strip()
_ALL_IDS = [s.strip() for s in (os.environ.get("SERVER_IDS") or "").split(",") if s.strip()]
MIN_HOURS_LEFT = float(os.environ.get("MIN_HOURS_LEFT") or "72")
TG_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT = os.environ.get("TG_CHAT_ID") or ""
STATE = os.environ.get("STATE_PATH") or ".state/liveness.json"
MAX_EVIDENCE_ATTEMPTS = int(os.environ.get("MAX_EVIDENCE_ATTEMPTS") or "3")
TRIES = int(os.environ.get("LIVENESS_TRIES") or "5")
WAIT = float(os.environ.get("LIVENESS_WAIT") or "8")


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
    return {"evidence_attempts": 0, "last_alert_date": ""}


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


def api_alive(tries=TRIES, wait=WAIT):
    """任意一次 200 且 body 含 renewal 就算恢复。

    三态抖动（200 / curl(28) 超时 / 404 Server not found）下，「连续成功」是错判据：
    它会把真恢复误判成没恢复。读到一次就是能。
    """
    from curl_cffi import requests
    url = "https://coalbyte.com/api/pelican/server"
    attempts, last = [], "no attempt"
    for i in range(1, tries + 1):
        t0 = time.time()
        try:
            r = requests.get(url, params={"id": SID, "email": EMAIL},
                             impersonate="chrome", timeout=45)
            dt = time.time() - t0
            if r.status_code == 200 and "renewal" in r.text:
                renewal = (r.json().get("server") or {}).get("renewal") or {}
                if renewal.get("expiresAt"):
                    attempts.append(f"#{i} 200")
                    detail = (f"HTTP 200 {dt:.1f}s expiresAt={renewal.get('expiresAt')} "
                              f"remaining={renewal.get('remainingSeconds')}")
                    log(f"判活第 {i}/{tries} 次：{detail} -> 判定已恢复")
                    return True, detail, renewal, attempts
                last = f"HTTP 200 但 renewal 为空：{r.text[:120]}"
            else:
                last = f"HTTP {r.status_code} {dt:.1f}s {r.text[:120]}"
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:100]}"
        attempts.append(f"#{i} {'HTTP' if last.startswith('HTTP') else 'ERR'}")
        log(f"判活第 {i}/{tries} 次失败：{last}")
        if i < tries:
            time.sleep(wait)
    return False, last, {}, attempts


def remaining_hours(renewal):
    """剩余小时数。缺 remainingSeconds 就用 expiresAt 现算；两者都不可信 → None（不当作 0）。"""
    rs = renewal.get("remainingSeconds")
    if isinstance(rs, (int, float)):
        return rs / 3600.0
    exp = renewal.get("expiresAt")
    try:
        dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
    except Exception as exc:
        log(f"remainingSeconds 缺失且 expiresAt 解析失败：{exp!r} {type(exc).__name__}: {exc}")
        return None


def main():
    if len(_ALL_IDS) > 1:
        log(f"注意：liveness 只盯第一台 {SID}；其余 {_ALL_IDS[1:]} 不参与判活")
    st = load_state()
    st.setdefault("evidence_attempts", 0)
    alive, detail, renewal, attempts = api_alive()
    log(f"alive={alive} detail={detail} attempts={attempts}")

    if not alive:
        today = date.today().isoformat()
        if st.get("last_alert_date") == today:
            log("今天已告警过，静默")
            return 0
        tg(f"⚠️ CoalByte 只读接口仍不可用\n"
           f"{TRIES} 次尝试：{' / '.join(attempts)}\n最后一次：{detail}\n"
           f"接口恢复后会自动补一次续期验证，不需要你做任何事。\n今天只发这一条。")
        st["last_alert_date"] = today
        save_state(st)
        return 0

    # 恢复之后的三种处置，都不再每小时发 TG
    if st["evidence_attempts"] >= MAX_EVIDENCE_ATTEMPTS:
        log(f"接口已恢复（{detail}），但补证据已尝试 {st['evidence_attempts']} 次达上限，不再触发")
        return 0

    remaining_h = remaining_hours(renewal)
    if remaining_h is None:
        log("接口恢复但剩余时间读不出来：不消费次数、不 dispatch")
        today = date.today().isoformat()
        if st.get("last_alert_date") != today:
            tg(f"⚠️ CoalByte 接口恢复，但剩余时间字段读不出来\n{detail}\n"
               f"本轮不 dispatch（不白烧补证据额度）\n今天只发这一条。")
            st["last_alert_date"] = today
            save_state(st)
        return 0

    if remaining_h > MIN_HOURS_LEFT:
        log(f"接口已恢复（{detail}），但剩余 {remaining_h:.1f}h > {MIN_HOURS_LEFT}h，"
            f"没进窗口：不消费次数、不 dispatch，等下一小时")
        return 0

    log(f"接口恢复且在窗口内（剩余 {remaining_h:.1f}h），dispatch 一轮 CLICK=1 补证据")
    code, b = gh("POST", f"/repos/{REPO}/actions/workflows/renew.yml/dispatches",
                 {"ref": "main", "inputs": {"click": "1"}})
    log(f"dispatch -> {code}")
    st["evidence_attempts"] = st["evidence_attempts"] + 1
    st["evidence_last_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(st)

    if code not in (204, 201):
        tg(f"❌ CoalByte 接口恢复了，但 dispatch 失败（第 {st['evidence_attempts']}/"
           f"{MAX_EVIDENCE_ATTEMPTS} 次）：{code} {str(b)[:200]}")
        return 1

    tg(f"🔔 CoalByte 接口恢复且在窗口内，已触发点击验证（CLICK=1）\n"
       f"{detail}\n尝试序列：{' / '.join(attempts)}\n"
       f"第 {st['evidence_attempts']}/{MAX_EVIDENCE_ATTEMPTS} 次；"
       f"到上限后不再触发。去 Actions 看最新一次运行。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
