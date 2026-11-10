"""
Everything a ticket looks like and does on the Discord side: embeds, the Reply/Close
buttons, and posting into / closing / reopening a ticket's private thread.

Shared by cogs/tickets.py (slash commands + button clicks) and handlers/ticket_api.py
(replies and status changes coming from the admin panel), so both paths render and
behave identically.

The bot has no Message Content intent, so it can't read what people type in a thread.
Every bot message therefore carries a Reply button that opens a modal instead.
"""
import logging
import disnake
from utils.database import get_role_ids_with_permission
from utils.ticket_database import TicketStatus

logger = logging.getLogger(__name__)

# custom_id layout: "ticket:<action>:<ticket_id>". Handled by a global on_button_click
# listener rather than a persistent View, so buttons keep working after restarts
# without registering one view per ticket.
TICKET_BUTTON_PREFIX = "ticket:"
ACTION_REPLY = "reply"
ACTION_CLOSE = "close"

# Discord caps embed descriptions at 4096; modal inputs and panel replies stay under it.
MAX_MESSAGE_LENGTH = 4000

STATUS_LABELS = {
    TicketStatus.AWAITING_DEVELOPER: "Waiting on developer",
    TicketStatus.AWAITING_USER: "Waiting on you",
    TicketStatus.CLOSED: "Closed",
}

COLOR_USER = disnake.Color.blurple()
COLOR_DEVELOPER = disnake.Color.green()
COLOR_SYSTEM = disnake.Color.dark_grey()


def build_button_custom_id(action: str, ticket_id: int) -> str:
    return f"{TICKET_BUTTON_PREFIX}{action}:{ticket_id}"


def parse_button_custom_id(custom_id: str) -> tuple[str, int] | None:
    """Returns (action, ticket_id) for a ticket button, or None for any other button."""
    if not custom_id.startswith(TICKET_BUTTON_PREFIX):
        return None
    parts = custom_id.split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def build_ticket_buttons(ticket_id: int) -> list[disnake.ui.Button]:
    return [
        disnake.ui.Button(
            label="Reply", emoji="💬", style=disnake.ButtonStyle.primary,
            custom_id=build_button_custom_id(ACTION_REPLY, ticket_id),
        ),
        disnake.ui.Button(
            label="Close ticket", emoji="🔒", style=disnake.ButtonStyle.secondary,
            custom_id=build_button_custom_id(ACTION_CLOSE, ticket_id),
        ),
    ]


def build_opening_embed(ticket_id: int, subject: str, message: str, opener: disnake.abc.User) -> disnake.Embed:
    embed = disnake.Embed(title=f"🎫 Ticket #{ticket_id}: {subject}", description=message, color=COLOR_USER)
    embed.set_author(name=str(opener), icon_url=opener.display_avatar.url)
    embed.set_footer(text="The developer will reply here. Use the Reply button to add more.")
    return embed


def build_user_reply_embed(message: str, author: disnake.abc.User) -> disnake.Embed:
    embed = disnake.Embed(description=message, color=COLOR_USER)
    embed.set_author(name=str(author), icon_url=author.display_avatar.url)
    return embed


def build_developer_reply_embed(message: str) -> disnake.Embed:
    embed = disnake.Embed(description=message, color=COLOR_DEVELOPER)
    embed.set_author(name="KeyVerify Developer")
    return embed


def build_status_embed(text: str) -> disnake.Embed:
    return disnake.Embed(description=text, color=COLOR_SYSTEM)


async def can_act_on_ticket(inter: disnake.Interaction, ticket) -> bool:
    """Opener, server owner, or anyone holding a role with manage_tickets.
    Silent check — the caller decides how to tell the user no."""
    if inter.guild is None or str(inter.guild.id) != ticket["guild_id"]:
        return False
    if str(inter.author.id) == ticket["opener_id"] or inter.author.id == inter.guild.owner_id:
        return True
    granted_role_ids = await get_role_ids_with_permission(str(inter.guild.id), "manage_tickets")
    return any(str(role.id) in granted_role_ids for role in getattr(inter.author, "roles", []))


async def resolve_thread(bot, thread_id) -> disnake.Thread | None:
    # Archived threads aren't in the cache, so fall back to an API fetch.
    if not thread_id:
        return None
    thread = bot.get_channel(int(thread_id))
    if thread is None:
        try:
            thread = await bot.fetch_channel(int(thread_id))
        except (disnake.NotFound, disnake.Forbidden):
            return None
    return thread if isinstance(thread, disnake.Thread) else None


async def close_thread(thread: disnake.Thread, closed_by: str):
    """Post a closing note, then archive + lock. Locking needs Manage Threads; if the
    server didn't grant it we still archive so the thread drops out of the sidebar."""
    await thread.send(embed=build_status_embed(f"🔒 Ticket closed by {closed_by}."))
    try:
        await thread.edit(archived=True, locked=True)
    except disnake.Forbidden:
        try:
            await thread.edit(archived=True)
        except disnake.Forbidden:
            logger.warning(f"[Tickets] No permission to archive thread {thread.id} in '{thread.guild.name}'.")


async def reopen_thread(thread: disnake.Thread, ticket_id: int):
    # Unlock first — a locked thread can't be posted into by the opener's Reply flow.
    try:
        await thread.edit(archived=False, locked=False)
    except disnake.Forbidden:
        await thread.edit(archived=False)
    await thread.send(
        embed=build_status_embed("🔓 Ticket reopened by the developer."),
        components=build_ticket_buttons(ticket_id),
    )
