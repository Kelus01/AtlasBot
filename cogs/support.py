from __future__ import annotations

import asyncio
import logging
import sqlite3

import disnake
from disnake.ext import commands

from guild_config import (
    GuildConfig,
    load_guild_configs,
    update_guild_config,
)
from support_ai.llm import SupportAIError, ask_support


CREATE_TICKET_CUSTOM_ID = "atlasbot:create-ticket"
OPEN_TICKET_CUSTOM_ID = "atlasbot:close-ticket"
AI_ASSISTANT_CUSTOM_ID = "atlasbot:choose-ai"
ADMIN_ASSISTANT_CUSTOM_ID = "atlasbot:choose-admin"
MAX_OPEN_TICKETS_PER_USER = 3
SERVER_INFO_COMMANDS = {"!serverinfo", "!server-info"}
logger = logging.getLogger(__name__)
_ticket_creation_locks: dict[tuple[int, int], asyncio.Lock] = {}


def ticket_topic(owner_id: int, mode: str = "choice") -> str:
    return f"atlasbot-ticket:{owner_id}:mode:{mode}"


def parse_ticket_topic(topic: str | None) -> tuple[int | None, str]:
    if not topic or not topic.startswith("atlasbot-ticket:"):
        return None, "none"
    try:
        parts = topic.split(":")
        owner_id = int(parts[1])
        mode = "choice"
        if len(parts) >= 4 and parts[2] == "mode":
            mode = parts[3]
        return owner_id, mode
    except (IndexError, ValueError):
        return None, "none"


def open_tickets_for_user(
    category: disnake.CategoryChannel,
    owner_id: int,
) -> list[disnake.TextChannel]:
    return [
        channel
        for channel in category.text_channels
        if isinstance(channel, disnake.TextChannel)
        and parse_ticket_topic(channel.topic)[0] == owner_id
    ]


def message_history_content(message: disnake.Message) -> str:
    parts = [message.content.strip()] if message.content.strip() else []
    for embed in message.embeds:
        if embed.title:
            parts.append(embed.title.strip())
        if embed.description:
            parts.append(embed.description.strip())
        parts.extend(
            f"{field.name}: {field.value}"
            for field in embed.fields
            if field.name.strip() or field.value.strip()
        )
    return "\n".join(part for part in parts if part)[:3000]


class TicketModal(disnake.ui.Modal):
    def __init__(self, support: Support) -> None:
        self.support = support
        components = [
            disnake.ui.TextInput(
                label="Тема звернення",
                placeholder="Коротко опишіть, з чим потрібна допомога",
                custom_id="ticket_subject",
                style=disnake.TextInputStyle.short,
                max_length=100,
                required=True,
            ),
            disnake.ui.TextInput(
                label="Опис проблеми",
                placeholder="Що сталося? Коли це почалося? Як відтворити проблему?",
                custom_id="ticket_description",
                style=disnake.TextInputStyle.paragraph,
                max_length=1500,
                required=True,
            ),
        ]
        super().__init__(
            title="Створення тікету підтримки",
            custom_id="atlasbot:ticket-modal",
            components=components,
        )

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Цю дію можна виконувати лише на сервері.",
                ephemeral=True,
            )
            return

        await inter.response.defer(ephemeral=True)

        config = self.support.guild_configs.get(guild.id)
        if (
            config is None
            or config.support_category_id is None
            or config.support_role_id is None
        ):
            await inter.edit_original_response(
                "Техпідтримка не налаштована. Попросіть адміністратора виконати /setup-support."
            )
            return
        category = guild.get_channel(config.support_category_id)
        if not isinstance(category, disnake.CategoryChannel):
            await inter.edit_original_response(
                "Категорію тікетів не знайдено. Попросіть адміністратора перевірити /setup-support."
            )
            return
        support_role = guild.get_role(config.support_role_id)
        if support_role is None:
            await inter.edit_original_response(
                "Роль техпідтримки не знайдено. Попросіть адміністратора перевірити /setup-support."
            )
            return

        subject = inter.text_values["ticket_subject"].strip()
        description = inter.text_values["ticket_description"].strip()

        overwrites = {
            guild.default_role: disnake.PermissionOverwrite(view_channel=False),
            inter.author: disnake.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
            ),
            support_role: disnake.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
            ),
            guild.me: disnake.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_channels=True,
            ),
        }

        creation_lock = _ticket_creation_locks.setdefault(
            (guild.id, inter.author.id),
            asyncio.Lock(),
        )
        async with creation_lock:
            open_tickets = open_tickets_for_user(category, inter.author.id)
            if len(open_tickets) >= MAX_OPEN_TICKETS_PER_USER:
                await inter.edit_original_response(
                    "У вас уже відкрито максимально дозволену кількість "
                    f"тікетів ({MAX_OPEN_TICKETS_PER_USER}). Закрийте один, "
                    "щоб створити новий."
                )
                return

            try:
                ticket_channel = await guild.create_text_channel(
                    name=f"ticket-{inter.author.id}",
                    category=category,
                    topic=ticket_topic(inter.author.id, "choice"),
                    overwrites=overwrites,
                    reason=f"Тікет підтримки для {inter.author}",
                )
            except disnake.HTTPException as error:
                await inter.edit_original_response(
                    f"Не вдалося створити канал тікету: {error}"
                )
                return

        embed = disnake.Embed(
            title=f"Тікет: {subject}",
            description=description,
            colour=disnake.Colour.blue(),
        )
        embed.add_field(
            name="Користувач",
            value=inter.author.mention,
            inline=True,
        )
        embed.add_field(
            name="Статус",
            value="Очікує відповіді",
            inline=True,
        )
        greeting_embed = disnake.Embed(
            title="Тікет техпідтримки відкрито",
            description=(
                f"{inter.author.mention}, як вам краще продовжити звернення?"
            ),
            colour=disnake.Colour.green(),
        )
        greeting_embed.set_footer(text="AtlasBot • Оберіть спосіб підтримки")
        await ticket_channel.send(
            content=f"{inter.author.mention}",
            embed=embed,
        )
        await ticket_channel.send(
            embed=greeting_embed,
            view=SupportChoiceView(),
        )
        await inter.edit_original_response(
            content=f"Тікет створено: {ticket_channel.mention}"
        )


class CreateTicketView(disnake.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            disnake.ui.Button(
                label="Створити тікет",
                style=disnake.ButtonStyle.primary,
                emoji="🎫",
                custom_id=CREATE_TICKET_CUSTOM_ID,
            )
        )

    async def on_error(
        self,
        error: Exception,
        item: disnake.ui.Item,
        inter: disnake.MessageInteraction,
    ) -> None:
        await inter.followup.send(
            "Сталася помилка при обробці кнопки.",
            ephemeral=True,
        )


class CloseTicketView(disnake.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            disnake.ui.Button(
                label="Закрити тікет",
                style=disnake.ButtonStyle.danger,
                emoji="🔒",
                custom_id=OPEN_TICKET_CUSTOM_ID,
            )
        )


class SupportChoiceView(disnake.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            disnake.ui.Button(
                label="Спілкуватись з ШІ-асистентом",
                style=disnake.ButtonStyle.primary,
                emoji="🤖",
                custom_id=AI_ASSISTANT_CUSTOM_ID,
            )
        )
        self.add_item(
            disnake.ui.Button(
                label="Почекати адміністратора",
                style=disnake.ButtonStyle.secondary,
                emoji="👤",
                custom_id=ADMIN_ASSISTANT_CUSTOM_ID,
            )
        )
        self.add_item(
            disnake.ui.Button(
                label="Закрити тікет",
                style=disnake.ButtonStyle.danger,
                emoji="🔒",
                custom_id=OPEN_TICKET_CUSTOM_ID,
            )
        )


class AIResponseView(disnake.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(
            disnake.ui.Button(
                label="Почекати адміністратора",
                style=disnake.ButtonStyle.secondary,
                emoji="👤",
                custom_id=ADMIN_ASSISTANT_CUSTOM_ID,
            )
        )
        self.add_item(
            disnake.ui.Button(
                label="Закрити тікет",
                style=disnake.ButtonStyle.danger,
                emoji="🔒",
                custom_id=OPEN_TICKET_CUSTOM_ID,
            )
        )


class Support(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.guild_configs: dict[int, GuildConfig] = load_guild_configs()
        self._panel_checked: set[int] = set()

    async def cog_load(self) -> None:
        self.bot.add_view(CreateTicketView())
        self.bot.add_view(CloseTicketView())
        self.bot.add_view(SupportChoiceView())
        self.bot.add_view(AIResponseView())

    def ticket_panel_embed(self) -> disnake.Embed:
        embed = disnake.Embed(
            title="Техпідтримка Minecraft-сервера Atlas",
            description="Зустріли проблему на сервері або у грі?",
            colour=disnake.Colour.dark_green(),
        )
        embed.add_field(
            name="Проблема з сервером",
            value="Розкажіть про помилку при вході, лаги або відключення.",
            inline=False,
        )
        embed.add_field(
            name="Скарга або порушення",
            value="Опишіть обставини та прикріпіть відео, скриншоти або інші докази.",
            inline=False,
        )
        embed.add_field(
            name="Пропозиція для проекту",
            value="Поділіться ідеєю покращення серверів або ігрового процесу.",
            inline=False,
        )
        embed.add_field(
            name="Як створити тікет",
            value=(
                "Щоб створити тікет, натисніть кнопку «Створити тікет». "
                "Потім оберіть ШІ-асистента або очікування адміністратора. "
                f"Можна мати до {MAX_OPEN_TICKETS_PER_USER} відкритих тікетів одночасно."
            ),
            inline=False,
        )
        embed.set_footer(text="Atlas • Техпідтримка Minecraft-сервера")
        return embed

    def server_info_embed(self) -> disnake.Embed:
        embed = disnake.Embed(
            title="Інформація про сервер Testia",
            colour=disnake.Colour.dark_green(),
            description="Приєднуйся до гри та пригод на Testia!",
        )
        embed.add_field(name="Назва", value="Testia", inline=True)
        embed.add_field(name="IP-адреса", value="`mc.testia.net`", inline=True)
        embed.add_field(name="Версія Minecraft", value="`1.21.6`", inline=True)
        embed.add_field(
            name="Моди",
            value=(
                "Обов'язкових модів немає — можна грати без них. "
                "За бажанням дозволені моди-помічники, наприклад Litematica. "
                "Для інших модів дотримуйся правил сервера."
            ),
            inline=False,
        )
        return embed

    async def send_server_info(self, message: disnake.Message) -> None:
        if message.guild is None or not message.author.guild_permissions.manage_guild:
            return
        if not isinstance(message.channel, disnake.TextChannel):
            return

        await message.channel.send(embed=self.server_info_embed())
        try:
            await message.delete()
        except disnake.Forbidden:
            logger.exception(
                "Не вдалося видалити виклик !serverinfo; "
                "боту потрібен дозвіл Manage Messages у каналі %s",
                message.channel.id,
            )
        except disnake.HTTPException:
            logger.exception(
                "Помилка Discord API під час видалення виклику !serverinfo"
            )

    async def ensure_ticket_panel(self) -> None:
        for guild in self.bot.guilds:
            if guild.id in self._panel_checked:
                continue
            self._panel_checked.add(guild.id)
            config = self.guild_configs.get(guild.id)
            if config is None or config.support_ticket_channel_id is None:
                continue

            channel = guild.get_channel(config.support_ticket_channel_id)
            if not isinstance(channel, disnake.TextChannel):
                continue

            async for message in channel.history(limit=50):
                if message.author.id == self.bot.user.id and any(
                    component.custom_id == CREATE_TICKET_CUSTOM_ID
                    for row in message.components
                    for component in row.children
                ):
                    break
            else:
                await channel.send(
                    embed=self.ticket_panel_embed(),
                    view=CreateTicketView(),
                )

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message) -> None:
        if message.author.bot:
            return
        if not isinstance(message.channel, disnake.TextChannel):
            return
        if message.content.strip().lower() in SERVER_INFO_COMMANDS:
            await self.send_server_info(message)
            return

        owner_id, mode = parse_ticket_topic(message.channel.topic)
        if owner_id is None:
            return
        if mode != "ai":
            return
        if not message.content.strip():
            return

        history: list[dict[str, str]] = []
        async for previous in message.channel.history(limit=20, before=message):
            content = message_history_content(previous)
            if not content:
                continue
            role = "assistant" if previous.author.bot else "user"
            history.append({"role": role, "content": content})
        history.reverse()

        async with message.channel.typing():
            try:
                answer, model, elapsed = await ask_support(
                    message.content,
                    history,
                    user_id=message.author.id,
                )
            except SupportAIError as error:
                await message.reply(error.message, mention_author=False)
                return
            except Exception:
                await message.reply(
                    "Сталася неочікувана помилка при зверненні до помічника.",
                    mention_author=False,
                )
                return

        embed = disnake.Embed(
            description=answer,
            colour=disnake.Colour.blurple(),
        )
        embed.set_footer(text=f"ШІ-асистент • {model} • {elapsed:.3f} c")
        await message.reply(embed=embed, mention_author=True, view=AIResponseView())

    async def start_ai_support(
        self,
        inter: disnake.MessageInteraction,
    ) -> None:
        channel = inter.channel
        if not isinstance(channel, disnake.TextChannel):
            await inter.response.send_message(
                "Цю дію можна виконувати лише всередині тікету.",
                ephemeral=True,
            )
            return

        owner_id, _ = parse_ticket_topic(channel.topic)
        if owner_id is None:
            await inter.response.send_message(
                "Не вдалося визначити тікет.",
                ephemeral=True,
            )
            return
        if inter.author.id != owner_id:
            await inter.response.send_message(
                "Спосіб підтримки може обрати лише автор тікету.",
                ephemeral=True,
            )
            return

        await channel.edit(topic=ticket_topic(owner_id, "ai"))

        initial_request = ""
        async for message in channel.history(limit=20):
            if message.author.bot and message.embeds:
                embed = message.embeds[0]
                if embed.title and embed.title.startswith("Тікет:"):
                    initial_request = (
                        f"{embed.title}\n{embed.description or ''}"
                    )
                    break

        await inter.response.defer(ephemeral=True)
        async with channel.typing():
            try:
                answer, model, elapsed = await ask_support(
                    (
                        "Користувач створив тікет і обрав ШІ-асистента. "
                        "Проаналізуй опис тікету та почни діалог:\n"
                        f"{initial_request}"
                    ),
                    user_id=inter.author.id,
                )
            except SupportAIError as error:
                await channel.send(
                    embed=disnake.Embed(
                        title="ШІ-асистент тимчасово недоступний",
                        description=error.message,
                        colour=disnake.Colour.red(),
                    ),
                    view=AIResponseView(),
                )
                await inter.edit_original_response(
                    content="Спроба звернення до ШІ-асистента виконана."
                )
                return

        embed = disnake.Embed(
            title="ШІ-асистент",
            description=answer,
            colour=disnake.Colour.blurple(),
        )
        embed.set_footer(text=f"{model} • {elapsed:.3f} c")
        await channel.send(
            embed=embed,
            view=AIResponseView(),
        )
        await inter.edit_original_response(
            content="ШІ-асистент почав діалог."
        )

    async def wait_for_admin(
        self,
        inter: disnake.MessageInteraction,
    ) -> None:
        channel = inter.channel
        if not isinstance(channel, disnake.TextChannel):
            await inter.response.send_message(
                "Цю дію можна виконувати лише всередині тікету.",
                ephemeral=True,
            )
            return

        owner_id, _ = parse_ticket_topic(channel.topic)
        if owner_id is None:
            await inter.response.send_message(
                "Не вдалося визначити тікет.",
                ephemeral=True,
            )
            return
        if inter.author.id != owner_id:
            await inter.response.send_message(
                "Цей вибір може зробити лише автор тікету.",
                ephemeral=True,
            )
            return

        await channel.edit(topic=ticket_topic(owner_id, "human"))

        config = self.guild_configs.get(inter.guild.id) if inter.guild else None
        support_role = (
            inter.guild.get_role(config.support_role_id)
            if inter.guild and config and config.support_role_id
            else None
        )
        role_mention = support_role.mention if support_role else "Адміністраціє"
        embed = disnake.Embed(
            title="Очікування адміністратора",
            description=(
                f"{role_mention}, у тікеті потрібна допомога людини. "
                "ШІ-асистент більше не буде відповідати на повідомлення цього каналу."
            ),
            colour=disnake.Colour.orange(),
        )
        embed.set_footer(text="AtlasBot • Режим очікування")
        await inter.response.send_message(
            embed=embed,
            view=CloseTicketView(),
        )

    async def close_ticket(
        self,
        inter: disnake.MessageInteraction,
    ) -> None:
        channel = inter.channel
        if not isinstance(channel, disnake.TextChannel):
            await inter.response.send_message(
                "Цю команду можна використовувати лише всередині тікету.",
                ephemeral=True,
            )
            return

        owner_id, _ = parse_ticket_topic(channel.topic)

        can_close = (
            inter.author.id == owner_id
            or inter.author.guild_permissions.manage_channels
        )
        if not can_close:
            await inter.response.send_message(
                "Закрити тікет можуть лише його автор або модератор.",
                ephemeral=True,
            )
            return

        await inter.response.send_message(
            "Тікет закривається..."
        )
        await channel.delete(reason=f"Тікет закрито користувачем {inter.author}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.ensure_ticket_panel()

    @commands.slash_command(
        name="setup-support",
        description="Налаштувати канали та роль техпідтримки",
        default_member_permissions=disnake.Permissions(manage_guild=True),
    )
    async def setup_support(
        self,
        inter: disnake.ApplicationCommandInteraction,
        ticket_channel: disnake.TextChannel,
        ticket_category: disnake.CategoryChannel,
        support_role: disnake.Role,
    ) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.manage_guild:
            await inter.response.send_message(
                "Для налаштування техпідтримки потрібен дозвіл Manage Server.",
                ephemeral=True,
            )
            return
        if support_role.id == guild.default_role.id:
            await inter.response.send_message(
                "Для тікетів виберіть окрему роль підтримки, не @everyone.",
                ephemeral=True,
            )
            return
        if (
            ticket_channel.guild.id != guild.id
            or ticket_category.guild.id != guild.id
            or support_role.guild.id != guild.id
        ):
            await inter.response.send_message(
                "Канал, категорія та роль мають належати цьому серверу.",
                ephemeral=True,
            )
            return
        try:
            config = update_guild_config(
                guild.id,
                support_ticket_channel_id=ticket_channel.id,
                support_category_id=ticket_category.id,
                support_role_id=support_role.id,
            )
        except sqlite3.Error:
            logger.exception(
                "Не вдалося зберегти налаштування техпідтримки (guild_id=%s)",
                guild.id,
            )
            await inter.response.send_message(
                "Не вдалося зберегти налаштування. Перевірте журнал бота.",
                ephemeral=True,
            )
            return

        self.guild_configs[guild.id] = config
        self._panel_checked.discard(guild.id)
        await inter.response.send_message(
            "Техпідтримку налаштовано:\n"
            f"• Панель тікетів: {ticket_channel.mention}\n"
            f"• Категорія приватних тікетів: {ticket_category.name}\n"
            f"• Роль підтримки: {support_role.mention}\n"
            "Тепер виконайте /ticket-panel, щоб опублікувати панель.",
            ephemeral=True,
        )

    @commands.slash_command(
        name="ticket-panel",
        description="Відправити повідомлення для створення тікетів",
        default_member_permissions=disnake.Permissions(manage_guild=True),
    )
    async def ticket_panel(
        self,
        inter: disnake.ApplicationCommandInteraction,
    ) -> None:
        guild = inter.guild
        if guild is None:
            await inter.response.send_message(
                "Команду можна використовувати лише на сервері.",
                ephemeral=True,
            )
            return
        if not inter.author.guild_permissions.manage_guild:
            await inter.response.send_message(
                "Для публікації панелі потрібен дозвіл Manage Server.",
                ephemeral=True,
            )
            return
        config = self.guild_configs.get(guild.id)
        if config is None or config.support_ticket_channel_id is None:
            await inter.response.send_message(
                "Техпідтримка не налаштована. Спочатку виконайте /setup-support.",
                ephemeral=True,
            )
            return
        channel = guild.get_channel(config.support_ticket_channel_id)
        if not isinstance(channel, disnake.TextChannel):
            await inter.response.send_message(
                "Не знайдено канал для створення тікетів.",
                ephemeral=True,
            )
            return

        await channel.send(
            embed=self.ticket_panel_embed(),
            view=CreateTicketView(),
        )
        await inter.response.send_message(
            f"Панель тікетів відправлено в {channel.mention}.",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_button_click(
        self,
        inter: disnake.MessageInteraction,
    ) -> None:
        if inter.component.custom_id == CREATE_TICKET_CUSTOM_ID:
            await inter.response.send_modal(modal=TicketModal(self))
        elif inter.component.custom_id == OPEN_TICKET_CUSTOM_ID:
            await self.close_ticket(inter)
        elif inter.component.custom_id == AI_ASSISTANT_CUSTOM_ID:
            await self.start_ai_support(inter)
        elif inter.component.custom_id == ADMIN_ASSISTANT_CUSTOM_ID:
            await self.wait_for_admin(inter)


def setup(bot: commands.Bot) -> None:
    bot.add_cog(Support(bot))
