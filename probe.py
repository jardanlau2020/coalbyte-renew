#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CoalByte 续期：探测 → （可选）点击 → 核实

默认 CLICK=0：只判定 + 提醒人来点，不发任何续期请求。
CLICK=1：只用于补「点击链路」的证据，一次为限。

口径（2026-11-29 大麻成复核后定稿）
------------------------------------
1. 只读探针读 expiresAt / remainingSeconds / canRenew，多次重试，且**总时限 120s**。
   200 但 renewal 为空 → 按「探针不可用」处理，不能算剩余 0。
2. 三态抖动（200 / curl(28) 超时 / 404 Server not found）下，失败原因原样上报。
3. 三条门槛都过才动：remaining ≤ MIN_HOURS_LEFT、canRenew 为真、入口可见可点。
4. 事后读数不可用 → 单列 after_unavailable，**不许写成「点了但到期时间没变」**。
5. 每个 except 打类型+原文；失败拆档：未匹配 / 点不动 / 事后读不到 / 点了没生效。
"""

import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone

from curl_cffi import requests

BASE = os.environ.get("COAL_BASE_URL", "https://coalbyte.com").rstrip("/")
EMAIL = (os.environ.get("EMAIL") or os.environ.get("CB_EMAIL") or "").strip()
SERVER_IDS = [s.strip() for s in (os.environ.get("SERVER_IDS") or "").split(",") if s.strip()]
PASSWORD = os.environ.get("CB_PASSWORD") or ""
MIN_HOURS_LEFT = float(os.environ.get("MIN_HOURS_LEFT") or "72")
COOLDOWN_H = float(os.environ.get("ALERT_COOLDOWN_HOURS") or "12")
STATE_FILE = os.environ.get("STATE_FILE") or "renew_state.json"
DIAG_DIR = os.environ.get("DIAG_DIR") or "diag"
HEADLESS = (os.environ.get("HEADLESS") or "1").lower() not in ("0", "false", "no")
DO_CLICK = (os.environ.get("CLICK") or "0").lower() in ("1", "true", "yes")
TG_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT = os.environ.get("TG_CHAT_ID") or ""
READ_BUDGET_S = float(os.environ.get("READ_BUDGET_S") or "120")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SUPA = "https://qkizsksiasriyrifkimk.supabase.co"
SUPA_REF = "qkizsksiasriyrifkimk"
SUPA_ANON = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InFraXpza3NpYXNyaXlyaWZraW1rIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODc1MDM3NjEsImV4cCI6MjEwMzA3OTc2MX0."
    "hJSzbl1YtMiaSQr0lKc5pS-ey6eomF9nirpPfZF9qLc")

TRIGGER_RE = re.compile(r"Renew Server|Reînnoiește Serverul|Extend Server", re.I)
CONFIRM_RE = re.compile(r"Confirm Renewal|Confirmă Reînnoirea", re.I)
OVERLAY_TEXTS = ("GOT IT, CONTINUE", "AM ÎNȚELES, CONTINUĂ")

DIAG = {"sid": None, "trigger_debug": [], "buttons": [], "stages": [],
        "renew_calls": [], "screenshots": []}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def mask(email):
    if not email or "@" not in email:
        return (email[:2] + "****") if email else "-"
    name, domain = email.split("@", 1)
    return f"{name[:2]}****{name[-2:]}@{domain}" if len(name) > 4 else f"{name}@{domain}"


def save_diag():
    try:
        os.makedirs(DIAG_DIR, exist_ok=True)
        with open(os.path.join(DIAG_DIR, "probe_diag.json"), "w", encoding="utf-8") as fh:
            json.dump(DIAG, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except Exception as exc:
        log(f"诊断落盘失败 {type(exc).__name__}: {exc}")


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data.get("servers"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"状态文件读取失败，按空处理: {type(exc).__name__}: {exc}")
    return {"servers": {}}


def save_state(state):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def hours_since(iso_text):
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except Exception as exc:
        log(f"时间解析失败 {iso_text!r}: {type(exc).__name__}: {exc}")
        return None


def cooled(rec):
    """冷却判定。解析失败（时钟戳坏了）按「未冷却」处理并记日志——宁可报一次，也不要静默。"""
    last = rec.get("last_alert_at")
    if not last:
        return False
    h = hours_since(last)
    if h is None:
        log(f"last_alert_at 解析失败（{last!r}），按未冷却处理")
        return False
    return h < COOLDOWN_H


def mark_alert(rec):
    rec["last_alert_at"] = datetime.now(timezone.utc).isoformat()


def read_live(sid, tries=5, wait=8, budget=READ_BUDGET_S):
    """只读探针。返回 (renewal|None, 最后一次失败原因)。

    总时限 budget 秒，超了立刻收手——避免单台吃掉整个 job 的时间预算。
    200 但 renewal 为空按不可用处理：不能把「读不到」当成「剩余 0 天」。
    """
    deadline = time.time() + budget
    last = "no attempt"
    for i in range(1, tries + 1):
        left = deadline - time.time()
        if left < 8:
            last = f"budget exhausted after {i-1} tries ({budget:.0f}s)"
            log(f"[{sid}] 探针总时限用尽：{last}")
            break
        timeout = max(8, min(45, left - 2))
        try:
            r = requests.get(f"{BASE}/api/pelican/server", params={"id": sid, "email": EMAIL},
                             impersonate="chrome", timeout=timeout)
            if r.status_code == 200:
                renewal = ((r.json().get("server") or {}).get("renewal")) or {}
                if renewal.get("expiresAt"):
                    return renewal, "ok"
                last = f"HTTP 200 但 renewal 为空：{r.text[:120]}"
            else:
                last = f"HTTP {r.status_code}: {r.text[:120]}"
            log(f"[{sid}] 探针第 {i}/{tries} 次：{last}")
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:100]}"
            log(f"[{sid}] 探针第 {i}/{tries} 次异常：{last}")
        if i < tries:
            time.sleep(wait)
    return None, last


def site_health():
    out = {}
    for path in ("/api/maintenance", "/en/login"):
        try:
            out[path] = requests.get(BASE + path, impersonate="chrome", timeout=20).status_code
        except Exception as exc:
            out[path] = type(exc).__name__
    return out


def supa_login(email, password):
    try:
        r = requests.post(f"{SUPA}/auth/v1/token?grant_type=password",
                          headers={"apikey": SUPA_ANON, "Content-Type": "application/json"},
                          json={"email": email, "password": password},
                          impersonate="chrome", timeout=45)
    except Exception as exc:
        return None, f"Supabase 请求异常 {type(exc).__name__}: {exc}"
    if r.status_code != 200:
        return None, f"Supabase 登录 HTTP {r.status_code}: {r.text[:200]}"
    return r.json(), None


def find_trigger(page):
    debug = []
    strategies = [
        ("get_by_role_button", lambda: page.get_by_role("button", name=TRIGGER_RE)),
        ("get_by_text", lambda: page.get_by_text(TRIGGER_RE)),
        ("css_button_has_text", lambda: page.locator('button:has-text("Renew Server")')),
        ("css_any_text", lambda: page.locator('[role="button"]:has-text("Renew Server")')),
    ]
    for name, fn in strategies:
        try:
            loc = fn()
            n = loc.count()
            debug.append(f"{name}: count={n}")
            log(f"  选择器 {name} count={n}")
            if n:
                DIAG["trigger_debug"] = debug
                return loc.first, debug, name
        except Exception as exc:
            debug.append(f"{name}: EXC {type(exc).__name__}: {exc}")
            log(f"  选择器 {name} 抛错：{type(exc).__name__}: {exc}")
    DIAG["trigger_debug"] = debug
    return None, debug, None


def renew_with_browser(sid, email, password):
    from playwright.sync_api import sync_playwright

    res = {"stage": "start", "matched": 0, "clicked": False, "dialog": False,
           "turnstile": False, "http": None, "body": "", "error": "", "selector": "",
           "visible": None, "enabled": None}

    sess, err = supa_login(email, password)
    if err:
        res.update(stage="login", error=err)
        return res
    log(f"Supabase 登录成功，token 长度 {len(sess.get('access_token', ''))}")

    store = json.dumps({
        "access_token": sess.get("access_token", ""),
        "token_type": sess.get("token_type", "bearer"),
        "expires_in": sess.get("expires_in", 3600),
        "expires_at": sess.get("expires_at", int(time.time()) + 3600),
        "refresh_token": sess.get("refresh_token", ""),
        "user": sess.get("user", {}),
    })
    init = ("(() => { try { localStorage.setItem(%s, %s); } catch (e) {} })();"
            % (json.dumps(f"sb-{SUPA_REF}-auth-token"), json.dumps(store)))

    with sync_playwright() as p:
        launch = {"headless": HEADLESS}
        if os.environ.get("BROWSER_EXE"):
            launch["executable_path"] = os.environ["BROWSER_EXE"]
        browser = p.chromium.launch(**launch)
        ctx = browser.new_context(locale="en-US", user_agent=UA)
        ctx.add_init_script(init)
        page = ctx.new_page()
        renew_calls = []

        def on_resp(r):
            if r.request.method != "POST":
                return          # OPTIONS 预检不算提交
            if "/api/pelican/renew" not in r.url:
                return
            try:
                body = r.text()[:400]
            except Exception as exc:
                body = f"<body unreadable: {type(exc).__name__}: {exc}>"
            renew_calls.append({"status": r.status, "body": body})
            DIAG["renew_calls"] = renew_calls
            log(f"  [NET] POST {r.url} -> {r.status} {body[:200]}")

        page.on("response", on_resp)

        def shot(tag):
            try:
                os.makedirs(DIAG_DIR, exist_ok=True)
                path = os.path.join(DIAG_DIR, f"{tag}_{sid}.png")
                page.screenshot(path=path, full_page=True)
                DIAG["screenshots"].append(path)
            except Exception as exc:
                log(f"  截图失败 {tag}: {type(exc).__name__}: {exc}")

        try:
            page.goto(f"{BASE}/en/dashboard/server?id={sid}&tab=overview",
                      wait_until="domcontentloaded", timeout=90000)
            try:
                page.wait_for_load_state("networkidle", timeout=30000)
                log("  页面已 networkidle")
            except Exception as exc:
                log(f"  networkidle 等待超时（继续）：{type(exc).__name__}: {exc}")

            body = page.inner_text("body")
            if "Client Area Login" in body or "/login" in page.url:
                res.update(stage="auth", error="会话注入未生效：仍被送到登录页")
                shot("auth")
                return res
            if "ANTI-ADBLOCK" in body or "AdBlock Detected" in body:
                res.update(stage="adblock", error="被反广告墙挡住（出口连不上广告域名）")
                shot("adblock")
                return res

            for txt in OVERLAY_TEXTS:
                try:
                    loc = page.get_by_text(txt, exact=False)
                    n = loc.count()
                    log(f"  提示层 {txt!r} count={n}")
                    if n:
                        loc.first.click(timeout=5000)
                        page.wait_for_timeout(600)
                except Exception as exc:
                    log(f"  关闭提示层 {txt!r} 失败：{type(exc).__name__}: {exc}")

            res["stage"] = "locate"
            target, debug, used = find_trigger(page)
            log(f"  定位结果：{debug}")
            if target is None:
                labels = page.eval_on_selector_all(
                    "button, [role='button'], a",
                    "els => els.map(e => (e.innerText||'').trim()).filter(Boolean).slice(0,40)")
                DIAG["buttons"] = labels
                res.update(stage="not_found", error=f"未匹配任何续期入口；按钮：{labels}")
                shot("not_found")
                return res

            res["matched"] = 1
            res["selector"] = used or ""
            label = (target.inner_text() or "").strip()
            log(f"  命中入口 {label!r}（策略 {used}）")
            try:
                res["visible"] = target.is_visible()
            except Exception as exc:
                res["visible"] = None
                log(f"  is_visible 异常：{type(exc).__name__}: {exc}")
            try:
                res["enabled"] = target.is_enabled()
            except Exception as exc:
                res["enabled"] = None
                log(f"  is_enabled 异常：{type(exc).__name__}: {exc}")
            log(f"  visible={res['visible']} enabled={res['enabled']}")

            if not DO_CLICK:
                res.update(stage="judged_only", error="CLICK=0，只判定未点击")
                shot("judged_only")
                return res

            res["stage"] = "click"
            try:
                target.click(timeout=10000)
                res["clicked"] = True
                log("  已点击续期入口")
            except Exception as exc:
                res.update(stage="click_failed", error=f"{type(exc).__name__}: {exc}")
                log(f"  点击失败原文：{type(exc).__name__}: {exc}")
                shot("click_failed")
                return res

            page.wait_for_timeout(2500)
            try:
                dialog = page.get_by_role("button", name=CONFIRM_RE)
                dcount = dialog.count()
            except Exception as exc:
                dcount = 0
                log(f"  弹窗按钮定位异常：{type(exc).__name__}: {exc}")
            res["dialog"] = bool(dcount)
            log(f"  弹窗确认按钮 count={dcount}")

            token = ""
            for _ in range(20):
                try:
                    token = page.evaluate("() => (window.turnstile && window.turnstile.getResponse()) || ''")
                except Exception as exc:
                    log(f"  读取 Turnstile 异常：{type(exc).__name__}: {exc}")
                    token = ""
                if token:
                    break
                page.wait_for_timeout(1500)
            res["turnstile"] = bool(token)
            log(f"  Turnstile token {'有' if token else '无'}")

            res["stage"] = "confirm"
            if dcount:
                try:
                    dialog.first.click(timeout=10000)
                    log("  已点击 Confirm Renewal")
                except Exception as exc:
                    res.update(stage="confirm_failed", error=f"{type(exc).__name__}: {exc}")
                    log(f"  确认点击失败原文：{type(exc).__name__}: {exc}")
                    shot("confirm_failed")
                    return res
            else:
                log("  没有弹窗确认按钮，可能一步直提")

            for _ in range(20):
                if renew_calls:
                    break
                page.wait_for_timeout(1500)
            if renew_calls:
                res["http"] = renew_calls[0]["status"]
                res["body"] = renew_calls[0]["body"]
            else:
                log("  未捕获到 POST /api/pelican/renew")
            res["stage"] = "done"
            shot("done")
            return res
        except Exception as exc:
            res.update(stage="exception", error=f"{type(exc).__name__}: {exc}")
            log(f"  浏览器阶段异常：{type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            return res
        finally:
            try:
                ctx.close()
            except Exception as exc:
                log(f"  关闭上下文异常：{type(exc).__name__}: {exc}")
            try:
                browser.close()
            except Exception as exc:
                log(f"  关闭浏览器异常：{type(exc).__name__}: {exc}")


def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        log("Telegram 未配置，跳过通知")
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text},
                          impersonate="chrome", timeout=20)
        log("TG 通知已发送" if r.status_code == 200 else f"TG 发送失败 {r.status_code}: {r.text[:120]}")
        return r.status_code == 200
    except Exception as exc:
        log(f"TG 发送异常：{type(exc).__name__}: {exc}")
        return False


def main():
    if not EMAIL or not SERVER_IDS:
        log("缺少 EMAIL 或 SERVER_IDS")
        return 2

    log(f"账号 {mask(EMAIL)} | 服务器 {','.join(SERVER_IDS)} | 窗口 <{MIN_HOURS_LEFT}h | "
        f"点击 {'开' if DO_CLICK else '关'} | 密码 {'有' if PASSWORD else '无'}")

    state = load_state()
    servers = state["servers"]
    failed = False
    DIAG["sid"] = ",".join(SERVER_IDS)

    for sid in SERVER_IDS:
        rec = servers.get(sid) or {}
        before_live, reason = read_live(sid)
        if before_live is None:
            health = site_health()
            log(f"[{sid}] 只读探针不可用（{reason}），旁证 {health}")
            if cooled(rec):
                log(f"[{sid}] {COOLDOWN_H}h 内已因同类原因告警过，静默")
                servers[sid] = rec
                save_state(state)
                continue
            send_tg(f"⚠️ CoalByte 只读接口不可用\n服务器 {sid}\n原因：{reason}\n旁证 {health}\n"
                    f"到期时间未核实，不是续期失败\n账号 {mask(EMAIL)}\n"
                    f"时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            mark_alert(rec)
            servers[sid] = rec
            save_state(state)
            failed = True
            continue

        before = before_live.get("expiresAt")
        remaining_h = (before_live.get("remainingSeconds") or 0) / 3600.0
        can_renew = before_live.get("canRenew")
        log(f"[{sid}] BEFORE expiresAt={before} remaining={remaining_h:.1f}h canRenew={can_renew}")
        if remaining_h > MIN_HOURS_LEFT:
            log(f"[{sid}] 剩余 {remaining_h:.1f}h > {MIN_HOURS_LEFT}h，未到窗口，跳过")
            continue

        if can_renew is False:
            log(f"[{sid}] 到窗口但 canRenew=false，不点")
            if not cooled(rec):
                send_tg(f"⚠️ CoalByte 到窗口但服务端说不可续\n服务器 {sid}｜剩余 {remaining_h:.1f}h\n"
                        f"canRenew={can_renew}｜到期 {before}\n账号 {mask(EMAIL)}\n"
                        f"时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
                mark_alert(rec)
                servers[sid] = rec
                save_state(state)
            continue

        if not PASSWORD:
            log(f"[{sid}] 到窗口但没有 CB_PASSWORD，无法判定入口")
            if not cooled(rec):
                send_tg(f"🔔 CoalByte 到续期窗口，但没有配置 CB_PASSWORD\n"
                        f"服务器 {sid}｜剩余 {remaining_h:.1f}h｜到期 {before}\n"
                        f"页面 https://coalbyte.com/en/dashboard/server?id={sid}&tab=overview\n"
                        f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
                mark_alert(rec)
                servers[sid] = rec
                save_state(state)
            continue

        r = renew_with_browser(sid, EMAIL, PASSWORD)
        after_live, after_reason = read_live(sid)
        after = (after_live or {}).get("expiresAt")

        log(f"[{sid}] 结果 stage={r['stage']} matched={r['matched']} clicked={r['clicked']} "
            f"dialog={r['dialog']} turnstile={r['turnstile']} http={r['http']}")
        log(f"[{sid}] AFTER expiresAt={after} reason={after_reason}")
        if r["error"]:
            log(f"[{sid}] 阶段错误：{r['error']}")
        save_diag()

        rec.update({"last_run_at": datetime.now(timezone.utc).isoformat(),
                    "stage": r["stage"], "clicked": r["clicked"],
                    "http": r["http"], "error": r["error"][:400]})

        if r["stage"] == "judged_only":
            clickable = bool(r.get("visible") and r.get("enabled") is not False)
            if cooled(rec):
                log(f"[{sid}] {COOLDOWN_H}h 内已提醒过，静默（入口可点={clickable}）")
                servers[sid] = rec
                save_state(state)
                continue
            if clickable:
                send_tg(f"🔔 CoalByte 到续期窗口，请手点一次\n"
                        f"服务器 {sid}｜剩余 {remaining_h:.1f}h｜到期 {before}\n"
                        f"页面 https://coalbyte.com/en/dashboard/server?id={sid}&tab=overview\n"
                        f"点「Renew Server」→ 弹窗里点「Confirm Renewal」→ 等 Turnstile 转绿\n"
                        f"判定：入口存在且可点（脚本未点击）\n"
                        f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
                rec["last_verdict"] = "clickable"
            else:
                send_tg(f"⚠️ CoalByte 入口存在但当前不可点\n服务器 {sid}｜剩余 {remaining_h:.1f}h\n"
                        f"visible={r.get('visible')} enabled={r.get('enabled')} selector={r['selector']}\n"
                        f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
                rec["last_verdict"] = "present_blocked"
                failed = True
            mark_alert(rec)
            servers[sid] = rec
            save_state(state)
            continue

        if r["clicked"] and after is None:
            # 点击发出去了，但事后读不到 → unknown，不是「没变」
            log(f"[{sid}] after_unavailable：{after_reason}")
            send_tg(f"⚠️ CoalByte 点击已发出，但事后读数不可用\n服务器 {sid}\n"
                    f"探针：{after_reason}\nHTTP={r['http']} body={r['body'][:160]}\n"
                    f"→ 结果未知，不是「没生效」。等接口稳定后重跑一次即可判定。\n"
                    f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            rec["stage"] = "after_unavailable"
            failed = True
            servers[sid] = rec
            save_state(state)
            continue

        ok = bool(r["clicked"] and after and before and after != before)
        if ok:
            rec["last_renew_at"] = datetime.now(timezone.utc).isoformat()
            rec["expires_at"] = after
            rec.pop("last_alert_at", None)
            servers[sid] = rec
            save_state(state)
            send_tg(f"✅ CoalByte 续期成功\n服务器 {sid}\n{before} → {after}\nhttp={r['http']}\n"
                    f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            continue

        rec["expires_at"] = after or before
        servers[sid] = rec
        save_state(state)
        failed = True
        if cooled(rec):
            log(f"[{sid}] {COOLDOWN_H}h 内已报过同类失败，静默（{r['stage']}）")
            continue
        mark_alert(rec)
        servers[sid] = rec
        save_state(state)
        if r["stage"] == "not_found":
            head = "❌ 续期入口未匹配（count=0）"
        elif r["stage"] in ("click_failed", "confirm_failed"):
            head = "❌ 匹配到了但点不动"
        elif r["clicked"]:
            head = "❌ 点了但到期时间没变"
        else:
            head = f"❌ 未完成（stage={r['stage']}）"
        send_tg(f"{head}\n服务器 {sid}｜剩余 {remaining_h:.1f}h\n"
                f"before={before}\nafter={after}\n"
                f"matched={r['matched']} clicked={r['clicked']} dialog={r['dialog']} "
                f"turnstile={r['turnstile']} http={r['http']}\nselector={r['selector']}\n"
                f"error={r['error'][:300]}\nbody={r['body'][:200]}\n"
                f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")

    save_diag()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
