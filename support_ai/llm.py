"""Gemini/OpenAI-сумісний помічник техпідтримки."""

import asyncio
import logging
import math
import os
import time
from pathlib import Path

from ai_gateway import AIGatewayError, create_chat_completion

from ai_usage import AICallLimitError, reserve_ai_attempt
from .docs import retrieve_official_docs


CONTEXT_FILE = Path(__file__).resolve().parent / "context.md"

logger = logging.getLogger(__name__)


class SupportAIError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _setting(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        logger.error("Помічник AI: не задано змінну середовища %s", name)
        raise SupportAIError("Помічник тимчасово не налаштований.")
    return value


def _number_setting(name: str, default: str, *, minimum: float) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise SupportAIError("Параметри помічника налаштовані некоректно.") from exc
    if not math.isfinite(value) or value < minimum:
        raise SupportAIError("Параметри помічника налаштовані некоректно.")
    return value


def _load_context() -> str:
    try:
        return CONTEXT_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        raise SupportAIError("Не вдалося завантажити базу знань.") from exc


def _call_model(
    question: str,
    history: list[dict[str, str]],
    user_id: int,
) -> tuple[str, str, float]:
    model = _setting("LLM_MODEL")
    logger.info(
        "AI: початок запиту | model=%s | question_chars=%d",
        model,
        len(question),
    )
    temperature = _number_setting("LLM_TEMPERATURE", "0.2", minimum=0)
    if temperature > 2:
        raise SupportAIError("Параметр temperature налаштований некоректно.")

    try:
        max_tokens = int(os.getenv("LLM_MAX_TOKENS", "600"))
    except ValueError as exc:
        raise SupportAIError("Параметр max_tokens налаштований некоректно.") from exc
    if max_tokens < 1:
        raise SupportAIError("Параметр max_tokens налаштований некоректно.")

    try:
        budget = int(os.getenv("LLM_TOKEN_BUDGET", "3000"))
    except ValueError as exc:
        raise SupportAIError("Бюджет токенів налаштований некоректно.") from exc
    if budget < 500:
        raise SupportAIError("Бюджет токенів налаштований некоректно.")

    history = list(history)
    context = _load_context()
    system_prompt = (
        "Ти — ШІ-асистент техпідтримки Minecraft-сервера Testia. "
        "Відповідай коротко та українською, спирайся на базу знань і не "
        "вигадуй дані. Спершу використовуй уже надану інформацію, став не "
        "більше двох уточнювальних питань за раз і пропонуй практичні "
        "безпечні кроки. Для проблем запуску, підключення чи вильотів "
        "з'ясовуй, чи є моди; якщо так — які саме, версію Minecraft і "
        "завантажувача. Якщо передано витяги з офіційної документації, "
        "використовуй їх лише коли вони стосуються проблеми та наведи "
        "відповідне посилання. Якщо витягів немає, не стверджуй, що "
        "перевірив документацію наживо. Не вигадуй URL і не радь "
        "ризикованих змін без резервної копії. "
        "Уважно враховуй усю передану історію чату, включно з відповідями "
        "в embed-повідомленнях. Перед кожним уточненням перевір, чи користувач "
        "вже відповів на це раніше. Вважай негативні відповіді (наприклад, "
        "«ще не пробував») повноцінною інформацією та не став те саме питання "
        "знову; запитай лише про результат нового кроку, який сам запропонував. "
        "Якщо не можеш допомогти, потрібна перевірка "
        "адміністратора або відповідь відсутня в базі знань, прямо порадь "
        "натиснути кнопку «Почекати адміністратора» під повідомленням. "
        "Обмежуй кожну відповідь приблизно 1500 символами. Нумеровані пункти "
        "розділяй окремими рядками, не обрізай питання всередині."
    )
    max_doc_chars = max(
        0,
        budget * 4 - len(system_prompt) - len(context) - len(question) - 400,
    )
    official_docs = retrieve_official_docs(
        question,
        history,
        max_chars=max_doc_chars,
    )
    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": system_prompt,
        },
        {
            "role": "user",
            "content": "Правила техпідтримки:\n\n<rules>\n" + context + "\n</rules>",
        },
    ]
    if official_docs:
        messages.append(
            {
                "role": "user",
                "content": (
                    "Релевантні витяги з офіційної документації:\n\n"
                    "<official_documentation>\n"
                    f"{official_docs}\n"
                    "</official_documentation>"
                ),
            }
        )

    question_message = {"role": "user", "content": question}
    fixed_tokens = sum(
        max(1, (len(message["content"]) + 3) // 4)
        for message in [*messages, question_message]
    )
    estimated_tokens = sum(
        max(1, (len(turn["content"]) + 3) // 4)
        for turn in history
    )
    while history and fixed_tokens + estimated_tokens > budget:
        removed = history.pop(0)
        estimated_tokens -= max(1, (len(removed["content"]) + 3) // 4)
    if fixed_tokens > budget:
        logger.warning(
            "AI: базовий контекст перевищує бюджет токенів | estimated=%d | budget=%d",
            fixed_tokens,
            budget,
        )
    messages.extend(history)
    messages.append(question_message)

    attempt_count = 0

    def reserve_attempt() -> None:
        nonlocal attempt_count
        try:
            reserve_ai_attempt(
                user_id,
                check_cooldown=attempt_count == 0,
            )
        except AICallLimitError as exc:
            raise SupportAIError(str(exc)) from exc
        except ValueError as exc:
            logger.exception("AI: некоректно налаштовані ліміти запитів")
            raise SupportAIError(
                "Ліміти помічника налаштовані некоректно."
            ) from exc
        attempt_count += 1

    started = time.perf_counter()
    try:
        completion = create_chat_completion(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            operation="support",
            before_attempt=reserve_attempt,
        )
    except SupportAIError:
        raise
    except AIGatewayError as exc:
        support_messages = {
            "configuration": "Помічник тимчасово не налаштований.",
            "timeout": "Час очікування відповіді минув.",
            "connection": "Не вдалося з'єднатися із сервісом AI.",
            "rate_limit": "Забагато запитів до AI-сервісу. Спробуйте трохи пізніше.",
            "unavailable": "Модель тимчасово перевантажена. Спробуйте ще раз через хвилину.",
            "http": "Сервіс AI тимчасово недоступний.",
            "request": "Сервіс AI тимчасово недоступний.",
        }
        message = support_messages[exc.kind]
        if exc.setting == "LLM_TIMEOUT":
            message = "Параметри помічника налаштовані некоректно."
        raise SupportAIError(message) from exc

    if not completion.choices:
        logger.error("AI: провайдер повернув порожній choices")
        raise SupportAIError("Модель не повернула відповідь.")
    choice = completion.choices[0]
    answer = choice.message.content
    logger.info(
        "AI: finish_reason=%r | prompt_tokens=%r",
        getattr(choice, "finish_reason", None),
        getattr(getattr(completion, "usage", None), "prompt_tokens", None),
    )
    if not isinstance(answer, str) or not answer.strip():
        logger.error("AI: провайдер повернув порожній або не текстовий answer")
        raise SupportAIError("Модель повернула порожню відповідь.")

    elapsed = round(time.perf_counter() - started, 3)
    logger.info(
        "AI: успішна відповідь | model=%s | elapsed=%.3f c | usage=%r",
        model,
        elapsed,
        getattr(completion, "usage", None),
    )
    return answer.strip(), model, elapsed


async def ask_support(
    question: str,
    history: list[dict[str, str]] | None = None,
    *,
    user_id: int,
) -> tuple[str, str, float]:
    """Викликати модель поза циклом event loop Discord."""
    return await asyncio.to_thread(_call_model, question, history or [], user_id)
