"""Telegram Bot API 的最小封装。只和配置里的私聊会话通信，其他人发来的消息一律忽略。"""

import json

import requests

from .config import secret

API = "https://api.telegram.org/bot{token}/{method}"


def _call(method: str, data=None, files=None, timeout=60):
    token = secret("TELEGRAM_BOT_TOKEN")
    try:
        r = requests.post(API.format(token=token, method=method), data=data, files=files, timeout=timeout)
    except requests.RequestException as e:  # 原始异常里带完整 URL（含 token），不能写进日志
        raise RuntimeError(f"Telegram {method} 网络错误: {type(e).__name__}") from None
    js = r.json()
    if not js.get("ok"):
        raise RuntimeError(f"Telegram {method} 失败: {js.get('description')}")
    return js["result"]


def chat_id() -> str:
    return secret("TELEGRAM_CHAT_ID")


def send(text: str, reply_to: int = None) -> int:
    data = {"chat_id": chat_id(), "text": text[:4000], "disable_web_page_preview": "true"}
    if reply_to:
        data["reply_to_message_id"] = reply_to
        data["allow_sending_without_reply"] = "true"
    return _call("sendMessage", data)["message_id"]


def send_photo(path: str, caption: str = "", reply_to: int = None) -> int:
    data = {"chat_id": chat_id(), "caption": caption[:1000]}
    if reply_to:
        data["reply_to_message_id"] = reply_to
        data["allow_sending_without_reply"] = "true"
    with open(path, "rb") as f:
        return _call("sendPhoto", data, files={"photo": f})["message_id"]


def send_document(path: str, caption: str = "", reply_to: int = None) -> int:
    data = {"chat_id": chat_id(), "caption": caption[:1000]}
    if reply_to:
        data["reply_to_message_id"] = reply_to
        data["allow_sending_without_reply"] = "true"
    with open(path, "rb") as f:
        return _call("sendDocument", data, files={"document": f})["message_id"]


def get_updates(offset: int, timeout: int = 25) -> list:
    return _call("getUpdates", {"offset": offset, "timeout": timeout,
                                "allowed_updates": json.dumps(["message"])}, timeout=timeout + 15)
