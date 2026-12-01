
import os
import asyncio
import logging
import threading

from pathlib import Path
from datetime import datetime

import httpx

from qqbot_agent_sdk import (
    QQApiClient,
    QQWebSocket,
    WSCallbacks,
    EventParser,
    MessageToCreate,
    QQMessageType,
    DEFAULT_INTENTS,
    WSSessionStore,
)

from live import LiveManager


# ---------------- Configuration ----------------

APP_ID = os.environ["QQ_APP_ID"].strip()
CLIENT_SECRET = os.environ["QQ_CLIENT_SECRET"].strip()

ADMIN_C2C_OPENID = os.getenv("ADMIN_C2C_OPENID", "").strip()
ADMIN_GROUP_MEMBER_OPENID = os.getenv(
    "ADMIN_GROUP_MEMBER_OPENID", ""
).strip()
TARGET_GROUP_OPENID = os.getenv(
    "TARGET_GROUP_OPENID", ""
).strip()

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)

log = logging.getLogger("qq-live-bot")

live = LiveManager()


# ---------------- Message API ----------------

async def reply(api, event, content):
    """
    只使用当前消息的 msg_id 进行被动回复。
    不调用主动推送接口。
    """

    message = MessageToCreate(
        content=content,
        msg_type=QQMessageType.TEXT,
        msg_id=event.message_id,
        msg_seq=api.next_msg_seq(),
    )

    if event.chat_scope == "c2c":
        await api.post_c2c_message(
            event.chat_id,
            message
        )

    elif event.chat_scope == "group":
        await api.post_group_message(
            event.chat_id,
            message
        )


# ---------------- Authorization ----------------

def is_admin(event):

    if event.chat_scope == "c2c":
        return (
            bool(ADMIN_C2C_OPENID)
            and event.user_id == ADMIN_C2C_OPENID
        )

    if event.chat_scope == "group":
        return (
            bool(TARGET_GROUP_OPENID)
            and bool(ADMIN_GROUP_MEMBER_OPENID)
            and event.chat_id == TARGET_GROUP_OPENID
            and event.user_id == ADMIN_GROUP_MEMBER_OPENID
        )

    return False


# ---------------- Commands ----------------

HELP = """QQ 直播助手

/直播              创建或获取直播地址
/直播 新建         创建新的直播流
/推流地址          获取 OBS 推流地址
/播放地址          获取播放地址
/直播分享          在指定群分享观看地址
/直播状态          查询直播状态
/直播结束          清除当前直播记录

/whoami            查询当前 QQ 身份标识
"""


async def handle_event(api, event_type, raw):

    event = EventParser.parse(event_type, raw)

    if event is None:
        return

    if event.chat_scope not in ("c2c", "group"):
        return

    command = event.content.strip()

    if not command:
        return

    # 身份查询，不需要管理员权限
    if command == "/whoami":

        if event.chat_scope == "c2c":
            result = (
                "你的 C2C OpenID：\n"
                f"{event.user_id}"
            )
        else:
            result = (
                "当前群的 Group OpenID：\n"
                f"{event.chat_id}\n\n"
                "你的群成员 OpenID：\n"
                f"{event.user_id}"
            )

        await reply(api, event, result)
        return

    if command in ("/帮助", "/help"):
        await reply(api, event, HELP)
        return

    # 非管理员不能操作
    if not is_admin(event):

        if command.startswith("/") and (
            command.startswith("/直播")
            or command in ("/推流地址", "/播放地址")
        ):
            await reply(
                api,
                event,
                "当前 QQ 用户或群聊尚未配置为管理员。\n"
                "请先使用 /whoami 获取标识并配置服务器 .env。"
            )

        return

    # 创建直播
    if command in ("/直播", "/直播 新建"):

        session = live.get_or_create(
            force=(command == "/直播 新建")
        )

        stream = session["stream"]

        push_url = live.push_url(stream)
        play_url = live.play_url(stream)

        if event.chat_scope == "group":

            result = (
                "直播流已准备好！\n\n"
                f"直播流名称：{stream}\n\n"
                "【观看地址】\n"
                f"{play_url}\n\n"
                "管理员：请私聊机器人发送 /推流地址，"
                "获取 OBS 推流地址。"
            )

        else:

            result = (
                "直播流已准备好！\n\n"
                f"直播流名称：{stream}\n\n"
                "【OBS 推流地址】\n"
                f"{push_url}\n\n"
                "【观看地址】\n"
                f"{play_url}\n\n"
                "需要在群内分享时，请在目标群发送：\n"
                "@机器人 /直播分享"
            )

        await reply(api, event, result)
        return

    # 只允许私聊获取推流地址
    if command == "/推流地址":

        if event.chat_scope != "c2c":
            await reply(
                api,
                event,
                "为了保护推流权限，推流地址只通过私聊发送。\n"
                "请私聊机器人发送 /推流地址。"
            )
            return

        session = live.current()

        if not session:
            await reply(api, event, "当前没有活动直播。")
            return

        push_url = live.push_url(session["stream"])

        await reply(
            api,
            event,
            f"直播流：{session['stream']}\n\n"
            f"【OBS 推流地址】\n{push_url}"
        )
        return

    # 重新生成播放地址
    if command == "/播放地址":

        session = live.current()

        if not session:
            await reply(api, event, "当前没有活动直播。")
            return

        await reply(
            api,
            event,
            "【观看地址】\n"
            f"{live.play_url(session['stream'])}"
        )
        return

    # 在指定群分享
    if command == "/直播分享":

        if event.chat_scope != "group":
            await reply(
                api,
                event,
                "请在配置好的直播群中 @机器人 /直播分享。"
            )
            return

        session = live.current()

        if not session:
            await reply(api, event, "当前没有活动直播。")
            return

        await reply(
            api,
            event,
            f"直播间：{session['stream']}\n\n"
            "欢迎观看直播！\n\n"
            f"{live.play_url(session['stream'])}"
        )
        return

    # 状态
    if command == "/直播状态":

        session = live.current()

        if not session:
            await reply(api, event, "当前没有活动直播。")
            return

        created = datetime.fromtimestamp(
            session["created_at"]
        ).strftime("%Y-%m-%d %H:%M:%S")

        await reply(
            api,
            event,
            f"当前直播：{session['stream']}\n"
            f"创建时间：{created}"
        )
        return

    # 结束
    if command in ("/直播结束", "/直播 结束"):

        live.end()

        await reply(
            api,
            event,
            "已清除当前直播记录。\n"
            "请记得在 OBS 中手动停止推流。"
        )
        return

    if command.startswith("/直播"):
        await reply(api, event, HELP)


# ---------------- WebSocket Session ----------------

def build_callbacks(api, on_message_event):

    store = WSSessionStore(str(DATA_DIR))

    saved = store.get(APP_ID)

    if saved.is_resumable and saved.is_fresh():
        state = {
            "session_id": saved.session_id,
            "seq": saved.seq,
        }
    else:
        state = {
            "session_id": None,
            "seq": None,
        }
        store.clear(APP_ID)

    lock = threading.Lock()

    def get_session():
        with lock:
            return state["session_id"], state["seq"]

    def set_session(session_id, seq):

        with lock:
            state["session_id"] = session_id
            state["seq"] = seq

        if session_id:
            store.save(
                APP_ID,
                session_id,
                seq,
                intents=int(DEFAULT_INTENTS),
            )
        else:
            store.clear(APP_ID)

    return WSCallbacks(
        on_message_event=on_message_event,

        on_connected=lambda: log.info("QQ Gateway connected"),
        on_disconnected=lambda: log.warning("QQ Gateway disconnected"),

        on_fatal_error=lambda code, message: log.error(
            "Fatal QQ Gateway error: %s %s", code, message
        ),

        get_token=api.ensure_token_sync,
        get_gateway_url=api.get_gateway_url_sync,

        get_session=get_session,
        set_session=set_session,

        set_heartbeat_interval=lambda interval: None,
        clear_token=api.clear_token,
        fail_pending=lambda reason: None,
    )


# ---------------- Main ----------------

async def main():

    api = QQApiClient(
        app_id=APP_ID,
        client_secret=CLIENT_SECRET,
    )

    async with httpx.AsyncClient(timeout=10.0) as http_client:

        api.setup(http_client)

        await api.ensure_token()

        gateway_url = await api.get_gateway_url()

        async def on_message_event(event_type, raw):
            try:
                await handle_event(api, event_type, raw)
            except Exception:
                log.exception("Message handling failed")

        callbacks = build_callbacks(
            api,
            on_message_event
        )

        ws = QQWebSocket(
            callbacks=callbacks,
            log_tag="QQ-Live-Bot",
        )

        ws.start(
            gateway_url,
            asyncio.get_running_loop()
        )

        log.info("QQ Live Bot started")

        try:
            await asyncio.Event().wait()
        finally:
            await ws.async_stop()


if __name__ == "__main__":
    asyncio.run(main())
