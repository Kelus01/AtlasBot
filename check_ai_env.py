import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv
from ai_gateway import (
    AIGatewayError,
    create_chat_completion,
    load_ai_settings,
)
from ai_usage import AICallLimitError


ROOT_DIR = Path(__file__).parent


def get_required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} не задано у .env")
    return value


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    load_dotenv(ROOT_DIR / ".env")

    try:
        model = get_required("LLM_MODEL")
        max_tokens = int(os.getenv("LLM_MAX_TOKENS", "600"))
        if max_tokens < 1:
            raise ValueError("LLM_MAX_TOKENS має бути додатним числом")
        settings = load_ai_settings()
    except (AIGatewayError, RuntimeError, ValueError) as exc:
        print(f"Конфігурація помилкова: {exc}")
        return

    print(f"Перевірка моделі: {model}")
    print(f"Ендпоінт: {settings.base_url}")
    print(f"Ключ задано: {'так' if settings.api_key else 'ні'}")
    started = time.perf_counter()
    try:
        response = create_chat_completion(
            model=model,
            messages=[
                {"role": "user", "content": "Відповідь одним словом: перевірка."}
            ],
            temperature=0,
            max_tokens=max_tokens,
            operation="configuration_check",
            settings=settings,
        )
        elapsed = round(time.perf_counter() - started, 3)
        answer = response.choices[0].message.content if response.choices else None
        finish_reason = response.choices[0].finish_reason if response.choices else None
        print("Перевірка успішна")
        print(f"Час: {elapsed:.3f} c")
        print(f"Модель: {model}")
        print(f"Відповідь: {answer}")
        print(f"Причина завершення: {finish_reason}")
        print(f"Usage: {getattr(response, 'usage', None)}")
    except AICallLimitError as exc:
        print(f"Ліміт запитів: {exc}")
    except AIGatewayError as exc:
        print(f"Помилка AI-запиту ({exc.kind}): {exc}")


if __name__ == "__main__":
    main()
