"""用 Playwright + 王坤PAS 的 Cookie 操作 X 网页：读关注时间线、热门话题、自己的帖子数据；发帖 / 回复 / 引用（可带图）。

发帖只有拿到 CreateTweet 的 200 返回和新推文 id 才算成功（沿用 cloud_publisher 修过的逻辑）。
"""

import json
import os
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright

from .config import COOKIES_FILE, HANDLE, LOGS

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0")


# ---------------- 解析 ----------------

def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _parse_time(s: str) -> datetime:
    return datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y")


def parse_tweet(t: dict):
    """把 GraphQL 的 Tweet 对象压成简单 dict；解析不了返回 None。"""
    if t.get("__typename") == "TweetWithVisibilityResults":
        t = t.get("tweet", {})
    if t.get("__typename") != "Tweet" or "legacy" not in t:
        return None
    lg = t["legacy"]
    try:
        user = t["core"]["user_results"]["result"]
    except (KeyError, TypeError):
        return None
    screen = (user.get("core") or {}).get("screen_name") or (user.get("legacy") or {}).get("screen_name")
    if not screen:
        return None
    text = lg.get("full_text", "")
    note = (t.get("note_tweet") or {}).get("note_tweet_results", {}).get("result", {}).get("text")
    if note:
        text = note
    quoted = None
    q = (t.get("quoted_status_result") or {}).get("result")
    if q:
        qp = parse_tweet(q)
        if qp:
            quoted = {"author": qp["author"], "text": qp["text"][:500]}
    media = [m.get("media_url_https") for m in (lg.get("extended_entities") or lg.get("entities") or {}).get("media", [])
             if m.get("media_url_https") and m.get("type", "photo") == "photo"]
    views = (t.get("views") or {}).get("count")
    return {
        "id": t.get("rest_id") or lg.get("id_str"),
        "author": screen,
        "author_name": (user.get("core") or {}).get("name", ""),
        "followers": (user.get("relationship_counts") or {}).get("followers")
                     or (user.get("legacy") or {}).get("followers_count") or 0,
        "created_at": _parse_time(lg["created_at"]).isoformat(),
        "text": text,
        "lang": lg.get("lang"),
        "likes": lg.get("favorite_count", 0),
        "retweets": lg.get("retweet_count", 0),
        "replies": lg.get("reply_count", 0),
        "quotes": lg.get("quote_count", 0),
        "views": int(views) if views and str(views).isdigit() else 0,
        "is_reply": bool(lg.get("in_reply_to_status_id_str")),
        "is_retweet": bool(lg.get("retweeted_status_result")),
        "quoted": quoted,
        "media": media[:4],
        "url": f"https://x.com/{screen}/status/{t.get('rest_id') or lg.get('id_str')}",
    }


def tweets_from(payload) -> list:
    seen, out = set(), []
    for o in _walk(payload):
        if o.get("__typename") in ("Tweet", "TweetWithVisibilityResults"):
            p = parse_tweet(o)
            if p and p["id"] not in seen:
                seen.add(p["id"])
                out.append(p)
    return out


def trends_from(payload) -> list:
    out = []
    for o in _walk(payload):
        if o.get("__typename") == "TimelineTrend" or ("trend_metadata" in o and "name" in o):
            meta = o.get("trend_metadata") or {}
            name = o.get("name")
            if name and name not in [x["name"] for x in out]:
                out.append({"name": name, "context": meta.get("domain_context", ""),
                            "volume": meta.get("meta_description", "")})
    return out


# ---------------- 浏览器会话 ----------------

class XSession:
    """with XSession() as x: x.following_timeline() / x.post(...)"""

    def __enter__(self):
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(
            headless=True, channel=os.getenv("X_BROWSER_CHANNEL", "msedge"),
            args=["--disable-dev-shm-usage"])
        self.ctx = self.browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 900})
        self.ctx.add_cookies(json.loads(COOKIES_FILE.read_text(encoding="utf-8")))
        self.page = self.ctx.new_page()
        return self

    def __exit__(self, *exc):
        try:
            self.browser.close()
        finally:
            self._pw.stop()

    # ---- 通用 ----
    def _goto(self, url: str):
        for attempt in (1, 2):
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
                break
            except Exception:
                if attempt == 2:
                    raise
        self.page.wait_for_timeout(4000)
        if any(k in self.page.url for k in ("/login", "/logout", "/i/flow")):
            raise RuntimeError(f"登录凭证失效，被跳到 {self.page.url}，需要重新导出 Cookie")

    def _capture(self, ops, action):
        """执行 action 期间收集指定 GraphQL 操作的返回。"""
        got = []

        def on_resp(r):
            if "/graphql/" in r.url and r.status == 200:
                op = r.url.split("?")[0].rsplit("/", 1)[-1]
                if (ops(op) if callable(ops) else op in ops):
                    try:
                        got.append(r.json())
                    except Exception:
                        pass
        self.page.on("response", on_resp)
        try:
            action()
        finally:
            self.page.remove_listener("response", on_resp)
        return got

    def shot(self, tag: str):
        p = LOGS / f"shot_{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        try:
            self.page.screenshot(path=str(p))
        except Exception:
            pass
        return p

    # ---- 读取 ----
    def following_timeline(self, scrolls: int = 2) -> list:
        """首页「Following」标签（按时间顺序、只含关注的人）。"""
        def act():
            self._goto("https://x.com/home")
            tab = self.page.get_by_role("tab", name="Following")
            if tab.count():
                tab.first.click()
                self.page.wait_for_timeout(5000)
            for _ in range(scrolls):
                self.page.mouse.wheel(0, 6000)
                self.page.wait_for_timeout(2500)
        payloads = self._capture({"HomeLatestTimeline"}, act)
        out = {}
        for pl in payloads:
            for t in tweets_from(pl):
                out[t["id"]] = t
        return list(out.values())

    def trends(self) -> list:
        def act():
            self._goto("https://x.com/explore/tabs/trending")
            self.page.wait_for_timeout(2000)
        payloads = self._capture({"ExplorePage", "GenericTimelineById", "ExploreSidebar"}, act)
        out = []
        for pl in payloads:
            for t in trends_from(pl):
                if t["name"] not in [x["name"] for x in out]:
                    out.append(t)
        return out

    def search(self, query: str) -> list:
        """X 搜索「热门」结果。"""
        from urllib.parse import quote as q
        def act():
            self._goto(f"https://x.com/search?q={q(query)}&src=typed_query")
            self.page.mouse.wheel(0, 4000)
            self.page.wait_for_timeout(2500)
        payloads = self._capture({"SearchTimeline"}, act)
        out = {}
        for pl in payloads:
            for t in tweets_from(pl):
                out[t["id"]] = t
        return list(out.values())

    def my_tweets(self, scrolls: int = 6) -> list:
        """自己的帖子和回复（周报用）。"""
        return self.user_tweets(HANDLE, scrolls=scrolls, with_replies=True)

    def user_tweets(self, handle: str, scrolls: int = 6, with_replies: bool = True) -> list:
        """某个账号自己发的帖子（含回复，不含转推）。"""
        def act():
            self._goto(f"https://x.com/{handle}" + ("/with_replies" if with_replies else ""))
            for _ in range(scrolls):
                self.page.mouse.wheel(0, 5000)
                self.page.wait_for_timeout(2500)
        # X 改过多次接口名（UserTweets / UserTweetsAndReplies / UserRepliesTimeline …），按名字模糊匹配，再按作者过滤
        payloads = self._capture(lambda op: op.startswith("User") and ("Timeline" in op or "Tweets" in op), act)
        out = {}
        for pl in payloads:
            for t in tweets_from(pl):
                if t["author"].lower() == handle.lower() and not t["is_retweet"]:
                    out[t["id"]] = t
        return list(out.values())

    # ---- 发布 ----
    def post(self, text: str, reply_to: str = None, image: str = None) -> str:
        """发一条：reply_to 给定时回复那条推文，否则在主页发新帖。返回新推文 id，失败抛异常。"""
        url = f"https://x.com/i/status/{reply_to}" if reply_to else "https://x.com/home"
        self._goto(url)
        pg = self.page
        box = pg.locator('[data-testid="tweetTextarea_0"]').first
        box.wait_for(state="visible", timeout=20000)
        box.click()
        pg.wait_for_timeout(500)
        pg.keyboard.insert_text(text)
        pg.wait_for_timeout(1200)
        if not box.inner_text().strip():
            self.shot("empty")
            raise RuntimeError("输入框里没有内容")
        if image:
            pg.locator('input[data-testid="fileInput"]').first.set_input_files(image)
            pg.locator('[data-testid="attachments"]').first.wait_for(state="visible", timeout=30000)
            pg.wait_for_timeout(2500)
        btn = pg.locator('[data-testid="tweetButtonInline"]').first
        btn.wait_for(state="visible", timeout=15000)
        for _ in range(20):  # 图片上传完按钮才可点
            if btn.get_attribute("aria-disabled") != "true":
                break
            pg.wait_for_timeout(1000)
        else:
            self.shot("disabled")
            raise RuntimeError("发布按钮一直不可点（超字数或图片没传完）")

        is_create = lambda r: ("CreateTweet" in r.url or "CreateNoteTweet" in r.url) and r.request.method == "POST"
        btn.evaluate("el => el.scrollIntoView({block: 'center'})")
        pg.wait_for_timeout(400)
        resp = None
        try:
            with pg.expect_response(is_create, timeout=15000) as ri:
                btn.evaluate("el => el.click()")
            resp = ri.value
        except Exception:
            with pg.expect_response(is_create, timeout=30000) as ri:
                btn.click(force=True)
            resp = ri.value
        if resp.status != 200:
            self.shot(f"http{resp.status}")
            raise RuntimeError(f"发帖请求 HTTP {resp.status}: {resp.text()[:200]}")
        body = resp.json()
        if body.get("errors"):
            self.shot("rejected")
            raise RuntimeError("X 拒绝: " + "; ".join(f"{e.get('code')}: {e.get('message')}" for e in body["errors"]))
        for o in _walk(body.get("data")):
            tr = o.get("tweet_results")
            if isinstance(tr, dict) and isinstance(tr.get("result"), dict):
                rid = tr["result"].get("rest_id") or (tr["result"].get("tweet") or {}).get("rest_id")
                if rid:
                    return rid
        raise RuntimeError("返回里没有新推文 id")

    def quote(self, text: str, tweet_url: str, image: str = None) -> str:
        """引用转发：正文末尾附上原帖链接，X 会把它渲染成引用卡片。"""
        return self.post(f"{text.rstrip()}\n{tweet_url}", image=image)


def download_image(url: str, dest) -> str:
    """下载推文里的原图（pbs.twimg.com 公开地址）。"""
    import requests
    r = requests.get(url + ("&" if "?" in url else "?") + "name=large", timeout=30)
    r.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    return str(dest)


def now_utc():
    return datetime.now(timezone.utc)
