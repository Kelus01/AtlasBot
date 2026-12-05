"""Спільний шлюз запитів до OpenAI-сумісного AI API."""

import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    OpenAI,
    OpenAIError,
)

from ai_usage import reserve_ai_attempt


ROOT_DIR = Path(__file__).resolve().parent
RETRY_DELAYS = (1.0, 2.5)
RETRYABLE_STATUS_CODES = {429, 503}
logger = logging.getLogger(__name__)

load_dotenv(ROOT_DIR / ".env")


ErrorKind = Literal[
    "configuration",
    "timeout",
    "connection",
    "rate_limit",
    "unavailable",
    "http",
    "request",
]


@dataclass(frozen=True)
class AISettings:
    base_url: str
    api_key: str
    timeout: float


class AIGatewayError(Exception):
    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        status_code: int | None = None,
        setting: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.setting = setting


def load_ai_settings(*, default_timeout: float = 30.0) -> AISettings:
    base_url = os.getenv("LLM_BASE_URL", "").strip()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not base_url or not api_key:
        missing = "LLM_BASE_URL" if not base_url else "LLM_API_KEY"
        logger.error("AI gateway: не задано змінну середовища %s", missing)
        raise AIGatewayError(
            "configuration",
            f"Не задано {missing}.",
            setting=missing,
        )

    try:
        timeout = float(os.getenv("LLM_TIMEOUT", str(default_timeout)))
    except ValueError as exc:
        logger.error("AI gateway: некоректне значення LLM_TIMEOUT")
        raise AIGatewayError(
            "configuration",
            "Налаштування AI мають некоректний формат.",
            setting="LLM_TIMEOUT",
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        logger.error("AI gateway: LLM_TIMEOUT має бути додатним числом")
        raise AIGatewayError(
            "configuration",
            "Налаштування AI мають некоректний формат.",
            setting="LLM_TIMEOUT",
        )

    return AISettings(base_url=base_url, api_key=api_key, timeout=timeout)


def _log_retry(operation: str, attempt: int, delay: float, reason: str) -> None:
    logger.warning(
        "AI gateway: повтор запиту | operation=%s | attempt=%d/%d | "
        "delay=%.1f c | reason=%s",
        operation,
        attempt + 1,
        len(RETRY_DELAYS) + 1,
        delay,
        reason,
    )
    time.sleep(delay)


def create_chat_completion(
    *,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    operation: str,
    default_timeout: float = 30.0,
    response_format: dict[str, str] | None = None,
    settings: AISettings | None = None,
    before_attempt: Callable[[], None] | None = None,
) -> Any:
    if before_attempt is None:
        before_attempt = reserve_ai_attempt
    config = settings or load_ai_settings(default_timeout=default_timeout)
    client = OpenAI(
        base_url=config.base_url,
        api_key=config.api_key,
        timeout=config.timeout,
        max_retries=0,
    )
    request_options: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format is not None:
        request_options["response_format"] = response_format

    started = time.perf_counter()
    logger.info(
        "AI gateway: початок запиту | operation=%s | model=%s",
        operation,
        model,
    )
    for attempt in range(len(RETRY_DELAYS) + 1):
        if before_attempt is not None:
            before_attempt()
        try:
            response = client.chat.completions.create(**request_options)
        except APITimeoutError as exc:
            if attempt < len(RETRY_DELAYS):
                _log_retry(operation, attempt, RETRY_DELAYS[attempt], "timeout")
                continue
            logger.error(
                "AI gateway: таймаут після повторів | operation=%s",
                operation,
            )
            raise AIGatewayError(
                "timeout",
                "Час очікування відповіді AI минув.",
            ) from exc
        except APIConnectionError as exc:
            if attempt < len(RETRY_DELAYS):
                _log_retry(operation, attempt, RETRY_DELAYS[attempt], "connection")
                continue
            logger.error(
                "AI gateway: помилка з'єднання після повторів | operation=%s",
                operation,
            )
            raise AIGatewayError(
                "connection",
                "Не вдалося з'єднатися з AI-сервісом.",
            ) from exc
        except APIStatusError as exc:
            if (
                exc.status_code in RETRYABLE_STATUS_CODES
                and attempt < len(RETRY_DELAYS)
            ):
                _log_retry(
                    operation,
                    attempt,
                    RETRY_DELAYS[attempt],
                    f"http_{exc.status_code}",
                )
                continue
            logger.error(
                "AI gateway: HTTP помилка | operation=%s | status=%s | code=%s",
                operation,
                exc.status_code,
                getattr(exc, "code", None),
            )
            if exc.status_code == 429:
                kind: ErrorKind = "rate_limit"
            elif exc.status_code == 503:
                kind = "unavailable"
            else:
                kind = "http"
            raise AIGatewayError(
                kind,
                "AI-сервіс не зміг виконати запит.",
                status_code=exc.status_code,
            ) from exc
        except OpenAIError as exc:
            logger.exception(
                "AI gateway: помилка SDK | operation=%s",
                operation,
            )
            raise AIGatewayError(
                "request",
                "AI-сервіс не зміг виконати запит.",
            ) from exc

        elapsed = round(time.perf_counter() - started, 3)
        logger.info(
            "AI gateway: запит успішний | operation=%s | model=%s | elapsed=%.3f c",
            operation,
            model,
            elapsed,
        )
        return response

    raise RuntimeError("AI gateway retry loop exited unexpectedly.")
