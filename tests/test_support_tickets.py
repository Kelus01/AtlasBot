import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import cogs.support as support_module
import guild_config


class FakeTextChannel:
    def __init__(self, topic: str | None, mention: str = "#ticket") -> None:
        self.topic = topic
        self.mention = mention
        self.send = AsyncMock()


class FakeCategoryChannel:
    def __init__(self, text_channels: list[FakeTextChannel]) -> None:
        self.text_channels = text_channels


class FakeAuthor:
    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.mention = f"<@{user_id}>"

    def __str__(self) -> str:
        return f"user-{self.id}"


class FakeRole:
    def __init__(self, role_id: int) -> None:
        self.id = role_id
        self.mention = f"<@&{role_id}>"


class TicketLimitTests(unittest.IsolatedAsyncioTestCase):
    def make_interaction(
        self,
        category: FakeCategoryChannel,
    ) -> tuple[SimpleNamespace, AsyncMock]:
        author = FakeAuthor(123)
        guild = SimpleNamespace(
            id=1,
            get_channel=lambda _channel_id: category,
            get_role=FakeRole,
            create_text_channel=AsyncMock(),
            default_role=object(),
            me=object(),
        )
        interaction = SimpleNamespace(
            guild=guild,
            author=author,
            response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),
            text_values={
                "ticket_subject": "Test",
                "ticket_description": "Description",
            },
        )
        return interaction, guild.create_text_channel

    @staticmethod
    def make_support() -> SimpleNamespace:
        return SimpleNamespace(
            guild_configs={
                1: guild_config.GuildConfig(
                    guild_id=1,
                    support_category_id=2,
                    support_role_id=4,
                )
            }
        )

    def test_counts_all_open_modes_for_only_the_owner(self) -> None:
        category = FakeCategoryChannel(
            [
                FakeTextChannel(support_module.ticket_topic(123, "choice")),
                FakeTextChannel(support_module.ticket_topic(123, "ai")),
                FakeTextChannel(support_module.ticket_topic(456, "human")),
                FakeTextChannel("unrelated-channel"),
            ]
        )

        with patch.object(
            support_module.disnake,
            "TextChannel",
            FakeTextChannel,
        ):
            tickets = support_module.open_tickets_for_user(category, 123)

        self.assertEqual(len(tickets), 2)

    async def test_blocks_ticket_creation_when_user_already_has_three(self) -> None:
        category = FakeCategoryChannel(
            [
                FakeTextChannel(support_module.ticket_topic(123, "choice")),
                FakeTextChannel(support_module.ticket_topic(123, "ai")),
                FakeTextChannel(support_module.ticket_topic(123, "human")),
            ]
        )
        interaction, create_channel = self.make_interaction(category)

        with (
            patch.object(
                support_module.disnake,
                "TextChannel",
                FakeTextChannel,
            ),
            patch.object(
                support_module.disnake,
                "CategoryChannel",
                FakeCategoryChannel,
            ),
        ):
            await support_module.TicketModal(self.make_support()).callback(interaction)

        create_channel.assert_not_awaited()
        interaction.edit_original_response.assert_awaited_once()
        self.assertIn(
            str(support_module.MAX_OPEN_TICKETS_PER_USER),
            interaction.edit_original_response.await_args.args[0],
        )

    async def test_allows_creation_when_user_has_two_open_tickets(self) -> None:
        category = FakeCategoryChannel(
            [
                FakeTextChannel(support_module.ticket_topic(123, "choice")),
                FakeTextChannel(support_module.ticket_topic(123, "human")),
            ]
        )
        interaction, create_channel = self.make_interaction(category)
        new_ticket = FakeTextChannel(
            support_module.ticket_topic(123, "choice"),
            mention="#new-ticket",
        )
        create_channel.return_value = new_ticket

        with (
            patch.object(
                support_module.disnake,
                "TextChannel",
                FakeTextChannel,
            ),
            patch.object(
                support_module.disnake,
                "CategoryChannel",
                FakeCategoryChannel,
            ),
        ):
            await support_module.TicketModal(self.make_support()).callback(interaction)

        create_channel.assert_awaited_once()
        self.assertEqual(new_ticket.send.await_count, 2)
        self.assertIn(
            "#new-ticket",
            interaction.edit_original_response.await_args.kwargs["content"],
        )

    async def test_concurrent_submissions_cannot_exceed_ticket_limit(self) -> None:
        category = FakeCategoryChannel(
            [
                FakeTextChannel(support_module.ticket_topic(123, "choice")),
                FakeTextChannel(support_module.ticket_topic(123, "human")),
            ]
        )
        first_interaction, create_channel = self.make_interaction(category)
        second_interaction, _ = self.make_interaction(category)

        async def create_ticket_channel(**kwargs):
            await asyncio.sleep(0)
            channel = FakeTextChannel(kwargs["topic"], mention="#new-ticket")
            category.text_channels.append(channel)
            return channel

        create_channel.side_effect = create_ticket_channel

        with (
            patch.object(
                support_module.disnake,
                "TextChannel",
                FakeTextChannel,
            ),
            patch.object(
                support_module.disnake,
                "CategoryChannel",
                FakeCategoryChannel,
            ),
        ):
            await asyncio.gather(
                support_module.TicketModal(self.make_support()).callback(
                    first_interaction
                ),
                support_module.TicketModal(self.make_support()).callback(
                    second_interaction
                ),
            )

        create_channel.assert_awaited_once()
        self.assertEqual(len(category.text_channels), 3)
        response_texts = [
            interaction.edit_original_response.await_args.args[0]
            if interaction.edit_original_response.await_args.args
            else interaction.edit_original_response.await_args.kwargs.get(
                "content",
                "",
            )
            for interaction in (first_interaction, second_interaction)
        ]
        limit_messages = [
            text
            for text in response_texts
            if "максимально дозволену кількість" in text
        ]
        self.assertEqual(len(limit_messages), 1)


if __name__ == "__main__":
    unittest.main()
