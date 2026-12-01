"""QQ gateway adapter. Business commands live in commands.py."""
import asyncio
import logging
import os
import re
import signal
import threading
from pathlib import Path

import httpx
from qqbot_agent_sdk import (
    DEFAULT_INTENTS, EventParser, MessageToCreate, QQApiClient, QQMessageType, QQWebSocket,
    WSCallbacks, WSSessionStore,
)

from commands import COMMANDS, LiveAnnouncement, LiveCommands, normalize_command
from f1 import Calendar, ReminderStore, Reminders, reminder_settings
from live import LiveManager, required

log = logging.getLogger("qq-live-bot")

FULL_GROUP_EVENT = "GROUP_MESSAGE_CREATE"
AT_GROUP_EVENT = "GROUP_AT_MESSAGE_CREATE"
GROUP_COMMANDS = COMMANDS | {"/help", "/whoami", "/schedule", "/next"}


def full_group_command(raw, target_group):
    """Filter plain group messages before passing them to the SDK parser."""
    if not isinstance(raw, dict):
        return False
    author = raw.get("author")
    content = raw.get("content")
    if (not isinstance(author, dict) or author.get("bot")
            or not isinstance(content, str)
            or not raw.get("id") or not raw.get("group_openid")
            or not author.get("member_openid")):
        return False
    command = normalize_command(content)
    if command not in GROUP_COMMANDS:
        return False
    if target_group:
        return raw["group_openid"] == target_group
    # Bootstrap an unconfigured bot without processing other group commands.
    return command == "/whoami"


class GroupCommandWebSocket(QQWebSocket):
    """Compatibility adapter for the pinned SDK's missing full-group event."""

    def __init__(self, *, callbacks, target_group, log_tag="QQ-Live-Bot"):
        super().__init__(callbacks=callbacks, log_tag=log_tag)
        self.target_group = target_group

    def _handle_dispatch(self, event_type, data):
        if event_type == FULL_GROUP_EVENT:
            if not full_group_command(data, self.target_group):
                return
            # SDK 1.2.2 only dispatches/parses GROUP_AT_MESSAGE_CREATE.
            # Both event payloads have the same group/member identity fields.
            # Reusing the SDK path retains its message-ID deduplication.
            event_type = AT_GROUP_EVENT
        super()._handle_dispatch(event_type, data)


async def reply_text(api, event, content, *, seq=1):
    # Explicit sequence numbers distinguish multiple replies to one QQ message.
    # Do not add a quote, label or any other content to a URL-only reply.
    message = MessageToCreate(
        content=content, msg_type=QQMessageType.TEXT,
        msg_id=event.message_id, msg_seq=seq,
    )
    if event.chat_scope == "c2c":
        await api.post_c2c_message(event.chat_id, message)
    else:
        await api.post_group_message(event.chat_id, message)


async def send_group_text(api, commands, content):
    # A proactive message is not associated with an inbound user, avoiding
    # QQ's automatic mention on passive group replies.
    if not commands.target_group:
        return False
    try:
        await api.post_group_message(
            commands.target_group,
            MessageToCreate(content=content, msg_type=QQMessageType.TEXT),
        )
        return True
    except Exception as exc:
        # Do not retry with msg_id: it can reintroduce the automatic @.
        status = re.search(r"QQ Bot API error \[(\d{3})\]", str(exc))
        log.warning("Group announcement failed: %s",
                    status.group(1) if status else type(exc).__name__)
        return False


async def announce_live(api, commands, event, response):
    # Only a verified C2C admin can produce this response.
    if event.chat_scope != "c2c" or not commands.is_admin(event):
        return
    await reply_text(api, event, response.push_url, seq=1)
    await reply_text(api, event, response.play_url, seq=2)
    if not commands.target_group:
        await reply_text(api, event, "未配置目标群，未发送群播放地址。", seq=3)
        return
    if not await send_group_text(api, commands, response.play_url):
        await reply_text(
            api, event,
            "群播放地址发送未确认（QQ 可能限制主动消息）。"
            "可手动复制私聊中单独的播放地址到群。",
            seq=3,
        )


async def handle_event(api, commands, event_type, raw, calendar=None):
    if event_type == FULL_GROUP_EVENT:
        if not full_group_command(raw, commands.target_group):
            return
        event_type = AT_GROUP_EVENT
    if isinstance(raw, dict) and isinstance(raw.get("author"), dict) and raw["author"].get("bot"):
        return
    event = EventParser.parse(event_type, raw)
    if event is None or event.chat_scope not in ("c2c", "group"):
        return
    # Never accept incomplete identities or reply without an inbound message ID.
    if not (event.message_id and event.chat_id and event.user_id):
        return
    command = normalize_command(event.content)
    if not command.startswith("/"):
        return
    if command in ("/schedule", "/next"):
        if not (commands.is_admin(event) or
                (event.chat_scope == "group" and commands.target_group
                 and event.chat_id == commands.target_group)):
            return
        response = (await calendar.describe(command) if calendar else
                    "F1 赛程暂时无法获取，请稍后重试。")
        await reply_text(api, event, response)
        return
    # Alibaba Cloud status calls are synchronous; keep the QQ event loop free.
    if command == "/status":
        response = await asyncio.to_thread(commands.handle, event)
    else:
        response = commands.handle(event)
    if isinstance(response, LiveAnnouncement):
        await announce_live(api, commands, event, response)
    elif (event.chat_scope == "group" and isinstance(response, str)
          and response.startswith(("https://", "http://"))):
        if not commands.is_admin(event):
            return
        if not await send_group_text(api, commands, response):
            # Only a failure notice is a passive reply; never attach the URL
            # to a message that QQ may automatically mention a group member in.
            await reply_text(api, event, "群播放地址发送未确认，请检查 QQ 主动消息权限；"
                             "可私聊发送 /play 获取链接。")
    elif response:
        await reply_text(api, event, response)


def build_callbacks(api, app_id, data_dir, on_message_event, on_fatal,
                    on_connected=None, on_disconnected=None):
    store = WSSessionStore(str(data_dir))
    lock = threading.Lock()
    try:
        saved = store.get(app_id)
        valid = (saved.is_resumable and saved.is_fresh()
                 and saved.intents == int(DEFAULT_INTENTS))
    except (ValueError, TypeError):
        valid = False
    state = (saved.session_id, saved.seq) if valid else (None, None)
    if not valid:
        store.clear(app_id)

    def get_session():
        with lock:
            return state

    def flush():
        with lock:
            session_id, seq = state
            if session_id and seq is not None:
                store.save(app_id, session_id, seq, intents=int(DEFAULT_INTENTS))

    def set_session(session_id, seq):
        nonlocal state
        with lock:
            state = (session_id, seq)
            if session_id is None:
                store.clear(app_id)
                return
            if seq is not None:
                store.save(app_id, session_id, seq, intents=int(DEFAULT_INTENTS))

    return WSCallbacks(
        on_message_event=on_message_event,
        on_connected=on_connected or (lambda: log.info("QQ Gateway connected")),
        on_disconnected=on_disconnected or (lambda: log.warning("QQ Gateway disconnected")),
        on_fatal_error=on_fatal,
        get_token=api.ensure_token_sync,
        get_gateway_url=api.get_gateway_url_sync,
        get_session=get_session,
        set_session=set_session,
        set_heartbeat_interval=lambda interval: None,
        clear_token=api.clear_token,
        fail_pending=lambda reason: None,
        on_heartbeat_ack=flush,
    )


async def main():
    os.umask(0o077)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # SDK REST error messages may echo message bodies (including signed URLs).
    # Keep application diagnostics, not the SDK's potentially sensitive payloads.
    logging.getLogger("qqbot_agent_sdk.api_client").disabled = True
    logging.getLogger("qqbot_agent_sdk.websocket").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    app_id = required("QQ_APP_ID")
    client_secret = required("QQ_CLIENT_SECRET")
    data_dir = Path(os.getenv("DATA_DIR", "/app/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    commands = LiveCommands.from_env(LiveManager())
    api = QQApiClient(app_id, client_secret, log_tag="QQ-Live-Bot")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    ready = asyncio.Event()
    fatal = []

    def on_fatal(code, _message):
        def mark_fatal():
            log.error("QQ Gateway fatal error: %s", code)
            fatal.append(code)
            stop.set()
        loop.call_soon_threadsafe(mark_fatal)

    def on_connected():
        log.info("QQ Gateway connected")
        loop.call_soon_threadsafe(ready.set)

    def on_disconnected():
        log.warning("QQ Gateway disconnected")
        loop.call_soon_threadsafe(ready.clear)

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async with httpx.AsyncClient(timeout=10.0) as http_client:
        api.setup(http_client)
        calendar = Calendar(http_client)
        try:
            await api.ensure_token()
            gateway_url = await api.get_gateway_url()
        except Exception as exc:
            log.error("QQ authentication/gateway initialization failed: %s",
                      type(exc).__name__)
            raise SystemExit(1) from None

        async def on_message_event(event_type, raw):
            try:
                await handle_event(api, commands, event_type, raw, calendar)
            except Exception as exc:
                log.error("Message handling failed: %s", type(exc).__name__)

        callbacks = build_callbacks(
            api, app_id, data_dir, on_message_event, on_fatal,
            on_connected, on_disconnected,
        )
        ws = GroupCommandWebSocket(callbacks=callbacks, target_group=commands.target_group)
        ws.start(gateway_url, loop)
        reminder_task = None
        try:
            try:
                offsets = reminder_settings()
                if commands.target_group and offsets:
                    reminders = Reminders(calendar, ReminderStore(data_dir / "f1.db"),
                                          commands.target_group, offsets,
                                          lambda message: send_group_text(api, commands, message))
                    reminder_task = asyncio.create_task(reminders.run(stop))
            except Exception as exc:
                log.warning("F1 reminders disabled: %s", type(exc).__name__)
            # The SDK starts a background thread; initial open failure can exit
            # without a fatal callback. Restart instead of hanging indefinitely.
            offline_seconds = 0
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except TimeoutError:
                    offline_seconds = 0 if ready.is_set() else offline_seconds + 5
                    if offline_seconds >= 180:
                        log.error("QQ Gateway unavailable for 180 seconds")
                        fatal.append("timeout")
                        break
        finally:
            if reminder_task is not None:
                reminder_task.cancel()
                await asyncio.gather(reminder_task, return_exceptions=True)
            await ws.async_stop()

    if fatal:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
