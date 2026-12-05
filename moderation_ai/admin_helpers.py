from __future__ import annotations
import asyncio
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
import disnake

if TYPE_CHECKING:
    from cogs.admin import Admin


DATA_DIR = Path(__file__).resolve().parent.parent / "data"


DATABASE_PATH = DATA_DIR / "moderation.sqlite3"


MAX_REASON_LENGTH = 500


MAX_TIMEOUT_MINUTES = 28 * 24 * 60


MAX_ANALYSIS_MINUTES = 72 * 60


MAX_SCANNED_MESSAGES = 2000


MAX_SELECTED_MESSAGES = 300


FLOOD_WINDOW_SECONDS = 10


FLOOD_MESSAGE_LIMIT = 5


FLOOD_AUTOMOD_SUPPRESSION_SECONDS = 5 * 60


RULE_ALERT_COOLDOWN_SECONDS = 60


PROFANITY_WINDOW_SECONDS = 60


PROFANITY_LIMIT = 3


LINK_CONTEXT_WAIT_SECONDS = 6


LINK_CONTEXT_MESSAGE_LIMIT = 4


LINK_CONTEXT_SIGNAL_PREFIX = "[Контекст посилання]"


EMAIL_PATTERN = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")


PHONE_PATTERN = re.compile(r"(?<!\w)\+\d[\d\s().-]{6,}\d(?!\w)")


MENTION_PATTERN = re.compile(r"<@!?[0-9]{15,22}>")


DOMAIN_PATTERN = (
    r"(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,63}"
    r"(?::\d{1,5})?(?:/[^\s<>()]*)?"
)


URL_PATTERN = re.compile(
    r"(?:https?://|www\.)[^\s<>()]+|discord(?:app)?\.com/invite/[^\s<>()]+|"
    r"discord\.gg/[^\s<>()]+|(?<![\w@.-])" + DOMAIN_PATTERN,
    re.IGNORECASE,
)


GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")


PROFANITY_PATTERN = re.compile(
    r"(?<!\w)(?:бля(?:дь|ха|ть)?|сука|хуй\w*|пизд\w*|ёб\w*|еб\w*|"
    r"нахуй|fuck\w*|shit\w*|bitch\w*)(?!\w)",
    re.IGNORECASE,
)


IDENTITY_GROUP_PATTERN = re.compile(
    r"\b(?:національн\w*|национальн\w*|росіян\w*|россиян\w*|українц\w*|"
    r"украинц\w*|мігрант\w*|мигрант\w*|жінк\w*|женщин\w*|чоловік\w*|"
    r"мужчин\w*|євр(?:е[йїївямиях]|ейськ)\w*|"
    r"евре(?:й|и|ев|ям|ями|ях)\w*|еврейск\w*|мусульман\w*|"
    r"ром(?:и|ів|ам|ами|ах|ськ\w*)?|циган\w*|гей\w*|лесбіян\w*|"
    r"трансгендер\w*|інвалід\w*|инвалид\w*)\b",
    re.IGNORECASE,
)


DISCRIMINATION_HOSTILITY_PATTERN = re.compile(
    r"\b(?:ненавид\w*|гнати\w*|вигнати\w*|изгнать\w*|нижч\w*|низш\w*|"
    r"неповноцін\w*|неполноцен\w*|знищ\w*|уничтож\w*|заборонити\w*|"
    r"запретить\w*|туп(?:ий|а|е|і|ого|ому|ою|им|ими|их|ой|ая|ое|ые|ую|ым|ых))\b",
    re.IGNORECASE,
)


TARGETED_INSULT_PATTERN = re.compile(
    r"\b(?:ти|ви|тебе|тобі|вас|ты|тебя)\b[^\n]{0,40}\b"
    r"(?:дебіл\w*|дебил\w*|ідіот\w*|идиот\w*|кретин\w*|"
    r"мудак\w*|урод\w*)\b",
    re.IGNORECASE,
)


PERSONAL_THREAT_PATTERN = re.compile(
    r"\b(?:знайду|найду|отыщу)\b[^\n]{0,40}\b(?:де|где)\b[^\n]{0,20}"
    r"\b(?:ти|ты)\b[^\n]{0,20}\b(?:живеш|живёшь|живешь)\b|"
    r"\b(?:знаю|узнаю)\b[^\n]{0,30}\bгде\b[^\n]{0,15}"
    r"\b(?:ты|тебя)\b[^\n]{0,20}\b(?:живёшь|живешь)\b",
    re.IGNORECASE,
)


IMPERSONATION_PATTERN = re.compile(
    r"\b(?:я|ми)\s+(?:(?:тут|здесь)\s+)?"
    r"(?:адмін(?:істратор)?|модератор|мод|admin|moderator)\b|"
    r"\b(?:я|ми)\s+(?:представляю|представляємо)\s+адміністрац\w*|"
    r"\b(?:i am|i['’]m)\s+(?:an?\s+)?(?:admin|moderator|mod)\b",
    re.IGNORECASE,
)


AUTOMOD_APPROVE_CUSTOM_ID = "atlasbot:automod:approve"


AUTOMOD_TIMEOUT_CUSTOM_ID = "atlasbot:automod:timeout"


AUTOMOD_REJECT_CUSTOM_ID = "atlasbot:automod:reject"


AUTOMOD_BAN_CUSTOM_ID = "atlasbot:automod:ban"


DISCORD_MESSAGE_LIMIT = 2000


logger = logging.getLogger(__name__)


def split_discord_message(content: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    chunks: list[str] = []
    while len(content) > limit:
        newline_index = content.rfind("\n", 0, limit + 1)
        end = newline_index + 1 if newline_index > 0 else limit
        chunks.append(content[:end])
        content = content[end:]
    if content:
        chunks.append(content)
    return chunks


def analysis_period_minutes(hours: int, minutes: int) -> int | None:
    if not 0 <= hours <= 72 or not 0 <= minutes <= 59:
        return None
    total_minutes = hours * 60 + minutes
    if not 1 <= total_minutes <= MAX_ANALYSIS_MINUTES:
        return None

    return total_minutes


def sanitize_moderation_content(content: str) -> str:
    content = EMAIL_PATTERN.sub("[email приховано]", content)
    content = PHONE_PATTERN.sub("[номер телефону приховано]", content)
    return MENTION_PATTERN.sub("[згадка користувача]", content)


def sanitize_automod_content(content: str) -> str:
    content = sanitize_moderation_content(content)
    content = URL_PATTERN.sub("[посилання приховано]", content)
    content = content.replace("@everyone", "@\u200beveryone")
    return content.replace("@here", "@\u200bhere")


def detect_automod_candidates(content: str) -> dict[str, list[str]]:
    candidates: dict[str, list[str]] = {}
    if (
        TARGETED_INSULT_PATTERN.search(content)
        or PERSONAL_THREAT_PATTERN.search(content)
    ):
        candidates["1.1"] = [
            "Виявлено можливу особисту образу або погрозу; потрібна оцінка контексту."
        ]
    if extract_non_gif_links(content):
        candidates["1.4"] = [
            "У повідомленні виявлено посилання, яке не схоже на GIF."
        ]
    sensitive_types = []
    if EMAIL_PATTERN.search(content):
        sensitive_types.append("email")
    if PHONE_PATTERN.search(content):
        sensitive_types.append("телефон")
    if sensitive_types:
        candidates["1.5"] = [
            "Локальний детектор виявив можливі приватні дані типу "
            + ", ".join(sensitive_types)
            + "; значення замасковано."
        ]
    if (
        IDENTITY_GROUP_PATTERN.search(content)
        and DISCRIMINATION_HOSTILITY_PATTERN.search(content)
    ):
        candidates["1.3"] = [
            "Виявлено згадку про групу людей разом із потенційно ворожим формулюванням."
        ]
    if IMPERSONATION_PATTERN.search(content):
        candidates["1.9"] = [
            "Повідомлення може містити заяву про представництво адміністрації."
        ]
    return candidates


def count_profanity_matches(content: str) -> int:
    return sum(1 for _ in PROFANITY_PATTERN.finditer(content))


def extract_non_gif_links(content: str) -> list[str]:
    links = []
    for match in URL_PATTERN.finditer(content):
        link = match.group(0).rstrip(".,!?;:)>]")
        if _is_gif_link(link):
            continue
        links.append(link)
    return links


def _is_gif_link(link: str) -> bool:
    link = link.rstrip(".,!?;:)>]")
    parsed = urlsplit(link if "://" in link else f"https://{link}")
    hostname = (parsed.hostname or "").lower()
    is_gif_provider = any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in GIF_HOSTS
    )
    return is_gif_provider or parsed.path.lower().endswith(".gif")


async def collect_link_context(message: disnake.Message) -> list[str]:
    await asyncio.sleep(LINK_CONTEXT_WAIT_SECONDS)
    try:
        before_messages = [
            item
            async for item in message.channel.history(
                limit=LINK_CONTEXT_MESSAGE_LIMIT,
                before=message,
            )
        ]
        after_messages = [
            item
            async for item in message.channel.history(
                limit=LINK_CONTEXT_MESSAGE_LIMIT,
                after=message,
                oldest_first=True,
            )
        ]
    except disnake.HTTPException:
        logger.exception(
            "Не вдалося отримати контекст посилання "
            "(guild_id=%s, channel_id=%s, message_id=%s)",
            message.guild.id,
            message.channel.id,
            message.id,
        )
        return [
            f"{LINK_CONTEXT_SIGNAL_PREFIX} Контекст не отримано через помилку Discord API."
        ]

    context_signals = []
    for direction, surrounding_messages in (
        ("до", reversed(before_messages)),
        ("після", after_messages),
    ):
        for surrounding_message in surrounding_messages:
            excerpt = sanitize_automod_content(
                surrounding_message.content.strip()
            )
            if surrounding_message.attachments:
                excerpt = (
                    f"{excerpt}\n[Вкладень: "
                    f"{len(surrounding_message.attachments)}]"
                ).strip()
            if not excerpt:
                excerpt = "[повідомлення без тексту]"
            context_signals.append(
                f"{LINK_CONTEXT_SIGNAL_PREFIX} Контекст розмови {direction} "
                "посилання (не доказ; не приписувати автору посилання): "
                f"{excerpt[:300]}"
            )
    return context_signals


def has_media_content(message: disnake.Message) -> bool:
    if message.attachments or message.stickers:
        return True
    if any(
        _is_gif_link(match.group(0))
        for match in URL_PATTERN.finditer(message.content)
    ):
        return True
    for embed in message.embeds:
        if str(getattr(embed, "type", "")).lower() in {"image", "gifv"}:
            return True
        if any(
            getattr(getattr(embed, attribute, None), "url", None)
            for attribute in ("image", "thumbnail", "video")
        ):
            return True
    return False


def is_support_ticket_channel(channel: disnake.abc.GuildChannel | disnake.Thread) -> bool:
    channel = getattr(channel, "parent", None) or channel
    topic = getattr(channel, "topic", None)
    return isinstance(topic, str) and topic.startswith("atlasbot-ticket:")


def automod_scope_channel_id(channel: disnake.abc.GuildChannel | disnake.Thread) -> int:
    return getattr(channel, "parent_id", None) or channel.id


class AutomodReviewView(disnake.ui.View):
    def __init__(
        self,
        cog: "Admin",
        actions: set[str] | None = None,
        timeout_minutes: int | None = None,
        include_ban: bool = False,
        ban_only: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        allowed_actions = {"warning", "timeout"} if actions is None else actions
        for item in list(self.children):
            if (
                item.custom_id == AUTOMOD_BAN_CUSTOM_ID
                and not include_ban
            ) or (
                ban_only and item.custom_id != AUTOMOD_BAN_CUSTOM_ID
            ):
                self.remove_item(item)
                continue
            if item.custom_id == AUTOMOD_APPROVE_CUSTOM_ID:
                item.disabled = "warning" not in allowed_actions
            elif item.custom_id == AUTOMOD_TIMEOUT_CUSTOM_ID:
                item.disabled = "timeout" not in allowed_actions
                if timeout_minutes is not None:
                    item.label = f"Таймаут {timeout_minutes} хв"
            elif item.custom_id == AUTOMOD_BAN_CUSTOM_ID:
                item.disabled = not include_ban
            elif ban_only:
                self.remove_item(item)

    @disnake.ui.button(
        label="Видати варн",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_APPROVE_CUSTOM_ID,
    )
    async def approve(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="warning")

    @disnake.ui.button(
        label="Таймаут",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_TIMEOUT_CUSTOM_ID,
    )
    async def timeout_action(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="timeout")

    @disnake.ui.button(
        label="Відхилити",
        style=disnake.ButtonStyle.secondary,
        custom_id=AUTOMOD_REJECT_CUSTOM_ID,
    )
    async def reject(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod(inter, action="dismiss")

    @disnake.ui.button(
        label="Заблокувати (3 варни)",
        style=disnake.ButtonStyle.danger,
        custom_id=AUTOMOD_BAN_CUSTOM_ID,
    )
    async def ban_action(
        self,
        _button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        await self.cog.review_automod_ban(inter)
