"""王坤PAS 热点系统常驻进程。

循环做四件事：
1. 长轮询 Telegram，处理你对卡片的回复（发 / 改 / 换 / 跳过）
2. 活跃时段内每 poll_minutes 分钟读一次「关注」时间线，挑上升最快的大号新帖让 Gemini 打分起草，高分的发卡片
3. 每 sweep_hours 小时联网扫一次热点，起草 @grok 提问 / 热点评论 / 引用转发
4. 每周一上午发一条周报
所有卡片、你的决定和发出的链接都记在 records/YYYY-MM-DD.md。

运行：python -m hotspot.daemon        （计划任务 "X Hotspot Daemon" 负责开机拉起和掉线重启）
"""

import json
import math
import msvcrt
import random
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import llm, styles, tg
from .config import ACCOUNT, DATA, HANDLE, LOGS, RECORDS, load_prefs, save_secret, secret
from .xweb import XSession, download_image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tweet_text import split_to_fit, weighted_len  # noqa: E402

PT = ZoneInfo("America/Los_Angeles")
STATE_FILE = DATA / "state.json"
LOG_FILE = LOGS / "hotspot.log"
HEARTBEAT = LOGS / "hotspot_heartbeat.json"
KIND_LABEL = {"reply": "回复", "grok": "@grok", "quote": "引用转发", "commentary": "热点评论"}
HELP = ("回复本消息：1 / 2 / 3 发对应版本 · 直接写文字 = 按你写的发 · 加「不要图」去掉配图 · "
        "换（可加要求）= 重写 · 跳过")


# ---------------- 基础 ----------------

def log(msg: str):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"tg_offset": 0, "seen": {}, "cards": {}, "msg_to_card": {}, "counters": {},
            "events_done": [], "next_card": 1, "tg_sent": [], "paused": False, "recent_hot": []}


def save_state(st: dict):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def today_key() -> str:
    return datetime.now(PT).strftime("%Y-%m-%d")


def counters(st) -> dict:
    return st["counters"].setdefault(today_key(), {"reply": 0, "grok": 0, "quote": 0, "commentary": 0,
                                                    "total": 0, "cards": 0})


def record(text: str):
    p = RECORDS / f"{today_key()}.md"
    if not p.exists():
        p.write_text(f"# 王坤PAS 热点记录 {today_key()}\n\n", encoding="utf-8")
    with open(p, "a", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n\n")


def active_now(prefs) -> bool:
    h0, h1 = prefs["active_hours_pt"]
    return h0 <= datetime.now(PT).hour < h1


def fmt_n(n: int) -> str:
    return f"{n / 10000:.1f}万" if n >= 10000 else str(n)


# ---------------- 卡片 ----------------

def cap_ok(st, prefs, kind) -> bool:
    c = counters(st)
    caps = prefs["daily_caps"]
    if c["total"] >= caps["total"] or c.get(kind, 0) >= caps.get(kind, 99):
        return False
    hour_ago = time.time() - 3600
    st["tg_sent"] = [t for t in st["tg_sent"] if t > hour_ago]
    return len(st["tg_sent"]) + len(st.get("held", [])) < prefs["max_tg_cards_per_hour"]


def is_reply_card(card) -> bool:
    """回复别人帖子的卡片（含轮询里 @grok 回复原帖）：时效强，批准后直接发，不排队。"""
    return card["kind"] in ("reply", "grok") and bool(card.get("source"))


def deliver(st, prefs, card: dict):
    """连续 max_unanswered_cards 张卡片没回复时，新卡片先压着，等你回复任意一张再发。"""
    if st.get("unanswered", 0) >= prefs.get("max_unanswered_cards", 2):
        card["status"] = "held"
        card["held_at"] = time.time()
        st.setdefault("held", []).append(card["id"])
        log(f"#{card['id']} 先压着：已有 {st['unanswered']} 张卡片没回复")
        return
    send_card(st, card)


def flush_held(st, prefs):
    """回复类卡片压超过 reply_hold_expire_minutes 就作废；未回复数没满时按先后补发压着的卡片。"""
    now = time.time()
    keep = []
    for cid in st.get("held", []):
        card = st["cards"][str(cid)]
        if is_reply_card(card) and now - card["held_at"] > prefs.get("reply_hold_expire_minutes", 30) * 60:
            card["status"] = "expired"
            record(f"- #{cid} 压了超过 {prefs.get('reply_hold_expire_minutes', 30)} 分钟没轮到发给你，作废")
            log(f"#{cid} 回复类卡片压太久，作废")
            continue
        keep.append(cid)
    st["held"] = keep
    while st["held"] and st.get("unanswered", 0) < prefs.get("max_unanswered_cards", 2):
        card = st["cards"][str(st["held"].pop(0))]
        card["status"] = "pending"
        send_card(st, card)


def send_card(st, card: dict):
    cid = card["id"]
    score = card.get("score", "-")
    head = f"#{cid} {KIND_LABEL[card['kind']]} · " + ("热点扫描" if score == "热点" else f"评分 {score}/10") \
        + (f" · 仿 @{card['style'].lstrip('@')}" if card.get("style") else "")
    lines = [head]
    if card.get("source"):
        s = card["source"]
        lines.append(f"@{s['author']}（{fmt_n(s['followers'])}粉）· {s['age_min']}分钟前 · "
                     f"{fmt_n(s['views'])}浏览 {s['likes']}赞 {s['replies']}回复")
        lines.append("「" + s["text"][:180].replace("\n", " ") + ("…」" if len(s["text"]) > 180 else "」"))
        lines.append(s["url"])
    if card.get("event"):
        lines.append("事件：" + card["event"])
    if card.get("facts"):
        lines.append("核实：" + "；".join(card["facts"])[:600])
    if card.get("why"):
        lines.append("理由：" + card["why"])
    lines.append("")
    for i, o in enumerate(card["options"], 1):
        lines.append(f"{i}️⃣ {o}")
        lines.append("")
    lines.append(HELP)
    text = "\n".join(lines)

    msg_ids = []
    if len(text) > 3500 or any(len(o) > 700 for o in card["options"]):
        p = DATA / "tg_files" / f"card_{cid}.md"
        p.parent.mkdir(exist_ok=True)
        p.write_text(text, encoding="utf-8")
        msg_ids.append(tg.send_document(str(p), caption=f"{head}（长稿，见文件）\n{HELP}"))
    else:
        msg_ids.append(tg.send(text))
    if card.get("image_path"):
        f = card.get("image_from") or {}
        msg_ids.append(tg.send_photo(card["image_path"],
                                     caption=f"#{cid} 配图，取自 @{f.get('author')} 的帖子（{fmt_n(f.get('views', 0))}浏览）\n"
                                             f"{f.get('url', '')}\n回复「不要图」可去掉",
                                     reply_to=msg_ids[0]))
    card["tg_msgs"] = msg_ids
    for m in msg_ids:
        st["msg_to_card"][str(m)] = cid
    st["tg_sent"].append(time.time())
    st["unanswered"] = st.get("unanswered", 0) + 1
    counters(st)["cards"] += 1


def new_card(st, prefs, **kw) -> dict:
    cid = st["next_card"]
    st["next_card"] += 1
    card = {"id": cid, "status": "pending", "created": datetime.now(timezone.utc).isoformat(), **kw}
    st["cards"][str(cid)] = card
    deliver(st, prefs, card)
    src = card.get("source") or {}
    opts = "\n".join(f"  {i}. {o}" for i, o in enumerate(card["options"], 1))
    record(f"## #{cid} {KIND_LABEL[card['kind']]} · {datetime.now(PT).strftime('%H:%M')} PT · 评分 {card.get('score', '-')}\n"
           + (f"- 原帖：{src.get('url')}（@{src.get('author')}）\n" if src else "")
           + (f"- 事件：{card.get('event')}\n" if card.get("event") else "")
           + f"- 理由：{card.get('why', '')}\n- 草稿：\n{opts}"
           + ("\n- 配图：取自 " + card["image_from"]["url"] if card.get("image_from") else ""))
    return card


# ---------------- 监控 ----------------

def run_poll(st, prefs):
    with XSession() as x:
        tl = x.following_timeline()
    now = datetime.now(timezone.utc)
    fresh = []
    for t in tl:
        age = (now - datetime.fromisoformat(t["created_at"])).total_seconds() / 60
        t["age_min"] = int(age)
        if t["author"].lower() == HANDLE.lower() or t["is_reply"] or t["is_retweet"]:
            continue
        if age > prefs["max_post_age_minutes"] or t["id"] in st["seen"]:
            continue
        if t["followers"] < 5000 and t["views"] < 3000:
            continue
        eng = t["likes"] + 2 * t["retweets"] + 3 * t["replies"] + 2 * t["quotes"]
        t["velocity"] = (eng + t["views"] / 100) / max(age, 3)
        t["rank"] = t["velocity"] * (1 + math.log10(max(t["followers"], 10)) / 6)
        fresh.append(t)
    # 记下最近的热帖，热点扫描时用
    hot = sorted([t for t in tl if not t["is_reply"] and t["author"].lower() != HANDLE.lower()],
                 key=lambda t: t["views"], reverse=True)[:30]
    st["recent_hot"] = [{k: t[k] for k in ("url", "author", "text", "views")} for t in hot]
    fresh.sort(key=lambda t: t["rank"], reverse=True)
    picks = fresh[:prefs["candidates_per_poll"]]
    log(f"轮询：时间线 {len(tl)} 条，新鲜候选 {len(fresh)}，送评 {len(picks)}")
    if not picks:
        return
    for t in picks:
        st["seen"][t["id"]] = time.time()
    by_id = {t["id"]: t for t in picks}
    drafts = llm.draft_for_tweets(picks, prefs, styles.menu(styles.load_all()))
    sent = 0
    for d in sorted(drafts, key=lambda d: d.get("score", 0), reverse=True):
        t = by_id.get(str(d.get("id")))
        if not t or d.get("action") in (None, "skip") or d.get("score", 0) < prefs["min_score_to_send"]:
            continue
        kind = d["action"] if d["action"] in ("reply", "grok", "quote") else "reply"
        if not d.get("options") or not cap_ok(st, prefs, kind):
            continue
        new_card(st, prefs, kind=kind, score=d.get("score"), why=d.get("why", ""), options=d["options"][:3],
                 urgency=d.get("urgency", "high"), style=d.get("style", ""),
                 source={k: t[k] for k in ("id", "author", "followers", "age_min", "views",
                                                                "likes", "replies", "text", "url")}
                 | {"created_at_ts": datetime.fromisoformat(t["created_at"]).timestamp()},
                 context=f"@{t['author']}：{t['text'][:600]}")
        sent += 1
    log(f"轮询：Gemini 评估 {len(drafts)} 条，发出卡片 {sent} 张")


def find_image(x, query: str, event: str):
    """在 X 上搜事件，取浏览最高的几条带照片的别人的帖子，让 Gemini 看图挑最贴合的一张；都不合适就不配图。"""
    import requests
    if not query:
        return None, None
    try:
        res = [t for t in x.search(query) if t["media"] and t["author"].lower() != HANDLE.lower()]
    except Exception as e:  # noqa: BLE001
        log(f"搜图失败 {query}: {e}")
        return None, None
    cands = []
    for t in sorted(res, key=lambda t: t["views"], reverse=True)[:6]:
        try:
            r = requests.get(t["media"][0] + "?name=small", timeout=20)
            r.raise_for_status()
            cands.append({**t, "image_bytes": r.content})
        except Exception:  # noqa: BLE001
            continue
    if not cands:
        return None, None
    idx, why = llm.pick_image(event, cands)
    log(f"挑图「{query}」：{len(cands)} 张候选，选 {idx}（{why}）")
    if not 0 <= idx < len(cands):
        return None, None
    best = cands[idx]
    try:
        path = download_image(best["media"][0], DATA / "images" / f"img_{time.time_ns()}.jpg")
    except Exception as e:  # noqa: BLE001
        log(f"下载图片失败: {e}")
        return None, None
    return path, {k: best[k] for k in ("author", "url", "views")}


def run_sweep(st, prefs):
    with XSession() as x:
        trends = x.trends()
        items = llm.sweep_hotspots(trends, st.get("recent_hot", []), prefs, st["events_done"],
                                   styles.menu(styles.load_all()))
        for it in items:  # 引用转发自带原帖的图，原创帖才需要搬图
            if it.get("action") in ("grok", "commentary"):
                it["_img"] = find_image(x, it.get("image_query", ""), it.get("event", ""))
    sent = 0
    for it in items:
        kind = it.get("action")
        if kind not in ("grok", "commentary", "quote") or not it.get("options"):
            continue
        if kind == "quote" and not it.get("quote_url"):
            continue
        if not cap_ok(st, prefs, kind):
            continue
        st["events_done"].append(it.get("event", "")[:40])
        st["events_done"] = st["events_done"][-60:]
        new_card(st, prefs, kind=kind, score="热点", event=it.get("event", ""), why=it.get("why_hot", ""),
                 facts=it.get("facts", []), options=it["options"][:3],
                 image_path=(it.get("_img") or (None, None))[0], image_from=(it.get("_img") or (None, None))[1],
                 quote_url=it.get("quote_url"), context=it.get("event", ""), urgency=it.get("urgency", "normal"),
                 style=it.get("style", ""))
        sent += 1
    log(f"热点扫描：趋势 {len(trends)} 个，Gemini 给出 {len(items)} 个事件，发出卡片 {sent} 张")


# ---------------- 发布 ----------------

def publish(card: dict, text: str, use_image: bool) -> list:
    """按卡片类型发出去，返回发出的链接列表。超过 280 的自动拆成串推。"""
    parts = []
    for seg in [s.strip() for s in re.split(r"\n-{3,}\n", text) if s.strip()]:
        parts.extend(split_to_fit(seg))
    image = card.get("image_path") if use_image else None
    urls = []
    with XSession() as x:
        if card["kind"] == "quote":
            target = card.get("quote_url") or card["source"]["url"]
            first = x.quote(parts[0], target)
        elif card["kind"] in ("reply", "grok") and card.get("source"):
            first = x.post(parts[0], reply_to=card["source"]["id"], image=image)
        else:
            first = x.post(parts[0], image=image)
        urls.append(f"https://x.com/{HANDLE}/status/{first}")
        prev = first
        for p in parts[1:]:
            prev = x.post(p, reply_to=prev)
            urls.append(f"https://x.com/{HANDLE}/status/{prev}")
    return urls


def handle_message(st, prefs, msg: dict):
    chat = msg.get("chat", {})
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if chat.get("type") != "private":
        return
    if not tg.chat_id():
        save_secret("telegram.env", "TELEGRAM_CHAT_ID", str(chat["id"]))
        tg.send("✅ 已绑定。之后王坤PAS 的热点草稿都会私发到这里。")
        log(f"绑定 Telegram 私聊 {chat.get('username')}")
        return
    if str(chat["id"]) != str(tg.chat_id()):
        return  # 只听你一个人的

    low = text.lower()
    if low in ("状态", "status", "/status"):
        c = counters(st)
        tg.send(f"今天：卡片 {c['cards']} 张，已发 {c['total']} 条（回复 {c['reply']} / @grok {c['grok']} / "
                f"评论 {c['commentary']} / 引用 {c['quote']}）。{'⏸ 已暂停' if st['paused'] else '▶ 运行中'}"
                + "".join(f"\n🕒 #{i['card']} {hhmm(i['due'])}" for i in st.get("outbox", []))
                + (f"\n📥 还有 {len(st['held'])} 张卡片压着，等你回复之前的卡片后再发" if st.get("held") else ""))
        return
    if low in ("暂停", "/pause"):
        st["paused"] = True
        tg.send("⏸ 已暂停推送新卡片（发「恢复」继续）。")
        return
    if low in ("恢复", "/resume"):
        st["paused"] = False
        tg.send("▶ 已恢复。")
        return
    if low in ("/start", "/help", "帮助"):
        tg.send("王坤PAS 热点助手。\n" + HELP + "\n其他：状态 / 暂停 / 恢复。不回复卡片时，用「#编号 内容」指定卡片。")
        return

    # 找到对应卡片：优先看回复的是哪条消息，其次 #编号
    cid = None
    rt = msg.get("reply_to_message")
    if rt:
        cid = st["msg_to_card"].get(str(rt.get("message_id")))
    m = re.match(r"#(\d+)\s*(.*)", text, re.S)
    if not cid and m:
        cid, text = int(m.group(1)), m.group(2).strip()
    card = st["cards"].get(str(cid)) if cid else None
    if not card:
        tg.send("没认出是哪张卡片：请直接回复那张卡片，或用「#编号 内容」。", reply_to=msg["message_id"])
        return
    if card["status"] in ("held",):
        tg.send(f"#{card['id']} 还没发给你，先回复已经收到的卡片。", reply_to=msg["message_id"])
        return
    st["unanswered"] = 0  # 你回了卡片，未回复计数清零，压着的卡片接着发
    try:
        act_on_card(st, prefs, msg, card, text)
    finally:
        flush_held(st, prefs)


def act_on_card(st, prefs, msg: dict, card: dict, text: str):
    if card["status"] in ("posted", "skipped", "expired"):
        tg.send(f"#{card['id']} " + {"posted": "已经发过了。", "skipped": "已经跳过了。",
                                      "expired": "已作废。"}[card["status"]], reply_to=msg["message_id"])
        return

    use_image = True
    for flag in ("不要图", "无图", "不配图"):
        if flag in text:
            use_image = False
            text = text.replace(flag, "").strip()

    if text in ("跳过", "不发", "skip", "x", "X"):
        st["outbox"] = [i for i in st.get("outbox", []) if i["card"] != card["id"]]
        st["direct"] = [i for i in st.get("direct", []) if i["card"] != card["id"]]
        card["status"] = "skipped"
        tg.send(f"#{card['id']} 已跳过。", reply_to=msg["message_id"])
        record(f"- #{card['id']} 你的决定：跳过")
        return
    if text.startswith("换"):
        prof = {k: v for k, v in styles.load_all().items() if k.lower() == card.get("style", "").lstrip("@").lower()}
        opts = llm.regenerate(card, prefs, hint=text[1:].strip(), style_menu=styles.menu(prof, 6, 3))
        if not opts:
            tg.send("重写失败，稍后再试。", reply_to=msg["message_id"])
            return
        card["options"] = opts[:3]
        send_card(st, card)
        record(f"- #{card['id']} 你要求重写：{text[1:].strip() or '换个角度'}")
        return
    if text in ("1", "2", "3"):
        idx = int(text) - 1
        if idx >= len(card["options"]):
            tg.send("没有这个版本。", reply_to=msg["message_id"])
            return
        final, how = card["options"][idx], f"选第 {text} 版"
    elif text.startswith("改"):
        final, how = text[1:].lstrip("：: ").strip(), "你改写后发"
    elif len(text) >= 2:
        final, how = text, "按你写的发"
    else:
        tg.send("没看懂，" + HELP, reply_to=msg["message_id"])
        return

    if card["kind"] == "grok" and "@grok" not in final.lower():
        final = "@grok " + final
    item = {"card": card["id"], "text": final, "use_image": use_image and bool(card.get("image_path")),
            "reply_msg": msg["message_id"], "how": how, "approved": time.time(), "fails": 0}
    record(f"- #{card['id']} 你的决定：{how}{'（不要图）' if not use_image else ''}"
           + ("，回复类直接发" if is_reply_card(card) else "，进发布队列"))
    if is_reply_card(card):  # 回复时效强：不排队，马上发
        st["direct"] = [i for i in st.get("direct", []) if i["card"] != card["id"]] + [item]
        card["status"] = "queued"
        process_direct(st, prefs)
        return
    box = st.setdefault("outbox", [])
    old = next((i for i in box if i["card"] == card["id"]), None)
    if old:  # 重复回复 = 换成新版本，排队位置和时间不变
        old.update(text=item["text"], use_image=item["use_image"], reply_msg=item["reply_msg"], how=how)
        tg.send(f"🕒 #{card['id']} 已换成新版本，仍在 {hhmm(old['due'])} 发", reply_to=msg["message_id"])
        return
    box.append(item)
    card["status"] = "queued"
    changed = reschedule(st, prefs)
    if item["due"] <= time.time() + 30:
        process_outbox(st, prefs)  # 可以立刻发：发完直接回「已发」
    else:
        tg.send(f"🕒 #{card['id']} 定在 {hhmm(item['due'])} 发（{why_later(st, prefs, item)}）", reply_to=msg["message_id"])
    notify_shifts(st, changed, exclude=card["id"])


# ---------------- 发布队列 ----------------
# 回复类（is_reply_card）批准后直接发，走 st["direct"]，失败隔几分钟重试；
# 其他类型按批准先后排队（不插队），每条和上一条排队发出的帖子隔 10–40 分钟的随机间隔。

def hhmm(ts: float) -> str:
    d = datetime.fromtimestamp(ts, PT)
    day = "" if d.date() == datetime.now(PT).date() else ("明天 " if (d.date() - datetime.now(PT).date()).days == 1 else d.strftime("%m-%d "))
    return f"{day}{d.strftime('%H:%M')} PT"


def into_window(ts: float, prefs) -> float:
    h0, h1 = prefs["active_hours_pt"]
    d = datetime.fromtimestamp(ts, PT)
    if d.hour < h0:
        d = d.replace(hour=h0, minute=0, second=0)
    elif h1 < 24 and d.hour >= h1:
        d = (d + timedelta(days=1)).replace(hour=h0, minute=0, second=0)
    return d.timestamp()


def reschedule(st, prefs) -> dict:
    """按批准先后排；每条的间隔在入队时随机定好（queue_gap_minutes 区间）。返回被顺延超过 5 分钟的 {卡片号: 旧时间}。"""
    lo, hi = prefs.get("queue_gap_minutes", [10, 40])
    box = st.setdefault("outbox", [])
    box.sort(key=lambda i: i["approved"])
    prev = st.get("last_queue_post_ts", 0)
    now = time.time()
    changed = {}
    for i in box:
        gap = i.setdefault("gap", random.uniform(lo, hi) * 60)
        due = into_window(max(now, prev + gap, i.get("retry_at", 0)), prefs)
        if i.get("notified") and i.get("due"):
            due = max(due, i["due"])  # 已经告诉过你的时间只会顺延，不会提前
            if due - i["due"] > 300:
                changed[i["card"]] = i["due"]
        i["due"] = due
        prev = due
    return changed


def why_later(st, prefs, item) -> str:
    ahead = [i for i in st["outbox"] if i["due"] < item["due"]]
    item["notified"] = True
    if ahead:
        return f"前面还有 {len(ahead)} 条排队，和上一条隔 {round(item['gap'] / 60)} 分钟"
    if not active_now(prefs):
        return "现在不在活跃时段"
    return f"和上一条排队帖子隔 {round(item['gap'] / 60)} 分钟"


def notify_shifts(st, changed: dict, exclude=None):
    for i in st.get("outbox", []):
        if i["card"] in changed and i["card"] != exclude:
            tg.send(f"🕒 #{i['card']} 顺延到 {hhmm(i['due'])}（前面一条没按时发出去）", reply_to=i["reply_msg"])


def try_publish(st, prefs, item, queued: bool) -> str:
    """发一条。返回 done / drop（不再发） / retry（稍后再试）。成功只回一条「已发」。"""
    card = st["cards"][str(item["card"])]
    src = card.get("source") or {}
    if src.get("created_at_ts") and time.time() - src["created_at_ts"] > prefs.get("reply_expire_hours", 6) * 3600:
        card["status"] = "pending"
        tg.send(f"⌛ #{card['id']} 原帖已超过 {prefs.get('reply_expire_hours', 6)} 小时，意义不大，没有发。"
                f"仍想发就再回复一次。", reply_to=item["reply_msg"])
        return "drop"
    try:
        urls = publish(card, item["text"], item["use_image"])
    except Exception as e:  # noqa: BLE001
        item["fails"] += 1
        log(f"发布失败 #{card['id']}（第 {item['fails']} 次）: {e}")
        if item["fails"] >= 3:
            card["status"] = "pending"
            tg.send(f"❌ #{card['id']} 连续 3 次发布失败：{str(e)[:300]}\n可以再回复一次重试。", reply_to=item["reply_msg"])
            return "drop"
        item["retry_at"] = time.time() + (600 if queued else 180)
        return "retry"
    now = time.time()
    st["last_post_ts"] = now
    if queued:
        st["last_queue_post_ts"] = now
    card.update(status="posted", posted=urls, final_text=item["text"],
                posted_at=datetime.now(timezone.utc).isoformat())
    c = counters(st)
    c[card["kind"]] = c.get(card["kind"], 0) + 1
    c["total"] += 1
    tg.send(f"✅ 已发" + ("（拆成串推）" if len(urls) > 1 else "") + "\n" + "\n".join(urls), reply_to=item["reply_msg"])
    record(f"- #{card['id']} 发出：{' '.join(urls)}\n- 正文：{item['text']}")
    log(f"已发 #{card['id']} {urls[0]}")
    return "done"


def process_direct(st, prefs):
    """回复类：批准即发；失败的到 retry_at 再试。"""
    for item in list(st.get("direct", [])):
        if item.get("retry_at", 0) <= time.time() + 1:
            if try_publish(st, prefs, item, queued=False) != "retry":
                st["direct"] = [i for i in st["direct"] if i is not item]


def process_outbox(st, prefs):
    """排队的到点发一条（一次只发一条）。"""
    box = st.get("outbox", [])
    if not box or box[0]["due"] > time.time() + 1:
        return
    if try_publish(st, prefs, box[0], queued=True) != "retry":
        box.pop(0)
    notify_shifts(st, reschedule(st, prefs))


# ---------------- 周报 ----------------

def run_weekly(st):
    with XSession() as x:
        mine = x.my_tweets()
    since = datetime.now(timezone.utc) - timedelta(days=7)
    week = [t for t in mine if datetime.fromisoformat(t["created_at"]) >= since]
    if not week:
        tg.send("📊 周报：过去 7 天没有抓到帖子数据。")
        return
    kinds = {}
    for c in st["cards"].values():
        for u in c.get("posted", []):
            kinds[u.rsplit("/", 1)[-1]] = KIND_LABEL[c["kind"]]
    lines = []
    for t in sorted(week, key=lambda t: t["views"], reverse=True):
        lines.append(f"[{kinds.get(t['id'], 'GitHub/其他')}] {t['views']}浏览 {t['likes']}赞 {t['replies']}回复 "
                     f"{'(回复)' if t['is_reply'] else ''} {t['text'][:80].replace(chr(10), ' ')}")
    total = sum(t["views"] for t in week)
    summary = llm.weekly_summary(f"共 {len(week)} 条，总浏览 {total}\n" + "\n".join(lines[:60]))
    tg.send(f"📊 王坤PAS 周报（{len(week)} 条，总浏览 {fmt_n(total)}）\n\n{summary or '（总结生成失败）'}")
    record(f"## 周报\n{summary}")


# ---------------- 主循环 ----------------

def heartbeat(st, note=""):
    HEARTBEAT.write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                     "note": note, "today": counters(st)}, ensure_ascii=False), encoding="utf-8")


def main():
    lock = open(LOGS / "hotspot.lock", "w")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # 已有一个在跑
    if not secret("TELEGRAM_BOT_TOKEN"):
        log("缺少 TELEGRAM_BOT_TOKEN，退出")
        return
    log("========== 热点系统启动 ==========")
    st = load_state()
    if "last_post_ts" not in st:  # 用已发卡片里最新的时间初始化
        ts = [datetime.fromisoformat(c["posted_at"]).timestamp() for c in st["cards"].values() if c.get("posted_at")]
        st["last_post_ts"] = max(ts, default=0)
    st.setdefault("last_queue_post_ts", st["last_post_ts"])
    st.setdefault("unanswered", 0)
    last_alert = 0
    while True:
        prefs = load_prefs()
        heartbeat(st, "running")
        try:
            for u in tg.get_updates(st["tg_offset"], timeout=20):
                st["tg_offset"] = u["update_id"] + 1
                if u.get("message"):
                    try:
                        handle_message(st, prefs, u["message"])
                    except Exception:  # noqa: BLE001
                        log("处理消息出错:\n" + traceback.format_exc())
                save_state(st)
        except Exception as e:  # noqa: BLE001
            log(f"Telegram 轮询出错: {e}")
            time.sleep(15)

        if not tg.chat_id():
            continue  # 还没绑定私聊，先不推卡片
        now = time.time()
        try:
            process_direct(st, prefs)
            process_outbox(st, prefs)
            flush_held(st, prefs)
            save_state(st)
        except Exception:  # noqa: BLE001
            log("发布队列出错:\n" + traceback.format_exc())
        if now - st.get("last_style_check", 0) >= 3600:
            st["last_style_check"] = now
            todo = styles.stale()
            if todo:
                try:
                    with XSession() as x:
                        for a in todo:
                            try:
                                styles.learn(x, a, log=log)
                            except Exception as e:  # noqa: BLE001
                                log(f"风格学习失败 @{a['handle']}: {e}")
                except Exception as e:  # noqa: BLE001
                    log(f"风格学习出错: {e}")
                save_state(st)
        try:
            if active_now(prefs) and not st["paused"]:
                if now - st.get("last_poll", 0) >= prefs["poll_minutes"] * 60:
                    st["last_poll"] = now
                    run_poll(st, prefs)
                    save_state(st)
                if now - st.get("last_sweep", 0) >= prefs["sweep_hours"] * 3600:
                    st["last_sweep"] = now
                    run_sweep(st, prefs)
                    save_state(st)
            pt = datetime.now(PT)
            if pt.weekday() == 0 and pt.hour >= 9 and st.get("last_weekly") != today_key():
                st["last_weekly"] = today_key()
                run_weekly(st)
                save_state(st)
        except Exception as e:  # noqa: BLE001
            log("任务出错:\n" + traceback.format_exc())
            if "登录凭证失效" in str(e) and now - last_alert > 6 * 3600:
                last_alert = now
                tg.send("⚠️ 王坤PAS 的 X 登录失效了，需要重新导出 Cookie。")
        # 清理 3 天前的已看记录
        cutoff = now - 3 * 86400
        st["seen"] = {k: v for k, v in st["seen"].items() if v > cutoff}


if __name__ == "__main__":
    main()
