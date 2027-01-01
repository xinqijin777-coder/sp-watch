#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smokingpipes 稀有斗草补货监控（GitHub Actions / VPS 通用单轮版）

设计要点
- 由 GitHub Actions runner（或境外 VPS）自己访问 smokingpipes.com，本机网络不跨境。
- 明确标识监控客户端。遇到拒绝访问或限流时停止本轮，保存冷却时间。
- 只在"缺货 -> 有货"跳变时告警；重复提醒有间隔锁。
- 状态只在跳变时写盘（CI 里据此决定是否提交 state.json，避免刷爆提交历史）。
- 告警走企业微信群机器人 webhook（repo secret SP_WECOM_WEBHOOK）。

用法
  python3 sp_watch_ci.py --once --dry-run    # 跑一轮，只打印不推送
  python3 sp_watch_ci.py --once              # 跑一轮（CI 用），有货才推送
  python3 sp_watch_ci.py --dump              # 打印解析到的指定商品，排查用
  python3 sp_watch_ci.py --test-push         # 发测试消息验证 webhook
  python3 sp_watch_ci.py                     # 常驻轮询（VPS 用，交给 systemd）

依赖： pip install curl_cffi
"""
import argparse
from email.utils import parsedate_to_datetime
import json
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

try:
    from curl_cffi import requests as creq
except ImportError:
    sys.stderr.write("缺少依赖: pip install curl_cffi\n")
    sys.exit(2)

# ============================ 配置区（改这里） ============================
BASE = "https://www.smokingpipes.com"

# 企业微信群机器人 webhook：GitHub Actions 里配成 repo secret: SP_WECOM_WEBHOOK
WECOM_WEBHOOK = os.environ.get("SP_WECOM_WEBHOOK", "")

# 可选代理：GitHub runner 访问站点被拒时，可在 Actions secret SP_PROXY 中配置
# 有权限使用的 HTTP(S) 代理 URL。不要把代理凭据写进仓库。
SP_PROXY = os.environ.get("SP_PROXY", "").strip()

# 品牌页仅用于读取数据。只记录、输出和提醒以下三个 SKU。
BRANDS = [
    ("Wessex", "/pipe-tobacco/wessex/"),
    ("Fribourg & Treyer", "/pipe-tobacco/fribourg-treyer/"),
    ("Samuel Gawith", "/pipe-tobacco/samuel-gawith/?displayNum=72"),
]
TARGETS = {
    "Wessex": {
        "003-068-0023": "Gold Brick Virginia Plug 100g",  # product_id=15990
    },
    "Fribourg & Treyer": {
        "003-028-0009": "Special Brown Flake 50g",  # product_id=1270
    },
    "Samuel Gawith": {
        "003-059-0094": "St. James Plug 8oz",  # product_id=526546
    },
}

INTERVAL_SEC = 45          # 基础轮询间隔（秒）
JITTER_SEC = 25            # 随机抖动上限，实际间隔 = INTERVAL + rand(0, JITTER)
REMIND_HOURS = 12          # 仍在售时，多少小时后再提醒一次
BLOCK_BACKOFF_MIN = 10     # 被 Cloudflare 拦时的退避起点（分钟），之后指数增长到上限
BLOCK_BACKOFF_MAX_MIN = 45
FIRST_RUN_ALERT = False    # 首次部署时若已有货是否立刻告警（False = 只记录基线，防刷屏）

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
LOG_FILE = os.path.join(HERE, "watch.log")
CST = timezone(timedelta(hours=8))

CF_MARKERS = (
    "just a moment",
    "cf-challenge",
    "attention required",
    "enable javascript and cookies to continue",
    "checking your browser",
    "cf-error-details",
)
# =======================================================================


def now_cst():
    return datetime.now(CST)


def log(msg):
    line = "[%s] %s" % (now_cst().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        if os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
    except Exception:
        pass


def strip_tags(s):
    s = re.sub(r"(?is)<script.*?</script>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    for a, b in (("&amp;", "&"), ("&nbsp;", " "), ("&#39;", "'"), ("&quot;", '"')):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"items": {}, "fail_streak": 0, "last_run": None}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def new_session():
    kwargs = {
        "headers": {
            "User-Agent": "sp-watch/1.0 (stock monitor)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    if SP_PROXY:
        kwargs["proxies"] = {"http": SP_PROXY, "https": SP_PROXY}
    return creq.Session(**kwargs)


def retry_deadline(value):
    # Retry-After 可以是秒数或 HTTP 日期，不能缩短原有的六小时暂停。
    now = int(time.time())
    minimum = now + 6 * 3600
    if not value:
        return minimum
    try:
        value = value.strip()
        deadline = (now + int(value) if re.fullmatch(r"[0-9]+", value)
                    else int(parsedate_to_datetime(value).timestamp()))
        if deadline > minimum:
            datetime.fromtimestamp(deadline, CST)  # 确保能显示截止时间
            return deadline
    except (ValueError, TypeError, OverflowError, OSError):
        log("Retry-After 无法解析，保留六小时暂停")
    return minimum


def fetch(session, path, attempts=2):
    """返回页面、错误类别和最早可再次访问的时间戳。"""
    url = BASE + path
    kind = None
    for attempt in range(attempts):
        try:
            started = time.monotonic()
            r = session.get(url, timeout=45)
            code = r.status_code
            txt = r.text or ""
            low = txt.lower()
            challenge = r.headers.get("cf-mitigated", "").lower() == "challenge"
            marker = next((m for m in CF_MARKERS if m in low), None)
            if code in (401, 403, 429, 503) or challenge or marker:
                # 仅输出固定类别，避免记录响应正文、Cookie 和请求标识符。
                retry = r.headers.get("Retry-After")
                html_type = r.headers.get("Content-Type", "").lower().startswith("text/html")
                log(f"HTTP {code} path={path} elapsed={time.monotonic() - started:.2f}s "
                    f"challenge_header={challenge} page_marker={marker!r} "
                    f"html={html_type} cf_ray_present={'CF-Ray' in r.headers} "
                    f"auth_challenge={'WWW-Authenticate' in r.headers} "
                    f"retry_after_present={bool(retry)} redirected={r.url != url} "
                    f"proxy_configured={bool(SP_PROXY)}")
                return None, f"blocked HTTP {code}", retry_deadline(retry)
            elif code != 200:
                kind = "http_%s" % code
            elif "product-card" not in low:
                kind = "parse"
                log("  no product cards (len=%d)" % len(txt))
            else:
                return txt, None, None
        except Exception as exc:
            kind = "%s" % type(exc).__name__
            log("  fetch error: %s" % kind)
        if attempt + 1 < attempts:
            time.sleep(3 + attempt * 4)
    return None, kind or "unknown", None


CARD_SPLIT = re.compile(r'(?i)<article class="product-card"')


def parse_cards(html, targets):
    items = []
    for blk in CARD_SPLIT.split(html)[1:]:
        blk = blk.split("</article>")[0]
        pid = re.search(r'data-productid="(\d+)"', blk)
        url = re.search(r'data-url="([^"]+)"', blk)
        title = re.search(r'(?is)product-card-title">\s*<a[^>]*>(.*?)</a>', blk)
        sku = re.search(r'product-card-sku">(.*?)<', blk)
        code = strip_tags(sku.group(1)) if sku else ""
        if code not in targets:
            continue
        price = re.search(r'product-card-base-price">(.*?)<', blk)
        if not title:
            continue
        nostock = "product-card-nostock-msg" in blk
        addcart = "product-card-add-to-cart-btn" in blk
        in_stock = (not nostock) and (addcart or bool(price))
        items.append({
            "id": pid.group(1) if pid else "",
            "key": code,
            "name": strip_tags(title.group(1)),
            "sku": code,
            "url": (BASE + url.group(1)) if url else BASE,
            "price": strip_tags(price.group(1)) if price else "",
            "in_stock": bool(in_stock),
        })
    return items


def stock_set(items):
    return ",".join(sorted(k for k, v in items.items() if v.get("in_stock")))


def wecom_send(text, dry=False):
    payload = {"msgtype": "markdown", "markdown": {"content": text[:4000]}}
    if dry:
        print("\n--- DRY RUN, 本应推送到企微 ---\n" + text + "\n--- end ---")
        return True
    if not WECOM_WEBHOOK:
        log("WARN: 未配置 SP_WECOM_WEBHOOK，告警只写日志")
        return False
    try:
        r = creq.post(WECOM_WEBHOOK, json=payload, impersonate="chrome", timeout=20)
        ok = r.status_code == 200 and '"errcode":0' in r.text.replace(" ", "")
        log("wecom push: HTTP %s %s" % (r.status_code, r.text[:120]))
        return ok
    except Exception as exc:
        log("wecom push failed: %s" % exc)
        return False


def notify_health(state, errors, dry=False):
    """Return whether notification state changed. Never acknowledge a failed push."""
    if dry:
        return False
    now = int(time.time())
    deadline = state.get("resume_after", 0)
    paused = deadline > now
    incident = state.get("health_alert")
    failed = paused or bool(errors)
    if not failed and not incident:
        return state.pop("health_retry", None) is not None
    if failed and incident and incident["deadline"] == deadline:
        if paused or now < incident["sent"] + 21600:
            return state.pop("health_retry", None) is not None
    kind = "fault" if failed else "recovery"
    retry = state.get("health_retry", {})
    if retry.get("kind") == kind and retry["after"] > now:
        return False
    stamp = now_cst().strftime("%Y-%m-%d %H:%M:%S")
    if failed:
        reason = "；".join(errors) or "上次访问受阻，目前仍在冷却，未查询库存"
        text = f"**⚠️ Smokingpipes 库存监控异常**\n北京时间：{stamp}\n原因：{reason[:500]}\n库存数据不完整，可能漏报补货。"
        if paused:
            end = datetime.fromtimestamp(deadline, CST).strftime("%Y-%m-%d %H:%M:%S")
            text += f"\n冷却截止：{end}（北京时间）\n冷却结束后仅在 19:00–次日 02:00 时段重试。"
    else:
        text = f"**✅ Smokingpipes 库存监控已恢复**\n北京时间：{stamp}\n本轮已查到全部监控商品的库存状态，不代表商品已补货。"
    if not wecom_send(text):
        state["health_retry"] = {"kind": kind, "after": now + 300}
        log("WARN health notification failed; retry after 5 minutes")
        return True
    state.pop("health_retry", None)
    if failed:
        state["health_alert"] = {"deadline": deadline, "sent": now}
    else:
        state.pop("health_alert", None)
    log(f"health notification sent: {kind}")
    return True


def report_check(message, warning=False):
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Smokingpipes 库存检查\n\n{message}\n")
        if warning:
            print(f"::warning::{message}")


def run_once(dry=False, dump=False):
    state = load_state()
    allowed = {f"{brand}|{sku}" for brand, targets in TARGETS.items() for sku in targets}
    previous = state.get("items", {})
    prev = {k: v for k, v in previous.items() if k in allowed}
    if previous and not prev:
        state["fail_streak"] = 0
    first_run = not prev
    now = now_cst()
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")

    resume = state.get("resume_after", 0)
    if resume > time.time():
        message = "冷却中，未查询库存。暂停访问至 %s" % datetime.fromtimestamp(resume, CST).isoformat()
        log("SKIP " + message)
        report_check(message)
        if notify_health(state, [], dry):
            save_state(state)
        return 0
    state.pop("resume_after", None)
    session = new_session()
    alerts, errors, fetched_any = [], [], False
    blocked_only = False
    has_nonblocked_error = False
    new_items = dict(prev)

    for index, (brand, path) in enumerate(BRANDS):
        if index:
            time.sleep(2)
        html, err, deadline = fetch(session, path)
        if html is None:
            errors.append("%s(%s)" % (brand, err))
            if deadline is not None:
                blocked_only = True
                log("WARN %s: %s" % (brand, err))
                state["resume_after"] = deadline
                log("停止本轮，暂停访问至 %s" % datetime.fromtimestamp(deadline, CST).isoformat())
                break
            has_nonblocked_error = True
            log("FAIL %s: %s" % (brand, err))
            continue
        targets = TARGETS[brand]
        cards = parse_cards(html, targets)
        found = {card["sku"]: card for card in cards}
        for code in targets.keys() - found.keys():
            has_nonblocked_error = True
            message = f"{brand}: missing {targets[code]} ({code})"
            errors.append(message)
            log("FAIL " + message)
        if not found:
            continue
        cards = list(found.values())
        fetched_any = True
        in_stock_n = sum(1 for c in cards if c["in_stock"])
        log("OK %s: %d 款, 在售 %d" % (brand, len(cards), in_stock_n))
        if dump:
            for c in cards:
                print("   [%s] %s | %s | %s" % ("有货" if c["in_stock"] else "缺货",
                                                c["name"][:46], c["price"] or "-", c["url"]))
        for it in cards:
            key = "%s|%s" % (brand, it["key"])
            old = prev.get(key) or {}
            was = bool(old.get("in_stock"))
            is_now = it["in_stock"]
            should, reason = False, ""
            if is_now and not was:
                if not old and not FIRST_RUN_ALERT:
                    reason = ""
                else:
                    should, reason = True, ("首次发现即在售" if not old else "新上架")
            elif is_now and was and old.get("last_alert"):
                try:
                    lt = datetime.strptime(old["last_alert"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
                    if now - lt >= timedelta(hours=REMIND_HOURS):
                        should, reason = True, "仍在售"
                except Exception:
                    pass
            rec = dict(old)
            rec.update({"brand": brand, "name": it["name"], "sku": it["sku"], "url": it["url"],
                        "price": it["price"], "in_stock": is_now, "seen_at": now_s})
            if should:
                rec["last_alert"] = now_s
                alerts.append((brand, rec, reason))
            new_items[key] = rec

    jumped = stock_set(new_items) != stock_set(prev)
    need_save = (bool(resume) or previous.keys() != new_items.keys() or jumped or bool(alerts)
                 or bool(errors) or bool(state.get("fail_streak")))
    state["items"] = new_items
    if fetched_any and not errors:
        state["fail_streak"] = 0
    else:
        state["fail_streak"] = int(state.get("fail_streak", 0)) + 1
    if not fetched_any and not errors:
        errors.append("未获取到库存数据")
    if notify_health(state, errors, dry):
        need_save = True
    if need_save and not dry:
        state["last_run"] = now_s
        save_state(state)
        log("state saved (first_run=%s jumped=%s alerts=%d)" % (first_run, jumped, len(alerts)))

    if alerts:
        lines = ["**🚨 Smokingpipes 斗草到货 %s**" % now_s, ""]
        by_brand = {}
        for brand, rec, reason in alerts:
            by_brand.setdefault(brand, []).append((rec, reason))
        for brand, rows in by_brand.items():
            lines.append("**【%s】%d 款**" % (brand, len(rows)))
            for rec, reason in rows:
                lines.append("- [%s](%s) %s（%s）" % (rec["name"], rec["url"],
                                                     rec.get("price") or "见页面", reason))
            lines.append("")
        lines.append("手慢无，稀有调配常几小时内售罄。")
        wecom_send("\n".join(lines), dry=dry)
        log("ALERT %d 款: %s" % (len(alerts), ", ".join(r["name"] for _b, r, _x in alerts)[:200]))

    if blocked_only:
        end = datetime.fromtimestamp(state["resume_after"], CST).isoformat()
        report_check(f"库存查询未完成，{errors[-1]}。暂停访问至 {end}", warning=True)
    elif errors:
        report_check("库存查询未完成，详见 Check stock 日志。", warning=True)
    else:
        report_check(f"已查询全部 {len(allowed)} 款商品，查询时间 {now_s}（北京时间）。")

    # 保留冷却时间，避免把站点拒绝当作需要立即重试的脚本错误。
    # 解析错误、HTTP 其他错误仍返回失败，便于发现真正的回归。
    if blocked_only and not has_nonblocked_error:
        return 0
    return 0 if fetched_any and not errors else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不推送企微")
    ap.add_argument("--dump", action="store_true", help="打印解析到的指定商品")
    ap.add_argument("--test-push", action="store_true", help="发一条测试消息到企微群，验证 webhook")
    args = ap.parse_args()

    if args.test_push:
        return 0 if wecom_send("**✅ Smokingpipes 监控已上线**\n测试消息 %s\n有货会带上名称/价格/链接。" %
                               now_cst().strftime("%Y-%m-%d %H:%M:%S")) else 1

    if args.once or args.dump:
        return run_once(dry=args.dry_run or args.dump, dump=args.dump)

    log("常驻模式启动：%d 个品牌页, 间隔 %ds+0~%ds" % (len(BRANDS), INTERVAL_SEC, JITTER_SEC))
    backoff_min = 0
    while True:
        try:
            rc = run_once()
            backoff_min = BLOCK_BACKOFF_MIN if rc != 0 else 0
        except Exception:
            log("EXC: %s" % traceback.format_exc().replace("\n", " | ")[:400])
            backoff_min = BLOCK_BACKOFF_MIN if backoff_min == 0 else min(backoff_min * 2, BLOCK_BACKOFF_MAX_MIN)
        if backoff_min:
            sleep = backoff_min * 60 + random.randint(0, 60)
            log("退避 %d 秒后再试" % sleep)
        else:
            sleep = INTERVAL_SEC + random.randint(0, JITTER_SEC)
        time.sleep(sleep)


if __name__ == "__main__":
    sys.exit(main())
