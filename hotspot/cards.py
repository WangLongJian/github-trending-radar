"""把 {title, points, source} 渲染成 1200x675 的信息卡片 PNG（X 的横图比例）。用本机 Edge 截图，不调用图片生成模型。"""

import html
from datetime import datetime

from playwright.sync_api import sync_playwright

from .config import DATA

TEMPLATE = """<!doctype html><html><head><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{width:1200px;height:675px;font-family:"Microsoft YaHei","PingFang SC",sans-serif;
  background:#0f1115;color:#f2f2f0;display:flex;flex-direction:column;padding:64px 72px}}
.tag{{font-size:22px;letter-spacing:4px;color:#ffb020;font-weight:700}}
h1{{font-size:{title_size}px;line-height:1.25;margin:22px 0 34px;font-weight:800}}
ul{{list-style:none;display:flex;flex-direction:column;gap:18px}}
li{{font-size:30px;line-height:1.4;padding-left:30px;position:relative;color:#d9d9d4}}
li:before{{content:"";position:absolute;left:0;top:16px;width:12px;height:12px;background:#ffb020}}
.foot{{margin-top:auto;display:flex;justify-content:space-between;font-size:20px;color:#8a8a85}}
</style></head><body>
<div class="tag">{tag}</div>
<h1>{title}</h1>
<ul>{points}</ul>
<div class="foot"><span>{source}</span><span>@PAS_ib</span></div>
</body></html>"""


def render(image: dict, tag: str = "热点速览") -> str:
    title = image.get("title", "").strip()
    points = [p for p in image.get("points", []) if p][:4]
    page = TEMPLATE.format(
        tag=html.escape(tag),
        title=html.escape(title),
        title_size=56 if len(title) <= 22 else 46,
        points="".join(f"<li>{html.escape(p)}</li>" for p in points),
        source=html.escape(("来源：" + image["source"]) if image.get("source") else ""),
    )
    out = DATA / "cards" / f"card_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
    out.parent.mkdir(exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, channel="msedge")
        pg = b.new_page(viewport={"width": 1200, "height": 675})
        pg.set_content(page)
        pg.wait_for_timeout(300)
        pg.screenshot(path=str(out))
        b.close()
    return str(out)
