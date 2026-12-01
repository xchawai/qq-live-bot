
import os
import re
import time
import uuid
import hashlib
import secrets
import sqlite3
import logging

from pathlib import Path
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from alibabacloud_live20161101.client import Client as AliyunClient
from alibabacloud_live20161101 import models as live_models
from alibabacloud_tea_openapi.models import Config
from darabonba.runtime import RuntimeOptions


log = logging.getLogger("qq-live-bot.status")


@dataclass(frozen=True)
class StreamStatus:
    state: str
    publish_time: datetime | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: int | None = None
    video_codec_id: int | None = None
    video_bitrate: int | None = None
    audio_bitrate: int | None = None
    details_missing: bool = False


class AliyunLiveStatus:
    """Read-only cloud status for one app/stream; never returns push URLs or IPs."""

    def __init__(self, client, domain, app_name, region):
        self.client = client
        self.domain = domain
        self.app_name = app_name
        self.region = region

    @classmethod
    def from_env(cls, live):
        access_id = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", "").strip()
        secret = os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "").strip()
        region = os.getenv("ALIBABA_CLOUD_REGION_ID", "").strip()
        if not (access_id and secret and region):
            return None
        client = AliyunClient(Config(
            access_key_id=access_id, access_key_secret=secret,
            region_id=region, endpoint="live.aliyuncs.com",
            protocol="HTTPS", connect_timeout=3000, read_timeout=5000,
        ))
        return cls(client, live.pull_domain.split(":")[0], live.app_name, region)

    @staticmethod
    def runtime():
        return RuntimeOptions(autoretry=False, connect_timeout=3000, read_timeout=5000)

    def describe(self, stream):
        common = dict(domain_name=self.domain, app_name=self.app_name,
                      stream_name=stream, region_id=self.region)
        # This operation distinguishes offline from API errors, independently
        # of any statistics or list reporting delays.
        try:
            response = self.client.describe_live_stream_state_with_options(
                live_models.DescribeLiveStreamStateRequest(**common), self.runtime())
            state = response.body.stream_state
            if state not in ("online", "offline"):
                raise ValueError("unexpected live stream state")
        except Exception as exc:
            # SDK errors may contain request information. Do not log raw payloads.
            log.warning("Cloud live state unavailable: %s", type(exc).__name__)
            return StreamStatus("unknown")
        if state == "offline":
            return StreamStatus("offline")

        # Additional fields are optional. Some accounts do not get bitrate
        # metadata without allowlisting, and details can lag during startup.
        try:
            response = self.client.describe_live_streams_online_list_with_options(
                live_models.DescribeLiveStreamsOnlineListRequest(
                    **common, query_type="strict", stream_type="raw",
                    only_stream="no", page_num=1, page_size=10),
                self.runtime())
            rows = response.body.online_info.live_stream_online_info or []
            row = next((item for item in rows
                        if item.app_name == self.app_name and item.stream_name == stream
                        and item.domain_name == self.domain), None)
            if row is None:
                return StreamStatus("online", details_missing=True)
        except Exception as exc:
            log.warning("Cloud live details unavailable: %s", type(exc).__name__)
            return StreamStatus("online", details_missing=True)

        publish_time = None
        try:
            if row.publish_time:
                parsed = datetime.fromisoformat(row.publish_time.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    publish_time = parsed
        except (ValueError, TypeError):
            pass

        return StreamStatus(
            "online", publish_time=publish_time, width=row.width, height=row.height,
            frame_rate=row.frame_rate, video_codec_id=row.video_codec_id,
            video_bitrate=row.video_data_rate, audio_bitrate=row.audio_data_rate,
        )


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


class LiveManager:

    def __init__(self):
        self.push_domain = required("PUSH_DOMAIN")
        self.pull_domain = required("PULL_DOMAIN")

        self.app_name = required("APP_NAME")

        self.push_key = required("PUSH_AUTH_KEY")
        self.pull_key = required("PULL_AUTH_KEY")

        self.push_scheme = os.getenv("PUSH_SCHEME", "rtmp")
        self.pull_scheme = os.getenv("PULL_SCHEME", "https")

        self.pull_suffix = os.getenv("PULL_SUFFIX", ".m3u8")

        self.stream_prefix = os.getenv("STREAM_PREFIX", "class")

        self.push_offset = int(
            os.getenv("PUSH_TIMESTAMP_OFFSET_SECONDS", "0")
        )
        self.pull_offset = int(
            os.getenv("PULL_TIMESTAMP_OFFSET_SECONDS", "7200")
        )

        self.db_path = Path(os.getenv("DB_PATH") or
                            str(Path(os.getenv("DATA_DIR", "/app/data")) / "live.db"))

        self.validate()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def validate(self):
        domain_pattern = r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?"

        if not re.fullmatch(domain_pattern, self.push_domain):
            raise ValueError("Invalid PUSH_DOMAIN")

        if not re.fullmatch(domain_pattern, self.pull_domain):
            raise ValueError("Invalid PULL_DOMAIN")

        if not re.fullmatch(r"[A-Za-z0-9_=-]{1,256}", self.app_name):
            raise ValueError("Invalid APP_NAME")

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", self.stream_prefix):
            raise ValueError("Invalid STREAM_PREFIX")

        if self.push_scheme not in ("rtmp", "rtmps"):
            raise ValueError("Invalid PUSH_SCHEME")

        if self.pull_scheme not in ("http", "https"):
            raise ValueError("Invalid PULL_SCHEME")

        if self.pull_suffix not in ("", ".m3u8", ".flv"):
            raise ValueError("Invalid PULL_SUFFIX")

        if not self.push_key or not self.pull_key:
            raise ValueError("Authentication keys cannot be empty")
        if self.push_key == self.pull_key:
            raise ValueError("Use different PUSH_AUTH_KEY and PULL_AUTH_KEY")
        if min(self.push_offset, self.pull_offset) < 0:
            raise ValueError("Timestamp offsets must be non-negative")

    @contextmanager
    def database(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_db(self):
        with self.database() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS live_session (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    stream TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
            """)

    def current(self):
        with self.database() as db:
            row = db.execute(
                "SELECT stream, created_at FROM live_session WHERE id=1"
            ).fetchone()

        if not row:
            return None

        return {
            "stream": row[0],
            "created_at": row[1]
        }

    def new_stream_name(self):
        timestamp = time.strftime(
            "%Y%m%d_%H%M%S", time.localtime()
        )
        return (
            f"{self.stream_prefix}_"
            f"{timestamp}_"
            f"{secrets.token_hex(4)}"
        )

    def create(self):
        with self.database() as db:
            # Serialize creation across concurrent callers.
            db.execute("BEGIN IMMEDIATE")
            stream = self.new_stream_name()
            created_at = int(time.time())
            db.execute("""
                INSERT INTO live_session(id, stream, created_at)
                VALUES(1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    stream=excluded.stream,
                    created_at=excluded.created_at
            """, (stream, created_at))
            return {"stream": stream, "created_at": created_at}

    def sign_url(
        self,
        domain,
        scheme,
        stream,
        key,
        suffix="",
        offset=0
    ):
        path = f"/{self.app_name}/{stream}{suffix}"

        timestamp = str(int(time.time()) + offset)

        # 阿里云要求 rand 不包含中划线
        rand = uuid.uuid4().hex
        uid = "0"

        sign_string = (
            f"{path}-{timestamp}-{rand}-{uid}-{key}"
        )

        signature = hashlib.md5(
            sign_string.encode("utf-8")
        ).hexdigest()

        auth_key = (
            f"{timestamp}-{rand}-{uid}-{signature}"
        )

        return (
            f"{scheme}://{domain}{path}"
            f"?auth_key={auth_key}"
        )

    def push_url(self, stream):
        return self.sign_url(
            self.push_domain,
            self.push_scheme,
            stream,
            self.push_key,
            offset=self.push_offset
        )

    def play_url(self, stream):
        return self.sign_url(
            self.pull_domain,
            self.pull_scheme,
            stream,
            self.pull_key,
            suffix=self.pull_suffix,
            offset=self.pull_offset
        )
