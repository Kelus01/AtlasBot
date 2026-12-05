from __future__ import annotations
import asyncio
import json
import os
import platform
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import disnake
from disnake.ext import commands
from db_utils import db_connection
from moderation_ai import ModerationAIError, analyze_messages, read_moderation_rules
from moderation_ai.policy import (
    BASE_AUTOMOD_TIMEOUT_MINUTES,
    WARNING_THRESHOLD,
    scale_timeout_for_warnings,
)
from guild_config import GuildConfig, ensure_config_table, load_guild_configs
from moderation_ai.admin_helpers import (
    AUTOMOD_APPROVE_CUSTOM_ID,
    AUTOMOD_BAN_CUSTOM_ID,
    AUTOMOD_REJECT_CUSTOM_ID,
    AUTOMOD_TIMEOUT_CUSTOM_ID,
    AutomodReviewView,
    DATABASE_PATH,
    DATA_DIR,
    DISCORD_MESSAGE_LIMIT,
    DISCRIMINATION_HOSTILITY_PATTERN,
    EMAIL_PATTERN,
    FLOOD_AUTOMOD_SUPPRESSION_SECONDS,
    FLOOD_MESSAGE_LIMIT,
    FLOOD_WINDOW_SECONDS,
    GIF_HOSTS,
    IDENTITY_GROUP_PATTERN,
    IMPERSONATION_PATTERN,
    LINK_CONTEXT_MESSAGE_LIMIT,
    LINK_CONTEXT_SIGNAL_PREFIX,
    LINK_CONTEXT_WAIT_SECONDS,
    MAX_ANALYSIS_MINUTES,
    MAX_REASON_LENGTH,
    MAX_SCANNED_MESSAGES,
    MAX_SELECTED_MESSAGES,
    MAX_TIMEOUT_MINUTES,
    MENTION_PATTERN,
    PHONE_PATTERN,
    PROFANITY_LIMIT,
    PROFANITY_PATTERN,
    PROFANITY_WINDOW_SECONDS,
    RULE_ALERT_COOLDOWN_SECONDS,
    URL_PATTERN,
    _is_gif_link,
    analysis_period_minutes,
    automod_scope_channel_id,
    collect_link_context,
    count_profanity_matches,
    detect_automod_candidates,
    extract_non_gif_links,
    has_media_content,
    is_support_ticket_channel,
    logger,
    sanitize_automod_content,
    sanitize_moderation_content,
    split_discord_message,
)
from moderation_ai.admin_features import AdminAutoModMixin


__all__ = [
    "Admin",
    "AUTOMOD_APPROVE_CUSTOM_ID",
    "AUTOMOD_BAN_CUSTOM_ID",
    "AUTOMOD_REJECT_CUSTOM_ID",
    "AUTOMOD_TIMEOUT_CUSTOM_ID",
    "AutomodReviewView",
    "DATA_DIR",
    "DATABASE_PATH",
    "DISCORD_MESSAGE_LIMIT",
    "DISCRIMINATION_HOSTILITY_PATTERN",
    "EMAIL_PATTERN",
    "FLOOD_AUTOMOD_SUPPRESSION_SECONDS",
    "FLOOD_MESSAGE_LIMIT",
    "FLOOD_WINDOW_SECONDS",
    "GIF_HOSTS",
    "IDENTITY_GROUP_PATTERN",
    "IMPERSONATION_PATTERN",
    "LINK_CONTEXT_MESSAGE_LIMIT",
    "LINK_CONTEXT_SIGNAL_PREFIX",
    "LINK_CONTEXT_WAIT_SECONDS",
    "MAX_ANALYSIS_MINUTES",
    "MAX_REASON_LENGTH",
    "MAX_SCANNED_MESSAGES",
    "MAX_SELECTED_MESSAGES",
    "MAX_TIMEOUT_MINUTES",
    "MENTION_PATTERN",
    "PHONE_PATTERN",
    "PROFANITY_LIMIT",
    "PROFANITY_PATTERN",
    "PROFANITY_WINDOW_SECONDS",
    "RULE_ALERT_COOLDOWN_SECONDS",
    "URL_PATTERN",
    "_is_gif_link",
    "analysis_period_minutes",
    "automod_scope_channel_id",
    "collect_link_context",
    "count_profanity_matches",
    "detect_automod_candidates",
    "extract_non_gif_links",
    "has_media_content",
    "is_support_ticket_channel",
    "logger",
    "sanitize_automod_content",
    "sanitize_moderation_content",
    "split_discord_message",
]


class Admin(AdminAutoModMixin, commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with db_connection(DATABASE_PATH) as connection:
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

        with db_connection(DATABASE_PATH) as connection:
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

        with db_connection(DATABASE_PATH) as connection:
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

        with db_connection(DATABASE_PATH) as connection:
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