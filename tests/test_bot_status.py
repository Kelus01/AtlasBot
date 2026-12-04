import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import disnake

import cogs.admin as admin_module
import guild_config
import moderation_ai.admin_features as admin_features
import moderation_ai.admin_helpers as admin_helpers


class BotStatusCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.data_dir_patcher = patch.object(
            admin_module,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.database_patcher = patch.object(
            admin_module,
            "DATABASE_PATH",
            Path(self.temp_dir.name) / "moderation.sqlite3",
        )
        self.helpers_data_dir_patcher = patch.object(
            admin_helpers,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.helpers_database_patcher = patch.object(
            admin_helpers,
            "DATABASE_PATH",
            Path(self.temp_dir.name) / "moderation.sqlite3",
        )
        self.features_database_patcher = patch.object(
            admin_features,
            "DATABASE_PATH",
            Path(self.temp_dir.name) / "moderation.sqlite3",
        )
        self.config_data_dir_patcher = patch.object(
            guild_config,
            "DATA_DIR",
            Path(self.temp_dir.name),
        )
        self.config_database_patcher = patch.object(
            guild_config,
            "DATABASE_PATH",
            Path(self.temp_dir.name) / "moderation.sqlite3",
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

        self.bot = SimpleNamespace(
            add_view=Mock(),
            guilds=[SimpleNamespace(members=[object(), object()])],
            shard_count=None,
            extensions={"cogs.admin": object()},
            cogs={"Admin": object()},
            intents=SimpleNamespace(
                message_content=True,
                members=False,
                presences=False,
            ),
            latency=0.125,
        )
        self.cog = admin_module.Admin(self.bot)

    async def test_admin_can_request_runtime_status(self) -> None:
        context = SimpleNamespace(
            guild=object(),
            author=SimpleNamespace(
                guild_permissions=SimpleNamespace(administrator=True)
            ),
            send=AsyncMock(),
        )

        await self.cog.status_command.callback(self.cog, context)

        context.send.assert_awaited_once()
        status = context.send.await_args.args[0]
        self.assertNotIn("embed", context.send.await_args.kwargs)
        self.assertIn("Python", status)
        self.assertIn("PID ", status)
        self.assertIn("WebSocket latency: 125 ms", status)
        self.assertIn("Members in cache: 2", status)
        self.assertNotIn("Учасників", status)
        allowed_mentions = context.send.await_args.kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.everyone)
        self.assertFalse(allowed_mentions.users)
        self.assertFalse(allowed_mentions.roles)

    async def test_non_admin_cannot_request_runtime_status(self) -> None:
        context = SimpleNamespace(
            guild=object(),
            author=SimpleNamespace(
                guild_permissions=SimpleNamespace(administrator=False)
            ),
            send=AsyncMock(),
        )

        await self.cog.status_command.callback(self.cog, context)

        context.send.assert_awaited_once()
        self.assertIn(
            "administrators only",
            context.send.await_args.args[0],
        )
        self.assertEqual(context.send.await_args.kwargs["delete_after"], 8)

