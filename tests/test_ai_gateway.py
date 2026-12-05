import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openai import APIStatusError, APITimeoutError

from ai_gateway import AIGatewayError, create_chat_completion, load_ai_settings


class AIGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = {
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_API_KEY": "test-key",
            "LLM_TIMEOUT": "10",
        }

    def test_retries_timeout_and_uses_shared_client_configuration(self) -> None:
        completion = SimpleNamespace(choices=[])
        create = MagicMock(
            side_effect=[
                APITimeoutError(request=MagicMock()),
                completion,
            ]
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=create),
            )
        )
        reserved_attempts: list[None] = []

        with (
            patch.dict(os.environ, self.environment, clear=True),
            patch("ai_gateway.OpenAI", return_value=client) as openai_client,
            patch("ai_gateway.time.sleep") as sleep,
        ):
            result = create_chat_completion(
                model="test-model",
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0,
                max_tokens=20,
                operation="test",
                before_attempt=lambda: reserved_attempts.append(None),
            )

        self.assertIs(result, completion)
        openai_client.assert_called_once_with(
            base_url="https://llm.example/v1",
            api_key="test-key",
            timeout=10.0,
            max_retries=0,
        )
        self.assertEqual(create.call_count, 2)
        self.assertEqual(len(reserved_attempts), 2)
        sleep.assert_called_once_with(1.0)

    def test_rejects_non_positive_timeout(self) -> None:
        environment = {**self.environment, "LLM_TIMEOUT": "0"}

        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(AIGatewayError) as raised:
                load_ai_settings()

        self.assertEqual(raised.exception.kind, "configuration")
        self.assertEqual(raised.exception.setting, "LLM_TIMEOUT")

    def test_retries_temporary_http_status(self) -> None:
        completion = SimpleNamespace(choices=[])
        response = SimpleNamespace(
            request=MagicMock(),
            status_code=503,
            headers={},
        )
        create = MagicMock(
            side_effect=[
                APIStatusError("temporarily unavailable", response=response, body=None),
                completion,
            ]
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=create),
            )
        )

        with (
            patch.dict(os.environ, self.environment, clear=True),
            patch("ai_gateway.OpenAI", return_value=client),
            patch("ai_gateway.time.sleep") as sleep,
        ):
            result = create_chat_completion(
                model="test-model",
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0,
                max_tokens=20,
                operation="test",
                response_format={"type": "json_object"},
                before_attempt=lambda: None,
            )

        self.assertIs(result, completion)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(
            create.call_args.kwargs["response_format"],
            {"type": "json_object"},
        )
        sleep.assert_called_once_with(1.0)

    def test_gateway_uses_daily_budget_reserver_by_default(self) -> None:
        completion = SimpleNamespace(choices=[])
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=MagicMock(return_value=completion),
                ),
            )
        )

        with (
            patch.dict(os.environ, self.environment, clear=True),
            patch("ai_gateway.OpenAI", return_value=client),
            patch("ai_gateway.reserve_ai_attempt") as reserve,
        ):
            result = create_chat_completion(
                model="test-model",
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0,
                max_tokens=20,
                operation="test",
            )

        self.assertIs(result, completion)
        reserve.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
