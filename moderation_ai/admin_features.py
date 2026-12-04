from __future__ import annotations
import asyncio
import json
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta, timezone
import disnake
from disnake.ext import commands
from guild_config import update_guild_config
from moderation_ai import ModerationAIError, analyze_messages
from moderation_ai.policy import AUTOMOD_TIMEOUT_MINUTES, BASE_AUTOMOD_TIMEOUT_MINUTES, WARNING_THRESHOLD, moderation_actions_for_rules, scale_timeout_for_warnings
from .admin_helpers import (
    AutomodReviewView,
    DATABASE_PATH,
    FLOOD_AUTOMOD_SUPPRESSION_SECONDS,
    FLOOD_MESSAGE_LIMIT,
    FLOOD_WINDOW_SECONDS,
    LINK_CONTEXT_SIGNAL_PREFIX,
    MAX_REASON_LENGTH,
    PROFANITY_LIMIT,
    PROFANITY_WINDOW_SECONDS,
    RULE_ALERT_COOLDOWN_SECONDS,
    automod_scope_channel_id,
    collect_link_context,
    count_profanity_matches,
    detect_automod_candidates,
    has_media_content,
    is_support_ticket_channel,
    logger,
    sanitize_automod_content,
    sanitize_moderation_content,
)


class AdminAutoModMixin:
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


