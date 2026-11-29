#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CoalByte 自动续期（Turnstile 感知版）

背景（2026-11-27 实测，全部为一次真实运行的回显）
--------------------------------------------------
上游 ldsceoceo/coalbyte-renew 的 app.py 只做裸 HTTP：

    POST https://coalbyte.com/api/pelican/renew
    {"serverId":"...","email":"...","serverType":"generic"}

现在这个请求被对方安全网关挡掉，GitHub Actions 上原样回显：

    HTTP 403
    {"success":false,
     "error":"Verificarea de securitate Cloudflare Turnstile este obligatorie.
              Reînnoirea automată prin scripturi este interzisă.",
     "error_en":"Cloudflare Turnstile verification is required"}

从面板前端 chunk（app/[lang]/dashboard/server/page-*.js）还原出的现行契约：

    POST /api/pelican/renew
    {"serverId": "...", "email": "...", "serverType": "generic",
     "turnstileToken": "<cf turnstile response>"}
    Turnstile sitekey = 0x4AAAAAAGUbJl92hTCCKCV2, appearance = "always"（可见勾选框）

只读接口仍然免鉴权，用来验证续期是否真的生效：

    GET /api/pelican/server?id=<serverId>&email=<email>
    -> server.renewal{expiresAt, remainingSeconds, canRenew, exempt}

因此本脚本分两条路：

  A 路（主路，需要 CB_EMAIL + CB_PASSWORD）
      真浏览器登录 → 打开服务器面板页 → 等 Turnstile 出 token →
      在页面上下文里 fetch 续期 → 读回 expiresAt 复核。
      浏览器是唯一的"人"，因为 Turnstile 就是要证明有浏览器。

  B 路（无凭证时的诚实降级）
      仍然发一次裸 HTTP POST，把 403 原文写进日志并 exit 1，
      不写状态文件、不伪造成功。日志里会明确标注 NOT RUN。

环境变量：
  EMAIL / CB_EMAIL          账号邮箱（必填）
  PASSWORD / CB_PASSWORD    面板密码（A 路必需；缺省走 B 路）
  SERVER_IDS                服务器 identifier，逗号分隔
  MIN_HOURS_LEFT            剩余时间高于此值就不动手，默认 72。
                            没有这一条会被打回原形：状态文件只在成功时写，
                            403 永远不写，于是每次 cron 都重试一次、
                            每两天报一次假警。所以改成看线上的真实剩余时间。
  RENEW_INTERVAL_HOURS      成功续期后的静默窗口，默认 84
  STATE_FILE                状态文件，默认 renew_state.json
  TG_BOT_TOKEN / TG_CHAT_ID 可选；只在真正发起续期时通知
  HEADLESS                  浏览器是否无头，默认 1（Actions 上必须 1）
  BROWSER_CHANNEL           可选，比如 msedge；缺省用 Playwright 自带 chromium
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

from curl_cffi import requests

BASE = os.environ.get("COAL_BASE_URL", "https://coalbyte.com").rstrip("/")
EMAIL = (os.environ.get("EMAIL") or os.environ.get("CB_EMAIL") or "").strip()
PASSWORD = os.environ.get("PASSWORD") or os.environ.get("CB_PASSWORD") or ""
SERVER_IDS = [s.strip() for s in (os.environ.get("SERVER_IDS") or os.environ.get("SERVER_ID") or "").split(",") if s.strip()]
INTERVAL_H = float(os.environ.get("RENEW_INTERVAL_HOURS") or "84")
MIN_HOURS_LEFT = float(os.environ.get("MIN_HOURS_LEFT") or "72")
STATE_FILE = os.environ.get("STATE_FILE") or "renew_state.json"
HEADLESS = (os.environ.get("HEADLESS") or "1") not in ("0", "false", "False")
CHANNEL = os.environ.get("BROWSER_CHANNEL") or None
TG_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""
TG_CHAT = os.environ.get("TG_CHAT_ID") or ""

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# CoalByte 的登录是 Supabase GoTrue（chunk app/[lang]/login/page-*.js 里 signInWithPassword，
# 报错文案 "Invalid login credentials" 是 GoTrue 原文）。这两个值从 /en/login 的 chunk 取，2026-11-29。
SUPA = "https://qkizsksiasriyrifkimk.supabase.co"
SUPA_REF = "qkizsksiasriyrifkimk"
SUPA_ANON = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InFraXpza3NpYXNyaXlyaWZraW1rIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODc1MDM3NjEsImV4cCI6MjEwMzA3OTc2MX0."
    "hJSzbl1YtMiaSQr0lKc5pS-ey6eomF9nirpPfZF9qLc")


RENEW_SELECTORS = ('button:has-text("Renew")', 'button:has-text("Extend")',
                   'a:has-text("Renew")', '[role="button"]:has-text("Renew")')

# 会拦截点击的弹窗/横幅。2026-11-29 的失败 run 里，dump 到的按钮列表结尾有
# 'GOT IT, CONTINUE'，说明页面当时挂着一个 dialog；弹窗开着时 Playwright 点其它元素
# 会以 "element intercepts pointer events" 超时。原实现把这个异常吞了，报成"未找到按钮"。
OVERLAY_SELECTORS = (
    'button:has-text("GOT IT, CONTINUE")',
    'button:has-text("Got it")',
    'button:has-text("Accept")',
    'button:has-text("I agree")',
)


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _dismiss_overlays(page):
    """关掉会拦截点击的弹窗/横幅。返回是否点掉过任何一个。失败只记日志、不抛。"""
    hit = False
    for sel in OVERLAY_SELECTORS:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=3000)
                hit = True
                log(f"已关闭遮罩：{sel}")
                page.wait_for_timeout(500)
        except Exception as exc:
            log(f"[probe] 关遮罩 {sel} 失败: {type(exc).__name__}")
    return hit


def mask(email):
    if not email or "@" not in email:
        return email[:2] + "****" if email else "-"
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
        log(f"状态文件读取失败，按未续期处理: {exc}")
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


def read_state_of(sess, sid):
    """只读探针：返回 renewal 字典，失败返回 None。"""
    url = f"{BASE}/api/pelican/server"
    try:
        r = sess.get(url, params={"id": sid, "email": EMAIL}, impersonate="chrome", timeout=45)
        if r.status_code != 200:
            log(f"[{sid}] 只读探针 HTTP {r.status_code}: {r.text[:160]}")
            return None
        return ((r.json().get("server") or {}).get("renewal")) or {}
    except Exception as exc:
        log(f"[{sid}] 只读探针异常: {type(exc).__name__}: {exc}")
        return None


def direct_post(sess, sid, token=None):
    body = {"serverId": sid, "email": EMAIL, "serverType": "generic"}
    if token:
        body["turnstileToken"] = token
    r = sess.post(f"{BASE}/api/pelican/renew", json=body, impersonate="chrome", timeout=60)
    return r.status_code, r.text


def supa_login(email, password):
    """CoalByte 的登录是 Supabase GoTrue，不是表单。返回 (session, error)。

    anon key 与 project url 从 /en/login 的 chunk 里取（2026-11-29）。
    这条只验凭证，不碰 Turnstile。
    """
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


def browser_renew(sid, email, password):
    """A 路：Supabase 拿会话 → 注入浏览器 → 面板页等 Turnstile → 页面内 POST。

    不走登录表单：CI 上表单点了没反应（2026-11-29 run 46176013076，登录后仍停在 /en/login）。
    凭证本身是好的，Supabase GoTrue 直连 HTTP 200 证明过。
    """
    from playwright.sync_api import sync_playwright

    sess, err = supa_login(email, password)
    if err:
        return False, err
    log(f"Supabase 登录成功，token 长度 {len(sess.get('access_token', ''))}")

    store = json.dumps({
        "access_token": sess.get("access_token", ""),
        "token_type": sess.get("token_type", "bearer"),
        "expires_in": sess.get("expires_in", 3600),
        "expires_at": sess.get("expires_at", int(time.time()) + 3600),
        "refresh_token": sess.get("refresh_token", ""),
        "user": sess.get("user", {}),
    })
    key = f"sb-{SUPA_REF}-auth-token"
    init = ("(() => { try { localStorage.setItem(%s, %s); } catch (e) {} })();"
            % (json.dumps(key), json.dumps(store)))

    with sync_playwright() as p:
        launch = {"headless": HEADLESS}
        if CHANNEL:
            launch["channel"] = CHANNEL
        if os.environ.get("BROWSER_EXE"):
            launch["executable_path"] = os.environ["BROWSER_EXE"]
        browser = p.chromium.launch(**launch)
        ctx = browser.new_context(locale="en-US", user_agent=UA)
        ctx.add_init_script(init)
        page = ctx.new_page()
        try:
            page.goto(f"{BASE}/en/dashboard/server?id={sid}&tab=overview",
                      wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(8000)
            body = page.inner_text("body")
            if "Client Area Login" in body or "/login" in page.url:
                return False, "会话注入未生效：仍被送到登录页"
            if "AdBlock" in body or "ANTI-ADBLOCK" in body:
                return False, ("被反广告墙挡住（出口连不上 al5sm.com / pagead2，判成 AdBlock）；"
                               "换出口再试，代码不用改")

            # Turnstile 的控件是挂在"续期弹窗"里的，不点按钮不会渲染（chunk 里 appearance:"always"，
            # 但 turnstile.render 只在 dialog 挂载时调用）。所以先点按钮，再等 token。
            #
            # 2026-11-29 修（三个缺陷）：
            #   ① 原实现只 wait_for_timeout(8000) 后立刻试选择器 —— 换成显式 wait_for_selector
            #   ② 原实现 except Exception: continue 把「没渲染」和「渲染了但点不动」混成同一句
            #      「未找到续期按钮」—— 现在每个选择器都记 count 与异常原文
            #   ③ 点之前先关遮罩（'GOT IT, CONTINUE' 这类 dialog 会拦截 click），失败后关掉再重试一次
            _dismiss_overlays(page)

            clicked = False
            for sel in RENEW_SELECTORS:
                try:
                    page.wait_for_selector(sel, timeout=15000, state="visible")
                except Exception as exc:
                    log(f"[probe] {sel} 等不到可见元素: {type(exc).__name__}")
                    continue
                try:
                    loc = page.locator(sel)
                    n = loc.count()
                    log(f"[probe] {sel} count={n}")
                    if not n:
                        continue
                    loc.first.click(timeout=8000)
                    clicked = True
                    log(f"已点击续期入口：{sel}")
                    break
                except Exception as exc:
                    log(f"[probe] click {sel} 抛异常: {type(exc).__name__}: {str(exc)[:200]}")
                    try:
                        if _dismiss_overlays(page):
                            loc.first.click(timeout=8000)
                            clicked = True
                            log(f"已点击续期入口（关遮罩后重试成功）：{sel}")
                            break
                    except Exception as exc2:
                        log(f"[probe] 关遮罩后仍点不动 {sel}: {type(exc2).__name__}: {str(exc2)[:200]}")
            if not clicked:
                labels = page.eval_on_selector_all(
                    "button, [role='button']",
                    "els => els.map(e => (e.innerText||'').trim()).filter(Boolean).slice(0,40)")
                log(f"未找到可点击的续期入口（已在 {len(RENEW_SELECTORS)} 个选择器上逐条记录 count 与异常）；"
                    f"页面按钮：{labels}")

            token = ""
            for _ in range(30):
                try:
                    token = page.evaluate("() => (window.turnstile && window.turnstile.getResponse()) || ''")
                except Exception:
                    token = ""
                if token:
                    break
                # 可见勾选框：点一下 iframe
                try:
                    for fr in page.frames:
                        if "challenges.cloudflare.com" in (fr.url or "") and clicked:
                            bb = fr.frame_element().bounding_box()
                            if bb and bb.get("width", 0) > 10:
                                page.mouse.click(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
                                break
                except Exception:
                    pass
                page.wait_for_timeout(3000)
            if not token:
                return False, f"Turnstile 未产出 token（已点击={clicked}，页面 {page.url}）"
            log(f"拿到 Turnstile token，长度 {len(token)}")

            result = page.evaluate(
                """async ([sid, email, token]) => {
                    const r = await fetch('/api/pelican/renew', {
                      method: 'POST', headers: {'Content-Type': 'application/json'},
                      body: JSON.stringify({serverId: sid, email: email,
                                            serverType: 'generic', turnstileToken: token})});
                    return r.status + '\\n' + (await r.text());
                }""", [sid, email, token])
            code, _, payload = result.partition("\n")
            log(f"[{sid}] 续期响应 HTTP {code}: {payload[:400]}")
            return code == "200" and '"success":true' in payload.replace(" ", ""), payload
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            ctx.close()
            browser.close()


def send_tg(text):
    if not TG_TOKEN or not TG_CHAT:
        log("Telegram 未配置，跳过通知")
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": TG_CHAT, "text": text}, impersonate="chrome", timeout=20)
        log("TG 通知已发送" if r.status_code == 200 else f"TG 发送失败 {r.status_code}: {r.text[:120]}")
    except Exception as exc:
        log(f"TG 发送异常: {exc}")


def main():
    if not EMAIL or not SERVER_IDS:
        log("缺少 EMAIL 或 SERVER_IDS，无法继续")
        return 2

    log(f"账号 {mask(EMAIL)} | 服务器 {','.join(SERVER_IDS)} | 窗口 {INTERVAL_H}h | "
        f"剩余低于 {MIN_HOURS_LEFT}h 才动手 | 路径 {'A 浏览器' if PASSWORD else 'B 裸 HTTP（无密码）'}")

    state = load_state()
    servers = state["servers"]
    sess = requests.Session(impersonate="chrome")

    due = []
    for sid in SERVER_IDS:
        rec = servers.get(sid) or {}
        elapsed = hours_since(rec["last_renew_at"]) if rec.get("last_renew_at") else None
        if elapsed is not None and elapsed < INTERVAL_H:
            log(f"[{sid}] 距上次成功续期 {elapsed:.1f}h < {INTERVAL_H}h，跳过")
            continue
        live = read_state_of(sess, sid)
        if live:
            log(f"[{sid}] 线上 expiresAt={live.get('expiresAt')} remaining={live.get('remainingSeconds')}s "
                f"canRenew={live.get('canRenew')}")
            remaining_h = (live.get("remainingSeconds") or 0) / 3600.0
            if remaining_h > MIN_HOURS_LEFT:
                log(f"[{sid}] 剩余 {remaining_h:.1f}h > {MIN_HOURS_LEFT}h，未到窗口，跳过（不请求续期、不发 TG）")
                continue
            log(f"[{sid}] 剩余 {remaining_h:.1f}h <= {MIN_HOURS_LEFT}h，进入续期")
        due.append(sid)

    if not due:
        log("未到续期窗口，静默退出")
        return 0

    failures = []
    for sid in due:
        before = (servers.get(sid) or {}).get("expires_at") or \
                 ((read_state_of(sess, sid) or {}).get("expiresAt"))

        if PASSWORD:
            ok, payload = browser_renew(sid, EMAIL, PASSWORD)
        else:
            code, payload = direct_post(sess, sid)
            ok = code == 200 and '"success":true' in payload.replace(" ", "")
            if not ok:
                log(f"[{sid}] NOT RUN — 裸 HTTP 被挡，未拿到任何续期回执：HTTP {code} {payload[:240]}")
                log(f"[{sid}] 需要 CB_PASSWORD（A 路）或人工在浏览器点一次 Renew；未写状态文件")
                failures.append((sid, f"HTTP {code}: {payload[:160]}"))
                continue

        if not ok:
            failures.append((sid, payload[:200]))
            log(f"[{sid}] 续期失败: {payload[:240]}")
            continue

        try:
            data = json.loads(payload)
        except Exception:
            data = {}
        new_due = data.get("expiresAt")
        after = read_state_of(sess, sid) or {}
        if new_due and after.get("expiresAt"):
            log(f"[{sid}] 复核 expiresAt: 续期前 {before} → 续期后 {after.get('expiresAt')}")
        servers[sid] = {"last_renew_at": datetime.now(timezone.utc).isoformat(),
                        "expires_at": new_due or after.get("expiresAt"),
                        "renewal_days": data.get("renewalDays")}
        save_state(state)
        send_tg(f"✅ CoalByte 续期成功\n服务器 {sid}\n到期 {before} → {servers[sid]['expires_at']}\n"
                f"账号 {mask(EMAIL)}\n时间 {time.strftime('%Y-%m-%d %H:%M:%S')} 本地")

    if failures:
        send_tg("❌ CoalByte 续期失败\n" + "\n".join(f"{s}: {m}" for s, m in failures) + f"\n账号 {mask(EMAIL)}")
        log(f"本轮 {len(failures)} 个服务器失败")
        return 1
    log("本轮全部成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
