"""Live command policy, independent of QQ transport."""
import os
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from live import AliyunLiveStatus


HELP = """QQ 直播助手（管理员）
/live（/开播）：创建新直播流，私聊时同时向指定群发送播放地址
/push：获取推流地址（仅管理员私聊）
/play：获取播放地址
/status：查询阿里云推流状态
/schedule：查看下一场 F1 周末赛程
/next：查看下一节 F1 比赛时段
/whoami：查询当前身份"""

COMMANDS = {
    "/live", "/push", "/play", "/status",
}

COMMAND_ALIASES = {
    "/开播": "/live", "/推流地址": "/push",
    "/播放地址": "/play", "/直播状态": "/status", "/帮助": "/help",
    "/赛程": "/schedule", "/下一场": "/next",
}


def normalize_command(content):
    command = " ".join(content.split()).lower()
    return COMMAND_ALIASES.get(command, command)


@dataclass(frozen=True)
class LiveAnnouncement:
    push_url: str
    play_url: str


@dataclass(frozen=True)
class LiveCommands:
    live: object
    admin_c2c: str
    admin_member: str
    target_group: str
    status_service: AliyunLiveStatus | None = None

    @classmethod
    def from_env(cls, live):
        return cls(live, *(os.getenv(name, "").strip() for name in (
            "ADMIN_C2C_OPENID", "ADMIN_GROUP_MEMBER_OPENID", "TARGET_GROUP_OPENID",
        )), status_service=AliyunLiveStatus.from_env(live))

    def is_admin(self, event):
        if event.chat_scope == "c2c":
            return bool(self.admin_c2c and event.chat_id == self.admin_c2c
                        and event.user_id == self.admin_c2c)
        return bool(event.chat_scope == "group" and self.target_group
                    and self.admin_member and event.chat_id == self.target_group
                    and event.user_id == self.admin_member)

    def handle(self, event):
        if event.chat_scope not in ("c2c", "group"):
            return None
        command = normalize_command(event.content)
        if command == "/whoami":
            if event.chat_scope == "c2c":
                return f"你的 C2C OpenID：\n{event.user_id}"
            return (f"当前群 Group OpenID：\n{event.chat_id}\n"
                    f"你的群成员 OpenID：\n{event.user_id}")
        if command == "/help":
            return HELP
        if command not in COMMANDS:
            return None
        if not self.is_admin(event):
            return "仅配置的管理员可操作直播。"
        if command == "/push" and event.chat_scope != "c2c":
            return "请私聊机器人发送 /push。"
        if command == "/live":
            session = self.live.create()
            stream = session["stream"]
            playback = self.live.play_url(stream)
            # Do not even generate ingest credentials in a group.
            if event.chat_scope == "group":
                return playback
            return LiveAnnouncement(self.live.push_url(stream), playback)

        session = self.live.current()
        if not session:
            return "尚未创建直播，请先发送 /live。"
        stream = session["stream"]
        if command == "/push":
            return self.live.push_url(stream)
        if command == "/play":
            return self.live.play_url(stream)
        if command == "/status":
            return self.describe_status(session)
        return None

    def describe_status(self, session):
        tz = ZoneInfo("Asia/Shanghai")
        stream = session["stream"]
        created = datetime.fromtimestamp(session["created_at"], tz)
        lines = ["直播状态", f"流名称：{stream}",
                 f"创建时间：{created:%Y-%m-%d %H:%M:%S}（北京时间）"]
        if self.status_service is None:
            lines.append("状态：未配置阿里云 API，无法判断是否正在推流。")
            return "\n".join(lines)
        status = self.status_service.describe(stream)
        if status.state == "offline":
            lines.append("状态：🔴 未推流（可能尚未开始或已停止）")
            return "\n".join(lines)
        if status.state != "online":
            lines.append("状态：⚪ 查询失败，请稍后重试或检查阿里云 API 权限。")
            return "\n".join(lines)

        lines.append("状态：🟢 正在推流")
        if status.publish_time is not None:
            started = status.publish_time.astimezone(tz)
            seconds = max(0, int((datetime.now(tz) - started).total_seconds()))
            hours, rest = divmod(seconds, 3600)
            minutes, seconds = divmod(rest, 60)
            lines.extend((f"开始推流：{started:%Y-%m-%d %H:%M:%S}（北京时间）",
                          f"已直播：{hours:02d}:{minutes:02d}:{seconds:02d}"))
        if status.width and status.height:
            lines.append(f"分辨率：{status.width}×{status.height}")
        if status.frame_rate:
            lines.append(f"帧率：{status.frame_rate} FPS")
        codecs = {7: "H.264", 12: "H.265 (HEVC)", 13: "AV1"}
        if status.video_codec_id:
            lines.append(f"视频编码：{codecs.get(status.video_codec_id, 'ID ' + str(status.video_codec_id))}")
        if status.video_bitrate:
            lines.append(f"视频码率：{status.video_bitrate} Kbps")
        if status.audio_bitrate:
            lines.append(f"音频码率：{status.audio_bitrate} Kbps")
        if status.details_missing:
            lines.append("推流详情暂不可用。")
        return "\n".join(lines)
