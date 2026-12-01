"""Environment settings and public company links."""
import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

SITE = "https://grunt17.github.io/gran_lesa/"
PROJECTS = SITE + "?page=projects"
PHOTO = Path(__file__).with_name("assets") / "hero.jpg"


@dataclass(frozen=True)
class Settings:
    token: str
    admin_id: int | None
    setup_code: str
    mode: str
    database: str
    timezone: ZoneInfo
    webhook_url: str
    webhook_secret: str
    port: int

    @classmethod
    def from_env(cls) -> "Settings":
        """Read configuration without logging credentials."""
        load_dotenv(encoding="utf-8-sig")
        token = os.getenv("BOT_TOKEN", "").strip()
        admin_id = int(os.getenv("ADMIN_ID") or 0) or None
        setup_code = os.getenv("SETUP_CODE", "")
        mode = os.getenv("BOT_MODE", "polling")
        database = os.getenv("DATABASE_URL") or "sqlite+aiosqlite:///demo.sqlite3"
        if database.startswith(("postgres://", "postgresql://")):
            database = "postgresql+asyncpg://" + database.split("://", 1)[1]
        base = os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
        secret = os.getenv("WEBHOOK_SECRET", "")
        if not token or mode not in {"polling", "webhook"}:
            raise ValueError("Set BOT_TOKEN and BOT_MODE (polling or webhook).")
        if not admin_id and len(setup_code) < 20:
            raise ValueError("Set ADMIN_ID or a SETUP_CODE of at least 20 characters.")
        if mode == "webhook" and (
            not base.startswith("https://") or not re.fullmatch(r"[a-zA-Z0-9_-]{20,256}", secret)
        ):
            raise ValueError("Webhook requires public HTTPS and WEBHOOK_SECRET.")
        return cls(
            token, admin_id, setup_code, mode, database,
            ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Moscow")),
            base.rstrip("/") + "/telegram", secret, int(os.getenv("PORT", "10000")),
        )
