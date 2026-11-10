import disnake
import logging
from disnake.ext import commands
from utils.database import get_database_pool, fetch_product_names
from utils.permissions import is_authorized
from handlers.verification_handler import create_verification_embed, create_verification_view
import config

logger = logging.getLogger(__name__)

# What the bot needs in a channel to post (and later edit) the verification message.
# Lookup table: permission attribute -> name shown to the server owner.
REQUIRED_CHANNEL_PERMISSIONS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "embed_links": "Embed Links",
    "read_message_history": "Read Message History",
}

ONBOARDING_TEXT = (
    "You've successfully set up the verification message! Here's what you can do next:\n\n"
    "• `/add_product` — Add a product via a secure form\n"
    "• `/list_products` — View current products and their roles\n"
    "• `/remove_product` — Remove a product from the server\n"
    "• `/reset_key` — Reset usage for a license key\n"
    "• `/set_lchannel` — Set up a log channel for verified users\n"
    "• `/help` —  Shows this message again + support server.\n"
    "• `/start_verification` — Repost the verification message if needed"
)


def _missing_permissions(channel: disnake.abc.GuildChannel) -> list[str]:
    perms = channel.permissions_for(channel.guild.me)
    return [label for attr, label in REQUIRED_CHANNEL_PERMISSIONS.items() if not getattr(perms, attr)]


async def _try_update_existing(guild: disnake.Guild, saved, embed, view) -> str | None:
    """Edit the previously posted verification message in place.
    Returns None on success, or a short reason why it couldn't be updated
    (the caller then posts a fresh message instead of failing)."""
    channel = guild.get_channel(int(saved["channel_id"]))
    if channel is None:
        return "the old verification channel no longer exists or I can't see it"
    try:
        message = await channel.fetch_message(int(saved["message_id"]))
        await message.edit(embed=embed, view=view)
    except disnake.NotFound:
        return "the old verification message was deleted"
    except disnake.Forbidden:
        return f"I lost access to {channel.mention}"
    return None


async def _save_message_location(guild_id: int, message: disnake.Message):
    async with (await get_database_pool()).acquire() as conn:
        await conn.execute(
            """
            INSERT INTO verification_message (guild_id, message_id, channel_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id)
            DO UPDATE SET message_id = $2, channel_id = $3
            """,
            str(guild_id), str(message.id), str(message.channel.id)
        )


async def _send_onboarding_dm(author: disnake.abc.User):
    embed = disnake.Embed(title="Welcome to KeyVerify!", description=ONBOARDING_TEXT, color=disnake.Color.green())
    embed.set_footer(text="Need help? Use /help at any time.")
    try:
        await author.send(embed=embed)
    except disnake.Forbidden:
        logger.warning(f"[Onboarding Failed] Could not DM {author} after verification setup.")


class StartVerification(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.slash_command(
        description="Start the product verification process (owner or permitted roles).",
    )
    async def start_verification(self, inter: disnake.ApplicationCommandInteraction):
        if not await is_authorized(inter, "start_verification"):
            return
        # Several Discord + DB round trips follow; defer so we never miss the 3s window.
        await inter.response.defer(ephemeral=True)

        has_products = bool(await fetch_product_names(str(inter.guild.id)))
        no_products_note = "" if has_products else (
            "\n\n⚠️ You have no products configured yet. Run `/add_product` before users try to verify."
        )
        embed = create_verification_embed()
        view = create_verification_view()

        async with (await get_database_pool()).acquire() as conn:
            saved = await conn.fetchrow(
                "SELECT message_id, channel_id FROM verification_message WHERE guild_id = $1",
                str(inter.guild.id)
            )

        replaced_reason = None
        if saved:
            replaced_reason = await _try_update_existing(inter.guild, saved, embed, view)
            if replaced_reason is None:
                await inter.followup.send(f"✅ Verification message updated successfully.{no_products_note}", ephemeral=True)
                return
            logger.info(f"[StartVerification] '{inter.guild.name}': can't update old message ({replaced_reason}); posting new one.")

        try:
            new_message = await inter.channel.send(embed=embed, view=view)
        except disnake.Forbidden:
            missing = _missing_permissions(inter.channel) or ["(unknown; check channel overrides)"]
            await inter.followup.send(
                f"❌ I can't post in {inter.channel.mention}. Missing permission(s): **{', '.join(missing)}**.\n"
                "Grant them to the KeyVerify role in this channel and run the command again.",
                ephemeral=True,
            )
            return

        await _save_message_location(inter.guild.id, new_message)
        replaced_note = f"\n(Posted a new one because {replaced_reason}.)" if replaced_reason else ""
        await inter.followup.send(
            f"✅ Verification message created successfully.{replaced_note}{no_products_note}", ephemeral=True
        )

        # First-time setup only — someone re-posting already knows the commands.
        if not saved:
            await _send_onboarding_dm(inter.author)


def setup(bot):
    bot.add_cog(StartVerification(bot))
