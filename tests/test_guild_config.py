import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import guild_config


class GuildConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.data_dir_patcher = patch.object(guild_config, "DATA_DIR", root)
        self.database_patcher = patch.object(
            guild_config,
            "DATABASE_PATH",
            root / "moderation.sqlite3",
        )
        self.data_dir_patcher.start()
        self.database_patcher.start()
        self.addCleanup(self.data_dir_patcher.stop)
        self.addCleanup(self.database_patcher.stop)

    def test_channel_and_support_settings_persist_per_guild(self) -> None:
        first = guild_config.update_guild_config(
            100,
            rules_channel_id=1,
            chat_channel_id=2,
            content_channel_id=3,
            automod_channel_id=4,
        )
        updated = guild_config.update_guild_config(
            100,
            support_ticket_channel_id=5,
            support_category_id=6,
            support_role_id=7,
        )
        second = guild_config.update_guild_config(
            200,
            chat_channel_id=8,
            automod_channel_id=9,
        )

        self.assertEqual(first.rules_channel_id, 1)
        self.assertEqual(updated.content_channel_id, 3)
        self.assertEqual(updated.support_ticket_channel_id, 5)
        self.assertEqual(second.chat_channel_id, 8)
        self.assertEqual(second.rules_channel_id, None)
        self.assertEqual(
            guild_config.load_guild_configs(),
            {100: updated, 200: second},
        )

    def test_rejects_unknown_fields_and_invalid_ids(self) -> None:
        with self.assertRaises(ValueError):
            guild_config.update_guild_config(100, unknown_channel_id=1)
        with self.assertRaises(ValueError):
            guild_config.update_guild_config(100, rules_channel_id=0)


if __name__ == "__main__":
    unittest.main()
