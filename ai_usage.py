"""Persistent global AI request limits."""

import math
import os
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from db_utils import db_connection
from guild_config import DATABASE_PATH


KYIV_TIMEZONE = ZoneInfo("Europe/Kyiv")
DEFAULT_DAILY_CALL_LIMIT = 500
DEFAULT_COOLDOWN_SECONDS = 10


class AICallLimitError(Exception):
    def __init__(
        self,
        kind: Literal["cooldown", "daily_limit"],
        *,
        retry_after: int = 0,
    ) -> None:
        self.kind = kind
        self.retry_after = retry_after
        if kind == "cooldown":
            message = (
                f"Зачекайте {retry_after} с перед наступним запитом до ШІ."
            )
        else:
            message = (
                "Денний ліміт запитів до ШІ вичерпано. "
                "Зачекайте до опівночі за київським часом або зверніться до адміністратора."
            )
        super().__init__(message)


def _configured_daily_limit() -> int:
    try:
        daily_limit = int(os.getenv("LLM_DAILY_CALL_LIMIT", str(DEFAULT_DAILY_CALL_LIMIT)))
    except ValueError as exc:
        raise ValueError("LLM_DAILY_CALL_LIMIT must be an integer.") from exc
    if daily_limit < 1:
        raise ValueError("LLM_DAILY_CALL_LIMIT must be positive.")
    return daily_limit


def _configured_cooldown() -> int:
    try:
        cooldown_seconds = int(
            os.getenv(
                "LLM_SUPPORT_COOLDOWN_SECONDS",
                str(DEFAULT_COOLDOWN_SECONDS),
            )
        )
    except ValueError as exc:
        raise ValueError("LLM_SUPPORT_COOLDOWN_SECONDS must be an integer.") from exc
    if cooldown_seconds < 0:
        raise ValueError("LLM_SUPPORT_COOLDOWN_SECONDS cannot be negative.")
    return cooldown_seconds


def reserve_ai_attempt(
    user_id: int | None = None,
    *,
    check_cooldown: bool = False,
    now: datetime | None = None,
    daily_limit: int | None = None,
    cooldown_seconds: int | None = None,
    database: str | Path = DATABASE_PATH,
) -> None:
    if daily_limit is None:
        daily_limit = _configured_daily_limit()
    if cooldown_seconds is None:
        cooldown_seconds = (
            _configured_cooldown()
            if user_id is not None and check_cooldown
            else 0
        )

    current_time = now or datetime.now(KYIV_TIMEZONE)
    if current_time.tzinfo is None:
        raise ValueError("The AI usage timestamp must be timezone-aware.")
    usage_date = current_time.astimezone(KYIV_TIMEZONE).date().isoformat()
    timestamp = current_time.timestamp()

    with db_connection(database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_daily_usage (
                usage_date TEXT PRIMARY KEY,
                call_count INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_user_cooldowns (
                user_id INTEGER PRIMARY KEY,
                last_call_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            "DELETE FROM ai_daily_usage WHERE usage_date != ?",
            (usage_date,),
        )

        if user_id is not None:
            user_usage = connection.execute(
                "SELECT last_call_at FROM ai_user_cooldowns WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if (
                check_cooldown
                and user_usage
                and timestamp - user_usage[0] < cooldown_seconds
            ):
                retry_after = max(
                    1,
                    math.ceil(cooldown_seconds - (timestamp - user_usage[0])),
                )
                raise AICallLimitError("cooldown", retry_after=retry_after)

        daily_usage = connection.execute(
            "SELECT call_count FROM ai_daily_usage WHERE usage_date = ?",
            (usage_date,),
        ).fetchone()
        if daily_usage and daily_usage[0] >= daily_limit:
            raise AICallLimitError("daily_limit")

        connection.execute(
            """
            INSERT INTO ai_daily_usage (usage_date, call_count)
            VALUES (?, 1)
            ON CONFLICT(usage_date) DO UPDATE SET
                call_count = ai_daily_usage.call_count + 1
            """,
            (usage_date,),
        )
        if user_id is not None and check_cooldown:
            connection.execute(
                """
                INSERT INTO ai_user_cooldowns (user_id, last_call_at)
                VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    last_call_at = excluded.last_call_at
                """,
                (user_id, timestamp),
            )
