import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import disnake

import cogs.admin as admin_module
import guild_config
import moderation_ai.admin_features as admin_features
import moderation_ai.admin_helpers as admin_helpers


class AutomodReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        database_path = Path(self.temp_dir.name) / "moderation.sqlite3"
        self.data_dir_patcher = patch.object(
            admin_module,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.database_patcher = patch.object(
            admin_module,
            "DATABASE_PATH",
            database_path,
        )
        self.helpers_data_dir_patcher = patch.object(
            admin_helpers,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.helpers_database_patcher = patch.object(
            admin_helpers,
            "DATABASE_PATH",
            database_path,
        )
        self.features_database_patcher = patch.object(
            admin_features,
            "DATABASE_PATH",
            database_path,
        )
        self.config_data_dir_patcher = patch.object(
            guild_config,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.config_database_patcher = patch.object(
            guild_config,
            "DATABASE_PATH",
            database_path,
        )
        self.data_dir_patcher.start()
        self.database_patcher.start()
        self.helpers_data_dir_patcher.start()
        self.helpers_database_patcher.start()
        self.features_database_patcher.start()
        self.config_data_dir_patcher.start()
        self.config_database_patcher.start()
        self.addCleanup(self.data_dir_patcher.stop)
        self.addCleanup(self.database_patcher.stop)
        self.addCleanup(self.helpers_data_dir_patcher.stop)
        self.addCleanup(self.helpers_database_patcher.stop)
        self.addCleanup(self.features_database_patcher.stop)
        self.addCleanup(self.config_data_dir_patcher.stop)
        self.addCleanup(self.config_database_patcher.stop)
        self.cog = admin_module.Admin(SimpleNamespace())
        with sqlite3.connect(database_path) as connection:
            connection.execute(
                """
                INSERT INTO automod_incidents
                    (
                        guild_id, channel_id, user_id, message_ids, reason,
                        detected_at, rule_ids
                    )
                VALUES (1, 2, 3, '[]', 'Правило 1.3: test', '2025-01-01T00:00:00+00:00', '["1.3"]')
                """
            )

    def configure_channels(self, automod_channel_id: int = 123) -> None:
        self.cog.guild_configs[1] = guild_config.GuildConfig(
            guild_id=1,
            rules_channel_id=10,
            chat_channel_id=20,
            content_channel_id=30,
            automod_channel_id=automod_channel_id,
        )

    async def test_set_channels_persists_settings_for_the_invoking_guild(self) -> None:
        guild = SimpleNamespace(id=2)
        channels = [
            SimpleNamespace(id=channel_id, guild=guild, mention=f"<#{channel_id}>")
            for channel_id in (20, 21, 22, 23)
        ]
        interaction = SimpleNamespace(
            guild=guild,
            author=SimpleNamespace(
                guild_permissions=SimpleNamespace(manage_guild=True)
            ),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        await self.cog.set_channels.callback(self.cog, interaction, *channels)

        config = self.cog.guild_configs[guild.id]
        self.assertEqual(config.rules_channel_id, 20)
        self.assertEqual(config.chat_channel_id, 21)
        self.assertEqual(config.content_channel_id, 22)
        self.assertEqual(config.automod_channel_id, 23)
        self.assertIn("<#23>", interaction.response.send_message.await_args.args[0])

    @staticmethod
    def make_interaction() -> disnake.MessageInteraction:
        moderator = SimpleNamespace(
            id=99,
            guild_permissions=SimpleNamespace(
                moderate_members=True,
                ban_members=True,
            ),
        )
        target = SimpleNamespace(
            id=3,
            mention="<@3>",
            top_role=0,
            timeout=AsyncMock(),
            ban=AsyncMock(),
        )
        guild = SimpleNamespace(
            id=1,
            owner_id=moderator.id,
            me=SimpleNamespace(top_role=1),
            get_member=lambda user_id: target if user_id == target.id else None,
        )
        embed = disnake.Embed(title="Automod")
        embed.set_footer(text="Automod incident #1")
        message = SimpleNamespace(
            embeds=[embed],
            edit=AsyncMock(),
        )
        return cast(
            disnake.MessageInteraction,
            SimpleNamespace(
                guild=guild,
                author=moderator,
                message=message,
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            ),
        )

    async def test_approval_creates_one_warning_and_closes_incident(self) -> None:
        interaction = self.make_interaction()

        await self.cog.review_automod(interaction, action="warning")
        await self.cog.review_automod(interaction, action="warning")

        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status, warning_id = connection.execute(
                "SELECT status, warning_id FROM automod_incidents WHERE id = 1"
            ).fetchone()
            warning_count = connection.execute(
                "SELECT COUNT(*) FROM warnings WHERE guild_id = 1 AND user_id = 3"
            ).fetchone()[0]

        self.assertEqual(status, "approved")
        self.assertIsNotNone(warning_id)
        self.assertEqual(warning_count, 1)

    async def test_rejection_closes_incident_without_warning(self) -> None:
        interaction = self.make_interaction()

        await self.cog.review_automod(interaction, action="dismiss")

        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status = connection.execute(
                "SELECT status FROM automod_incidents WHERE id = 1"
            ).fetchone()[0]
            warning_count = connection.execute(
                "SELECT COUNT(*) FROM warnings"
            ).fetchone()[0]

        self.assertEqual(status, "dismissed")
        self.assertEqual(warning_count, 0)

    async def test_third_automod_warning_offers_ban_without_applying_it(self) -> None:
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            connection.executemany(
                """
                INSERT INTO warnings
                    (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (1, 3, 99, 'previous warning', '2025-01-01T00:00:00+00:00')
                """,
                [(), ()],
            )
        interaction = self.make_interaction()

        await self.cog.review_automod(interaction, action="warning")

        self.assertIn(
            "Бот не банить автоматично",
            interaction.edit_original_response.call_args.kwargs["content"],
        )
        view = interaction.message.edit.await_args.kwargs["view"]
        self.assertIsInstance(view, admin_module.AutomodReviewView)
        self.assertEqual(len(view.children), 1)
        self.assertEqual(
            view.children[0].custom_id,
            admin_module.AUTOMOD_BAN_CUSTOM_ID,
        )
        self.assertEqual(
            interaction.message.edit.await_args.kwargs["embed"].fields[-1].name,
            "Поріг попереджень досягнуто",
        )
        interaction.guild.get_member(3).ban.assert_not_awaited()

    async def test_manual_third_warning_sends_ban_review_to_automod_channel(self) -> None:
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            connection.executemany(
                """
                INSERT INTO warnings
                    (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (1, 3, 99, 'previous warning', '2025-01-01T00:00:00+00:00')
                """,
                [(), ()],
            )

        guild = SimpleNamespace(
            id=1,
            owner_id=99,
            get_role=lambda _role_id: None,
        )
        member = SimpleNamespace(
            id=3,
            mention="<@3>",
            top_role=0,
        )
        moderator = SimpleNamespace(id=99)
        interaction = SimpleNamespace(
            guild=guild,
            guild_id=1,
            author=moderator,
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        class FakeAlertChannel:
            def __init__(self) -> None:
                self.id = 123
                self.guild = guild
                self.send = AsyncMock()

        alert_channel = FakeAlertChannel()
        self.cog.bot = SimpleNamespace(get_channel=lambda _channel_id: alert_channel)
        self.configure_channels(alert_channel.id)

        with patch.object(self.cog, "_target_error", return_value=None), patch.object(
            admin_module.disnake,
            "TextChannel",
            FakeAlertChannel,
        ):
            await self.cog.warn.callback(self.cog, interaction, member, "Manual test")

        alert_channel.send.assert_awaited_once()
        sent_embed = alert_channel.send.await_args.kwargs["embed"]
        sent_view = alert_channel.send.await_args.kwargs["view"]
        self.assertIn("3 активні варни", sent_embed.description)
        self.assertIsInstance(sent_view, admin_module.AutomodReviewView)
        self.assertEqual(len(sent_view.children), 1)
        self.assertTrue(sent_embed.footer.text.startswith("Ban review #"))

        review_interaction = self.make_interaction()
        review_interaction.message.embeds[0].set_footer(text=sent_embed.footer.text)
        review_interaction.guild.owner_id = 99
        review_interaction.guild.get_member(3).ban.assert_not_awaited()

        await self.cog.review_automod_ban(review_interaction)

        review_interaction.guild.get_member(3).ban.assert_awaited_once()
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status = connection.execute(
                "SELECT status FROM automod_incidents WHERE id = 2"
            ).fetchone()[0]
        self.assertEqual(status, "banned")

    async def test_mixed_incident_exposes_separate_warning_and_timeout_buttons(self) -> None:
        view = admin_module.AutomodReviewView(
            self.cog,
            actions={"warning", "timeout"},
            timeout_minutes=60,
        )
        buttons = {item.custom_id: item for item in view.children}

        self.assertFalse(buttons[admin_module.AUTOMOD_APPROVE_CUSTOM_ID].disabled)
        self.assertFalse(buttons[admin_module.AUTOMOD_TIMEOUT_CUSTOM_ID].disabled)
        self.assertEqual(
            buttons[admin_module.AUTOMOD_TIMEOUT_CUSTOM_ID].label,
            "Таймаут 60 хв",
        )
        self.assertNotIn(admin_module.AUTOMOD_BAN_CUSTOM_ID, buttons)

    async def test_report_view_enables_ban_button_at_warning_threshold(self) -> None:
        view = admin_module.AutomodReviewView(self.cog, include_ban=True)
        buttons = {item.custom_id: item for item in view.children}

        self.assertFalse(buttons[admin_module.AUTOMOD_BAN_CUSTOM_ID].disabled)

    async def test_automod_timeout_uses_recommended_duration(self) -> None:
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            connection.execute(
                """
                UPDATE automod_incidents SET rule_ids = '["1.4"]', timeout_minutes = 60
                WHERE id = 1
                """
            )
        interaction = self.make_interaction()

        await self.cog.review_automod(interaction, action="timeout")

        target = interaction.guild.get_member(3)
        target.timeout.assert_awaited_once()
        self.assertEqual(
            target.timeout.await_args.kwargs["duration"].total_seconds(),
            3600,
        )
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status = connection.execute(
                "SELECT status FROM automod_incidents WHERE id = 1"
            ).fetchone()[0]
        self.assertEqual(status, "timed_out")

    async def test_ban_button_requires_three_active_warnings_and_bans_on_click(self) -> None:
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            connection.executemany(
                """
                INSERT INTO warnings
                    (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (1, 3, 99, 'warning', '2025-01-01T00:00:00+00:00')
                """,
                [(), (), ()],
            )
        interaction = self.make_interaction()

        await self.cog.review_automod_ban(interaction)

        target = interaction.guild.get_member(3)
        target.ban.assert_awaited_once()
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status = connection.execute(
                "SELECT status FROM automod_incidents WHERE id = 1"
            ).fetchone()[0]
        self.assertEqual(status, "banned")

    async def test_flood_alert_triggers_at_threshold_and_obeys_cooldown(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        guild = SimpleNamespace(id=1)
        author = SimpleNamespace(
            id=3,
            bot=False,
            guild_permissions=SimpleNamespace(moderate_members=False),
        )
        channel = SimpleNamespace(
            id=20,
            topic=None,
        )
        messages = [
            SimpleNamespace(
                guild=guild,
                author=author,
                channel=channel,
                content="",
                created_at=None,
            )
            for _ in range(6)
        ]

        with patch(
            "moderation_ai.admin_features.time.monotonic",
            side_effect=range(1, 7),
        ):
            for message in messages:
                await self.cog.on_message(message)

        self.cog._send_flood_alert.assert_awaited_once()
        triggered_messages = self.cog._send_flood_alert.await_args.args[1]
        self.assertEqual(len(triggered_messages), admin_module.FLOOD_MESSAGE_LIMIT)
        self.assertEqual(triggered_messages[-1], messages[4])

    async def test_flood_suppresses_all_automod_for_user_for_five_minutes(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        guild = SimpleNamespace(id=1)
        author = SimpleNamespace(
            id=3,
            bot=False,
            guild_permissions=SimpleNamespace(moderate_members=False),
        )
        flood_channel = SimpleNamespace(
            id=20,
            topic=None,
        )
        flood_messages = [
            SimpleNamespace(
                guild=guild,
                author=author,
                channel=flood_channel,
                content="",
            )
            for _ in range(admin_module.FLOOD_MESSAGE_LIMIT)
        ]
        link_message = SimpleNamespace(
            guild=guild,
            author=author,
            channel=flood_channel,
            content="https://example.com",
        )
        after_cooldown_message = SimpleNamespace(
            guild=guild,
            author=author,
            channel=flood_channel,
            content="https://example.com",
        )

        with patch(
            "moderation_ai.admin_features.time.monotonic",
            side_effect=[0, 1, 2, 3, 4, 100, 304],
        ), patch(
            "moderation_ai.admin_features.collect_link_context",
            new_callable=AsyncMock,
            return_value=[],
        ):
            for message in [
                *flood_messages,
                link_message,
                after_cooldown_message,
            ]:
                await self.cog.on_message(message)

        self.cog._send_flood_alert.assert_awaited_once()
        self.cog._send_rule_alert.assert_awaited_once()
        self.assertIs(
            self.cog._send_rule_alert.await_args.args[0],
            after_cooldown_message,
        )

    async def test_rule_candidates_generate_a_single_review_report(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        author = SimpleNamespace(
            id=3,
            bot=False,
            guild_permissions=SimpleNamespace(moderate_members=False),
        )
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=author,
            channel=SimpleNamespace(
                id=20,
                topic=None,
            ),
            content="Подивіться https://example.com",
        )

        with patch(
            "moderation_ai.admin_features.time.monotonic",
            return_value=1,
        ), patch(
            "moderation_ai.admin_features.collect_link_context",
            new_callable=AsyncMock,
            return_value=[],
        ):
            await self.cog.on_message(message)

        self.cog._send_rule_alert.assert_awaited_once()
        self.assertIn("1.4", self.cog._send_rule_alert.await_args.args[2])
        self.assertIn(
            f"{admin_module.LINK_CONTEXT_SIGNAL_PREFIX} Суміжних повідомлень не знайдено.",
            self.cog._send_rule_alert.await_args.args[2]["1.4"],
        )

    async def test_link_context_collects_four_sanitized_messages_each_side(self) -> None:
        def make_context_message(message_id: int, content: str) -> SimpleNamespace:
            return SimpleNamespace(
                id=message_id,
                content=content,
                attachments=[],
            )

        before_messages = [
            make_context_message(14, "Чотири повідомлення тому"),
            make_context_message(13, "Три повідомлення тому"),
            make_context_message(12, "Два повідомлення тому"),
            make_context_message(11, "Скинь посилання на https://example.com"),
        ]
        after_messages = [
            make_context_message(21, "Так, ось відповідь"),
            make_context_message(22, "Дякую!"),
            make_context_message(23, "Ще повідомлення"),
            make_context_message(24, "Останнє повідомлення"),
        ]

        class FakeChannel:
            def __init__(self) -> None:
                self.history_calls = []

            def history(self, **kwargs):
                self.history_calls.append(kwargs)
                messages = (
                    before_messages if "before" in kwargs else after_messages
                )

                async def iterate_messages():
                    for item in messages:
                        yield item

                return iterate_messages()

        channel = FakeChannel()
        trigger = SimpleNamespace(
            id=20,
            guild=SimpleNamespace(id=1),
            channel=channel,
        )

        with patch("moderation_ai.admin_helpers.asyncio.sleep", new_callable=AsyncMock) as sleep:
            context = await admin_module.collect_link_context(trigger)

        sleep.assert_awaited_once_with(admin_module.LINK_CONTEXT_WAIT_SECONDS)
        self.assertEqual(len(channel.history_calls), 2)
        self.assertEqual(
            [call["limit"] for call in channel.history_calls],
            [admin_module.LINK_CONTEXT_MESSAGE_LIMIT] * 2,
        )
        self.assertEqual(len(context), 8)
        self.assertIn("Скинь посилання", context[0])
        self.assertNotIn("https://example.com", context[0])
        self.assertIn("Так, ось відповідь", context[4])

    async def test_support_tickets_are_excluded_from_all_automod(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                id=3,
                bot=False,
                guild_permissions=SimpleNamespace(moderate_members=False),
            ),
            channel=SimpleNamespace(id=2, topic="atlasbot-ticket:3:mode:ai"),
            content="Подивіться https://example.com",
        )

        await self.cog.on_message(message)

        self.cog._send_flood_alert.assert_not_awaited()
        self.cog._send_rule_alert.assert_not_awaited()

    async def test_content_post_with_klipy_gif_link_is_not_flagged(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                id=3,
                bot=False,
                guild_permissions=SimpleNamespace(moderate_members=False),
            ),
            channel=SimpleNamespace(
                id=30,
                topic=None,
            ),
            content="https://klipy.com/gifs/waving-lizard",
            attachments=[],
            stickers=[],
            embeds=[],
        )

        with patch("moderation_ai.admin_features.time.monotonic", return_value=1):
            await self.cog.on_message(message)

        self.cog._send_rule_alert.assert_not_awaited()

    async def test_text_only_content_post_triggers_offtopic_report(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                id=3,
                bot=False,
                guild_permissions=SimpleNamespace(moderate_members=False),
            ),
            channel=SimpleNamespace(
                id=30,
                topic=None,
            ),
            content="Просто текст без медіа",
            attachments=[],
            stickers=[],
            embeds=[],
        )

        with patch("moderation_ai.admin_features.time.monotonic", return_value=1):
            await self.cog.on_message(message)

        self.cog._send_rule_alert.assert_awaited_once()
        self.assertIn("1.7", self.cog._send_rule_alert.await_args.args[2])

    async def test_content_post_with_embedded_gif_is_not_flagged_as_offtopic(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                id=3,
                bot=False,
                guild_permissions=SimpleNamespace(moderate_members=False),
            ),
            channel=SimpleNamespace(
                id=30,
                topic=None,
            ),
            content="https://tenor.com/view/cat-123",
            attachments=[],
            stickers=[],
            embeds=[
                SimpleNamespace(
                    type="rich",
                    image=SimpleNamespace(url="https://media.tenor.com/cat.gif"),
                    thumbnail=None,
                    video=None,
                )
            ],
        )

        with patch("moderation_ai.admin_features.time.monotonic", return_value=1):
            await self.cog.on_message(message)

        self.cog._send_rule_alert.assert_not_awaited()

    async def test_automod_ignores_channels_outside_the_two_configured_ids(self) -> None:
        self.configure_channels()
        self.cog._send_flood_alert = AsyncMock()
        self.cog._send_rule_alert = AsyncMock()
        message = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(
                id=3,
                bot=False,
                guild_permissions=SimpleNamespace(moderate_members=False),
            ),
            channel=SimpleNamespace(id=999, topic=None),
            content="https://example.com",
        )

        await self.cog.on_message(message)

        self.cog._send_flood_alert.assert_not_awaited()
        self.cog._send_rule_alert.assert_not_awaited()

    async def test_rule_report_redacts_personal_data_and_persists_incident(self) -> None:
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            connection.executemany(
                """
                INSERT INTO warnings
                    (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (1, 3, 99, 'previous warning', '2025-01-01T00:00:00+00:00')
                """,
                [(), (), ()],
            )
        member = SimpleNamespace(id=3, display_name="Member", mention="<@3>")
        guild = SimpleNamespace(
            id=1,
            get_member=lambda user_id: member if user_id == member.id else None,
            get_role=lambda role_id: None,
        )

        class FakeAlertChannel:
            def __init__(self) -> None:
                self.id = 123
                self.guild = guild
                self.send = AsyncMock()

        alert_channel = FakeAlertChannel()
        self.cog.bot = SimpleNamespace(get_channel=lambda channel_id: alert_channel)
        self.configure_channels(alert_channel.id)
        message = SimpleNamespace(
            id=555,
            guild=guild,
            author=SimpleNamespace(id=member.id),
            channel=SimpleNamespace(id=2, name="general"),
            content="Мій контакт test@example.com",
            created_at=datetime.now(timezone.utc),
            attachments=[],
            jump_url="https://discord.com/channels/1/2/555",
        )
        analyzer_result = {
            "summary": "Можливе поширення приватного контакту.",
            "findings": [
                {
                    "participant": "P1",
                    "rule_id": "1.5",
                    "severity": "medium",
                    "reasoning": "Повідомлення містить схожий на email контакт.",
                    "evidence_ids": [1],
                    "recommendation": "admin_review",
                }
            ],
            "uncertainties": [],
            "model": "test-model",
            "elapsed": 0.1,
        }
        analyzer = AsyncMock(return_value=analyzer_result)

        with patch("moderation_ai.admin_features.analyze_messages", analyzer), patch.object(
            admin_module.disnake,
            "TextChannel",
            FakeAlertChannel,
        ):
            await self.cog._send_rule_alert(
                message,
                [message],
                {"1.5": ["Локально виявлено email; значення замасковано."]},
            )

        analyzed_content = analyzer.await_args.args[3][0]["content"]
        self.assertNotIn("test@example.com", analyzed_content)
        self.assertEqual(
            analyzer.await_args.kwargs["candidate_rule_ids"],
            {"1.5"},
        )
        alert_channel.send.assert_awaited_once()
        sent_view = alert_channel.send.await_args.kwargs["view"]
        ban_button = next(
            item
            for item in sent_view.children
            if item.custom_id == admin_module.AUTOMOD_BAN_CUSTOM_ID
        )
        self.assertFalse(ban_button.disabled)
        sent_embed = alert_channel.send.await_args.kwargs["embed"]
        embed_text = " ".join(
            [
                sent_embed.title or "",
                sent_embed.description or "",
                sent_embed.footer.text or "",
                *(field.value for field in sent_embed.fields),
            ]
        )
        self.assertNotIn("test@example.com", embed_text)
        self.assertIn("[email приховано]", embed_text)
        self.assertIn("Automod incident #2", sent_embed.footer.text or "")

        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            status, user_id, message_ids, reason = connection.execute(
                """
                SELECT status, user_id, message_ids, reason
                FROM automod_incidents
                WHERE id = 2
                """
            ).fetchone()
        self.assertEqual(status, "pending")
        self.assertEqual(user_id, member.id)
        self.assertEqual(message_ids, "[555]")
        self.assertIn("Правило 1.5", reason)

    async def test_requested_link_with_no_action_does_not_create_report(self) -> None:
        member = SimpleNamespace(id=3, display_name="Member", mention="<@3>")
        guild = SimpleNamespace(
            id=1,
            get_member=lambda user_id: member if user_id == member.id else None,
        )
        message = SimpleNamespace(
            id=555,
            guild=guild,
            author=SimpleNamespace(id=member.id),
            channel=SimpleNamespace(id=2, name="general"),
            content="https://example.com",
            created_at=datetime.now(timezone.utc),
            attachments=[],
        )
        analyzer = AsyncMock(
            return_value={
                "summary": "The link was requested.",
                "findings": [
                    {
                        "participant": "P1",
                        "rule_id": "1.4",
                        "severity": "low",
                        "reasoning": "A member asked for the link.",
                        "evidence_ids": [1],
                        "recommendation": "no_action",
                    }
                ],
                "uncertainties": [],
                "link_context": "requested",
                "model": "test-model",
                "elapsed": 0.1,
            }
        )
        self.configure_channels()

        with patch("moderation_ai.admin_features.analyze_messages", analyzer):
            await self.cog._send_rule_alert(
                message,
                [message],
                {
                    "1.4": [
                        "У повідомленні виявлено посилання, яке не схоже на GIF.",
                        f"{admin_module.LINK_CONTEXT_SIGNAL_PREFIX} Контекст: прохання надати посилання.",
                    ]
                },
            )

        analyzer.assert_awaited_once()
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            incident_count = connection.execute(
                "SELECT COUNT(*) FROM automod_incidents"
            ).fetchone()[0]
        self.assertEqual(incident_count, 1)

    async def test_unclassified_link_without_findings_gets_manual_review_report(self) -> None:
        member = SimpleNamespace(id=3, display_name="Member", mention="<@3>")
        guild = SimpleNamespace(
            id=1,
            get_member=lambda user_id: member if user_id == member.id else None,
            get_role=lambda role_id: None,
        )

        class FakeAlertChannel:
            def __init__(self) -> None:
                self.id = 123
                self.guild = guild
                self.send = AsyncMock()

        alert_channel = FakeAlertChannel()
        self.cog.bot = SimpleNamespace(get_channel=lambda channel_id: alert_channel)
        self.configure_channels(alert_channel.id)
        message = SimpleNamespace(
            id=555,
            guild=guild,
            author=SimpleNamespace(id=member.id),
            channel=SimpleNamespace(id=2, name="general"),
            content="https://example.com",
            created_at=datetime.now(timezone.utc),
            attachments=[],
            jump_url="https://discord.com/channels/1/2/555",
        )
        analyzer = AsyncMock(
            return_value={
                "summary": "No violations found.",
                "findings": [],
                "uncertainties": [],
                "link_context": "unclear",
                "model": "test-model",
                "elapsed": 0.1,
            }
        )

        with patch("moderation_ai.admin_features.analyze_messages", analyzer), patch.object(
            admin_module.disnake,
            "TextChannel",
            FakeAlertChannel,
        ):
            await self.cog._send_rule_alert(
                message,
                [message],
                {
                    "1.4": [
                        "У повідомленні виявлено посилання, яке не схоже на GIF.",
                        f"{admin_module.LINK_CONTEXT_SIGNAL_PREFIX} Контекст не дає чіткого висновку.",
                    ]
                },
            )

        alert_channel.send.assert_awaited_once()
        embed = alert_channel.send.await_args.kwargs["embed"]
        self.assertIn("ручної перевірки", embed.description or "")

    async def test_link_report_uses_summary_without_revealing_context(self) -> None:
        member = SimpleNamespace(id=3, display_name="Member", mention="<@3>")
        guild = SimpleNamespace(
            id=1,
            get_member=lambda user_id: member if user_id == member.id else None,
            get_role=lambda role_id: None,
        )

        class FakeAlertChannel:
            def __init__(self) -> None:
                self.id = 123
                self.guild = guild
                self.send = AsyncMock()

        alert_channel = FakeAlertChannel()
        self.cog.bot = SimpleNamespace(get_channel=lambda channel_id: alert_channel)
        self.configure_channels(alert_channel.id)
        private_context = "Скинь мені https://secret.example"
        message = SimpleNamespace(
            id=555,
            guild=guild,
            author=SimpleNamespace(id=member.id),
            channel=SimpleNamespace(id=2, name="general"),
            content="https://example.com",
            created_at=datetime.now(timezone.utc),
            attachments=[],
            jump_url="https://discord.com/channels/1/2/555",
        )
        analyzer = AsyncMock(
            return_value={
                "summary": f"Контекст: {private_context}; можлива реклама.",
                "findings": [
                    {
                        "participant": "P1",
                        "rule_id": "1.4",
                        "severity": "medium",
                        "reasoning": f"Посилання надіслали після прохання: {private_context}.",
                        "evidence_ids": [1],
                        "recommendation": "timeout",
                        "timeout_minutes": 60,
                    }
                ],
                "uncertainties": [f"Перевірте, чи було прохання: {private_context}"],
                "model": "test-model",
                "elapsed": 0.1,
            }
        )

        with patch("moderation_ai.admin_features.analyze_messages", analyzer), patch.object(
            admin_module.disnake,
            "TextChannel",
            FakeAlertChannel,
        ):
            await self.cog._send_rule_alert(
                message,
                [message],
                {
                    "1.4": [
                        "У повідомленні виявлено посилання, яке не схоже на GIF.",
                        f"{admin_module.LINK_CONTEXT_SIGNAL_PREFIX} {private_context}",
                    ]
                },
            )

        sent_embed = alert_channel.send.await_args.kwargs["embed"]
        embed_text = " ".join(
            [
                sent_embed.description or "",
                *(field.value for field in sent_embed.fields),
            ]
        )
        self.assertIn(
            "Я переглянув контекст розмови; це схоже на рекламу.",
            embed_text,
        )
        self.assertNotIn(private_context, embed_text)
        with sqlite3.connect(admin_module.DATABASE_PATH) as connection:
            reason = connection.execute(
                "SELECT reason FROM automod_incidents WHERE id = 2"
            ).fetchone()[0]
        self.assertNotIn(private_context, reason)


class AutomodDetectorTests(unittest.TestCase):
    def test_ignores_gif_links_but_keeps_other_links_as_candidates(self) -> None:
        gif_links = (
            "https://tenor.com/view/cat-123 "
            "https://media.giphy.com/media/abc/giphy.gif "
            "https://klipy.com/gifs/waving-lizard "
            "https://cdn.discordapp.com/attachments/1/2/animation.gif?width=400"
        )

        self.assertNotIn("1.4", admin_module.detect_automod_candidates(gif_links))
        self.assertIn(
            "1.4",
            admin_module.detect_automod_candidates(
                f"{gif_links} https://example.com/product"
            ),
        )

    def test_detects_requested_rule_candidates_without_exposing_pii(self) -> None:
        content = (
            "Ненавиджу мігрантів. Я тут адмін. Напишіть на test@example.com "
            "або +380 50 123 45 67, дивіться https://example.com"
        )

        candidates = admin_module.detect_automod_candidates(content)
        sanitized = admin_module.sanitize_automod_content(content)

        self.assertEqual(set(candidates), {"1.3", "1.4", "1.5", "1.9"})
        self.assertNotIn("test@example.com", sanitized)
        self.assertNotIn("+380 50 123 45 67", sanitized)
        self.assertNotIn("https://example.com", sanitized)

    def test_detects_targeted_insults_and_personal_threats(self) -> None:
        for content in (
            "Ти дебіл конченний.",
            "Знайду де ти живеш.",
            "Знаю, где ты живешь.",
        ):
            with self.subTest(content=content):
                self.assertIn(
                    "1.1",
                    admin_module.detect_automod_candidates(content),
                )

    def test_detects_bare_domain_links_and_sanitizes_them(self) -> None:
        content = "Заходьте на play.mysrv.net, там сервер!"

        self.assertIn("play.mysrv.net", admin_module.extract_non_gif_links(content))
        self.assertIn("1.4", admin_module.detect_automod_candidates(content))
        self.assertNotIn(
            "play.mysrv.net",
            admin_module.sanitize_automod_content(content),
        )

    def test_avoids_common_word_matches_in_discrimination_detector(self) -> None:
        for content in (
            "Роман, глянь ромашку… там тупик.",
            "Європа тупо краща.",
        ):
            with self.subTest(content=content):
                self.assertNotIn(
                    "1.3",
                    admin_module.detect_automod_candidates(content),
                )

        self.assertIn(
            "1.3",
            admin_module.detect_automod_candidates("Ненавиджу євреїв."),
        )

    def test_counts_repeated_profanity_for_excessive_language_trigger(self) -> None:
        self.assertEqual(
            admin_module.count_profanity_matches("бля, сука, fuck"),
            3,
        )

    def test_ticket_thread_is_recognized_from_parent_channel_topic(self) -> None:
        parent = SimpleNamespace(topic="atlasbot-ticket:3:mode:ai")
        thread = SimpleNamespace(parent=parent)

        self.assertTrue(admin_module.is_support_ticket_channel(thread))


if __name__ == "__main__":
    unittest.main()
