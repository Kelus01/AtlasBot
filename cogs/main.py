import disnake
from disnake.ext import commands


class General(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.slash_command(description="test")
    async def ping(self, inter: disnake.ApplicationCommandInteraction) -> None:
        latency_ms = round(self.bot.latency * 1000)
        await inter.response.send_message(f"Pong! Затримка: {latency_ms} мс")

    @commands.slash_command(description="Hi test")
    async def hello(self, inter: disnake.ApplicationCommandInteraction) -> None:
        await inter.response.send_message(f"Hi, {inter.author.mention}!")

    @commands.slash_command(
        name="help",
        description="Інструкція з налаштування AtlasBot на сервері",
    )
    async def help(self, inter: disnake.ApplicationCommandInteraction) -> None:
        embed = disnake.Embed(
            title="Налаштування AtlasBot",
            description=(
                "Налаштування зберігаються окремо для кожного Discord-сервера. "
                "Команди налаштування доступні адміністраторам сервера."
            ),
            colour=disnake.Colour.blurple(),
        )
        embed.add_field(
            name="Канали модерації",
            value=(
                "Виконайте `/set-channels` і виберіть канали:\n"
                "• **rules** — куди команда `/publish-rules` публікує правила;\n"
                "• **chat** — канал спілкування, який перевіряє автомод;\n"
                "• **content** — канал контенту, який перевіряє автомод;\n"
                "• **automod** — канал для звітів і рішень модераторів.\n"
                "За бажанням укажіть роль для сповіщень модераторів.\n"
                "Потрібен дозвіл **Manage Server**."
            ),
            inline=False,
        )
        embed.add_field(
            name="Технічна підтримка",
            value=(
                "1. Створіть текстовий канал для панелі, категорію для приватних "
                "тікетів і роль команди підтримки.\n"
                "2. Виконайте `/setup-support`, указавши ці канал, категорію та роль.\n"
                "3. Виконайте `/ticket-panel`, щоб надіслати панель у вибраний канал.\n"
                "Боту потрібні права переглядати канали й історію, надсилати "
                "повідомлення, **Manage Channels** і створювати приватні тікети."
            ),
            inline=False,
        )
        embed.add_field(
            name="AI та підказки",
            value=(
                "Для AI-функцій заповніть `LLM_BASE_URL`, `LLM_API_KEY` і "
                "`LLM_MODEL` у `.env`. Токен Discord задається через `DISCORD_TOKEN`. "
                "Для підказок з інших серверів перевірте спільну базу знань "
                "`support_ai/context.md` і відредагуйте серверні дані відповідно."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Потрібні дозволи Discord для команд, модерації та приватних тікетів."
        )
        await inter.response.send_message(embed=embed, ephemeral=True)


def setup(bot: commands.Bot) -> None:
    bot.add_cog(General(bot))


