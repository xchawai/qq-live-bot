import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import qqbot_agent_sdk as sdk
from bot import build_callbacks, handle_event
from commands import LiveAnnouncement, LiveCommands
from live import LiveManager


def raw(scope, command, admin=True, group="target", message_id="msg-1"):
    if scope == "c2c":
        return "C2C_MESSAGE_CREATE", {
            "id": message_id, "content": command,
            "author": {"user_openid": "admin-dm" if admin else "stranger"},
        }
    return "GROUP_AT_MESSAGE_CREATE", {
        "id": message_id, "content": "@bot " + command, "group_openid": group,
        "author": {"member_openid": "admin-member" if admin else "stranger"},
    }


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        config = {
            "PUSH_DOMAIN": "ingest.example.invalid", "PULL_DOMAIN": "play.example.invalid",
            "APP_NAME": "live", "PUSH_AUTH_KEY": "test-only-push",
            "PULL_AUTH_KEY": "test-only-play", "DATA_DIR": self.temp.name,
            "PUSH_TIMESTAMP_OFFSET_SECONDS": "0", "PULL_TIMESTAMP_OFFSET_SECONDS": "7200",
        }
        env = patch.dict(os.environ, config, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.live = LiveManager()
        self.commands = LiveCommands(self.live, "admin-dm", "admin-member", "target")

    def command(self, scope, command, **kwargs):
        return self.commands.handle(sdk.EventParser.parse(*raw(scope, command, **kwargs)))

    def test_sdk_version(self):
        self.assertEqual(sdk.__version__, "1.2.2")

    def test_group_create_never_generates_ingest(self):
        with patch.object(self.live, "push_url", side_effect=AssertionError):
            for command in ("/live", "/播放地址"):
                response = self.command("group", command)
                self.assertTrue(response.startswith("https://play.example.invalid/"))
                self.assertNotIn("rtmp", response)

    def test_admin_dm(self):
        response = self.command("c2c", "/live")
        self.assertIsInstance(response, LiveAnnouncement)
        self.assertTrue(response.push_url.startswith("rtmp://ingest.example.invalid/"))
        self.assertTrue(response.play_url.startswith("https://play.example.invalid/"))
        self.assertTrue(self.command("c2c", "/推流地址").startswith("rtmp://"))
        self.assertTrue(self.command("c2c", "/播放地址").startswith("https://"))

    def test_non_admin_and_wrong_group(self):
        for command in ("/live", "/推流地址", "/播放地址", "/直播状态"):
            for scope, kwargs in (("c2c", {"admin": False}),
                                  ("group", {"admin": False}),
                                  ("group", {"group": "wrong"})):
                self.assertEqual(self.command(scope, command, **kwargs), "仅配置的管理员可操作直播。")
        self.assertIsNone(self.live.current())

    def test_group_ingest_denied(self):
        self.command("group", "/live")
        self.assertNotIn("rtmp", self.command("group", "/推流地址"))

    def test_empty_admin_config_fails_closed(self):
        empty = LiveCommands(self.live, "", "", "")
        for scope in ("c2c", "group"):
            self.assertFalse(empty.is_admin(sdk.EventParser.parse(*raw(scope, "/live"))))

    def test_whoami(self):
        self.assertIn("admin-dm", self.command("c2c", "/whoami"))
        self.assertIn("admin-member", self.command("group", "/whoami"))
        self.assertIn("target", self.command("group", "/whoami"))

    def test_persistence_and_commands(self):
        self.assertIn("尚未创建", self.command("c2c", "/直播状态"))
        self.command("c2c", "/live")
        first = self.live.current()
        self.assertIn(first["stream"], self.command("group", "/播放地址"))
        self.assertIn(first["stream"], self.command("c2c", "/推流地址"))
        self.assertEqual(first, LiveManager().current())
        self.command("group", "/live")
        second = self.live.current()
        self.assertNotEqual(first["stream"], second["stream"])
        self.assertEqual(second, LiveManager().current())
        self.assertIn("北京时间", self.command("c2c", "/直播状态"))

    def test_removed_commands_do_nothing(self):
        self.command("c2c", "/live")
        session = self.live.current()
        for command in ("/直播", "/直播 新建", "/直播分享", "/直播结束", "/直播 结束"):
            for scope in ("group", "c2c"):
                self.assertIsNone(self.command(scope, command))
                self.assertNotIn(command, self.command(scope, "/帮助"))
        self.assertEqual(session, self.live.current())

    def test_concurrent_create(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            sessions = list(pool.map(lambda _: self.live.create(), range(12)))
        self.assertEqual(len({row["stream"] for row in sessions}), 12)
        self.assertIn(self.live.current(), sessions)

    def test_signatures(self):
        with patch("live.time.time", return_value=1700000000):
            for url, secret, offset, suffix in (
                (self.live.push_url("demo"), "test-only-push", 0, ""),
                (self.live.play_url("demo"), "test-only-play", 7200, ".m3u8"),
            ):
                parsed = urlsplit(url)
                ts, rand, uid, digest = parse_qs(parsed.query)["auth_key"][0].split("-")
                self.assertEqual(int(ts), 1700000000 + offset)
                self.assertEqual(parsed.path, "/live/demo" + suffix)
                self.assertEqual(len(rand), 32)
                self.assertEqual(uid, "0")
                expected = hashlib.md5(f"{parsed.path}-{ts}-{rand}-{uid}-{secret}".encode()).hexdigest()
                self.assertEqual(digest, expected)

    def test_same_key_rejected(self):
        with patch.dict(os.environ, {"PULL_AUTH_KEY": "test-only-push"}):
            with self.assertRaises(ValueError):
                LiveManager()

    def test_gateway_resume_and_clear(self):
        api = sdk.QQApiClient("app", "test-secret")
        args = (api, "app", Path(self.temp.name), Mock(), Mock())
        cb = build_callbacks(*args)
        self.assertEqual(cb.get_session(), (None, None))
        cb.set_session(None, 0)
        cb.set_session("session", 0)
        cb.set_session("session", 42)
        cb.on_heartbeat_ack()
        self.assertEqual(build_callbacks(*args).get_session(), ("session", 42))
        cb.set_session(None, None)
        self.assertEqual(build_callbacks(*args).get_session(), (None, None))
        store = sdk.WSSessionStore(self.temp.name)
        store.save("app", "bad-intents", 1, intents=0)
        self.assertEqual(build_callbacks(*args).get_session(), (None, None))
        self.assertIsInstance(sdk.QQWebSocket(cb), sdk.QQWebSocket)

    def test_real_sdk_group_link_is_proactive_and_private_link_is_passive(self):
        requests = []

        async def run():
            def respond(request):
                requests.append((request.url.path, json.loads(request.content)))
                return httpx.Response(200, json={"id": "sent"})
            api = sdk.QQApiClient("app", "test-secret")
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                api.setup(client)
                async def token():
                    return "test-token"
                api.ensure_token = token
                await handle_event(api, self.commands, *raw("group", "/live"))
                await handle_event(api, self.commands, *raw("c2c", "/推流地址", message_id="msg-2"))
                await handle_event(api, self.commands, *raw("c2c", "/live", message_id=""))
                await handle_event(api, self.commands, "GUILD_MESSAGE_CREATE", {})
        asyncio.run(run())
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0][0], "/v2/groups/target/messages")
        self.assertEqual(requests[1][0], "/v2/users/admin-dm/messages")
        group, private = requests[0][1], requests[1][1]
        self.assertNotIn("msg_id", group)
        self.assertNotIn("msg_seq", group)
        self.assertEqual(private["msg_id"], "msg-2")
        for _, body in requests:
            self.assertEqual(body["msg_type"], 0)
        self.assertNotIn("rtmp", requests[0][1]["content"])
        self.assertIn("rtmp://", requests[1][1]["content"])

    def test_dm_announcement_sends_three_separate_urls(self):
        requests = self.announcement_requests()
        self.assertEqual(len(requests), 3)
        push, play, group = requests
        self.assertEqual(push[0], "/v2/users/admin-dm/messages")
        self.assertEqual(play[0], push[0])
        self.assertEqual(group[0], "/v2/groups/target/messages")
        self.assertEqual([push[1]["msg_seq"], play[1]["msg_seq"]], [1, 2])
        self.assertEqual(push[1]["msg_id"], "msg-1")
        self.assertEqual(play[1]["msg_id"], "msg-1")
        self.assertNotIn("msg_id", group[1])
        self.assertNotIn("event_id", group[1])
        self.assertNotIn("message_reference", group[1])
        self.assertEqual(play[1]["content"], group[1]["content"])
        stream = self.live.current()["stream"]
        for (_, body), scheme, host in (
            (push, "rtmp", "ingest.example.invalid"),
            (play, "https", "play.example.invalid"),
            (group, "https", "play.example.invalid"),
        ):
            content = body["content"]
            self.assertEqual(body["msg_type"], 0)
            self.assertNotIn("message_reference", body)
            self.assertFalse(any(ch.isspace() for ch in content))
            parsed = urlsplit(content)
            self.assertEqual(parsed.scheme, scheme)
            self.assertEqual(parsed.hostname, host)
            self.assertIn(stream, parsed.path)

    def test_group_rejection_reports_failure_without_repeating_send(self):
        with self.assertLogs("qq-live-bot", level="WARNING") as captured:
            requests = self.announcement_requests(status=403)
        self.assertEqual(len(requests), 4)
        self.assertEqual(len([r for r in requests if "/groups/" in r[0]]), 1)
        path, body = requests[-1]
        self.assertEqual(path, "/v2/users/admin-dm/messages")
        self.assertEqual(body["msg_seq"], 3)
        self.assertIn("复制私聊", body["content"])
        self.assertNotIn("sensitive-test-url", " ".join(captured.output))

    def test_empty_group_does_not_send_proactively(self):
        commands = LiveCommands(self.live, "admin-dm", "admin-member", "")
        requests = self.announcement_requests(commands=commands)
        self.assertEqual(len(requests), 3)
        self.assertTrue(all("/users/admin-dm/" in path for path, _ in requests))
        self.assertIn("未配置目标群", requests[-1][1]["content"])

    def test_non_admin_cannot_trigger_proactive_send(self):
        requests = self.announcement_requests(admin=False)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][0], "/v2/users/stranger/messages")
        self.assertIn("仅配置的管理员", requests[0][1]["content"])
        self.assertIsNone(self.live.current())

    def test_group_playback_command_has_no_reply_context(self):
        self.live.create()
        requests = self.announcement_requests(scope="group", command="/播放地址")
        self.assertEqual(len(requests), 1)
        path, body = requests[0]
        self.assertEqual(path, "/v2/groups/target/messages")
        self.assertEqual(set(body), {"msg_type", "content"})
        self.assertTrue(body["content"].startswith("https://"))

    def test_group_playback_failure_never_falls_back_to_at_link(self):
        self.live.create()
        with self.assertLogs("qq-live-bot", level="WARNING"):
            requests = self.announcement_requests(
                scope="group", command="/播放地址", status=403)
        self.assertEqual(len(requests), 2)
        self.assertNotIn("msg_id", requests[0][1])
        notice = requests[1][1]
        self.assertEqual(notice["msg_id"], "msg-1")
        self.assertNotIn("https://", notice["content"])

    def announcement_requests(self, *, status=200, commands=None, admin=True,
                              scope="c2c", command="/live"):
        requests = []
        async def run():
            def respond(request):
                requests.append((request.url.path, json.loads(request.content)))
                if ("/groups/" in request.url.path and status != 200
                        and "msg_id" not in requests[-1][1]):
                    return httpx.Response(status, json={"message": "sensitive-test-url"})
                return httpx.Response(200, json={"id": "sent"})
            api = sdk.QQApiClient("app", "test-secret")
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                api.setup(client)
                async def token():
                    return "test-token"
                api.ensure_token = token
                # Production disables SDK REST logs so raw replies cannot leak secrets.
                with patch.object(__import__("logging").getLogger("qqbot_agent_sdk.api_client"),
                                  "disabled", True):
                    await handle_event(api, commands or self.commands,
                                       *raw(scope, command, admin=admin))
        asyncio.run(run())
        return requests


if __name__ == "__main__":
    unittest.main()
