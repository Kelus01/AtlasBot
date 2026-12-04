import asyncio
import json
import logging
import os
import platform
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import disnake
from disnake.ext import commands

from guild_config import (
    GuildConfig,
    ensure_config_table,
    load_guild_configs,
    update_guild_config,
)
from moderation_ai import ModerationAIError, analyze_messages, read_moderation_rules
from moderation_ai.policy import (
    AUTOMOD_TIMEOUT_MINUTES,
    BASE_AUTOMOD_TIMEOUT_MINUTES,
    WARNING_THRESHOLD,
    moderation_actions_for_rules,
    scale_timeout_for_warnings,
)


DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATABASE_PATH = DATA_DIR / "moderation.sqlite3"
MAX_REASON_LENGTH = 500
MAX_TIMEOUT_MINUTES = 28 * 24 * 60
MAX_ANALYSIS_MINUTES = 72 * 60
MAX_SCANNED_MESSAGES = 2000
MAX_SELECTED_MESSAGES = 300
FLOOD_WINDOW_SECONDS = 10
FLOOD_MESSAGE_LIMIT = 5
FLOOD_AUTOMOD_SUPPRESSION_SECONDS = 5 * 60
RULE_ALERT_COOLDOWN_SECONDS = 60
PROFANITY_WINDOW_SECONDS = 60
PROFANITY_LIMIT = 3
LINK_CONTEXT_WAIT_SECONDS = 6
LINK_CONTEXT_MESSAGE_LIMIT = 4
LINK_CONTEXT_SIGNAL_PREFIX = "[Контекст посилання]"
EMAIL_PATTERN = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
PHONE_PATTERN = re.compile(r"(?<!\w)\+\d[\d\s().-]{6,}\d(?!\w)")
MENTION_PATTERN = re.compile(r"<@!?[0-9]{15,22}>")
URL_PATTERN = re.compile(
    r"(?:https?://|www\.)[^\s<>()]+|discord(?:app)?\.com/invite/[^\s<>()]+|"
    r"discord\.gg/[^\s<>()]+",
    re.IGNORECASE,
)
GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")
PROFANITY_PATTERN = re.compile(
    r"(?<!\w)(?:бля(?:дь|ха|ть)?|сука|хуй\w*|пизд\w*|ёб\w*|еб\w*|"
    r"нахуй|fuck\w*|shit\w*|bitch\w*)(?!\w)",
    re.IGNORECASE,
)
IDENTITY_GROUP_PATTERN = re.compile(
    r"\b(?:національн\w*|национальн\w*|росіян\w*|россиян\w*|українц\w*|"
    r"украинц\w*|мігрант\w*|мигрант\w*|жінк\w*|женщин\w*|чоловік\w*|"
    r"мужчин\w*|євр\w*|евре\w*|мусульман\w*|ром\w*|циган\w*|гей\w*|"
    r"лесбіян\w*|трансгендер\w*|інвалід\w*|инвалид\w*)\b",
    re.IGNORECASE,
)
DISCRIMINATION_HOSTILITY_PATTERN = re.compile(
    r"\b(?:ненавид\w*|гнати\w*|вигнати\w*|изгнать\w*|нижч\w*|низш\w*|"
    r"неповноцін\w*|неполноцен\w*|знищ\w*|уничтож\w*|заборонити\w*|"
    r"запретить\w*|туп\w*)\b",
    re.IGNORECASE,
)
IMPERSONATION_PATTERN = re.compile(
    r"\b(?:я|ми)\s+(?:(?:тут|здесь)\s+)?"
    r"(?:адмін(?:істратор)?|модератор|мод|admin|moderator)\b|"
    r"\b(?:я|ми)\s+(?:представляю|представляємо)\s+адміністрац\w*|"
    r"\b(?:i am|i['’]m)\s+(?:an?\s+)?(?:admin|moderator|mod)\b",
    re.IGNORECASE,
)
AUTOMOD_APPROVE_CUSTOM_ID = "atlasbot:automod:approve"
AUTOMOD_TIMEOUT_CUSTOM_ID = "atlasbot:automod:timeout"
AUTOMOD_REJECT_CUSTOM_ID = "atlasbot:automod:reject"
AUTOMOD_BAN_CUSTOM_ID = "atlasbot:automod:ban"
DISCORD_MESSAGE_LIMIT = 2000

logger = logging.getLogger(__name__)


def split_discord_message(content: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    chunks: list[str] = []
    while len(content) > limit:
        newline_index = content.rfind("\n", 0, limit + 1)
        end = newline_index + 1 if newline_index > 0 else limit
        chunks.append(content[:end])
        content = content[end:]
    if content:
        chunks.append(content)
    return chunks


def analysis_period_minutes(hours: int, minutes: int) -> int | None:
    if not 0 <= hours <= 72 or not 0 <= minutes <= 59:
        return None
    total_minutes = hours * 60 + minutes
    if not 1 <= total_minutes <= MAX_ANALYSIS_MINUTES:
        return None

    return total_minutes


def sanitize_moderation_content(content: str) -> str:
    content = EMAIL_PATTERN.sub("[email приховано]", content)
    content = PHONE_PATTERN.sub("[номер телефону приховано]", content)
    return MENTION_PATTERN.sub("[згадка користувача]", content)


def sanitize_automod_content(content: str) -> str:
    content = sanitize_moderation_content(content)
    content = URL_PATTERN.sub("[посилання приховано]", content)
    content = content.replace("@everyone", "@\u200beveryone")
    return content.replace("@here", "@\u200bhere")


def detect_automod_candidates(content: str) -> dict[str, list[str]]:
    candidates: dict[str, list[str]] = {}
    if extract_non_gif_links(content):
        candidates["1.4"] = [
            "У повідомленні виявлено посилання, яке не схоже на GIF."
        ]
    sensitive_types = []
    if EMAIL_PATTERN.search(content):
        sensitive_types.append("email")
    if PHONE_PATTERN.search(content):
        sensitive_types.append("телефон")
    if sensitive_types:
        candidates["1.5"] = [
            "Локальний детектор виявив можливі приватні дані типу "
            + ", ".join(sensitive_types)
            + "; значення замасковано."
        ]
    if (
        IDENTITY_GROUP_PATTERN.search(content)
        and DISCRIMINATION_HOSTILITY_PATTERN.search(content)
    ):
        candidates["1.3"] = [
            "Виявлено згадку про групу людей разом із потенційно ворожим формулюванням."
        ]
    if IMPERSONATION_PATTERN.search(content):
        candidates["1.9"] = [
            "Повідомлення може містити заяву про представництво адміністрації."
        ]
    return candidates


def count_profanity_matches(content: str) -> int:
    return sum(1 for _ in PROFANITY_PATTERN.finditer(content))


def extract_non_gif_links(content: str) -> list[str]:
    links = []
    for match in URL_PATTERN.finditer(content):
        link = match.group(0).rstrip(".,!?;:)>]")
        if _is_gif_link(link):
            continue
        links.append(link)
    return links


def _is_gif_link(link: str) -> bool:
    link = link.rstrip(".,!?;:)>]")
    parsed = urlsplit(link if "://" in link else f"https://{link}")
    hostname = (parsed.hostname or "").lower()
    is_gif_provider = any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in GIF_HOSTS
    )
    return is_gif_provider or parsed.path.lower().endswith(".gif")


async def collect_link_context(message: disnake.Message) -> list[str]:
    await asyncio.sleep(LINK_CONTEXT_WAIT_SECONDS)
    try:
        before_messages = [
            item
            async for item in message.channel.history(
                limit=LINK_CONTEXT_MESSAGE_LIMIT,
                before=message,
            )
        ]
        after_messages = [
            item
            async for item in message.channel.history(
                limit=LINK_CONTEXT_MESSAGE_LIMIT,
                after=message,
                oldest_first=True,
            )
        ]
    except disnake.HTTPException:
        logger.exception(
            "Не вдалося отримати контекст посилання "
            "(guild_id=%s, channel_id=%s, message_id=%s)",
            message.guild.id,
            message.channel.id,
            message.id,
        )
        return [
            f"{LINK_CONTEXT_SIGNAL_PREFIX} Контекст не отримано через помилку Discord API."
        ]

    context_signals = []
    for direction, surrounding_messages in (
        ("до", reversed(before_messages)),
        ("після", after_messages),
    ):
        for surrounding_message in surrounding_messages:
            excerpt = sanitize_automod_content(
                surrounding_message.content.strip()
            )
            if surrounding_message.attachments:
                excerpt = (
                    f"{excerpt}\n[Вкладень: "
                    f"{len(surrounding_message.attachments)}]"
                ).strip()
            if not excerpt:
                excerpt = "[повідомлення без тексту]"
            context_signals.append(
                f"{LINK_CONTEXT_SIGNAL_PREFIX} Контекст розмови {direction} "
                "посилання (не доказ; не приписувати автору посилання): "
                f"{excerpt[:300]}"
            )
    return context_signals


def has_media_content(message: disnake.Message) -> bool:
    if message.attachments or message.stickers:
        return True
    if any(
        _is_gif_link(match.group(0))
        for match in URL_PATTERN.finditer(message.content)
    ):
        return True
    for embed in message.embeds:
        if str(getattr(embed, "type", "")).lower() in {"image", "gifv"}:
            return True
        if any(
            getattr(getattr(embed, attribute, None), "url", None)
            for attribute in ("image", "thumbnail", "video")
        ):
            return True
    return False


def is_support_ticket_channel(channel: disnake.abc.GuildChannel | disnake.Thread) -> bool:
    channel = getattr(channel, "parent", None) or channel
    topic = getattr(channel, "topic", None)
    return isinstance(topic, str) and topic.startswith("atlasbot-ticket:")


def automod_scope_channel_id(channel: disnake.abc.GuildChannel | disnake.Thread) -> int:
    return getattr(channel, "parent_id", None) or channel.id


class AutomodReviewView(disnake.ui.View):
    def __init__(
        self,
        cog: "Admin",
        actions: set[str] | None = None,
        timeout_minutes: int | None = None,
        include_ban: bool = False,
        ban_only: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        allowed_actions = {"warning", "timeout"} if actions is None else actions
        for item in list(self.children):
            if (
                item.custom_id == AUTOMOD_BAN_CUSTOM_ID
                and not include_ban
            ) or (
                ban_only and item.custom_id != AUTOMOD_BAN_CUSTOM_ID
            ):
                self.remove_item(item)
                continue
            if item.custom_id == AUTOMOD_APPROVE_CUSTOM_ID:
                item.disabled = "warning" not in allowed_actions
            elif item.custom_id == AUTOMOD_TIMEOUT_CUSTOM_ID:
                item.disabled = "timeout" not in allowed_actions
                if timeout_minutes is not None:
                    item.label = f"Таймаут {timeout_minutes} хв"
            elif item.custom_id == AUTOMOD_BAN_CUSTOM_ID:
                item.disabled = not include_ban
            elif ban_only:
                self.remove_item(item)

    @disnake.ui.button(
        label="Видати варн",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_APPROVE_CUSTOM_ID,
    )
    async def approve(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="warning")

    @disnake.ui.button(
        label="Таймаут",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_TIMEOUT_CUSTOM_ID,
    )
    async def timeout_action(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="timeout")

    @disnake.ui.button(
        label="Відхилити",
        style=disnake.ButtonStyle.secondary,
        custom_id=AUTOMOD_REJECT_CUSTOM_ID,
    )
    async def reject(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="dismiss")

    @disnake.ui.button(
        label="Заблокувати (3 варни)",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_BAN_CUSTOM_ID,
    )
    async def ban_action(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod_ban(inter)


class Admin(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS warnings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    moderator_id INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    revoked_by INTEGER,
                    revoked_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS automod_incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    message_ids TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewed_by INTEGER,
                    reviewed_at TEXT,
                    warning_id INTEGER,
                    rule_ids TEXT NOT NULL DEFAULT '[]',
                    timeout_minutes INTEGER
                )
                """
            )
            incident_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(automod_incidents)"
                ).fetchall()
            }
            migrate_legacy_rule_ids = "rule_ids" not in incident_columns
            if "rule_ids" not in incident_columns:
                connection.execute(
                    "ALTER TABLE automod_incidents "
                    "ADD COLUMN rule_ids TEXT NOT NULL DEFAULT '[]'"
                )
            if "timeout_minutes" not in incident_columns:
                connection.execute(
                    "ALTER TABLE automod_incidents ADD COLUMN timeout_minutes INTEGER"
                )
            if migrate_legacy_rule_ids:
                legacy_incidents = connection.execute(
                    "SELECT id, reason FROM automod_incidents"
                ).fetchall()
                for incident_id, reason in legacy_incidents:
                    legacy_rule_ids = set(re.findall(r"Правило (1\.\d+)", reason))
                    if not legacy_rule_ids and "Можливий флуд" in reason:
                        legacy_rule_ids.add("1.1")
                    if legacy_rule_ids:
                        connection.execute(
                            "UPDATE automod_incidents SET rule_ids = ? WHERE id = ?",
                            (json.dumps(sorted(legacy_rule_ids)), incident_id),
                        )
        ensure_config_table()
        self.guild_configs: dict[int, GuildConfig] = load_guild_configs()
        self._flood_activity: dict[
            tuple[int, int, int], deque[tuple[float, disnake.Message]]
        ] = {}
        self._automod_suppressed_until: dict[tuple[int, int], float] = {}
        self._profanity_activity: dict[
            tuple[int, int, int], deque[tuple[float, disnake.Message, int]]
        ] = {}
        self._rule_alerted_until: dict[tuple[int, int, int, str], float] = {}
        self._automod_config_warned: set[int] = set()
        self._automod_alert_error_logged = False

    async def cog_load(self) -> None:
        self.bot.add_view(AutomodReviewView(self, include_ban=True))

    @commands.command(name="jsk", help="Show AtlasBot's runtime status")
    async def status_command(self, ctx: commands.Context) -> None:
        if ctx.guild is None or not ctx.author.guild_permissions.administrator:
            await ctx.send(
                "This command is available to server administrators only.",
                delete_after=8,
                allowed_mentions=disnake.AllowedMentions.none(),
            )
            return

        guilds = self.bot.guilds
        member_count = sum(len(guild.members) for guild in guilds)
        shard_count = self.bot.shard_count or 1
        shard_status = (
            f"Enabled ({shard_count} shard(s))"
            if self.bot.shard_count
            else "Disabled (1 shard)"
        )
        extension_names = sorted(self.bot.extensions)
        cog_names = sorted(self.bot.cogs)
        intents = self.bot.intents

        status = (
            f"AtlasBot status\n"
            f"disnake {disnake.__version__} | Python {platform.python_version()} "
            f"on {platform.system()}\n\n"
            f"Loaded modules: {', '.join(extension_names) or 'none'}\n"
            f"Loaded cogs: {', '.join(cog_names) or 'none'}\n"
            f"Process: PID {os.getpid()} | Threads: {threading.active_count()}\n"
            f"Guilds in cache: {len(guilds)}\n"
            f"Members in cache: {member_count}\n"
            f"Sharding: {shard_status}\n"
            f"WebSocket latency: {round(self.bot.latency * 1000)} ms\n"
            f"Enabled intents: Message Content "
            f"{'yes' if intents.message_content else 'no'}, "
            f"Members {'yes' if intents.members else 'no'}, "
            f"Presences {'yes' if intents.presences else 'no'}"
        )
        await ctx.send(
            status[:2000],
            allowed_mentions=disnake.AllowedMentions.none(),
        )

    @staticmethod
    def _reason_error(reason: str) -> str | None:
        if not reason.strip():
            return "Вкажіть причину."
        if len(reason.strip()) > MAX_REASON_LENGTH:
            return f"Причина не може бути довшою за {MAX_REASON_LENGTH} символів."
        return None

    @staticmethod
    def _active_warning_counts(guild_id: int, user_ids: list[int]) -> dict[int, int]:
        placeholders = ",".join("?" for _ in user_ids)
        with sqlite3.connect(DATABASE_PATH) as connection:
            rows = connection.execute(
                f"""
                SELECT user_id, COUNT(*)
                FROM warnings
                WHERE guild_id = ? AND active = 1 AND user_id IN ({placeholders})
                GROUP BY user_id
                """,
                (guild_id, *user_ids),
            ).fetchall()
        return {int(user_id): int(count) for user_id, count in rows}

    @staticmethod
    def _format_analysis_embed(
        result: dict[str, object],
        members: list[disnake.Member],
        warning_counts: dict[int, int],
        participants: dict[str, disnake.Member],
        messages_by_id: dict[int, dict[str, int | str]],
        guild_id: int,
        channel_id: int,
    ) -> disnake.Embed:
        summary = str(result["summary"])
        findings = result["findings"]
        uncertainties = result["uncertainties"]
        if not isinstance(findings, list) or not isinstance(uncertainties, list):
            raise ModerationAIError("AI повернув некоректну структуру звіту.")

        embed = disnake.Embed(
            title="Результат аналізу модерації",
            description=summary[:800],
            colour=disnake.Colour.orange() if findings else disnake.Colour.green(),
        )
        participants_text = "\n".join(
            (
                f"• {member.display_name}: активних варнів — "
                f"{warning_counts.get(member.id, 0)}"
                + (
                    f" • ⚠️ досягнуто поріг {WARNING_THRESHOLD}; "
                    "розгляньте бан"
                    if warning_counts.get(member.id, 0) >= WARNING_THRESHOLD
                    else ""
                )
            )
            for member in members
        )
        embed.add_field(
            name="Учасники та активні варни",
            value=participants_text[:900],
            inline=False,
        )

        recommendation_names = {
            "no_action": "Не рекомендується",
            "warning": "Попередження",
            "timeout": "Таймаут",
            "admin_review": "Потрібна ручна перевірка адміністратора",
        }
        severity_names = {
            "low": "низька",
            "medium": "середня",
            "high": "висока",
            "uncertain": "непевна",
        }
        for finding in findings[:4]:
            if not isinstance(finding, dict):
                continue
            participant = str(finding["participant"])
            member = participants.get(participant)
            member_name = member.display_name if member else participant
            recommendation = recommendation_names.get(
                str(finding["recommendation"]),
                "Потрібна ручна перевірка адміністратора",
            )
            base_timeout_minutes = finding.get("timeout_minutes")
            if (
                finding["recommendation"] == "timeout"
                and isinstance(base_timeout_minutes, int)
                and base_timeout_minutes in BASE_AUTOMOD_TIMEOUT_MINUTES
            ):
                active_warnings = (
                    warning_counts.get(member.id, 0) if member is not None else 0
                )
                timeout_minutes = scale_timeout_for_warnings(
                    base_timeout_minutes,
                    active_warnings,
                )
                recommendation += f" на {timeout_minutes} хв"
            severity = severity_names.get(str(finding["severity"]), "непевна")
            value_parts = [
                str(finding["reasoning"])[:350],
                f"Рекомендація: **{recommendation}**",
            ]
            evidence_parts: list[str] = []
            for evidence_id in finding["evidence_ids"][:2]:
                source = messages_by_id.get(int(evidence_id))
                if source is None:
                    continue
                message_id = int(source["message_id"])
                message_link = (
                    f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
                )
                excerpt = str(source["content"]).replace("@everyone", "@\u200beveryone")
                excerpt = excerpt.replace("@here", "@\u200bhere")[:100]
                evidence_parts.append(
                    f"[доказ #{evidence_id}](<{message_link}>): {excerpt}"
                )
            if evidence_parts:
                value_parts.append("Докази:\n" + "\n".join(evidence_parts))
            embed.add_field(
                name=f"{member_name} • правило {finding['rule_id']} • серйозність: {severity}"[:256],
                value="\n".join(value_parts)[:700],
                inline=False,
            )

        if len(findings) > 4:
            embed.add_field(
                name="Інші висновки",
                value=f"У звіті є ще {len(findings) - 4} пункт(и); перевірте їх окремо.",
                inline=False,
            )
        if uncertainties:
            uncertainty_text = "\n".join(
                f"• {str(item)[:120]}" for item in uncertainties[:3]
            )
            embed.add_field(
                name="Що варто перевірити вручну",
                value=uncertainty_text[:500],
                inline=False,
            )
        embed.set_footer(
            text=(
                f"Лише рекомендація — рішення за адміністратором • "
                f"{result['model']} • {float(result['elapsed']):.2f} c"
            )
        )
        return embed

    def _configured_automod_channel_id(self, guild_id: int) -> int | None:
        config = self.guild_configs.get(guild_id)
        return config.automod_channel_id if config else None

    def _automod_role_mention(
        self,
        guild: disnake.Guild,
    ) -> tuple[str | None, disnake.AllowedMentions]:
        config = self.guild_configs.get(guild.id)
        role = (
            guild.get_role(config.moderator_role_id)
            if config and config.moderator_role_id
            else None
        )
        if role is None:
            return None, disnake.AllowedMentions.none()
        return role.mention, disnake.AllowedMentions(roles=[role])

    async def _send_flood_alert(
        self,
        message: disnake.Message,
        triggered_messages: list[disnake.Message],
    ) -> None:
        guild = message.guild
        alert_channel_id = (
            self._configured_automod_channel_id(guild.id) if guild else None
        )
        if guild is None or alert_channel_id is None:
            return

        reason = (
            f"Правило 1.1: можливий флуд — {FLOOD_MESSAGE_LIMIT} повідомлень "
            f"за {FLOOD_WINDOW_SECONDS} секунд."
        )
        warning_counts = await asyncio.to_thread(
            self._active_warning_counts,
            guild.id,
            [message.author.id],
        )
        active_warnings = warning_counts.get(message.author.id, 0)
        timeout_minutes = scale_timeout_for_warnings(15, active_warnings)
        message_ids = [item.id for item in triggered_messages]
        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                INSERT INTO automod_incidents
                    (
                        guild_id, channel_id, user_id, message_ids, reason,
                        detected_at, rule_ids, timeout_minutes
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild.id,
                    message.channel.id,
                    message.author.id,
                    json.dumps(message_ids),
                    reason,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    json.dumps(["1.1"]),
                    timeout_minutes,
                ),
            )
            incident_id = cursor.lastrowid

        try:
            alert_channel = self.bot.get_channel(alert_channel_id)
            if alert_channel is None:
                alert_channel = await self.bot.fetch_channel(alert_channel_id)
            if (
                not isinstance(alert_channel, disnake.TextChannel)
                or alert_channel.guild.id != guild.id
            ):
                raise ValueError("Configured AutoMod channel must be in this guild")
        except (disnake.HTTPException, ValueError):
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (incident_id,),
                )
            if not self._automod_alert_error_logged:
                logger.exception(
                    "Не вдалося отримати канал автомоду (channel_id=%s)",
                    alert_channel_id,
                )
                self._automod_alert_error_logged = True
            return

        evidence = []
        for item in triggered_messages:
            content = sanitize_moderation_content(item.content.strip())
            content = content.replace("@everyone", "@\u200beveryone")
            content = content.replace("@here", "@\u200bhere")
            if item.attachments:
                content = f"{content} [вкладень: {len(item.attachments)}]".strip()
            if not content:
                content = "[повідомлення без тексту]"
            evidence.append(
                f"[{item.created_at.strftime('%H:%M:%S')}] "
                f"[відкрити](<{item.jump_url}>) {content[:140]}"
            )

        embed = disnake.Embed(
            title="Автомод: можливий флуд",
            description=(
                f"Виявлено {FLOOD_MESSAGE_LIMIT} повідомлень від "
                f"{message.author.mention} за {FLOOD_WINDOW_SECONDS} секунд "
                f"у {message.channel.mention}."
            ),
            colour=disnake.Colour.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Повідомлення-тригер",
            value="\n".join(evidence)[:1000],
            inline=False,
        )
        embed.add_field(
            name="Варни у користувача",
            value=str(warning_counts.get(message.author.id, 0)),
            inline=True,
        )
        embed.add_field(
            name="Статус",
            value="Очікується рішення адміністратора",
            inline=False,
        )
        embed.set_footer(text=f"Automod incident #{incident_id}")

        role_mention, allowed_mentions = self._automod_role_mention(guild)
        try:
            await alert_channel.send(
                content=role_mention,
                embed=embed,
                view=AutomodReviewView(
                    self,
                    actions={"timeout"},
                    timeout_minutes=timeout_minutes,
                    include_ban=(
                        warning_counts.get(message.author.id, 0)
                        >= WARNING_THRESHOLD
                    ),
                ),
                allowed_mentions=allowed_mentions,
            )
            self._automod_alert_error_logged = False
        except disnake.HTTPException:
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (incident_id,),
                )
            if not self._automod_alert_error_logged:
                logger.exception(
                    "Не вдалося надіслати інцидент автомоду #%s у канал %s",
                    incident_id,
                    alert_channel_id,
                )
                self._automod_alert_error_logged = True

    async def _send_rule_alert(
        self,
        message: disnake.Message,
        triggered_messages: list[disnake.Message],
        candidate_signals: dict[str, list[str]],
    ) -> None:
        guild = message.guild
        alert_channel_id = (
            self._configured_automod_channel_id(guild.id) if guild else None
        )
        if guild is None or alert_channel_id is None:
            return
        member = guild.get_member(message.author.id)
        if member is None:
            try:
                member = await guild.fetch_member(message.author.id)
            except disnake.NotFound:
                logger.warning(
                    "Учасника вже немає на сервері для автомод-звіту (user_id=%s)",
                    message.author.id,
                )
                return
            except disnake.HTTPException:
                logger.exception(
                    "Не вдалося отримати учасника для автомод-звіту (user_id=%s)",
                    message.author.id,
                )
                return

        evidence_messages: list[dict[str, int | str]] = []
        messages_by_id: dict[int, dict[str, int | str]] = {}
        for evidence_id, source_message in enumerate(triggered_messages, start=1):
            excerpt = sanitize_automod_content(source_message.content.strip())
            if source_message.attachments:
                excerpt = (
                    f"{excerpt}\n[Вкладень: {len(source_message.attachments)}]"
                ).strip()
            if not excerpt:
                excerpt = "[повідомлення без тексту]"
            evidence: dict[str, int | str] = {
                "evidence_id": evidence_id,
                "participant": "P1",
                "timestamp": source_message.created_at.isoformat(),
                "content": excerpt[:1200],
            }
            evidence_messages.append(evidence)
            messages_by_id[evidence_id] = {
                **evidence,
                "message_id": source_message.id,
            }

        rule_ids = set(candidate_signals)
        actionable_rule_ids: set[str] = set()
        timeout_minutes: int | None = None
        detector_signals = [
            signal
            for signals in candidate_signals.values()
            for signal in signals
        ]
        warning_counts = await asyncio.to_thread(
            self._active_warning_counts,
            guild.id,
            [member.id],
        )
        try:
            result = await analyze_messages(
                message.channel.name,
                1,
                [{"participant": "P1"}],
                evidence_messages,
                {"P1": warning_counts.get(member.id, 0)},
                candidate_rule_ids=rule_ids,
                detector_signals=detector_signals,
            )
            findings = result["findings"]
            uncertainties = result["uncertainties"]
            has_link_context = any(
                signal.startswith(LINK_CONTEXT_SIGNAL_PREFIX)
                for signal in detector_signals
            )
            link_context_status = str(
                result.get(
                    "link_context",
                    "unclear" if has_link_context else "not_applicable",
                )
            )
            if (
                has_link_context
                and rule_ids == {"1.4"}
                and link_context_status == "requested"
            ):
                return
            if (
                has_link_context
                and rule_ids == {"1.4"}
                and link_context_status in {"advertising", "unclear"}
                and not findings
                and not uncertainties
            ):
                uncertainties = [
                    "Контекст навколо посилання потребує ручної перевірки."
                ]
                result = {**result, "uncertainties": uncertainties}
            if not findings and not uncertainties:
                return
            actionable_findings = [
                finding
                for finding in findings
                if finding["recommendation"] in {"warning", "timeout"}
            ]
            actionable_rule_ids = {
                str(finding["rule_id"]) for finding in actionable_findings
            }
            active_warnings = warning_counts.get(member.id, 0)
            timeout_recommendations = []
            for finding in actionable_findings:
                base_minutes = finding.get("timeout_minutes")
                if (
                    finding["recommendation"] == "timeout"
                    and isinstance(base_minutes, int)
                    and base_minutes in BASE_AUTOMOD_TIMEOUT_MINUTES
                ):
                    timeout_recommendations.append(
                        scale_timeout_for_warnings(base_minutes, active_warnings)
                    )
            if timeout_recommendations:
                timeout_minutes = max(timeout_recommendations)
            visible_detector_signals = [
                signal
                for signal in detector_signals
                if not signal.startswith(LINK_CONTEXT_SIGNAL_PREFIX)
            ]
            report_result = result
            if has_link_context:
                link_findings = [
                    finding
                    for finding in findings
                    if finding["rule_id"] == "1.4"
                ]
                has_advertising_finding = any(
                    finding["recommendation"] in {"warning", "timeout"}
                    for finding in link_findings
                )
                link_status = (
                    "Я переглянув контекст розмови; це схоже на рекламу."
                    if has_advertising_finding
                    or link_context_status == "advertising"
                    else "Посилання надіслане на прохання; рекламу не підтверджено."
                    if link_context_status == "requested"
                    else "Я переглянув контекст розмови; оцінка посилання потребує ручної перевірки."
                    if link_findings
                    or uncertainties
                    or link_context_status == "unclear"
                    else "Я переглянув контекст розмови; рекламу не підтверджено."
                )
                display_findings = []
                for finding in findings:
                    display_finding = dict(finding)
                    if finding["rule_id"] == "1.4":
                        display_finding["reasoning"] = link_status
                    display_findings.append(display_finding)
                report_result = {
                    **result,
                    "summary": link_status,
                    "findings": display_findings,
                    "uncertainties": (
                        ["Потрібна ручна перевірка контексту посилання."]
                        if uncertainties
                        else []
                    ),
                }
            report = self._format_analysis_embed(
                report_result,
                [member],
                warning_counts,
                {"P1": member},
                messages_by_id,
                guild.id,
                message.channel.id,
            )
            report.title = "Автомод: звіт для перевірки"
            report.colour = disnake.Colour.orange()
            report.add_field(
                name="Сигнали локальних детекторів",
                value="\n".join(visible_detector_signals)[:900]
                or "Сигналів немає.",
                inline=False,
            )
            details = [
                f"Правило {finding['rule_id']}: {finding['reasoning']}"
                for finding in report_result["findings"]
            ]
            incident_reason = (
                "; ".join(details)
                if details
                else f"Автомод: потрібна ручна перевірка правил {', '.join(sorted(rule_ids))}."
            )
        except ModerationAIError as error:
            logger.warning(
                "AI-звіт автомоду недоступний (guild_id=%s, channel_id=%s, "
                "user_id=%s): %s",
                guild.id,
                message.channel.id,
                member.id,
                error,
            )
            report = disnake.Embed(
                title="Автомод: потрібна ручна перевірка",
                description=(
                    "AI-звіт не вдалося сформувати. Сигнали детектора не є "
                    "підтвердженням порушення."
                ),
                colour=disnake.Colour.orange(),
                timestamp=datetime.now(timezone.utc),
            )
            report.add_field(
                name="Правила-кандидати",
                value=", ".join(sorted(rule_ids)),
                inline=True,
            )
            report.add_field(
                name="Сигнали локальних детекторів",
                value="\n".join(
                    signal
                    for signal in detector_signals
                    if not signal.startswith(LINK_CONTEXT_SIGNAL_PREFIX)
                )[:900]
                or "Сигналів немає.",
                inline=False,
            )
            report.add_field(
                name="Помилка AI-звіту",
                value=str(error)[:500],
                inline=False,
            )
            evidence_lines = []
            for source_message in triggered_messages[:5]:
                excerpt = sanitize_automod_content(source_message.content.strip())
                evidence_lines.append(
                    f"[відкрити](<{source_message.jump_url}>) "
                    f"{excerpt[:150] or '[повідомлення без тексту]'}"
                )
            report.add_field(
                name="Докази для перегляду",
                value="\n".join(evidence_lines)[:1000],
                inline=False,
            )
            incident_reason = (
                f"Автомод: сигнали правил {', '.join(sorted(rule_ids))}; "
                "AI-звіт недоступний, потрібна ручна перевірка."
            )

        message_ids = [item.id for item in triggered_messages]
        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                INSERT INTO automod_incidents
                    (
                        guild_id, channel_id, user_id, message_ids, reason,
                        detected_at, rule_ids, timeout_minutes
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild.id,
                    message.channel.id,
                    member.id,
                    json.dumps(message_ids),
                    incident_reason[:MAX_REASON_LENGTH],
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    json.dumps(sorted(actionable_rule_ids)),
                    timeout_minutes,
                ),
            )
            incident_id = cursor.lastrowid

        try:
            alert_channel = self.bot.get_channel(alert_channel_id)
            if alert_channel is None:
                alert_channel = await self.bot.fetch_channel(alert_channel_id)
            if (
                not isinstance(alert_channel, disnake.TextChannel)
                or alert_channel.guild.id != guild.id
            ):
                raise ValueError("Configured AutoMod channel must be in this guild")
        except (disnake.HTTPException, ValueError):
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (incident_id,),
                )
            logger.exception(
                "Не вдалося отримати канал автомоду (channel_id=%s)",
                alert_channel_id,
            )
            return

        report.set_footer(text=f"{report.footer.text or ''} • Automod incident #{incident_id}")
        role_mention, allowed_mentions = self._automod_role_mention(guild)
        try:
            await alert_channel.send(
                content=role_mention,
                embed=report,
                view=AutomodReviewView(
                    self,
                    actions=moderation_actions_for_rules(actionable_rule_ids),
                    timeout_minutes=timeout_minutes,
                    include_ban=warning_counts.get(member.id, 0) >= WARNING_THRESHOLD,
                ),
                allowed_mentions=allowed_mentions,
            )
        except disnake.HTTPException:
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (incident_id,),
                )
            logger.exception(
                "Не вдалося надіслати автомод-звіт #%s у канал %s",
                incident_id,
                alert_channel_id,
            )
            return

        logger.info(
            "Створено автомод-звіт #%s (guild_id=%s, user_id=%s, rules=%s)",
            incident_id,
            guild.id,
            member.id,
            ",".join(sorted(rule_ids)),
        )

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if is_support_ticket_channel(message.channel):
            return
        config = self.guild_configs.get(message.guild.id)
        if (
            config is None
            or config.chat_channel_id is None
            or config.content_channel_id is None
            or config.automod_channel_id is None
        ):
            if message.guild.id not in self._automod_config_warned:
                logger.warning(
                    "Автомод не налаштований для сервера %s: виконайте /set-channels",
                    message.guild.id,
                )
                self._automod_config_warned.add(message.guild.id)
            return
        if automod_scope_channel_id(message.channel) not in {
            config.chat_channel_id,
            config.content_channel_id,
        }:
            return
        if message.author.guild_permissions.moderate_members:
            return

        key = (message.guild.id, message.channel.id, message.author.id)
        now = time.monotonic()
        suppression_key = (message.guild.id, message.author.id)
        if self._automod_suppressed_until.get(suppression_key, 0) > now:
            return

        activity = self._flood_activity.setdefault(key, deque())
        while activity and now - activity[0][0] > FLOOD_WINDOW_SECONDS:
            activity.popleft()
        activity.append((now, message))
        if len(activity) >= FLOOD_MESSAGE_LIMIT:
            self._automod_suppressed_until[suppression_key] = (
                now + FLOOD_AUTOMOD_SUPPRESSION_SECONDS
            )
            triggered_messages = [item for _, item in activity][-FLOOD_MESSAGE_LIMIT:]
            await self._send_flood_alert(message, triggered_messages)
            return

        candidates = detect_automod_candidates(message.content)
        if (
            automod_scope_channel_id(message.channel) == config.content_channel_id
            and not getattr(message.channel, "parent_id", None)
            and not has_media_content(message)
        ):
            candidates["1.7"] = [
                "Текстовий допис у каналі контенту не містить вкладення "
                "або вбудованого медіа."
            ]
        profanity_activity = self._profanity_activity.setdefault(key, deque())
        while (
            profanity_activity
            and now - profanity_activity[0][0] > PROFANITY_WINDOW_SECONDS
        ):
            profanity_activity.popleft()
        profanity_count = count_profanity_matches(message.content)
        if profanity_count:
            profanity_activity.append((now, message, profanity_count))
        total_profanity = sum(count for _, _, count in profanity_activity)
        if total_profanity >= PROFANITY_LIMIT:
            candidates["1.6"] = [
                f"Локально виявлено {total_profanity} нецензурних фрагментів "
                f"за {PROFANITY_WINDOW_SECONDS} секунд."
            ]

        active_candidates: dict[str, list[str]] = {}
        for rule_id, signals in candidates.items():
            alert_key = (*key, rule_id)
            if self._rule_alerted_until.get(alert_key, 0) <= now:
                active_candidates[rule_id] = signals
                self._rule_alerted_until[alert_key] = (
                    now + RULE_ALERT_COOLDOWN_SECONDS
                )
        if active_candidates:
            if "1.4" in active_candidates:
                link_context = await collect_link_context(message)
                if not link_context:
                    link_context = [
                        f"{LINK_CONTEXT_SIGNAL_PREFIX} Суміжних повідомлень не знайдено."
                    ]
                active_candidates["1.4"].extend(link_context)
            evidence_messages = [message]
            if "1.6" in active_candidates:
                evidence_messages = [
                    source
                    for _, source, _ in profanity_activity
                ][-5:]
            await self._send_rule_alert(
                message,
                evidence_messages,
                active_candidates,
            )

    async def review_automod(
        self,
        inter: disnake.MessageInteraction,
        action: str,
    ) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Цю дію можна виконувати лише на сервері.",
                ephemeral=True,
            )
            return
        if action not in {"warning", "timeout", "dismiss"}:
            await inter.response.send_message(
                "Невідома дія автомоду.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.moderate_members:
            await inter.response.send_message(
                "Для розгляду автомоду потрібен дозвіл Moderate Members.",
                ephemeral=True,
            )
            return
        if not inter.message.embeds:
            await inter.response.send_message(
                "Не вдалося прочитати картку інциденту.",
                ephemeral=True,
            )
            return
        footer = inter.message.embeds[0].footer.text or ""
        incident_match = re.search(
            r"(?:Automod incident|Ban review) #(\d+)",
            footer,
        )
        if incident_match is None:
            await inter.response.send_message(
                "Не вдалося визначити номер інциденту.",
                ephemeral=True,
            )
            return

        incident_id = int(incident_match.group(1))
        await inter.response.defer(ephemeral=True)
        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.row_factory = sqlite3.Row
            incident = connection.execute(
                """
                SELECT guild_id, user_id, reason, status, rule_ids, timeout_minutes
                FROM automod_incidents
                WHERE id = ? AND guild_id = ?
                """,
                (incident_id, guild.id),
            ).fetchone()

        if incident is None or incident["status"] != "pending":
            await inter.edit_original_response(
                content="Цей інцидент уже розглянуто або не знайдений."
            )
            return

        try:
            rule_ids = set(json.loads(incident["rule_ids"]))
        except (json.JSONDecodeError, TypeError):
            logger.exception(
                "Некоректний список правил автомоду (incident_id=%s)",
                incident_id,
            )
            await inter.edit_original_response(
                content="Не вдалося перевірити правила цього інциденту."
            )
            return
        if action != "dismiss" and action not in moderation_actions_for_rules(rule_ids):
            await inter.edit_original_response(
                content="Цей вид покарання не відповідає підтвердженим правилам."
            )
            return

        target = guild.get_member(int(incident["user_id"])) if action != "dismiss" else None
        if action != "dismiss" and target is None:
            try:
                target = await guild.fetch_member(int(incident["user_id"]))
            except disnake.NotFound:
                await inter.edit_original_response(
                    content="Користувача вже немає на сервері; покарання не застосовано."
                )
                return
            except disnake.HTTPException:
                logger.exception(
                    "Не вдалося отримати учасника для інциденту #%s",
                    incident_id,
                )
                await inter.edit_original_response(
                    content="Не вдалося перевірити учасника. Спробуйте пізніше."
                )
                return

        timeout_minutes = incident["timeout_minutes"]
        if action == "timeout":
            if (
                not isinstance(timeout_minutes, int)
                or timeout_minutes not in AUTOMOD_TIMEOUT_MINUTES
            ):
                await inter.edit_original_response(
                    content="Для цього інциденту не задано коректну тривалість таймауту."
                )
                return

        if action != "dismiss" and target is not None:
            target_error = self._target_error(
                inter,
                target,
                "moderate_members",
            )
            if target_error:
                await inter.edit_original_response(content=target_error)
                return

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if action == "timeout" and target is not None:
            with sqlite3.connect(DATABASE_PATH) as connection:
                cursor = connection.execute(
                    """
                    UPDATE automod_incidents
                    SET status = 'processing', reviewed_by = ?, reviewed_at = ?
                    WHERE id = ? AND guild_id = ? AND status = 'pending'
                    """,
                    (inter.author.id, now, incident_id, guild.id),
                )
            if cursor.rowcount == 0:
                await inter.edit_original_response(
                    content="Інцидент уже оброблений іншим модератором."
                )
                return
            try:
                await target.timeout(
                    duration=timedelta(minutes=timeout_minutes),
                    reason=f"Автомод: {incident['reason']} Інцидент #{incident_id}.",
                )
            except disnake.Forbidden:
                with sqlite3.connect(DATABASE_PATH) as connection:
                    connection.execute(
                        "UPDATE automod_incidents SET status = 'pending' WHERE id = ?",
                        (incident_id,),
                    )
                logger.exception(
                    "Discord заборонив таймаут для інциденту #%s",
                    incident_id,
                )
                await inter.edit_original_response(
                    content="Discord відмовив у таймауті. Перевірте права бота та ієрархію ролей."
                )
                return
            except disnake.HTTPException:
                with sqlite3.connect(DATABASE_PATH) as connection:
                    connection.execute(
                        "UPDATE automod_incidents SET status = 'pending' WHERE id = ?",
                        (incident_id,),
                    )
                logger.exception(
                    "Discord API помилка таймауту для інциденту #%s",
                    incident_id,
                )
                await inter.edit_original_response(
                    content="Не вдалося застосувати таймаут через помилку Discord API."
                )
                return
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    """
                    UPDATE automod_incidents
                    SET status = 'timed_out', reviewed_by = ?, reviewed_at = ?
                    WHERE id = ? AND status = 'processing'
                    """,
                    (inter.author.id, now, incident_id),
                )
            result_text = (
                f"Таймаут на **{timeout_minutes} хв** застосовано "
                f"за інцидентом **#{incident_id}**."
            )
            final_status = "таймаут застосовано"
        elif action == "warning" and target is not None:
            with sqlite3.connect(DATABASE_PATH) as connection:
                cursor = connection.execute(
                    """
                    UPDATE automod_incidents
                    SET status = 'approved', reviewed_by = ?, reviewed_at = ?
                    WHERE id = ? AND guild_id = ? AND status = 'pending'
                    """,
                    (inter.author.id, now, incident_id, guild.id),
                )
                if cursor.rowcount == 0:
                    await inter.edit_original_response(
                        content="Інцидент уже оброблений іншим модератором."
                    )
                    return

                warning_reason = (
                    f"Автомод: {incident['reason']} Інцидент #{incident_id}."
                )
                warning_cursor = connection.execute(
                    """
                    INSERT INTO warnings
                        (guild_id, user_id, moderator_id, reason, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        guild.id,
                        target.id,
                        inter.author.id,
                        warning_reason[:MAX_REASON_LENGTH],
                        now,
                    ),
                )
                warning_id = warning_cursor.lastrowid
                connection.execute(
                    "UPDATE automod_incidents SET warning_id = ? WHERE id = ?",
                    (warning_id, incident_id),
                )
                active_count = int(
                    connection.execute(
                        """
                        SELECT COUNT(*) FROM warnings
                        WHERE guild_id = ? AND user_id = ? AND active = 1
                        """,
                        (guild.id, target.id),
                    ).fetchone()[0]
                )
            result_text = (
                f"Варн **#{warning_id}** видано після перевірки інциденту "
                f"**#{incident_id}**. Активних варнів: **{active_count}**."
            )
            if active_count >= WARNING_THRESHOLD:
                result_text += (
                    f"\nДосягнуто поріг у {WARNING_THRESHOLD} активні варни. "
                    "Бот не банить автоматично; пропозиція бану додана в канал автомоду."
                )
            final_status = "варн видано"
        else:
            with sqlite3.connect(DATABASE_PATH) as connection:
                cursor = connection.execute(
                    """
                    UPDATE automod_incidents
                    SET status = 'dismissed', reviewed_by = ?, reviewed_at = ?
                    WHERE id = ? AND guild_id = ? AND status = 'pending'
                    """,
                    (inter.author.id, now, incident_id, guild.id),
                )
            if cursor.rowcount == 0:
                await inter.edit_original_response(
                    content="Інцидент уже оброблений іншим модератором."
                )
                return
            result_text = (
                f"Сигнал автомоду **#{incident_id}** відхилено; покарання не застосовано."
            )
            final_status = "відхилено"

        await inter.edit_original_response(content=result_text)

        updated_embed = inter.message.embeds[0]
        if action == "warning" and active_count >= WARNING_THRESHOLD:
            updated_embed.add_field(
                name="Поріг попереджень досягнуто",
                value=(
                    f"У користувача {target.mention} є {active_count} активні варни. "
                    "Розгляньте бан; він не застосовується автоматично."
                ),
                inline=False,
            )
        updated_embed.set_footer(
            text=(
                f"Automod incident #{incident_id} • "
                f"{final_status} • "
                f"модератор {inter.author}"
            )
        )
        try:
            await inter.message.edit(
                embed=updated_embed,
                view=(
                    AutomodReviewView(self, include_ban=True, ban_only=True)
                    if action == "warning" and active_count >= WARNING_THRESHOLD
                    else None
                ),
                allowed_mentions=disnake.AllowedMentions.none(),
            )
        except disnake.HTTPException:
            logger.exception(
                "Не вдалося оновити картку інциденту #%s після розгляду",
                incident_id,
            )
        logger.info(
            "Інцидент автомоду #%s %s (moderator_id=%s, warning_id=%s)",
            incident_id,
            final_status,
            inter.author.id,
            warning_id if action == "warning" else None,
        )

    async def review_automod_ban(
        self,
        inter: disnake.MessageInteraction,
    ) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Цю дію можна виконувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.ban_members:
            await inter.response.send_message(
                "Для бану потрібен дозвіл Ban Members.",
                ephemeral=True,
            )
            return
        if not inter.message.embeds:
            await inter.response.send_message(
                "Не вдалося прочитати картку інциденту.",
                ephemeral=True,
            )
            return
        footer = inter.message.embeds[0].footer.text or ""
        incident_match = re.search(
            r"(?:Automod incident|Ban review) #(\d+)",
            footer,
        )
        if incident_match is None:
            await inter.response.send_message(
                "Не вдалося визначити номер інциденту.",
                ephemeral=True,
            )
            return

        incident_id = int(incident_match.group(1))
        await inter.response.defer(ephemeral=True)
        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.row_factory = sqlite3.Row
            incident = connection.execute(
                """
                SELECT user_id, reason, status FROM automod_incidents
                WHERE id = ? AND guild_id = ?
                """,
                (incident_id, guild.id),
            ).fetchone()
            if incident is None or incident["status"] not in {"pending", "approved"}:
                await inter.edit_original_response(
                    content="Бан уже розглянуто або автомод-звіт не знайдений."
                )
                return
            active_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM warnings
                    WHERE guild_id = ? AND user_id = ? AND active = 1
                    """,
                    (guild.id, int(incident["user_id"])),
                ).fetchone()[0]
            )
        if active_count < WARNING_THRESHOLD:
            await inter.edit_original_response(
                content=(
                    f"Зараз у користувача {active_count} активних варнів; "
                    "поріг для пропозиції бану більше не виконано."
                )
            )
            return

        target = guild.get_member(int(incident["user_id"]))
        if target is None:
            try:
                target = await guild.fetch_member(int(incident["user_id"]))
            except disnake.NotFound:
                await inter.edit_original_response(
                    content="Користувача вже немає на сервері."
                )
                return
            except disnake.HTTPException:
                logger.exception(
                    "Не вдалося отримати учасника для бану (incident_id=%s)",
                    incident_id,
                )
                await inter.edit_original_response(
                    content="Не вдалося перевірити учасника. Спробуйте пізніше."
                )
                return

        target_error = self._target_error(inter, target, "ban_members")
        if target_error:
            await inter.edit_original_response(content=target_error)
            return

        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                UPDATE automod_incidents SET status = 'ban_processing'
                WHERE id = ? AND guild_id = ? AND status IN ('pending', 'approved')
                """,
                (incident_id, guild.id),
            )
        if cursor.rowcount == 0:
            await inter.edit_original_response(
                content="Цей бан уже обробляється або інцидент змінено."
            )
            return

        ban_reason = (
            f"Досягнуто {WARNING_THRESHOLD} активних попереджень. "
            f"Підстава: {incident['reason']}"
        )
        try:
            await target.ban(reason=ban_reason[:MAX_REASON_LENGTH], clean_history_duration=0)
        except disnake.Forbidden:
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'approved' WHERE id = ?",
                    (incident_id,),
                )
            logger.exception("Discord заборонив бан за інцидентом #%s", incident_id)
            await inter.edit_original_response(
                content="Discord відмовив у бані. Перевірте права бота та ієрархію ролей."
            )
            return
        except disnake.HTTPException:
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'approved' WHERE id = ?",
                    (incident_id,),
                )
            logger.exception("Discord API помилка бану за інцидентом #%s", incident_id)
            await inter.edit_original_response(
                content="Не вдалося виконати бан через помилку Discord API."
            )
            return

        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.execute(
                "UPDATE automod_incidents SET status = 'banned' WHERE id = ?",
                (incident_id,),
            )
        await inter.edit_original_response(
            f"{target.mention} забанено за рішенням модератора після "
            f"{active_count} активних варнів."
        )
        updated_embed = inter.message.embeds[0]
        updated_embed.set_footer(
            text=f"Automod incident #{incident_id} • бан застосовано • модератор {inter.author}"
        )
        try:
            await inter.message.edit(
                embed=updated_embed,
                view=None,
                allowed_mentions=disnake.AllowedMentions.none(),
            )
        except disnake.HTTPException:
            logger.exception(
                "Не вдалося оновити картку інциденту #%s після бану",
                incident_id,
            )

    @staticmethod
    def _target_error(
        inter: disnake.ApplicationCommandInteraction | disnake.MessageInteraction,
        target: disnake.Member,
        permission: str,
    ) -> str | None:
        guild = inter.guild
        if guild is None:
            return "Команду можна використовувати лише на сервері."
        if not getattr(inter.author.guild_permissions, permission):
            return "У вас немає потрібного дозволу для цієї дії."
        if target.id == guild.owner_id:
            return "Не можна застосувати цю дію до власника сервера."
        if target.id == inter.author.id:
            return "Не можна застосувати цю дію до себе."
        if (
            inter.author.id != guild.owner_id
            and not inter.author.guild_permissions.administrator
            and target.top_role >= inter.author.top_role
        ):
            return "Не можна модерувати учасника з рівною або вищою роллю."

        bot_member = guild.me
        if bot_member is None:
            return "Не вдалося перевірити ролі бота на сервері."
        if target.top_role >= bot_member.top_role:
            return "Перемістіть роль бота вище за роль цього учасника."
        return None

    @staticmethod
    async def _run_action(
        inter: disnake.ApplicationCommandInteraction,
        action: Callable[[], Awaitable[object]],
        success_message: str,
        action_name: str,
    ) -> None:
        await inter.response.defer(ephemeral=True)
        try:
            await action()
        except disnake.Forbidden:
            logger.exception(
                "Discord заборонив дію модерації %s (moderator_id=%s)",
                action_name,
                inter.author.id,
            )
            await inter.edit_original_response(
                "Discord відмовив у виконанні. Перевірте права бота та ієрархію ролей."
            )
        except disnake.HTTPException:
            logger.exception(
                "Discord API помилка під час %s (moderator_id=%s)",
                action_name,
                inter.author.id,
            )
            await inter.edit_original_response(
                "Не вдалося виконати дію через помилку Discord API."
            )
        else:
            logger.info(
                "Виконано модераторську дію %s (moderator_id=%s)",
                action_name,
                inter.author.id,
            )
            await inter.edit_original_response(success_message)

    async def _send_warning_threshold_alert(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        warning_id: int,
        active_count: int,
    ) -> None:
        guild = inter.guild
        alert_channel_id = (
            self._configured_automod_channel_id(guild.id) if guild else None
        )
        if guild is None or alert_channel_id is None:
            logger.error(
                "Не вдалося надіслати повідомлення про поріг варнів: "
                "не налаштовано канал автомоду для сервера"
            )
            return

        reason = (
            f"Ручне попередження #{warning_id}; досягнуто "
            f"{active_count} активних попереджень."
        )
        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                INSERT INTO automod_incidents
                    (
                        guild_id, channel_id, user_id, message_ids, reason,
                        detected_at, status, warning_id, rule_ids
                    )
                VALUES (?, ?, ?, '[]', ?, ?, 'approved', ?, '[]')
                """,
                (
                    guild.id,
                    alert_channel_id,
                    member.id,
                    reason,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    warning_id,
                ),
            )
            review_id = cursor.lastrowid

        try:
            alert_channel = self.bot.get_channel(alert_channel_id)
            if alert_channel is None:
                alert_channel = await self.bot.fetch_channel(alert_channel_id)
            if (
                not isinstance(alert_channel, disnake.TextChannel)
                or alert_channel.guild.id != guild.id
            ):
                raise ValueError("Configured AutoMod channel must be in this guild")
        except (disnake.HTTPException, ValueError):
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (review_id,),
                )
            logger.exception(
                "Не вдалося отримати канал для повідомлення про 3 варни "
                "(channel_id=%s, review_id=%s)",
                alert_channel_id,
                review_id,
            )
            return

        embed = disnake.Embed(
            title="Досягнуто поріг попереджень",
            description=(
                f"{member.mention} має **{active_count} активні варни**. "
                "Адміністратор може розглянути бан; бот не застосовує його автоматично."
            ),
            colour=disnake.Colour.red(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Останнє попередження",
            value=f"Видане вручну як **#{warning_id}**.",
            inline=False,
        )
        embed.set_footer(text=f"Ban review #{review_id}")
        role_mention, allowed_mentions = self._automod_role_mention(guild)
        try:
            await alert_channel.send(
                content=role_mention,
                embed=embed,
                view=AutomodReviewView(self, include_ban=True, ban_only=True),
                allowed_mentions=allowed_mentions,
            )
        except disnake.HTTPException:
            with sqlite3.connect(DATABASE_PATH) as connection:
                connection.execute(
                    "UPDATE automod_incidents SET status = 'alert_failed' WHERE id = ?",
                    (review_id,),
                )
            logger.exception(
                "Не вдалося надіслати повідомлення про 3 варни "
                "(review_id=%s, channel_id=%s)",
                review_id,
                alert_channel_id,
            )

    @commands.slash_command(
        name="set-channels",
        description="Налаштувати канали сервера для модерації",
        default_member_permissions=disnake.Permissions(manage_guild=True),
    )
    async def set_channels(
        self,
        inter: disnake.ApplicationCommandInteraction,
        rules: disnake.TextChannel,
        chat: disnake.TextChannel,
        content: disnake.TextChannel,
        automod: disnake.TextChannel,
        moderator_role: disnake.Role | None = None,
    ) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.manage_guild:
            await inter.response.send_message(
                "Для налаштування каналів потрібен дозвіл Manage Server.",
                ephemeral=True,
            )
            return
        if any(
            channel.guild.id != guild.id
            for channel in (rules, chat, content, automod)
        ):
            await inter.response.send_message(
                "Усі канали мають належати цьому серверу.",
                ephemeral=True,
            )
            return
        if moderator_role is not None and moderator_role.guild.id != guild.id:
            await inter.response.send_message(
                "Роль модераторів має належати цьому серверу.",
                ephemeral=True,
            )
            return
        if (
            moderator_role is not None
            and moderator_role.id == guild.default_role.id
        ):
            await inter.response.send_message(
                "Для сповіщень виберіть окрему роль модераторів, не @everyone.",
                ephemeral=True,
            )
            return
        if automod.id in {chat.id, content.id}:
            await inter.response.send_message(
                "Канал звітів автомоду має бути окремим від каналів, які він перевіряє.",
                ephemeral=True,
            )
            return

        try:
            changes = {
                "rules_channel_id": rules.id,
                "chat_channel_id": chat.id,
                "content_channel_id": content.id,
                "automod_channel_id": automod.id,
            }
            if moderator_role is not None:
                changes["moderator_role_id"] = moderator_role.id
            config = update_guild_config(guild.id, **changes)
        except sqlite3.Error:
            logger.exception(
                "Не вдалося зберегти налаштування каналів (guild_id=%s)",
                guild.id,
            )
            await inter.response.send_message(
                "Не вдалося зберегти налаштування. Перевірте журнал бота.",
                ephemeral=True,
            )
            return
        self.guild_configs[guild.id] = config
        self._automod_config_warned.discard(guild.id)
        await inter.response.send_message(
            "Канали налаштовано:\n"
            f"• Правила: {rules.mention}\n"
            f"• Спілкування: {chat.mention}\n"
            f"• Контент: {content.mention}\n"
            f"• Звіти автомоду: {automod.mention}"
            + (
                f"\n• Роль сповіщення: {moderator_role.mention}"
                if moderator_role
                else ""
            ),
            ephemeral=True,
        )

    @commands.slash_command(
        name="warn",
        description="Видати учаснику попередження",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def warn(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        reason: str,
    ) -> None:
        error = self._target_error(inter, member, "moderate_members")
        if error is None:
            error = self._reason_error(reason)
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    inter.guild_id,
                    member.id,
                    inter.author.id,
                    reason.strip(),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            warning_id = cursor.lastrowid
            active_count = connection.execute(
                """
                SELECT COUNT(*) FROM warnings
                WHERE guild_id = ? AND user_id = ? AND active = 1
                """,
                (inter.guild_id, member.id),
            ).fetchone()[0]

        await inter.response.send_message(
            f"⚠️ {member.mention} отримав попередження **#{warning_id}**.\n"
            f"Причина: {reason.strip()}\n"
            f"Активних попереджень: **{active_count}**."
            + (
                f"\nДосягнуто поріг у {WARNING_THRESHOLD} активні варни. "
                "Розгляньте бан; бот не банить автоматично."
                if active_count >= WARNING_THRESHOLD
                else ""
            ),
            ephemeral=True,
        )
        if active_count >= WARNING_THRESHOLD:
            await self._send_warning_threshold_alert(
                inter,
                member,
                warning_id,
                int(active_count),
            )
        logger.info(
            "Попередження #%s видано (guild_id=%s, user_id=%s, moderator_id=%s)",
            warning_id,
            inter.guild_id,
            member.id,
            inter.author.id,
        )

    @commands.slash_command(
        name="warnings",
        description="Переглянути попередження учасника",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def warnings(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
    ) -> None:
        if not inter.author.guild_permissions.moderate_members:
            await inter.response.send_message(
                "У вас немає дозволу переглядати попередження.",
                ephemeral=True,
            )
            return

        with sqlite3.connect(DATABASE_PATH) as connection:
            connection.row_factory = sqlite3.Row
            active_count = connection.execute(
                """
                SELECT COUNT(*) FROM warnings
                WHERE guild_id = ? AND user_id = ? AND active = 1
                """,
                (inter.guild_id, member.id),
            ).fetchone()[0]
            records = connection.execute(
                """
                SELECT id, moderator_id, reason, created_at, active
                FROM warnings
                WHERE guild_id = ? AND user_id = ?
                ORDER BY id DESC
                LIMIT 10
                """,
                (inter.guild_id, member.id),
            ).fetchall()

        if not records:
            await inter.response.send_message(
                f"У {member.mention} ще немає попереджень.",
                ephemeral=True,
            )
            return

        lines = [
            f"**#{record['id']}** {'активне' if record['active'] else 'скасоване'} "
            f"• <t:{int(datetime.fromisoformat(record['created_at']).timestamp())}:d>\n"
            f"Причина: {record['reason'][:180]}\n"
            f"Модератор: <@{record['moderator_id']}>"
            for record in records
        ]
        embed = disnake.Embed(
            title=f"Попередження: {member}",
            description="\n\n".join(lines)[:4000],
            colour=disnake.Colour.orange(),
        )
        footer = f"Активних попереджень: {active_count} • Показано до 10"
        if active_count >= WARNING_THRESHOLD:
            footer += f" • Досягнуто поріг {WARNING_THRESHOLD}: розгляньте бан"
        embed.set_footer(text=footer)
        await inter.response.send_message(embed=embed, ephemeral=True)

    @commands.slash_command(
        name="publish-rules",
        description="Опублікувати правила модерації у визначеному каналі",
        default_member_permissions=disnake.Permissions(manage_guild=True),
    )
    async def publish_rules(self, inter: disnake.ApplicationCommandInteraction) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.manage_guild:
            await inter.response.send_message(
                "Для публікації правил потрібен дозвіл Manage Server.",
                ephemeral=True,
            )
            return
        config = self.guild_configs.get(guild.id)
        if config is None or config.rules_channel_id is None:
            await inter.response.send_message(
                "Канал правил не налаштований. Спочатку виконайте /set-channels.",
                ephemeral=True,
            )
            return
        channel = guild.get_channel(config.rules_channel_id)
        if (
            not isinstance(channel, disnake.TextChannel)
            or channel.guild.id != guild.id
        ):
            await inter.response.send_message(
                "Визначений канал правил не знайдено на цьому сервері.",
                ephemeral=True,
            )
            return

        bot_member = guild.me
        if bot_member is None:
            await inter.response.send_message(
                "Не вдалося перевірити права бота на сервері.",
                ephemeral=True,
            )
            return
        permissions = channel.permissions_for(bot_member)
        if not permissions.view_channel or not permissions.send_messages:
            await inter.response.send_message(
                "Боту потрібні дозволи View Channel і Send Messages у вибраному каналі.",
                ephemeral=True,
            )
            return

        try:
            rules = read_moderation_rules()
        except ModerationAIError as error:
            await inter.response.send_message(str(error), ephemeral=True)
            return
        chunks = split_discord_message(rules)
        if not chunks:
            await inter.response.send_message(
                "Файл правил порожній — нічого публікувати.",
                ephemeral=True,
            )
            return

        await inter.response.defer(ephemeral=True)
        sent_count = 0
        try:
            for chunk in chunks:
                await channel.send(
                    chunk,
                    allowed_mentions=disnake.AllowedMentions.none(),
                )
                sent_count += 1
        except disnake.Forbidden:
            logger.exception(
                "Discord заборонив публікацію правил (channel_id=%s)",
                channel.id,
            )
            await inter.edit_original_response(
                content=(
                    f"Не вдалося надіслати правила в {channel.mention}. "
                    f"Успішно надіслано частин: {sent_count} із {len(chunks)}. "
                    "Перевірте права бота."
                )
            )
            return
        except disnake.HTTPException:
            logger.exception(
                "Discord API помилка публікації правил (channel_id=%s)",
                channel.id,
            )
            await inter.edit_original_response(
                content=(
                    f"Не вдалося завершити публікацію в {channel.mention}. "
                    f"Успішно надіслано частин: {sent_count} із {len(chunks)}."
                )
            )
            return

        logger.info(
            "Опубліковано правила модерації (guild_id=%s, channel_id=%s, parts=%s)",
            guild.id,
            channel.id,
            sent_count,
        )
        await inter.edit_original_response(
            content=f"Правила модерації опубліковано в {channel.mention}."
        )

    @commands.slash_command(
        name="unwarn",
        description="Скасувати попередження за його номером",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def unwarn(
        self,
        inter: disnake.ApplicationCommandInteraction,
        warning_id: int,
    ) -> None:
        if not inter.author.guild_permissions.moderate_members:
            await inter.response.send_message(
                "У вас немає дозволу скасовувати попередження.",
                ephemeral=True,
            )
            return

        with sqlite3.connect(DATABASE_PATH) as connection:
            cursor = connection.execute(
                """
                UPDATE warnings
                SET active = 0, revoked_by = ?, revoked_at = ?
                WHERE id = ? AND guild_id = ? AND active = 1
                """,
                (
                    inter.author.id,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    warning_id,
                    inter.guild_id,
                ),
            )

        if cursor.rowcount == 0:
            await inter.response.send_message(
                "Активне попередження з таким номером не знайдено.",
                ephemeral=True,
            )
            return
        await inter.response.send_message(
            f"Попередження **#{warning_id}** скасовано.",
            ephemeral=True,
        )
        logger.info(
            "Попередження #%s скасовано (guild_id=%s, moderator_id=%s)",
            warning_id,
            inter.guild_id,
            inter.author.id,
        )

    @commands.slash_command(
        name="timeout",
        description="Тимчасово обмежити учаснику можливість спілкуватися",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def timeout(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        minutes: int,
        reason: str,
    ) -> None:
        error = self._target_error(inter, member, "moderate_members")
        if error is None:
            error = self._reason_error(reason)
        if error is None and not 1 <= minutes <= MAX_TIMEOUT_MINUTES:
            error = f"Тривалість має бути від 1 до {MAX_TIMEOUT_MINUTES} хвилин."
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        await self._run_action(
            inter,
            lambda: member.timeout(
                duration=timedelta(minutes=minutes),
                reason=reason.strip(),
            ),
            f"🔇 {member.mention} отримав таймаут на **{minutes} хв**.\n"
            f"Причина: {reason.strip()}",
            "timeout",
        )

    @commands.slash_command(
        name="untimeout",
        description="Зняти таймаут з учасника",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def untimeout(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        reason: str,
    ) -> None:
        error = self._target_error(inter, member, "moderate_members")
        if error is None:
            error = self._reason_error(reason)
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        await self._run_action(
            inter,
            lambda: member.timeout(until=None, reason=reason.strip()),
            f"🔊 Таймаут для {member.mention} знято.\nПричина: {reason.strip()}",
            "untimeout",
        )

    @commands.slash_command(
        name="kick",
        description="Вигнати учасника із сервера",
        default_member_permissions=disnake.Permissions(kick_members=True),
    )
    async def kick(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        reason: str,
    ) -> None:
        error = self._target_error(inter, member, "kick_members")
        if error is None:
            error = self._reason_error(reason)
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        await self._run_action(
            inter,
            lambda: member.kick(reason=reason.strip()),
            f"👢 {member.mention} вигнано із сервера.\nПричина: {reason.strip()}",
            "kick",
        )

    @commands.slash_command(
        name="ban",
        description="Заблокувати учаснику доступ до сервера",
        default_member_permissions=disnake.Permissions(ban_members=True),
    )
    async def ban(
        self,
        inter: disnake.ApplicationCommandInteraction,
        member: disnake.Member,
        reason: str,
    ) -> None:
        error = self._target_error(inter, member, "ban_members")
        if error is None:
            error = self._reason_error(reason)
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        await self._run_action(
            inter,
            lambda: member.ban(
                reason=reason.strip(),
                clean_history_duration=0,
            ),
            f"🔨 {member.mention} заблоковано на сервері.\nПричина: {reason.strip()}",
            "ban",
        )

    @commands.slash_command(
        name="unban",
        description="Зняти блокування з користувача за його Discord ID",
        default_member_permissions=disnake.Permissions(ban_members=True),
    )
    async def unban(
        self,
        inter: disnake.ApplicationCommandInteraction,
        user_id: int,
        reason: str,
    ) -> None:
        if inter.guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.ban_members:
            await inter.response.send_message(
                "У вас немає дозволу знімати блокування.",
                ephemeral=True,
            )
            return
        if user_id <= 0:
            await inter.response.send_message(
                "Вкажіть коректний Discord ID користувача.",
                ephemeral=True,
            )
            return
        error = self._reason_error(reason)
        if error:
            await inter.response.send_message(error, ephemeral=True)
            return

        guild = inter.guild
        user = disnake.Object(id=user_id)
        await self._run_action(
            inter,
            lambda: guild.unban(user, reason=reason.strip()),
            f"Блокування з користувача з ID `{user_id}` знято.\n"
            f"Причина: {reason.strip()}",
            "unban",
        )

    @commands.slash_command(
        name="analyze-chat",
        description="AI-аналіз каналу; текст передається налаштованому AI API",
        default_member_permissions=disnake.Permissions(moderate_members=True),
    )
    async def analyze_chat(
        self,
        inter: disnake.ApplicationCommandInteraction,
        user1: disnake.Member,
        user2: disnake.Member,
        hours: int = commands.Param(
            default=0,
            description="Кількість годин для періоду аналізу (0–72)",
            ge=0,
            le=72,
        ),
        minutes: int = commands.Param(
            default=0,
            description="Додаткова кількість хвилин (0–59)",
            ge=0,
            le=59,
        ),
        user3: disnake.Member | None = None,
        user4: disnake.Member | None = None,
        user5: disnake.Member | None = None,
        user6: disnake.Member | None = None,
        user7: disnake.Member | None = None,
        user8: disnake.Member | None = None,
        user9: disnake.Member | None = None,
        user10: disnake.Member | None = None,
    ) -> None:
        guild = inter.guild
        channel = inter.channel
        period_minutes = analysis_period_minutes(hours, minutes)
        if guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.moderate_members:
            await inter.response.send_message(
                "Для аналізу потрібен дозвіл Moderate Members.",
                ephemeral=True,
            )
            return
        if not isinstance(channel, (disnake.TextChannel, disnake.Thread)):
            await inter.response.send_message(
                "Не вдалося визначити текстовий канал для аналізу.",
                ephemeral=True,
            )
            return
        if period_minutes is None:
            await inter.response.send_message(
                "Вкажіть період від 1 хвилини до 72 годин. "
                "Наприклад: 1 година — hours=1, minutes=0; "
                "16 годин 35 хвилин — hours=16, minutes=35.",
                ephemeral=True,
            )
            return

        members = [
            member
            for member in (
                user1,
                user2,
                user3,
                user4,
                user5,
                user6,
                user7,
                user8,
                user9,
                user10,
            )
            if member is not None
        ]
        user_ids = [member.id for member in members]
        if len(set(user_ids)) != len(user_ids):
            await inter.response.send_message(
                "Виберіть різних учасників.",
                ephemeral=True,
            )
            return
        if any(member.bot for member in members):
            await inter.response.send_message(
                "Учасники-боти не підтримуються в цьому аналізі.",
                ephemeral=True,
            )
            return

        bot_member = guild.me
        if bot_member is None:
            await inter.response.send_message(
                "Не вдалося перевірити права бота на сервері.",
                ephemeral=True,
            )
            return
        channel_permissions = channel.permissions_for(bot_member)
        if not channel_permissions.view_channel or not channel_permissions.read_message_history:
            await inter.response.send_message(
                "Боту потрібні дозволи View Channel і Read Message History у цьому каналі.",
                ephemeral=True,
            )
            return

        await inter.response.defer(ephemeral=True)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=period_minutes)
        selected_ids = set(user_ids)
        participant_by_user_id = {
            member.id: f"P{index}"
            for index, member in enumerate(members, start=1)
        }
        participants = {
            participant_by_user_id[member.id]: member
            for member in members
        }
        analyzed_messages: list[dict[str, int | str]] = []
        messages_by_id: dict[int, dict[str, int | str]] = {}
        scanned_count = 0

        try:
            async for message in channel.history(
                limit=MAX_SCANNED_MESSAGES + 1,
                after=cutoff,
                oldest_first=True,
            ):
                scanned_count += 1
                if scanned_count > MAX_SCANNED_MESSAGES:
                    await inter.edit_original_response(
                        content=(
                            "У цьому проміжку забагато повідомлень для одного запиту. "
                            "Зменште період аналізу."
                        )
                    )
                    return
                if message.author.id not in selected_ids:
                    continue

                content = message.content.strip()
                if message.embeds:
                    embedded_text = "\n".join(
                        part
                        for embed in message.embeds
                        for part in (embed.title or "", embed.description or "")
                        if part.strip()
                    )
                    if embedded_text:
                        content = f"{content}\n{embedded_text}".strip()
                content = sanitize_moderation_content(content)
                if message.attachments:
                    content = (
                        f"{content}\n[Вкладення не аналізуються; "
                        f"кількість: {len(message.attachments)}]"
                    ).strip()
                if not content:
                    continue

                entry: dict[str, int | str] = {
                    "evidence_id": len(analyzed_messages) + 1,
                    "participant": participant_by_user_id[message.author.id],
                    "timestamp": message.created_at.isoformat(),
                    "content": content[:1200],
                }
                analyzed_messages.append(entry)
                messages_by_id[int(entry["evidence_id"])] = {
                    **entry,
                    "message_id": message.id,
                }
                if len(analyzed_messages) > MAX_SELECTED_MESSAGES:
                    await inter.edit_original_response(
                        content=(
                            f"Вибрані учасники мають понад {MAX_SELECTED_MESSAGES} повідомлень "
                            "у цьому проміжку. Зменште період аналізу."
                        )
                    )
                    return
        except disnake.Forbidden:
            logger.exception(
                "Немає доступу до історії каналу під час аналізу (channel_id=%s)",
                channel.id,
            )
            await inter.edit_original_response(
                content="Не вдалося прочитати історію цього каналу. Перевірте права бота."
            )
            return
        except disnake.HTTPException:
            logger.exception(
                "Discord API помилка читання історії (channel_id=%s)",
                channel.id,
            )
            await inter.edit_original_response(
                content="Discord API не дозволив отримати історію каналу."
            )
            return

        if not analyzed_messages:
            await inter.edit_original_response(
                content="За цей період у каналі не знайдено повідомлень вибраних учасників."
            )
            return

        try:
            warning_counts = await asyncio.to_thread(
                self._active_warning_counts,
                guild.id,
                user_ids,
            )
            selected_users = [
                {"participant": participant_by_user_id[member.id]}
                for member in members
            ]
            participant_warning_counts = {
                participant_by_user_id[user_id]: count
                for user_id, count in warning_counts.items()
            }
            result = await analyze_messages(
                channel.name,
                period_minutes,
                selected_users,
                analyzed_messages,
                participant_warning_counts,
            )
            report = self._format_analysis_embed(
                result,
                members,
                warning_counts,
                participants,
                messages_by_id,
                guild.id,
                channel.id,
            )
        except ModerationAIError as error:
            await inter.edit_original_response(content=str(error))
            return
        except sqlite3.Error:
            logger.exception("Не вдалося прочитати історію попереджень")
            await inter.edit_original_response(
                content="Не вдалося завантажити варни. Перевірте локальну базу даних."
            )
            return

        await inter.edit_original_response(
            embed=report,
            allowed_mentions=disnake.AllowedMentions.none(),
        )


def setup(bot: commands.Bot) -> None:
    bot.add_cog(Admin(bot))