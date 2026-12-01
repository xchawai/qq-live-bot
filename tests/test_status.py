import asyncio
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx
import qqbot_agent_sdk as qq
from alibabacloud_live20161101.client import Client
from alibabacloud_tea_openapi.models import Config
from bot import handle_event
from commands import LiveCommands
from live import AliyunLiveStatus, LiveManager, StreamStatus


class CloudStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {
            "PUSH_DOMAIN": "push.example.invalid",
            "PULL_DOMAIN": "play.example.invalid",
            "APP_NAME": "live",
            "PUSH_AUTH_KEY": "test-push-only",
            "PULL_AUTH_KEY": "test-play-only",
            "DATA_DIR": self.temp.name,
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.live = LiveManager()
        self.stream = self.live.create()["stream"]
        self.client = Client(Config(
            access_key_id="test-id", access_key_secret="test-secret",
            endpoint="live.aliyuncs.com", region_id="cn-shanghai",
        ))
        self.service = AliyunLiveStatus(self.client, self.live.pull_domain,
                                       self.live.app_name, "cn-shanghai")
        self.commands = LiveCommands(self.live, "admin", "member", "group", self.service)

    def online_details(self, **extra):
        row = {
            "DomainName": "play.example.invalid", "AppName": "live",
            "StreamName": self.stream, "Width": 1920, "Height": 1080,
            "VideoCodecId": 12, "FrameRate": 60, "PublishTime": "2026-12-01T01:00:00Z",
            "PublishUrl": "rtmp://sensitive.example.invalid/",
            "ClientIp": "192.0.2.10", "ServerIp": "192.0.2.20",
            **extra,
        }
        return {"body": {"OnlineInfo": {"LiveStreamOnlineInfo": [row]}}}

    def event(self, *, admin=True):
        return qq.EventParser.parse("C2C_MESSAGE_CREATE", {
            "id": "m1", "author": {"user_openid": "admin" if admin else "stranger"},
            "content": "/直播状态",
        })

    def test_actual_sdk_request_and_status_format(self):
        with patch.object(self.client, "call_api", side_effect=[
            {"body": {"StreamState": "online", "Type": "push"}},
            self.online_details(VideoDataRate=6000, AudioDataRate=192),
        ]) as call:
            result = self.commands.handle(self.event())
        self.assertIn("正在推流", result)
        self.assertIn("1920×1080", result)
        self.assertIn("60 FPS", result)
        self.assertIn("H.265 (HEVC)", result)
        self.assertIn("6000 Kbps", result)
        self.assertIn("192 Kbps", result)
        self.assertIn("2026-12-01 09:00:00", result)
        self.assertIn("已直播", result)
        self.assertNotIn("sensitive", result)
        self.assertNotIn("192.0.2", result)
        state_call, details_call = call.call_args_list
        self.assertEqual(state_call.args[0].action, "DescribeLiveStreamState")
        self.assertEqual(details_call.args[0].action, "DescribeLiveStreamsOnlineList")
        for invocation in (state_call, details_call):
            query = invocation.args[1].query
            self.assertEqual(query["DomainName"], self.live.pull_domain)
            self.assertEqual(query["StreamName"], self.stream)
            self.assertEqual(query["RegionId"], "cn-shanghai")
            self.assertEqual(query["AppName"], "live")
        self.assertEqual(details_call.args[1].query["QueryType"], "strict")
        self.assertEqual(details_call.args[1].query["StreamType"], "raw")

    def test_offline_is_not_a_query_failure(self):
        with patch.object(self.client, "call_api",
                          return_value={"body": {"StreamState": "offline"}}) as call:
            result = self.commands.handle(self.event())
        self.assertIn("未推流", result)
        self.assertNotIn("查询失败", result)
        self.assertEqual(call.call_count, 1)

    def test_api_failure_is_not_offline(self):
        with (patch.object(self.client, "call_api", side_effect=RuntimeError("secret")),
              self.assertLogs("qq-live-bot.status", level="WARNING") as logs):
            result = self.commands.handle(self.event())
        self.assertIn("查询失败", result)
        self.assertNotIn("未推流", result)
        self.assertNotIn("secret", " ".join(logs.output + [result]))

    def test_online_without_optional_bitrates(self):
        with patch.object(self.client, "call_api", side_effect=[
            {"body": {"StreamState": "online"}}, self.online_details(),
        ]):
            result = self.commands.handle(self.event())
        self.assertIn("正在推流", result)
        self.assertNotIn("码率", result)

    def test_online_does_not_become_offline_if_details_fail(self):
        with patch.object(self.client, "call_api", side_effect=[
            {"body": {"StreamState": "online"}}, RuntimeError("failure"),
        ]), self.assertLogs("qq-live-bot.status", level="WARNING"):
            result = self.commands.handle(self.event())
        self.assertIn("正在推流", result)
        self.assertIn("详情暂不可用", result)

    def test_different_stream_details_are_not_used(self):
        with patch.object(self.client, "call_api", side_effect=[
            {"body": {"StreamState": "online"}},
            self.online_details(StreamName="other"),
        ]):
            result = self.commands.handle(self.event())
        self.assertIn("详情暂不可用", result)
        self.assertNotIn("1920", result)

    def test_missing_configuration_is_not_reported_as_offline(self):
        self.assertIsNone(AliyunLiveStatus.from_env(self.live))
        commands = LiveCommands(self.live, "admin", "member", "group")
        result = commands.handle(self.event())
        self.assertIn("未配置阿里云 API", result)
        self.assertNotIn("未推流", result)
        with patch.dict(os.environ, {
            "ALIBABA_CLOUD_ACCESS_KEY_ID": "test-id",
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "test-secret",
            "ALIBABA_CLOUD_REGION_ID": "cn-shanghai",
        }):
            service = AliyunLiveStatus.from_env(self.live)
        self.assertIsInstance(service, AliyunLiveStatus)
        self.assertEqual(service.domain, self.live.pull_domain)

    def test_non_admin_does_not_call_aliyun(self):
        with patch.object(self.client, "call_api") as call:
            self.assertIn("仅配置的管理员", self.commands.handle(self.event(admin=False)))
        call.assert_not_called()

    def test_cloud_query_does_not_run_on_qq_event_loop(self):
        requests = []
        main_thread = threading.get_ident()

        def query(stream):
            self.assertEqual(stream, self.stream)
            self.assertNotEqual(threading.get_ident(), main_thread)
            return StreamStatus("online")

        async def run():
            def respond(request):
                requests.append(json.loads(request.content))
                return httpx.Response(200, json={"id": "sent"})
            api = qq.QQApiClient("test-app", "test-secret")
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                api.setup(client)
                async def token():
                    return "test-token"
                api.ensure_token = token
                with patch.object(self.service, "describe", side_effect=query):
                    await handle_event(api, self.commands, "C2C_MESSAGE_CREATE", {
                        "id": "m1", "content": "/直播状态",
                        "author": {"user_openid": "admin"},
                    })
        asyncio.run(run())
        self.assertEqual(len(requests), 1)
        self.assertIn("正在推流", requests[0]["content"])
