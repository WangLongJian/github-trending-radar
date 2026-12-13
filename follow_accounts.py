#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用王坤PAS 分批关注 watchlist.json 里的大号。

每关注一个都要拿到 friendships/create 的 200 返回才算成功；两次之间随机等 4-10 分钟，避免触发 X 的限制。
进度写在 logs/follow_progress.json，重复运行会跳过已关注的。
用法: python follow_accounts.py
"""

import json
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

DIR = Path(__file__).resolve().parent
WATCHLIST = DIR / "watchlist.json"
PROGRESS = DIR / "logs" / "follow_progress.json"
COOKIES = Path(os.getenv("X_COOKIES_DIR", Path.home() / ".secrets" / "x-auto-poster")) / "cookies_wangkun.json"


def save(progress):
    PROGRESS.parent.mkdir(exist_ok=True)
    PROGRESS.write_text(json.dumps(progress, ensure_ascii=False, indent=1), encoding="utf-8")


def main():
    handles = [a["handle"] for a in json.loads(WATCHLIST.read_text(encoding="utf-8"))["accounts"]]
    progress = json.loads(PROGRESS.read_text(encoding="utf-8")) if PROGRESS.exists() else {}
    todo = [h for h in handles if progress.get(h, {}).get("status") not in ("followed", "already")]
    progress["_summary"] = {"total": len(handles), "started_at": datetime.now().isoformat(timespec="seconds")}
    save(progress)

    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, channel=os.getenv("X_BROWSER_CHANNEL", "msedge"))
        c = b.new_context(viewport={"width": 1280, "height": 900})
        c.add_cookies(json.loads(COOKIES.read_text(encoding="utf-8")))
        pg = c.new_page()
        for n, h in enumerate(todo):
            entry = {"at": datetime.now().isoformat(timespec="seconds")}
            try:
                pg.goto(f"https://x.com/{h}", wait_until="domcontentloaded", timeout=60000)
                pg.wait_for_timeout(5000)
                if pg.locator('[data-testid$="-unfollow"]').count():
                    entry["status"] = "already"
                else:
                    btn = pg.locator('[data-testid$="-follow"]').first
                    btn.wait_for(state="visible", timeout=15000)
                    with pg.expect_response(lambda r: "friendships/create" in r.url, timeout=20000) as ri:
                        btn.evaluate("el => el.click()")
                    r = ri.value
                    entry["status"] = "followed" if r.status == 200 else f"http_{r.status}"
                    if r.status != 200:
                        entry["detail"] = r.text()[:200]
            except Exception as e:
                entry["status"] = "error"
                entry["detail"] = str(e)[:200]
            progress[h] = entry
            done = sum(1 for k, v in progress.items() if not k.startswith("_") and v.get("status") in ("followed", "already"))
            progress["_summary"].update(done=done, last=h, updated_at=entry["at"])
            save(progress)
            print(f"[{entry['at']}] {h}: {entry['status']}  ({done}/{len(handles)})", flush=True)
            # 遇到频率限制就停下，下次再跑
            if entry["status"] in ("http_429", "http_403"):
                print("被限制，停止本轮", flush=True)
                break
            if n + 1 < len(todo):
                time.sleep(random.randint(240, 600))
        b.close()
    progress["_summary"]["finished_at"] = datetime.now().isoformat(timespec="seconds")
    save(progress)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
