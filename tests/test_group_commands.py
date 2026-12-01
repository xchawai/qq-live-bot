import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from qqbot_agent_sdk import QQApiClient
from bot import GroupCommandWebSocket, build_callbacks, handle_event
from commands import LiveCommands


def group_message(content, *, group="target", member="member", bot=False, msg_id="m1"):
    return {
        "id": msg_id, "content": content, "group_openid": group,
        "author": {"member_openid": member, "bot": bot},
    }


class GroupCommandsTests(unittest.TestCase):
    def test_sdk_dispatch_accepts_plain_commands_and_deduplicates(self):
        async def run(path):
            callback = AsyncMock()
            api = QQApiClient("test", "test")
            callbacks = build_callbacks(api, "test", path, callback, Mock())
            ws = GroupCommandWebSocket(callbacks=callbacks, target_group="target")
            messages = [
                ("GROUP_MESSAGE_CREATE", group_message("普通聊天", msg_id="a")),
                ("GROUP_MESSAGE_CREATE", group_message("/unknown", msg_id="b")),
                ("GROUP_MESSAGE_CREATE", group_message("/play", group="other", msg_id="c")),
                ("GROUP_MESSAGE_CREATE", group_message("/play", bot=True, msg_id="d")),
                ("GROUP_MESSAGE_CREATE", group_message("/play", msg_id="e")),
                ("GROUP_AT_MESSAGE_CREATE", group_message("@bot /play", msg_id="e")),
                ("GROUP_AT_MESSAGE_CREATE", group_message("@bot /play", msg_id="f")),
            ]
            for kind, message in messages:
                ws._dispatch_payload({"op": 0, "t": kind, "d": message})
            await asyncio.sleep(0)
            self.assertEqual(callback.await_count, 2)
            self.assertEqual([c.args[1]["id"] for c in callback.await_args_list], ["e", "f"])
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(Path(tmp)))

    def test_plain_group_playback_is_standalone_and_admin_only(self):
        async def run():
            api = Mock()
            api.post_group_message = AsyncMock()
            live = Mock()
            live.current.return_value = {"stream": "test"}
            live.play_url.return_value = "https://example.invalid/play"
            commands = LiveCommands(live, "admin", "member", "target")
            await handle_event(api, commands, "GROUP_MESSAGE_CREATE", group_message("/play"))
            msg = api.post_group_message.call_args.args[1].to_dict()
            self.assertEqual(msg, {"msg_type": 0, "content": "https://example.invalid/play"})
            await handle_event(api, commands, "GROUP_MESSAGE_CREATE",
                               group_message("/live", member="stranger"))
            live.create.assert_not_called()
            self.assertIn("仅配置的管理员", api.post_group_message.call_args.args[1].content)
        asyncio.run(run())

    def test_plain_schedule_for_group_members_and_not_other_groups(self):
        async def run():
            api = Mock()
            api.post_group_message = AsyncMock()
            calendar = AsyncMock()
            calendar.describe.return_value = "赛程"
            commands = LiveCommands(Mock(), "admin", "member", "target")
            for group in ("other", "target"):
                await handle_event(api, commands, "GROUP_MESSAGE_CREATE",
                                   group_message("/schedule", group=group, member="stranger"),
                                   calendar)
            calendar.describe.assert_awaited_once_with("/schedule")
            api.post_group_message.assert_awaited_once()
        asyncio.run(run())

    def test_unconfigured_group_only_allows_whoami(self):
        async def run():
            api = Mock()
            api.post_group_message = AsyncMock()
            commands = LiveCommands(Mock(), "", "", "")
            await handle_event(api, commands, "GROUP_MESSAGE_CREATE", group_message("/help"))
            api.post_group_message.assert_not_awaited()
            await handle_event(api, commands, "GROUP_MESSAGE_CREATE", group_message("/whoami"))
            self.assertIn("target", api.post_group_message.call_args.args[1].content)
        asyncio.run(run())
