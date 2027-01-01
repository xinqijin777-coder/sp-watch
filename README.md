# Smokingpipes 补货监控 · 免费版（GitHub Actions，不买机器）

监控 Wessex、Fribourg & Treyer、Samuel Gawith 品牌页中的指定 SKU，只在「缺货 → 有货」跳变时推企业微信。当前指定商品为 Gold Brick Virginia Plug 100g、Special Brown Flake 50g、St. James Plug 8oz；可在 `sp_watch_ci.py` 的 `TARGETS` 中核对或调整。
零成本：公开仓库的 Actions 分钟数不限。

程序使用 `curl_cffi` 的 Chrome impersonation 请求站点。此设置不保证绕过站点限制：GitHub Actions runner 可能收到 HTTP 403/429。遇到这种响应，程序保留库存状态并进入冷却期；如果你有权使用 HTTP(S) 代理，可在仓库 Actions secrets 中添加可选的 `SP_PROXY`，程序会将其用于库存请求。不要把代理 URL 或凭据提交到仓库。

**代价**：GitHub 定时最短 5 分钟，高峰期可能延后 5–30 分钟。抢「几小时卖不完」的补货够用，抢「几分钟售罄」的首发会慢半拍。

---

## 部署

### 1. 配企业微信 webhook
仓库 Settings → Secrets and variables → Actions → New repository secret
- Name: `SP_WECOM_WEBHOOK`
- Secret: `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxx`

（机器人 webhook：企微群 → 右上角「…」→ 群机器人 → 添加 → 复制）

### 2. 手动跑一次验证
Actions → sp-watch → Run workflow。成功访问页面时，日志会按品牌显示找到的目标商品数和在售数。若日志显示 `SKIP 暂停访问至 ...`，表示前一次请求被拒绝或限流，当前运行按冷却时间跳过，不应反复手动重跑。
```
OK Wessex: 1 款, 在售 0
OK Fribourg & Treyer: 1 款, 在售 0
OK Samuel Gawith: 1 款, 在售 0
```
验证推送通道：在 Actions job 中临时执行 `python sp_watch_ci.py --test-push`，群里应收到测试消息。

之后每 5 分钟自动跑；只在跳变时推企微并提交 `state.json`；`keepalive.yml` 每月提交一次时间戳，防止公开仓库 60 天无活动被自动停掉定时任务。遇到站点阻挡/限流时会记录冷却并跳过扫描；此时 Actions job 不再把预期冷却状态当成程序失败，但非阻挡类 HTTP 或解析错误仍会失败并保留日志。

---

## 已验证 / 未验证

**本仓库的 Actions 曾验证过告警 webhook 返回成功。** 这不代表当前站点扫描可用：2027-01-01 的 runner 日志记录到 HTTP 403，之后进入冷却期。当前请求需要由下一次冷却结束后的 Actions 运行验证；代理配置是否有效也取决于你提供的代理服务。

不要为测试连续触发工作流，避免加重站点限流。

---

## 参数

`sp_watch_ci.py` 顶部：
- `BRANDS` 和 `TARGETS`：分别配置品牌页及要跟踪的 SKU
- `REMIND_HOURS`：仍在售的重复提醒间隔（默认 12 小时）
- `FIRST_RUN_ALERT`：首次部署是否立刻告警现有库存（默认 False）

---

## 可选：把粒度压到 1 分钟

`workflow_dispatch` 不受 5 分钟限制。用免费 Cloudflare Worker 每分钟调 GitHub API 触发：
```js
fetch(`https://api.github.com/repos/xinqijin777-coder/sp-watch/actions/workflows/watch.yml/dispatches`, {
  method: 'POST',
  headers: { authorization: `Bearer ${env.GH_TOKEN}`, accept: 'application/vnd.github+json',
             'content-type': 'application/json', 'user-agent': 'sp-watch' },
  body: JSON.stringify({ ref: 'main' }),
})
```
需要一个 fine-grained token（仅该仓库 Actions:write）。建议只在盯爆款那几天开。

---

## 海关提醒

烟丝属限制进境物品，邮寄进境有免税额与限值，超限退运或征税。少量自用、如实申报。
