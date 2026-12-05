import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import support_ai.llm as support_llm
from support_ai.llm import _load_context


class SupportDocumentationTests(unittest.TestCase):
    def test_context_contains_official_forge_and_fabric_player_docs(self) -> None:
        context = _load_context()

        self.assertIn("https://docs.minecraftforge.net/en/latest/", context)
        self.assertIn("https://docs.fabricmc.net/players/", context)
        self.assertIn("відповідно до завантажувача", context)
        self.assertIn(
            "Якщо актуальні витяги не надані",
            context,
        )

    def test_live_document_excerpts_are_sent_to_the_ai_model(self) -> None:
        completion = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Перевірте цю інструкцію."),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=100),
        )

        def call_gateway(**kwargs: object) -> object:
            before_attempt = kwargs.get("before_attempt")
            if not callable(before_attempt):
                raise AssertionError("Gateway must reserve the model attempt.")
            before_attempt()
            return completion

        create_completion = MagicMock(side_effect=call_gateway)
        environment = {
            "LLM_MODEL": "test-model",
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_API_KEY": "test-key",
            "LLM_TIMEOUT": "10",
            "LLM_TEMPERATURE": "0.2",
            "LLM_MAX_TOKENS": "600",
            "LLM_TOKEN_BUDGET": "3000",
        }

        with patch.dict("os.environ", environment), patch.object(
            support_llm,
            "create_chat_completion",
            create_completion,
        ), patch.object(
            support_llm,
            "retrieve_official_docs",
            return_value="[Crash Reports] https://docs.fabricmc.net/players/troubleshooting/crash-reports",
        ), patch.object(
            support_llm,
            "reserve_ai_attempt",
        ) as reserve_call:
            answer, model, _ = support_llm._call_model(
                "Fabric mod crashes",
                [],
                42,
            )

        reserve_call.assert_called_once_with(
            42,
            check_cooldown=True,
        )
        sent_messages = create_completion.call_args.kwargs["messages"]
        documentation_message = next(
            message
            for message in sent_messages
            if "<official_documentation>" in message["content"]
        )
        self.assertIn("docs.fabricmc.net/players/troubleshooting/crash-reports", documentation_message["content"])
        self.assertEqual(answer, "Перевірте цю інструкцію.")
        self.assertEqual(model, "test-model")


if __name__ == "__main__":
    unittest.main()
