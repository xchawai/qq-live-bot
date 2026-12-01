
import os
import re
import time
import uuid
import hashlib
import secrets
import sqlite3

from pathlib import Path
from contextlib import contextmanager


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

        self.db_path = Path(
            os.getenv("DB_PATH", "/app/data/live.db")
        )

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

    def get_or_create(self, force=False):
        current = self.current()

        if current and not force:
            return current

        stream = self.new_stream_name()

        with self.database() as db:
            db.execute("""
                INSERT INTO live_session(id, stream, created_at)
                VALUES(1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    stream=excluded.stream,
                    created_at=excluded.created_at
            """, (stream, int(time.time())))

        return self.current()

    def end(self):
        with self.database() as db:
            db.execute("DELETE FROM live_session")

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
