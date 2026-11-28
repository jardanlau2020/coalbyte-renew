# coalbyte-renew (jardanlau2020)

Fork 自 **ldsceoceo/coalbyte-renew**（2026-11-27 06:24 UTC 最后提交），在它上面做了三处实质改动，原因是上游的实现方式在 2026-11-27 已经跑不通了。

## 为什么不能直接用上游

上游 `app.py` 只发裸 HTTP：

```
POST https://coalbyte.com/api/pelican/renew
{"serverId":"...","email":"...","serverType":"generic"}
```

2026-11-27 11:46 UTC 在 GitHub Actions 上真实运行，回显是失败：

```
HTTP 403
{"success":false,
 "error":"Verificarea de securitate Cloudflare Turnstile este obligatorie. Reînnoirea automată prin scripturi este interzisă.",
 "error_en":"Cloudflare Turnstile verification is required"}
```

对面明确要求 Cloudflare Turnstile，并且写明"禁止脚本自动续期"。

从面板前端 chunk（`app/[lang]/dashboard/server/page-*.js`）还原出的现行契约：

```
POST /api/pelican/renew
{"serverId":"<id>","email":"<email>","serverType":"generic",
 "turnstileToken":"<cf-turnstile-response>"}
Turnstile sitekey 0x4AAAAAAGUbJl92hTCCKCV2，appearance="always"（可见勾选框）
```

只读接口仍然免鉴权，用来复核续期有没有真的生效：

```
GET /api/pelican/server?id=<id>&email=<email>
-> server.renewal{expiresAt, remainingSeconds, canRenew, exempt}
```

注意：这个 GET **没有**续期副作用。上游注释里"expiresAt 恒等于请求时刻+5天"的说法与实测不符——本仓库 2026-11-27 连续两次读取，`expiresAt` 始终是 `2026-12-01T09:00:07Z`（= 服务器创建时间 + 5 天）。

## 本 fork 的改动

1. `app.py` → `renew.py`：两条路。
   - **A 路**：配置了 `CB_PASSWORD` 时用 Playwright 真浏览器登录 → 打开服务器面板页 → 等 Turnstile 出 token → 在页面上下文里 fetch 续期 → 再读 `expiresAt` 复核。
   - **B 路**：没有密码时仍发一次裸 HTTP，把 403 原文打进日志、标 NOT RUN、exit 1，不写状态文件、不伪造成功。
2. 删掉上游那个 `bash <(wget -qO- https://main.ssss.nyc.mn/setup_proxy.sh)` 步骤——它把仓库 secrets 暴露给第三方域名下发的脚本，而 Coalbyte 的 `/api/pelican/*` 直连可答，不需要代理。
3. cron 从 `0 0 */2 * *` 改成 `17 3 */2 * *`，避开整点。
4. 门控改成看线上真实剩余时间（`MIN_HOURS_LEFT`，默认 72h）。原因：状态文件只在**成功**时写，403 永远不写，只靠状态文件会导致每次 cron 都重试一次、每两天报一次假警。现在剩余 >72h 直接静默跳过，不动手、不请求续期、不发 TG。

## 实测对照（2026-11-29 02:25）

人工在浏览器点过一次 Renew 后，线上到期时间从 `2026-12-01T09:00:07Z` 变成 `2026-12-02T17:46:26Z`（= 续期时刻 + 5 天），验证了"续期就是重置为 +5 天"这个语义。同一次读取：

```
剩余 95.3h > 72.0h，未到窗口，跳过（不请求续期、不发 TG）
```

## Secrets

| 名称 | 必需 | 说明 |
|---|---|---|
| `EMAIL` | 是 | CoalByte 账号邮箱 |
| `SERVER_IDS` | 是 | 服务器 identifier，逗号分隔（实测 `aa51a4eb`） |
| `CB_PASSWORD` | 否 | 配了才走 A 路；不配就是 B 路，会明确报 NOT RUN |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | 否 | 只有真正发起续期时才通知 |

`RENEW_INTERVAL_HOURS` 放在 **Variables**（默认 84）。
