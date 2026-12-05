"""Persistent per-guild Discord channel and support configuration."""

from dataclasses import dataclass
from pathlib import Path

from db_utils import db_connection


DATA_DIR = Path(__file__).resolve().parent / "data"
DATABASE_PATH = DATA_DIR / "moderation.sqlite3"


@dataclass(frozen=True)
class GuildConfig:
    guild_id: int
    rules_channel_id: int | None = None
    chat_channel_id: int | None = None
    content_channel_id: int | None = None
    automod_channel_id: int | None = None
    moderator_role_id: int | None = None
    support_ticket_channel_id: int | None = None
    support_category_id: int | None = None
    support_role_id: int | None = None


CONFIG_COLUMNS = {
    "rules_channel_id",
    "chat_channel_id",
    "content_channel_id",
    "automod_channel_id",
    "moderator_role_id",
    "support_ticket_channel_id",
    "support_category_id",
    "support_role_id",
}


def ensure_config_table() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db_connection(DATABASE_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id INTEGER PRIMARY KEY,
                rules_channel_id INTEGER,
                chat_channel_id INTEGER,
                content_channel_id INTEGER,
                automod_channel_id INTEGER,
                moderator_role_id INTEGER,
                support_ticket_channel_id INTEGER,
                support_category_id INTEGER,
                support_role_id INTEGER
            )
            """
        )
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(guild_config)")
        }
        if "moderator_role_id" not in columns:
            connection.execute(
                "ALTER TABLE guild_config ADD COLUMN moderator_role_id INTEGER"
            )


def _config_from_row(row: tuple[int, ...]) -> GuildConfig:
    return GuildConfig(*row)


def load_guild_configs() -> dict[int, GuildConfig]:
    ensure_config_table()
    with db_connection(DATABASE_PATH) as connection:
        rows = connection.execute(
            """
            SELECT guild_id, rules_channel_id, chat_channel_id,
                   content_channel_id, automod_channel_id, moderator_role_id,
                   support_ticket_channel_id, support_category_id,
                   support_role_id
            FROM guild_config
            """
        ).fetchall()
    return {row[0]: _config_from_row(row) for row in rows}


def update_guild_config(guild_id: int, **changes: int) -> GuildConfig:
    invalid_columns = changes.keys() - CONFIG_COLUMNS
    if invalid_columns:
        raise ValueError(f"Unknown guild config fields: {sorted(invalid_columns)}")
    if any(not isinstance(value, int) or value <= 0 for value in changes.values()):
        raise ValueError("Guild config IDs must be positive integers.")
    if not changes:
        raise ValueError("At least one guild config field is required.")

    ensure_config_table()
    assignments = ", ".join(f"{column} = ?" for column in changes)
    values = [*changes.values(), guild_id]
    with db_connection(DATABASE_PATH) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)",
            (guild_id,),
        )
        connection.execute(
            f"UPDATE guild_config SET {assignments} WHERE guild_id = ?",
            values,
        )
        row = connection.execute(
            """
            SELECT guild_id, rules_channel_id, chat_channel_id,
                   content_channel_id, automod_channel_id, moderator_role_id,
                   support_ticket_channel_id, support_category_id,
                   support_role_id
            FROM guild_config
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
    if row is None:
        raise RuntimeError(f"Guild config was not saved for guild {guild_id}.")
    return _config_from_row(row)
