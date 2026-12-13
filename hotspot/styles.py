"""风格账号：抓他们的帖子，让 Gemini 总结写法，写稿时按话题挑一个账号仿写。

列表在 style_accounts.json；学到的风格存 hotspot_data/styles/<handle>.json（含范例原文，只留本机，不进 git），
可读版记录在 records/styles/<handle>.md。
"""

import json
import time
from datetime import datetime

from . import llm
from .config import DATA, RECORDS, ROOT

LIST_FILE = ROOT / "style_accounts.json"
DIR = DATA / "styles"
REFRESH_DAYS = 7


def accounts() -> list:
    if not LIST_FILE.exists():
        return []
    return [a for a in json.loads(LIST_FILE.read_text(encoding="utf-8")).get("accounts", []) if a.get("handle")]


def load_all() -> dict:
    out = {}
    for a in accounts():
        p = DIR / f"{a['handle'].lstrip('@')}.json"
        if p.exists():
            out[a["handle"].lstrip("@")] = json.loads(p.read_text(encoding="utf-8"))
    return out


def stale() -> list:
    """需要（重新）学习的账号。"""
    todo = []
    for a in accounts():
        p = DIR / f"{a['handle'].lstrip('@')}.json"
        if not p.exists() or time.time() - p.stat().st_mtime > REFRESH_DAYS * 86400:
            todo.append(a)
    return todo


def _score(t):
    return t["likes"] + 3 * t["retweets"] + 2 * t["replies"] + t["views"] / 500


def learn(x, account: dict, log=print) -> dict:
    handle = account["handle"].lstrip("@")
    tweets = x.user_tweets(handle, scrolls=10, with_replies=True)
    tweets += [t for t in x.user_tweets(handle, scrolls=6, with_replies=False) if t["id"] not in {u["id"] for u in tweets}]
    tweets = [t for t in tweets if len(t["text"].strip()) >= 12]
    if len(tweets) < 5:
        raise RuntimeError(f"@{handle} 只抓到 {len(tweets)} 条帖子，可能是私密号或账号名不对")
    tweets.sort(key=_score, reverse=True)
    originals = [t for t in tweets if not t["is_reply"]]
    replies = [t for t in tweets if t["is_reply"]]
    sample = (originals[:50] + replies[:30])
    guide = llm.analyze_style(handle, account.get("note", ""), sample)
    if not guide:
        raise RuntimeError(f"@{handle} 风格总结失败")
    clean = lambda s: s.replace("\n\n", "\n").strip()
    prof = {
        "handle": handle,
        "learned_at": datetime.now().isoformat(timespec="seconds"),
        "n_posts": len(tweets),
        "guide": guide,
        "examples": [clean(t["text"]) for t in originals[:10] if len(t["text"]) <= 400][:8],
        "reply_examples": [clean(t["text"]) for t in replies[:8] if len(t["text"]) <= 250][:5],
    }
    DIR.mkdir(parents=True, exist_ok=True)
    (DIR / f"{handle}.json").write_text(json.dumps(prof, ensure_ascii=False, indent=1), encoding="utf-8")
    md = RECORDS / "styles" / f"{handle}.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    g = guide
    md.write_text(
        f"# @{handle} 风格（{prof['learned_at']}，抓到 {len(tweets)} 条）\n\n"
        f"**一句话**：{g.get('one_line', '')}\n\n**擅长话题**：{'、'.join(g.get('topics', []))}\n\n"
        f"**语气**：{g.get('voice', '')}\n\n**结构**：{g.get('structure', '')}\n\n"
        "**招牌写法**：\n" + "".join(f"- {m}\n" for m in g.get("moves", [])) +
        "\n**用词习惯**：" + "、".join(g.get("word_habits", [])) +
        f"\n\n**怎么仿写**：{g.get('how_to_imitate', '')}\n\n## 高互动范例\n\n" +
        "".join(f"> {e.replace(chr(10), chr(10) + '> ')}\n\n" for e in prof["examples"]) +
        "## 回复范例\n\n" + "".join(f"> {e.replace(chr(10), chr(10) + '> ')}\n\n" for e in prof["reply_examples"]),
        encoding="utf-8")
    log(f"风格学习 @{handle}：{len(tweets)} 条帖子 → {g.get('one_line', '')[:40]}")
    return prof


def menu(profiles: dict, n_examples: int = 4, n_replies: int = 2) -> str:
    """写稿提示词里的风格菜单。"""
    blocks = []
    for h, p in profiles.items():
        g = p["guide"]
        ex = "\n".join(f"    · {e[:260].replace(chr(10), ' / ')}" for e in p["examples"][:n_examples])
        rx = "\n".join(f"    · {e[:200].replace(chr(10), ' / ')}" for e in p["reply_examples"][:n_replies])
        blocks.append(f"""【@{h}】{g.get('one_line', '')}
  适合话题：{'、'.join(g.get('topics', []))}
  语气：{g.get('voice', '')}
  结构：{g.get('structure', '')}
  招牌写法：{'；'.join(g.get('moves', []))}
  用词习惯：{'、'.join(g.get('word_habits', []))}
  仿写要点：{g.get('how_to_imitate', '')}
  他的原帖：
{ex}
  他的回复：
{rx}""")
    return "\n\n".join(blocks)
