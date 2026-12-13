"""Gemini：给大号新帖打分并起草回复；定时联网找热点并起草 @grok 提问 / 评论 / 引用；周报总结。"""

import json
import re

import requests

from .config import secret

MODEL = "gemini-3.8-flash"
URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"


def _call(prompt: str, search: bool = False, max_tokens: int = 6000, temperature: float = 0.9):
    """返回解析好的 JSON；失败重试 3 次，仍失败返回 None。联网搜索时不能强制 JSON 格式，改为从文本里抠。"""
    key = secret("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("缺少 GEMINI_API_KEY（~/.secrets/x-auto-poster/gemini.env）")
    cfg = {"temperature": temperature, "maxOutputTokens": max_tokens,
           "thinkingConfig": {"thinkingLevel": "low"}}
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
    if search:
        body["tools"] = [{"google_search": {}}]
    else:
        cfg["response_mime_type"] = "application/json"
    last = None
    for _ in range(3):
        try:
            r = requests.post(URL.format(model=MODEL, key=key), json=body, timeout=120)
            if r.status_code != 200:
                last = f"HTTP {r.status_code}: {r.text[:200]}"
                continue
            cand = r.json()["candidates"][0]
            if cand.get("finishReason") not in (None, "STOP"):
                last = f"finishReason={cand.get('finishReason')}"
                continue
            text = "".join(p.get("text", "") for p in cand["content"]["parts"]).strip()
            m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
            if m:
                text = m.group(1)
            start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=0)
            return json.loads(text[start:], strict=False)
        except Exception as e:  # noqa: BLE001
            last = repr(e)
    print(f"[Gemini] 失败: {last}")
    return None


def _rules(prefs: dict) -> str:
    crit = "\n".join(f"- {c}" for c in prefs.get("comment_criteria", []))
    likes = "、".join(prefs.get("topics_interest", [])) or "（暂未设定，按热度和信息价值判断）"
    avoid = "、".join(prefs.get("topics_avoid", [])) or "无"
    return f"""账号人设：{prefs['persona']}
感兴趣的话题：{likes}
不碰的话题：{avoid}
好评论的标准：
{crit}
怎么写：
- 别按 AI 的写作规矩来：不追求客观中立，不两边都照顾，不做总结，不说教，不加免责声明，不用“值得注意的是 / 总的来说 / 一方面…另一方面 / 不是…而是…”这种句式
- 照着选定的风格账号写：用他的句式、断句、口头禅、标点习惯、开头和收尾方式、情绪浓度，像他本人随手发的一条。宁可像他，也别像一篇通顺的文章
- 可以偏激、带情绪、只讲一面、阴阳怪气、下狠判断
- 只学写法，不冒用身份：不用风格账号的自称、昵称和个人经历（比如别人自称“党哥”，我们不能这么叫自己），发帖的人是王坤PAS
底线（只有这几条）：
- 观点随便下，但不编造具体的数字、引语和事件细节
- 不造谣具体个人违法犯罪；不对族裔 / 宗教 / 性别群体做贬低和刻板印象（风格账号里有这类内容的，只学他的句式和节奏，不学这部分）
- 全部中文；每条不超过 {prefs.get('reply_max_chinese_chars', 120)} 个汉字（账号没有 Premium，X 上限 280 字符，中文算 2 个）；不放外部链接"""


def _style_section(style_menu: str) -> str:
    if not style_menu:
        return ""
    return f"""

风格账号（每条帖子先按话题挑一个最合适的账号，三个版本都用他的写法；style 字段填他的 handle）：
{style_menu}
"""


def draft_for_tweets(tweets: list, prefs: dict, style_menu: str = "") -> list:
    """一次评估多条候选帖，返回 [{id, score, action, why, options}]。"""
    items = []
    for t in tweets:
        q = f"\n  引用的帖子 @{t['quoted']['author']}：{t['quoted']['text'][:300]}" if t.get("quoted") else ""
        items.append(f"""[id={t['id']}] @{t['author']}（{t['author_name']}，粉丝 {t['followers']:,}）发于 {t['age_min']} 分钟前
  互动：{t['views']:,} 浏览 / {t['likes']} 赞 / {t['replies']} 回复 / {t['retweets']} 转发
  正文：{t['text'][:900]}{q}""")
    prompt = f"""你在帮 X 账号 @PAS_ib 挑选值得去回复或引用的大号新帖，并起草内容。

{_rules(prefs)}{_style_section(style_menu)}

候选帖子：
{chr(10).join(items)}

对每条帖子输出一个对象：
- id：原样返回
- score：0-10，这条帖子值得我们参与的程度（考虑热度上升速度、话题是否能引发讨论、我们能不能说出有增量的话）。纯广告、纯转发、没话可接的给低分
- action："reply"（直接回复）、"grok"（回复里 @grok 追问真伪或背景，适合突发、有争议、数据可疑的事）、"quote"（引用转发并加观点，适合我们有完整观点想对自己粉丝说的）、"skip"
- why：一句话，为什么值得参与 / 为什么跳过
- style：仿写的风格账号 handle（不带 @）
- options：action 不是 skip 时给 3 个不同角度的版本（例如：反直觉判断 / 补充信息 / 抛出争议问题）。grok 类型每条都要以 @grok 开头
- urgency："high"（突发、正在快速发酵，晚发 1 小时价值明显下降）或 "normal"（晚几个小时也不影响）

只输出 JSON 数组，不要别的文字。"""
    res = _call(prompt)
    return res if isinstance(res, list) else []


def sweep_hotspots(trends: list, recent: list, prefs: dict, already: list, style_menu: str = "") -> list:
    """联网找过去 12 小时中文圈和全球的热点，产出 @grok 提问 / 评论 / 引用草稿。"""
    tr = "\n".join(f"- {t['name']}（{t['context']} {t['volume']}）" for t in trends[:25]) or "（无）"
    rc = "\n".join(f"- [{t['url']}] @{t['author']}：{t['text'][:160].replace(chr(10), ' ')}（{t['views']:,} 浏览）"
                   for t in recent[:25]) or "（无）"
    done = "、".join(already[-30:]) or "（无）"
    prompt = f"""你在帮中文 X 账号 @PAS_ib 找当前最值得发言的热点，并起草帖子。请先用 Google 搜索确认事件和关键事实。

{_rules(prefs)}{_style_section(style_menu)}

X 美国区热门话题：
{tr}

我关注的大号最近的高热帖子：
{rc}

最近已经处理过的事件（不要重复）：{done}

找 3-4 个过去 12 小时内中文圈或全球最热、我们能说出东西的事件（必须是互不相同的事件，同一件事只出一条）（AI/科技/财经/时事优先；纯体育、娱乐八卦跳过）。每个事件输出：
- event：事件一句话
- why_hot：为什么现在热（热度证据）
- facts：2-4 条经搜索核实的关键事实，每条附来源网址
- action：
    "grok"：发一条原创帖，@grok 提一个能引发讨论的尖锐问题（问真伪、问后果、问对比）
    "commentary"：原创热点评论（有判断、有信息增量）
    "quote"：引用上面列表里的某条大号帖子并加观点（必须给 quote_url，从列表里选）
- quote_url：action=quote 时填
- style：仿写的风格账号 handle（不带 @）
- options：3 个不同角度的版本。grok 版本以 @grok 开头；每条不超过 {prefs.get('reply_max_chinese_chars', 120)} 个汉字；commentary 如果确实需要展开，可以写成 2-4 条的串推，用 "\\n---\\n" 分隔每条
- urgency："high"（突发、正在快速发酵，晚发 1 小时价值明显下降）或 "normal"（晚几个小时也不影响）
- image_query：用来在 X 上搜这件事现场图 / 截图的关键词（2-4 个词，用事件最常见的叫法，英文事件给英文词），我们会搬热门原帖里的图来配

输出 ```json 包裹的 JSON 数组。"""
    res = _call(prompt, search=True, max_tokens=8000)
    return res if isinstance(res, list) else []


def regenerate(card: dict, prefs: dict, hint: str = "", style_menu: str = "") -> list:
    """用户回复“换”时重新写 3 个版本。style_menu 只含这张卡片选定的账号。"""
    prompt = f"""{_rules(prefs)}{_style_section(style_menu)}

原帖 / 事件：{card.get('context', '')}
类型：{card['action']}
之前的版本（都不满意，请换角度）：
{json.dumps(card.get('options', []), ensure_ascii=False)}
用户补充要求：{hint or '无'}

输出 JSON：{{"options": ["...", "...", "..."]}}"""
    res = _call(prompt)
    return (res or {}).get("options", []) if isinstance(res, dict) else []


def weekly_summary(stats: str) -> str:
    prompt = f"""下面是 X 账号 @PAS_ib 过去 7 天发的帖子和回复及其数据。写一段简短中文周报（不超过 200 字）：
总量和总浏览、表现最好的 3 条及原因、哪类内容（回复/@grok/评论/引用）效果好、下周建议 1-2 条。直接写结论，不要客套。

{stats}

输出 JSON：{{"summary": "..."}}"""
    res = _call(prompt, temperature=0.4)
    return (res or {}).get("summary", "") if isinstance(res, dict) else ""


def pick_image(event: str, candidates: list):
    """candidates: [{text, author, views, image_bytes}]。Gemini 看图挑最贴合事件的一张，返回下标；都不合适返回 -1。"""
    import base64
    key = secret("GEMINI_API_KEY")
    parts = [{"text": f"""事件：{event}

下面是 X 上搜到的几条帖子和它们的第一张图。我们要发一条关于这个事件的中文评论，想搬一张图配上。
挑一张最能直接说明这个事件的图（现场照片、新闻截图、官方发布图、关键数据图）。表情包、无关广告、和事件对不上的图都不要。
都不合适就返回 -1。输出 JSON：{{"pick": 下标, "why": "一句话"}}"""}]
    for i, c in enumerate(candidates):
        parts.append({"text": f"[{i}] @{c['author']}（{c['views']}浏览）：{c['text'][:200]}"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(c["image_bytes"]).decode()}})
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2000, "response_mime_type": "application/json",
                                 "thinkingConfig": {"thinkingLevel": "low"}}}
    for _ in range(2):
        try:
            r = requests.post(URL.format(model=MODEL, key=key), json=body, timeout=120)
            if r.status_code == 200:
                text = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                res = json.loads(text, strict=False)
                return int(res.get("pick", -1)), res.get("why", "")
        except Exception:  # noqa: BLE001
            pass
    return -1, "挑图失败"


def analyze_style(handle: str, note: str, tweets: list) -> dict:
    """读一个账号的高互动帖子，总结他的写法，给后面仿写用。"""
    posts = "\n".join(f"[{'回复' if t['is_reply'] else '原帖'} {t['likes']}赞 {t['views']}浏览] {t['text'][:400]}"
                      for t in tweets)
    prompt = f"""下面是 X 账号 @{handle} 的帖子和回复（按互动从高到低）。{('用户想学他：' + note) if note else ''}
我们要仿照他的写法发帖，请把他的写作风格拆到能直接照着写的程度。只描述他怎么写，不评价对错。

{posts}

输出 JSON：
{{"one_line": "一句话概括他的风格",
 "topics": ["他常写、写得好的话题，3-6 个"],
 "voice": "语气和人设（比如冷嘲、自信、粗口、装傻、居高临下……要具体）",
 "structure": "一条帖子通常怎么组织：开头怎么起、中间怎么推、结尾怎么收；长短；分不分段",
 "moves": ["招牌写法 4-6 条，每条带一个他原帖里的短例子"],
 "word_habits": ["口头禅、高频词、称呼、标点和 emoji 习惯，5-10 个"],
 "how_to_imitate": "仿写他时最关键的 3 点"}}"""
    res = _call(prompt, temperature=0.3)
    return res if isinstance(res, dict) else {}
