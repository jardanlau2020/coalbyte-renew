#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CoalByte 续期——探测与告警（不自动续期）

为什么只探测、不自动续期
------------------------
CoalByte 的续期接口是 Turnstile 门槛后面的一步，对方在 403 里写明：

    {"success":false,
     "error":"Verificarea de securitate Cloudflare Turnstile este obligatorie.
              Reînnoirea automată prin scripturi este interzisă.",
     "error_en":"Cloudflare Turnstile verification is required.
                 Automated renewals via scripts are prohibited."}

业务方明确拒绝脚本自动续期。所以本脚本的职责到此为止：

  1  只读探针 GET /api/pelican/server 读 expiresAt / remainingSeconds / canRenew（免鉴权）
  2  到窗口后用 Supabase 会话注入浏览器，打开面板页，确认「Renew Server (n Days)」按钮
     真的在页面上、可见、可点（只判定，不点击）
  3  可点时发 Telegram 让人手点一次；不可点时把页面诊断原样发出去
  4  全程不发 POST /api/pelican/renew

历史契约（2026-11-29 从面板前端 chunk 还原，仅作记录，本脚本不使用）
    POST /api/pelican/renew {"serverId","email","serverType","turnstileToken"}
    Turnstile sitekey 0x4AAAAAAGUbJl92hTCCKCV2，appearance "always"，挂在续期弹窗里

环境变量
  EMAIL / CB_EMAIL          账号邮箱（必填）
  SERVER_IDS                服务器 identifier，逗号分隔
  CB_PASSWORD               面板密码；配了才会做浏览器可点性判定
  MIN_HOURS_LEFT            剩余低于此值才进入告警窗口，默认 72（实测周期 5 天/120 小时）
  ALERT_COOLDOWN_HOURS      同一服务器两条告警的最小间隔，默认 12
  STATE_FILE                状态文件，默认 renew_state.json
  TG_BOT_TOKEN / TG_CHAT_ID 通知
  HEADLESS                  浏览器无头，默认 1
  BROWSER_EXE               本地调试用的浏览器路径；CI 上用 playwright install 的
"""

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone

from curl_cffi import requests

BASE = os.environ.get("COAL_BASE_URL", "https://coalbyte.com").rstrip("/")
EMAIL = (os.environ.get("EMAIL") or os.environ.get("CB_EMAIL") or "").strip()
SERVER_IDS = [s.strip() for s in (os.environ.get("SERVER_IDS") or "").split(",") if s.strip()]
PASSWORD = os.environ.get("CB_PASSWORD") or ""
MIN_HOURS_LEFT = float(os.environ.get("MIN_HOURS_LEFT") or "72")
COOLDOWN_H = float(os.environ.get("ALERT_COOLDOWN_HOURS") or "12")
STATE_FILE = os.environ.get("STATE_FILE") or "renew_state.json"
HEADLESS = (os.environ.get("HEADLESS") or "1").lower() not in ("0", "false", "no")
TG_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT = os.environ.get("TG_CHAT_ID") or ""

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# CoalByte 登录是 Supabase GoTrue（chunk app/[lang]/login/page-*.js 的 signInWithPassword），
# 值与 ref 从 /en/login 的 chunk 取，2026-11-29。
SUPA = "https://qkizsksiasriyrifkimk.supabase.co"
SUPA_REF = "qkizsksiasriyrifkimk"
SUPA_ANON = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InFraXpza3NpYXNyaXlyaWZraW1rIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODc1MDM3NjEsImV4cCI6MjEwMzA3OTc2MX0."
    "hJSzbl1YtMiaSQr0lKc5pS-ey6eomF9nirpPfZF9qLc")

# 页面上的续期入口：实测文案是「Renew Server (5 Days)」，天数是变量；罗马尼亚语界面是「Reînnoiește Serverul」。
RENEW_TEXTS = ("Renew Server", "Reînnoiește Serverul", "Extend Server")
OVERLAY_TEXTS = ("GOT IT, CONTINUE", "AM ÎNȚELES, CONTINUĂ")


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def mask(email):
    if not email or "@" not in email:
        return (email[:2] + "****") if email else "-"
    name, domain = email.split("@", 1)
    return f"{name[:2]}****{name[-2:]}@{domain}" if len(name) > 4 else f"{name}@{domain}"


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data.get("servers"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"状态文件读取失败，按空处理: {exc}")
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
    except Exception:
        return None


def read_live(sid, tries=3, wait=6):
    """只读探针。返回 (renewal dict | None, reason)。

    2026-11-29 实测：/api/pelican/server 会整段挂起 —— 连不存在的 id 也超时，
    而 /api/maintenance 0.8s 回 200、/en/login 0.3s 回 200。所以超时不能说成
    「续期失败」，必须区分成「站点接口挂起」。
    """
    url = f"{BASE}/api/pelican/server"
    last = ""
    for i in range(1, tries + 1):
        try:
            r = requests.get(url, params={"id": sid, "email": EMAIL},
                             impersonate="chrome", timeout=45)
            if r.status_code != 200:
                last = f"HTTP {r.status_code}: {r.text[:160]}"
            else:
                return (((r.json().get("server") or {}).get("renewal")) or {}), "ok"
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:120]}"
        log(f"[{sid}] 探针第 {i}/{tries} 次失败：{last}")
        if i < tries:
            time.sleep(wait)
    return None, last


def site_health():
    """站点其余路径是否正常，用来把「接口挂起」和「整站故障」分开。"""
    out = {}
    for path in ("/api/maintenance", "/en/login"):
        try:
            r = requests.get(BASE + path, impersonate="chrome", timeout=20)
            out[path] = r.status_code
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


def probe_button(sid, email, password):
    """打开面板页，判定续期入口是否存在/可见/可点。只判定，绝不点击。

    返回 (verdict, detail)，verdict ∈ {"clickable", "present_blocked", "absent", "error"}
    """
    from playwright.sync_api import sync_playwright

    sess, err = supa_login(email, password)
    if err:
        return "error", err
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
        try:
            page.goto(f"{BASE}/en/dashboard/server?id={sid}&tab=overview",
                      wait_until="domcontentloaded", timeout=90000)
            # 等页面稳定：按钮是客户端渲染的，8 秒不够时会拿到半成品 DOM
            try:
                page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass

            body = page.inner_text("body")
            if "Client Area Login" in body or "/login" in page.url:
                return "error", "会话注入未生效：仍被送到登录页"
            if "AdBlock" in body or "ANTI-ADBLOCK" in body:
                return "error", "被反广告墙挡住（出口连不上广告域名，被判定成 AdBlock）"

            # 先关掉提示层，否则按钮被遮住，点击类判定会超时（run 46217556055 就是这么误报的）
            for txt in OVERLAY_TEXTS:
                try:
                    loc = page.get_by_text(txt, exact=False)
                    if loc.count():
                        loc.first.click(timeout=5000)
                        log(f"已关闭提示层：{txt}")
                        page.wait_for_timeout(800)
                        break
                except Exception:
                    continue

            target = None
            for txt in RENEW_TEXTS:
                try:
                    loc = page.get_by_text(txt, exact=False)
                    if loc.count():
                        target = loc.first
                        break
                except Exception:
                    continue

            if target is None:
                labels = page.eval_on_selector_all(
                    "button, [role='button'], a",
                    "els => els.map(e => (e.innerText||'').trim()).filter(Boolean).slice(0,40)")
                return "absent", f"页面上找不到续期入口，可见按钮：{labels}"

            label = (target.inner_text() or "").strip()
            try:
                visible = target.is_visible()
            except Exception:
                visible = None
            enabled = None
            try:
                enabled = target.is_enabled()
            except Exception:
                pass
            log(f"续期入口：{label!r} visible={visible} enabled={enabled}")
            if visible and enabled is not False:
                return "clickable", f"入口 {label!r} 在页面上且可点（未点击）"
            return "present_blocked", f"入口 {label!r} 存在但当前不可用（visible={visible} enabled={enabled}）"
        except Exception as exc:
            return "error", f"{type(exc).__name__}: {exc}"
        finally:
            ctx.close()
            browser.close()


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
        log(f"TG 发送异常: {exc}")
        return False


def main():
    if not EMAIL or not SERVER_IDS:
        log("缺少 EMAIL 或 SERVER_IDS")
        return 2

    log(f"账号 {mask(EMAIL)} | 服务器 {','.join(SERVER_IDS)} | 告警窗口 <{MIN_HOURS_LEFT}h | "
        f"可点性判定 {'开' if PASSWORD else '关（无 CB_PASSWORD）'}")

    state = load_state()
    servers = state["servers"]

    pending = []
    for sid in SERVER_IDS:
        live, reason = read_live(sid)
        if live is None:
            pending.append((sid, "probe_failed", {"reason": reason}))
            continue
        remaining_h = (live.get("remainingSeconds") or 0) / 3600.0
        log(f"[{sid}] expiresAt={live.get('expiresAt')} remaining={remaining_h:.1f}h canRenew={live.get('canRenew')}")
        if remaining_h > MIN_HOURS_LEFT:
            log(f"[{sid}] 剩余 {remaining_h:.1f}h > {MIN_HOURS_LEFT}h，未到窗口，静默退出")
            continue
        pending.append((sid, "due", live))

    if not pending:
        log("无可处理项")
        return 0

    exit_code = 0
    for sid, kind, live in pending:
        rec = servers.get(sid) or {}
        if kind == "probe_failed":
            last = rec.get("last_alert_at")
            if last and (hours_since(last) or 1e9) < COOLDOWN_H:
                log(f"[{sid}] 探针失败，但 {COOLDOWN_H}h 内已告警，静默")
                continue
            health = site_health()
            hang = (health.get("/api/maintenance") == 200 or health.get("/en/login") == 200)
            head = "⚠️ CoalByte 只读接口挂起（站点其余路径正常）" if hang else "⚠️ CoalByte 站点整体不可达"
            send_tg(f"{head}\n服务器 {sid}\n"
                    f"探测结果：{live.get('reason')}\n"
                    f"旁证：{health}\n"
                    f"结论：到期时间未核实，不是续期失败；等接口恢复后会自动重试\n"
                    f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            rec["last_alert_at"] = datetime.now(timezone.utc).isoformat()
            servers[sid] = rec
            save_state(state)
            exit_code = 1
            continue

        remaining_h = (live.get("remainingSeconds") or 0) / 3600.0
        if PASSWORD:
            verdict, detail = probe_button(sid, EMAIL, PASSWORD)
        else:
            verdict, detail = "unknown", "未配置 CB_PASSWORD，只做了接口探针"

        last = rec.get("last_alert_at")
        cooled = last and (hours_since(last) or 1e9) < COOLDOWN_H
        if cooled and verdict == "clickable":
            log(f"[{sid}] {COOLDOWN_H}h 内已提醒过，静默（判定：{verdict}）")
            continue

        if verdict == "clickable":
            send_tg(f"🔔 CoalByte 续期窗口到了，请手点一次\n"
                    f"服务器 {sid}｜剩余 {remaining_h:.1f}h\n"
                    f"到期 {live.get('expiresAt')}\n"
                    f"页面 https://coalbyte.com/en/dashboard/server?id={sid}&tab=overview\n"
                    f"按钮「Renew Server」→ 弹窗里点「Confirm Renewal」\n"
                    f"判定：{detail}\n账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            rec["last_alert_at"] = datetime.now(timezone.utc).isoformat()
            rec["last_verdict"] = verdict
        else:
            send_tg(f"⚠️ CoalByte 需要处理\n服务器 {sid}｜剩余 {remaining_h:.1f}h\n"
                    f"判定：{verdict} — {detail}\n"
                    f"到期 {live.get('expiresAt')}\n账号 {mask(EMAIL)}\n"
                    f"时间 {time.strftime('%Y-%m-%d %H:%M:%S')}")
            rec["last_alert_at"] = datetime.now(timezone.utc).isoformat()
            rec["last_verdict"] = verdict
            exit_code = 1 if verdict == "error" else exit_code
        rec["expires_at"] = live.get("expiresAt")
        servers[sid] = rec
        save_state(state)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
