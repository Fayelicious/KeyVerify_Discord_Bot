"""
Support tickets: a server owner (or a role granted "manage_tickets") opens a ticket,
which becomes a private thread in the server's ticket channel. The developer answers
from the admin panel; replies show up in the thread, and the server answers back via
the Reply button (the bot can't read typed messages — no Message Content intent).
"""
import uuid
import logging
import disnake
from utils.error_handling import LoggedModal
from disnake.ext import commands
import config
from utils.errors import DatabaseError
from utils.permissions import is_authorized
from utils.ticket_database import (
    TicketStatus, TicketAuthorKind,
    set_ticket_channel, get_ticket_channel_id, count_open_tickets,
    create_ticket, set_ticket_thread, delete_ticket, get_ticket,
    add_ticket_message, set_ticket_status,
)
from handlers.ticket_discord import (
    ACTION_REPLY, ACTION_CLOSE, MAX_MESSAGE_LENGTH,
    parse_button_custom_id, build_ticket_buttons, build_opening_embed,
    build_user_reply_embed, can_act_on_ticket, close_thread,
)

logger = logging.getLogger(__name__)

# Stops one server from flooding the developer's inbox. Closed tickets don't count.
MAX_OPEN_TICKETS_PER_GUILD = 3
# Discord thread names max out at 100 characters.
MAX_THREAD_NAME_LENGTH = 100
# 7 days of inactivity before Discord auto-archives; a new bot post un-archives it.
THREAD_AUTO_ARCHIVE_MINUTES = 10080


async def _reply_ephemeral(inter: disnake.Interaction, message: str):
    # Works whether or not the interaction was already deferred/answered.
    if inter.response.is_done():
        await inter.followup.send(message, ephemeral=True)
    else:
        await inter.response.send_message(message, ephemeral=True, delete_after=config.message_timeout)


def _missing_thread_permissions(channel: disnake.TextChannel) -> list[str]:
    """Permission names the bot lacks in the ticket channel. Manage Threads is
    only needed for locking closed tickets, so it's reported but not required."""
    perms = channel.permissions_for(channel.guild.me)
    required = {
        "View Channel": perms.view_channel,
        "Create Private Threads": perms.create_private_threads,
        "Send Messages in Threads": perms.send_messages_in_threads,
        "Manage Threads (to lock closed tickets)": perms.manage_threads,
    }
    return [name for name, granted in required.items() if not granted]


class OpenTicketModal(LoggedModal):
    def __init__(self, ticket_channel: disnake.TextChannel):
        self.ticket_channel = ticket_channel
        components = [
            disnake.ui.TextInput(
                label="Subject", custom_id="subject", style=disnake.TextInputStyle.short,
                placeholder="Short summary (e.g. 'Role not assigned after verify')", max_length=80,
            ),
            disnake.ui.TextInput(
                label="Describe the issue", custom_id="message", style=disnake.TextInputStyle.paragraph,
                placeholder="What happened, what you expected, any product names involved…",
                max_length=MAX_MESSAGE_LENGTH,
            ),
        ]
        # Unique per instance — static modal custom_ids collide in disnake's modal store.
        super().__init__(title="Open a support ticket", custom_id=f"ticket_open:{uuid.uuid4().hex[:12]}", components=components)

    async def callback(self, inter: disnake.ModalInteraction):
        subject = inter.text_values["subject"].strip()
        message = inter.text_values["message"].strip()
        # Thread creation + several API calls can exceed Discord's 3s response window.
        await inter.response.defer(ephemeral=True)

        try:
            ticket_id = await create_ticket(
                inter.guild.id, inter.guild.name, inter.author.id, str(inter.author), subject, message
            )
        except DatabaseError:
            logger.exception(f"[Tickets] Failed to save ticket from {inter.author} in '{inter.guild.name}'")
            await inter.followup.send("❌ Couldn't create the ticket right now. Please try again later.", ephemeral=True)
            return

        thread_name = f"ticket-{ticket_id} {subject}"[:MAX_THREAD_NAME_LENGTH]
        try:
            thread = await self.ticket_channel.create_thread(
                name=thread_name,
                type=disnake.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=THREAD_AUTO_ARCHIVE_MINUTES,
            )
            await thread.add_user(inter.author)
            await thread.send(
                embed=build_opening_embed(ticket_id, subject, message, inter.author),
                components=build_ticket_buttons(ticket_id),
            )
            await set_ticket_thread(ticket_id, thread.id)
        except (disnake.HTTPException, DatabaseError):
            # Roll back so the panel never shows a ticket nobody in Discord can see.
            logger.exception(f"[Tickets] Thread setup failed for ticket #{ticket_id} in '{inter.guild.name}'")
            await delete_ticket(ticket_id)
            await inter.followup.send(
                f"❌ Couldn't create the ticket thread in {self.ticket_channel.mention}. "
                "Make sure the bot can **Create Private Threads** and **Send Messages in Threads** there.",
                ephemeral=True,
            )
            return

        logger.info(f"[Tickets] #{ticket_id} opened by {inter.author} in '{inter.guild.name}': {subject}")
        await inter.followup.send(f"✅ Ticket #{ticket_id} opened: {thread.mention}", ephemeral=True)


class TicketReplyModal(LoggedModal):
    def __init__(self, ticket_id: int):
        self.ticket_id = ticket_id
        components = [
            disnake.ui.TextInput(
                label="Your reply", custom_id="message", style=disnake.TextInputStyle.paragraph,
                max_length=MAX_MESSAGE_LENGTH,
            ),
        ]
        super().__init__(
            title=f"Reply to ticket #{ticket_id}",
            custom_id=f"ticket_reply:{ticket_id}:{uuid.uuid4().hex[:12]}",
            components=components,
        )

    async def callback(self, inter: disnake.ModalInteraction):
        message = inter.text_values["message"].strip()
        # Re-check: the ticket may have been closed while the modal was open.
        ticket = await get_ticket(self.ticket_id)
        if ticket is None or ticket["status"] == TicketStatus.CLOSED:
            await _reply_ephemeral(inter, "❌ This ticket is closed.")
            return

        try:
            await add_ticket_message(
                self.ticket_id, TicketAuthorKind.USER, inter.author.id, str(inter.author),
                message, TicketStatus.AWAITING_DEVELOPER,
            )
        except DatabaseError:
            logger.exception(f"[Tickets] Failed to save reply on #{self.ticket_id}")
            await _reply_ephemeral(inter, "❌ Couldn't send your reply. Please try again later.")
            return

        # Posting the reply publicly is the confirmation; no extra ephemeral needed.
        await inter.response.send_message(
            embed=build_user_reply_embed(message, inter.author),
            components=build_ticket_buttons(self.ticket_id),
        )
        logger.info(f"[Tickets] #{self.ticket_id} reply from {inter.author}")


class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # Button action -> handler; a lookup instead of an if-chain per action.
        self._button_handlers = {
            ACTION_REPLY: self._handle_reply_button,
            ACTION_CLOSE: self._handle_close_button,
        }

    # No default_member_permissions: is_authorized() is the real gate so the owner can
    # delegate "manage_tickets" to roles without granting a server-wide Discord permission.
    @commands.slash_command(description="Open a support ticket with the KeyVerify developer (owner or permitted roles).")
    async def ticket(self, inter: disnake.ApplicationCommandInteraction):
        if not await is_authorized(inter, "manage_tickets"):
            return

        channel_id = await get_ticket_channel_id(inter.guild.id)
        channel = inter.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, disnake.TextChannel):
            await _reply_ephemeral(inter, "❌ No ticket channel set yet. Use `/set_ticket_channel` first.")
            return

        if await count_open_tickets(inter.guild.id) >= MAX_OPEN_TICKETS_PER_GUILD:
            await _reply_ephemeral(
                inter,
                f"❌ This server already has {MAX_OPEN_TICKETS_PER_GUILD} open tickets. "
                "Please continue in an existing one or close one first.",
            )
            return

        await inter.response.send_modal(OpenTicketModal(channel))

    @commands.slash_command(description="Choose the channel where support ticket threads are created (owner or permitted roles).")
    async def set_ticket_channel(self, inter: disnake.ApplicationCommandInteraction, channel: disnake.TextChannel):
        if not await is_authorized(inter, "manage_tickets"):
            return

        try:
            await set_ticket_channel(inter.guild.id, channel.id)
        except DatabaseError:
            logger.exception(f"[Tickets] Failed to set ticket channel for '{inter.guild.name}'")
            await _reply_ephemeral(inter, "❌ Failed to save the ticket channel. Please try again.")
            return

        missing = _missing_thread_permissions(channel)
        if missing:
            await _reply_ephemeral(
                inter,
                f"⚠️ Ticket channel set to {channel.mention}, but the bot is missing: **{', '.join(missing)}**. "
                "Grant these in that channel so tickets work properly.",
            )
            return
        await _reply_ephemeral(inter, f"✅ Support tickets will be created as private threads in {channel.mention}.")

    @commands.Cog.listener()
    async def on_button_click(self, inter: disnake.MessageInteraction):
        parsed = parse_button_custom_id(inter.component.custom_id)
        if parsed is None:
            return  # not a ticket button — other cogs/views handle it
        action, ticket_id = parsed
        handler = self._button_handlers.get(action)
        if handler is None:
            return

        ticket = await get_ticket(ticket_id)
        if ticket is None:
            await _reply_ephemeral(inter, "❌ This ticket no longer exists.")
            return
        if not await can_act_on_ticket(inter, ticket):
            await _reply_ephemeral(inter, "❌ Only the ticket opener, the server owner, or roles with ticket access can do that.")
            return
        if ticket["status"] == TicketStatus.CLOSED:
            await _reply_ephemeral(inter, "❌ This ticket is closed.")
            return
        await handler(inter, ticket)

    async def _handle_reply_button(self, inter: disnake.MessageInteraction, ticket):
        await inter.response.send_modal(TicketReplyModal(ticket["id"]))

    async def _handle_close_button(self, inter: disnake.MessageInteraction, ticket):
        try:
            await set_ticket_status(ticket["id"], TicketStatus.CLOSED)
        except DatabaseError:
            logger.exception(f"[Tickets] Failed to close #{ticket['id']}")
            await _reply_ephemeral(inter, "❌ Couldn't close the ticket. Please try again.")
            return
        await inter.response.send_message("Closing ticket…", ephemeral=True, delete_after=5)
        if isinstance(inter.channel, disnake.Thread):
            await close_thread(inter.channel, closed_by=inter.author.mention)
        logger.info(f"[Tickets] #{ticket['id']} closed by {inter.author}")


def setup(bot):
    bot.add_cog(Tickets(bot))
