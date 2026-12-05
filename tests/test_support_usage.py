import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from ai_usage import AICallLimitError, reserve_ai_attempt
from db_utils import db_connection


KYIV = ZoneInfo("Europe/Kyiv")


class SupportUsageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database = Path(self.temp_dir.name) / "usage.sqlite3"
        self.now = datetime(2026, 12, 5, 12, 0, tzinfo=KYIV)

    def reserve(
        self,
        user_id: int | None,
        now: datetime | None = None,
        *,
        daily_limit: int = 2,
        cooldown_seconds: int = 10,
    ) -> None:
        reserve_ai_attempt(
            user_id,
            now=now or self.now,
            daily_limit=daily_limit,
            cooldown_seconds=cooldown_seconds,
            check_cooldown=user_id is not None,
            database=self.database,
        )

    def test_enforces_user_cooldown_and_daily_global_limit(self) -> None:
        self.reserve(1)

        with self.assertRaises(AICallLimitError) as cooldown:
            self.reserve(1)
        self.assertEqual(cooldown.exception.kind, "cooldown")

        self.reserve(None, self.now + timedelta(seconds=10))

        with self.assertRaises(AICallLimitError) as daily_limit:
            self.reserve(3, self.now + timedelta(seconds=20))
        self.assertEqual(daily_limit.exception.kind, "daily_limit")

    def test_daily_budget_resets_at_kyiv_midnight(self) -> None:
        self.reserve(1, daily_limit=1, cooldown_seconds=0)

        self.reserve(
            2,
            datetime(2026, 12, 6, 0, 0, tzinfo=KYIV),
            daily_limit=1,
            cooldown_seconds=0,
        )

    def test_database_helper_closes_connection_after_transaction(self) -> None:
        with db_connection(self.database) as connection:
            connection.execute("CREATE TABLE sample (value INTEGER)")
            connection.execute("INSERT INTO sample VALUES (1)")

        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


if __name__ == "__main__":
    unittest.main()
