import disnake
from disnake.ext import commands
from utils.permissions import has_any_permission
import config

# Bot invite with every permission the bot uses (see readme "Setup" for the list).
INVITE_URL = (
    "https://discord.com/oauth2/authorize?client_id=1314098590951673927"
    "&permissions=361045773312&integration_type=0&scope=bot+applications.commands"
)

# Help command providing a full overview of KeyVerify's capabilities (owner or permitted roles).
class HelpCommand(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # No default_member_permissions: it would hide /help from delegated roles.
    @commands.slash_command(
        name="help",
        description="Displays information about what the KeyVerify bot can do (owner or permitted roles).",
    )
    async def help(self, inter: disnake.ApplicationCommandInteraction):
        # In a server, restrict to the owner and anyone granted a command. DMs are open to all.
        if inter.guild and not await has_any_permission(inter):
            await inter.response.send_message(
                "❌ You don't have permission to use this command.",
                ephemeral=True,
                delete_after=config.message_timeout
            )
            return

        embed = disnake.Embed(
            title="🔑 Welcome to KeyVerify",
            description=(
                "KeyVerify helps you manage Payhip license verification and role assignment.\n\n"
                "Here's what you can do:"
            ),
            color=disnake.Color.blurple()
        )

        embed.add_field(
            name="🛠️ Verification",
            value="/start_verification — Post or update the verification message",
            inline=False
        )

        embed.add_field(
            name="🎁 Product Management",
            value=(
                "/add_product — Add a product with role assignment\n"
                "/edit_product — Rename a product or change its assigned role\n"
                "/list_products — View all added products\n"
                "/remove_product — Delete a product from the server"
            ),
            inline=False
        )

        embed.add_field(
            name="🔁 License Actions",
            value=(
                "/reset_key — Reset usage for a license key\n"
                "/remove_user — Revoke a user's access and remove all their verification records"
            ),
            inline=False
        )

        embed.add_field(
            name="📜 Utility",
            value=(
                "/set_lchannel — Set a channel for verification log messages\n"
                "/permissions — Choose which commands a role can use (owner only)\n"
                "/feedback — Send feedback or a suggestion to the developer"
            ),
            inline=False
        )

        embed.add_field(
            name="🎫 Support Tickets",
            value=(
                "/set_ticket_channel — Choose where private ticket threads are created\n"
                "/ticket — Open a support ticket and talk with the developer"
            ),
            inline=False
        )

        embed.add_field(
            name="🛡️ Security & Features",
            value=(
                "• Secure encrypted storage for license data\n"
                "• Role reassignment for rejoining users\n"
                "• Cooldown protection to prevent abuse\n"
                "• Activity logs and optional logging channel"
            ),
            inline=False
        )
        embed.add_field(
            name="Need support?",
            value=(
                "Use `/ticket` to talk to the developer directly.\n"
                f"[Invite KeyVerify to another server]({INVITE_URL})"
            ),
            inline=False
        )
        await inter.response.send_message(embed=embed, ephemeral=True, delete_after=config.message_timeout)

def setup(bot):
    bot.add_cog(HelpCommand(bot))
