import unittest

from cogs.admin import (
    analysis_period_minutes,
    sanitize_moderation_content,
    split_discord_message,
)
from moderation_ai.analyzer import (
    ModerationAIError,
    RULES_FILE,
    _extract_rule_ids,
    _validate_result,
    read_moderation_rules,
)
from moderation_ai.policy import scale_timeout_for_warnings


class ModerationResultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = {
            "summary": "Можливе порушення правил флуду.",
            "findings": [
                {
                    "participant": "P1",
                    "rule_id": "1.1",
                    "severity": "medium",
                    "reasoning": "Повторювані повідомлення.",
                    "evidence_ids": [1],
                    "recommendation": "warning",
                }
            ],
            "uncertainties": [],
        }
        self.valid_rule_ids = _extract_rule_ids(read_moderation_rules())

    def test_accepts_findings_with_selected_author_and_message_evidence(self) -> None:
        summary, findings, uncertainties, link_context = _validate_result(
            self.payload,
            {"P1", "P2"},
            {1: "P1", 2: "P2"},
            self.valid_rule_ids,
        )

        self.assertIn("флуду", summary)
        self.assertEqual(findings[0]["participant"], "P1")
        self.assertEqual(findings[0]["evidence_ids"], [1])
        self.assertEqual(findings[0]["recommendation"], "timeout")
        self.assertEqual(findings[0]["timeout_minutes"], 60)
        self.assertEqual(uncertainties, [])
        self.assertEqual(link_context, "not_applicable")

    def test_warning_rules_override_ai_timeout_recommendation(self) -> None:
        self.payload["findings"][0].update(
            rule_id="1.9",
            severity="high",
            recommendation="timeout",
        )

        _, findings, _, _ = _validate_result(
            self.payload,
            {"P1"},
            {1: "P1"},
            self.valid_rule_ids,
        )

        self.assertEqual(findings[0]["recommendation"], "warning")
        self.assertIsNone(findings[0]["timeout_minutes"])

    def test_uncertain_timeout_is_escalated_to_manual_review(self) -> None:
        self.payload["findings"][0].update(
            severity="uncertain",
            recommendation="timeout",
        )

        _, findings, _, _ = _validate_result(
            self.payload,
            {"P1"},
            {1: "P1"},
            self.valid_rule_ids,
        )

        self.assertEqual(findings[0]["recommendation"], "admin_review")
        self.assertIsNone(findings[0]["timeout_minutes"])

    def test_active_warnings_double_timeout_and_cap_it_at_three_hours(self) -> None:
        self.assertEqual(scale_timeout_for_warnings(15, 0), 15)
        self.assertEqual(scale_timeout_for_warnings(15, 1), 30)
        self.assertEqual(scale_timeout_for_warnings(15, 2), 60)
        self.assertEqual(scale_timeout_for_warnings(15, 3), 120)
        self.assertEqual(scale_timeout_for_warnings(15, 4), 180)
        self.assertEqual(scale_timeout_for_warnings(60, 1), 120)
        self.assertEqual(scale_timeout_for_warnings(180, 1), 180)

    def test_rejects_evidence_message_missing_from_sample(self) -> None:
        self.payload["findings"][0]["evidence_ids"] = [999]

        with self.assertRaisesRegex(ModerationAIError, "немає у вибірці"):
            _validate_result(
                self.payload,
                {"P1"},
                {1: "P1"},
                self.valid_rule_ids,
            )

    def test_rejects_finding_without_evidence_from_named_user(self) -> None:
        self.payload["findings"][0]["evidence_ids"] = [2]

        with self.assertRaisesRegex(ModerationAIError, "від вказаного учасника"):
            _validate_result(
                self.payload,
                {"P1", "P2"},
                {1: "P1", 2: "P2"},
                self.valid_rule_ids,
            )

    def test_rejects_rule_not_present_in_server_rules(self) -> None:
        self.payload["findings"][0]["rule_id"] = "9.99"

        with self.assertRaisesRegex(ModerationAIError, "невідоме правило"):
            _validate_result(
                self.payload,
                {"P1"},
                {1: "P1"},
                self.valid_rule_ids,
            )

    def test_missing_link_context_defaults_to_manual_review(self) -> None:
        payload = {
            "summary": "Оцінка посилання потребує перевірки.",
            "findings": [],
            "uncertainties": [],
        }

        _, _, _, link_context = _validate_result(
            payload,
            {"P1"},
            {1: "P1"},
            {"1.4"},
            link_context_applicable=True,
        )

        self.assertEqual(link_context, "unclear")

    def test_accepts_requested_link_context(self) -> None:
        payload = {
            "summary": "Посилання надіслано на прохання.",
            "findings": [],
            "uncertainties": [],
            "link_context": "requested",
        }

        _, _, _, link_context = _validate_result(
            payload,
            {"P1"},
            {1: "P1"},
            {"1.4"},
            link_context_applicable=True,
        )

        self.assertEqual(link_context, "requested")

    def test_sanitizes_common_private_identifiers_before_ai_analysis(self) -> None:
        sanitized = sanitize_moderation_content(
            "Напишіть на test@example.com або +380 50 123 45 67; <@123456789012345678>"
        )

        self.assertIn("[email приховано]", sanitized)
        self.assertIn("[номер телефону приховано]", sanitized)
        self.assertIn("[згадка користувача]", sanitized)

    def test_published_rules_source_is_same_file_used_for_analysis(self) -> None:
        published_rules = read_moderation_rules()
        self.assertEqual(published_rules, RULES_FILE.read_text(encoding="utf-8"))
        expected_rule_ids = {f"1.{number}" for number in range(1, 13)}
        self.assertEqual(self.valid_rule_ids, expected_rule_ids)
        self.assertNotIn("Вказівки ШІ", published_rules)
        self.assertNotIn("Рекомендація може бути лише", published_rules)
        self.assertIn("правил **1.2, 1.3, 1.9 та 1.11**", published_rules)
        self.assertIn("15 хвилин до 3 годин", published_rules)
        self.assertIn("подвоює базову тривалість таймауту", published_rules)
        self.assertIn("Три активні попередження", published_rules)

    def test_discord_rules_chunks_respect_limit_without_losing_text(self) -> None:
        content = ("Коротке правило.\n" * 250) + ("Довге правило " * 200)

        chunks = split_discord_message(content, limit=200)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 200 for chunk in chunks))
        self.assertEqual("".join(chunks), content)

    def test_analysis_period_accepts_hours_and_minutes_within_one_day(self) -> None:
        self.assertEqual(analysis_period_minutes(1, 0), 60)
        self.assertEqual(analysis_period_minutes(0, 15), 15)
        self.assertEqual(analysis_period_minutes(16, 35), 995)
        self.assertEqual(analysis_period_minutes(72, 0), 4320)
        self.assertIsNone(analysis_period_minutes(0, 0))
        self.assertIsNone(analysis_period_minutes(72, 1))
        self.assertIsNone(analysis_period_minutes(1, 60))


if __name__ == "__main__":
    unittest.main()
