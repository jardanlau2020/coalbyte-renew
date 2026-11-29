# coalbyte-renew

CoalByte 免费面板服务器的**续期探测与告警**。默认不自动续期——点的事交给人在浏览器里做。

## 这个仓库为什么长这样

上游 `ldsceoceo/coalbyte-renew` 用裸 HTTP 直接 POST 续期，2026-11-27 在 Actions 上实跑被拒：

```
HTTP 403
{"success":false,
 "error":"Verificarea de securitate Cloudflare Turnstile este obligatorie.
          Reînnoirea automată prin scripturi este interzisă.",
 "error_en":"Cloudflare Turnstile verification is required.
             Automated renewals via scripts are prohibited."}
```

从面板前端 chunk 还原出的现行契约（**仅供记录，本仓库不用它提交**）：

```
POST /api/pelican/renew
{"serverId","email","serverType","turnstileToken"}
Turnstile sitekey 0x4AAAAAAGUbJl92hTCCKCV2，appearance "always"，挂在续期弹窗里
```

对方明确禁止脚本自动续期，所以本仓库只做三件事：读到期时间、到窗口提醒人来点、把可点性判定结果一起发出来。

## 两个脚本

| 文件 | 作用 | 触发 |
|---|---|---|
| `probe.py` | 读 `expiresAt` / `remainingSeconds` / `canRenew`；到窗口后开浏览器判定「Renew Server」入口是否可见可点；发 TG | `renew.yml`，cron `23 */6 * * *` |
| `liveness.py` | 每小时只读判活；接口恢复且进窗口时 dispatch 一次 `click=1` 补证据 | `liveness.yml`，cron `11 * * * *` |

只读接口（免鉴权，用来核实）：

```
GET https://coalbyte.com/api/pelican/server?id=<serverId>&email=<email>
-> server.renewal{expiresAt, remainingSeconds, canRenew, exempt}
```

这个接口会**三态抖动**：`200` / `curl(28) 45s 超时` / `404 {"error":"Server not found."}`，同一分钟内能看到两种。所以探针必须重试，且**任意一次 200 就算活**。

## 变量与 Secret

| 名称 | 类型 | 说明 |
|---|---|---|
| `EMAIL` | secret | 账号邮箱 |
| `SERVER_IDS` | secret | 服务器 identifier，逗号分隔（当前 `aa51a4eb`）。**probe 支持多台，liveness 只盯第一台** |
| `CB_PASSWORD` | secret | Supabase 密码。不配 → 只做接口探针，不做浏览器判定 |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | secret | 通知 |
| `MIN_HOURS_LEFT` | **variable** | 剩余低于此值才动手，当前 **96**（周期实测 5 天 / 120 小时）。代码默认 72，以变量为准 |
| `ALERT_COOLDOWN_HOURS` | **variable** | 同类告警最小间隔，当前 12 |

`workflow_dispatch` 有输入 `click`，默认 `"0"`：

- `click=0`（默认）：只判定 + 提醒人来点，`exit 0`。
- `click=1`：真点一次并核实 `expiresAt` 是否变化。**只用于补证据**，由 liveness 自动触发，封顶 3 次。

## 状态文件

`.state/liveness.json`

```json
{"evidence_attempts": 0, "last_alert_date": ""}
```

- `evidence_attempts`：已触发过几次 `click=1` 补证据，上限 **3**。
- `last_alert_date`：接口不可用告警的日期，一天最多一条。

**额度怎么复位**：补证据烧完 3 次后**没有自愈路径**。要重新武装，改 `.state/liveness.json` 把 `evidence_attempts` 归零并提交到 `main`：

```bash
# 本地
echo '{"evidence_attempts": 0, "last_alert_date": ""}' > .state/liveness.json
git commit -am "state: reset evidence_attempts" && git push
```

`last_alert_date` 同理——写成空串，下一条接口告警就能立刻发出（否则要等次日）。

`renew_state.json` 是 probe 的告警冷却与最近判定记录（`last_alert_at` / `stage` / `expires_at`），一般不用手改。

## 失败分档（读日志先看这个）

| stage | 含义 | 下一步 |
|---|---|---|
| `judged_only` | 到窗口，入口可见可点，**脚本没点** | 人去点 |
| `not_found` | 页面上找不到 `Renew Server` | 看 artifact 里的按钮清单 |
| `click_failed` / `confirm_failed` | 匹配到了但点不动 | 看 `diag/*.png` |
| `after_unavailable` | 点击已发出，但事后读不到到期时间 | **结果未知，不是没生效**；接口稳定后重跑 |
| `present_blocked` | 入口存在但不可点 | 服务端状态问题 |

## 诊断产物

每次运行会生成 `diag/probe_diag.json`（各选择器 `count`、按钮文案、截图路径、`[NET]` 抓到的续期响应）和 `diag/*.png`，通过 artifact `probe-diag` 上传，保留 14 天。`diag/` 已在 `.gitignore` 里，永不入库。

## 本地自检

```bash
python tests/test_logic.py        # 三个不变量：空 renewal≠0 天 / 窗口外不消费 / 上限 3
```

## 已知边界

- `/api/pelican/server` 2026-11-29 起三态抖动，读不到时脚本只报「接口不可用」，不会把 unknown 说成「没续期」。
- 点击链路的验收（`clicked=True` + `expiresAt` 变化 + `[NET] POST /api/pelican/renew -> 200`）在抖动期间**没有证据**，接口恢复后由 liveness 自动补一次。
