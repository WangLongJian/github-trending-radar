"""路径、密钥和偏好配置。偏好在 preferences.json 里改，不用动代码。"""

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = Path(os.getenv("X_SECRETS_DIR", Path.home() / ".secrets" / "x-auto-poster"))
DATA = ROOT / "hotspot_data"          # 运行状态（不进 git）
RECORDS = ROOT / "records"            # 每日记录 md（进 git，供以后查阅）
LOGS = ROOT / "logs"
PREFS_FILE = ROOT / "preferences.json"
WATCHLIST_FILE = ROOT / "watchlist.json"

ACCOUNT = "wangkun"
HANDLE = "PAS_ib"
COOKIES_FILE = SECRETS / "cookies_wangkun.json"


def _read_env(name: str) -> dict:
    p = SECRETS / name
    out = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def secret(key: str) -> str:
    if os.getenv(key):
        return os.environ[key]
    for f in ("telegram.env", "gemini.env"):
        v = _read_env(f).get(key)
        if v:
            return v
    return ""


def save_secret(file: str, key: str, value: str):
    p = SECRETS / file
    env = _read_env(file)
    env[key] = value
    p.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")


DEFAULT_PREFS = {
    "_说明": "王坤PAS 热点系统的偏好。话题偏好和评论标准以后往这里加；改完下一轮自动生效。",
    "persona": "王坤PAS：北美职业乐子人。关注 AI、科技、财经和时事；风格是认知反差、讲透原帖没说的信息、敢下判断，语气口语化，不端着，不说教。",
    "active_hours_pt": [8, 24],
    "poll_minutes": 10,
    "sweep_hours": 3,
    "max_post_age_minutes": 90,
    "candidates_per_poll": 6,
    "min_score_to_send": 7,
    "max_tg_cards_per_hour": 6,
    "daily_caps": {"reply": 6, "grok": 2, "commentary": 2, "quote": 2, "total": 10},
    "topics_interest": [],
    "topics_avoid": ["纯体育赛事", "明星八卦"],
    "comment_criteria": [
        "能激发冲突、对立或激烈讨论，但不人身攻击",
        "补充原帖没提到的关键信息、背景或数据",
        "突发事件真假难辨时，@grok 追问求证",
        "给出反直觉、有信息增量的判断"
    ],
    "reply_max_chinese_chars": 120,
    "queue_gap_minutes": [10, 40],
    "max_unanswered_cards": 2,
    "reply_hold_expire_minutes": 30,
    "reply_expire_hours": 6
}


def load_prefs() -> dict:
    if not PREFS_FILE.exists():
        PREFS_FILE.write_text(json.dumps(DEFAULT_PREFS, ensure_ascii=False, indent=1), encoding="utf-8")
    prefs = dict(DEFAULT_PREFS)
    prefs.update(json.loads(PREFS_FILE.read_text(encoding="utf-8")))
    return prefs


for d in (DATA, RECORDS, LOGS):
    d.mkdir(exist_ok=True)
