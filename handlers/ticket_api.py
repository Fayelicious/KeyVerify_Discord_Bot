"""
Internal API routes for tickets, called by the admin backend (never by browsers).

The bot is the single writer for ticket messages coming from the panel: it posts to
Discord first and only records the message once that succeeded, so the panel can't
show a reply the server never received.

  POST /internal/tickets/reply   {"ticket_id": int, "message": str}
  POST /internal/tickets/status  {"ticket_id": int, "status": "awaiting_dev"|"awaiting_user"|"closed"}
"""
import logging
import disnake
from aiohttp import web
from utils.errors import DatabaseError
from utils.ticket_database import (
    TicketStatus, TicketAuthorKind, get_ticket, add_ticket_message, set_ticket_status,
)
from handlers.ticket_discord import (
    MAX_MESSAGE_LENGTH, STATUS_LABELS,
    build_developer_reply_embed, build_ticket_buttons, build_status_embed,
    resolve_thread, close_thread, reopen_thread,
)

logger = logging.getLogger(__name__)

DEVELOPER_DISPLAY_NAME = "KeyVerify Developer"


def _error(message: str, status: int) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _load_ticket_and_thread(bot, raw_ticket_id):
    """Returns (ticket, thread, error_response). error_response is set when lookup failed."""
    if not isinstance(raw_ticket_id, int):
        return None, None, _error("ticket_id must be an integer.", 400)
    ticket = await get_ticket(raw_ticket_id)
    if ticket is None:
        return None, None, _error("Ticket not found.", 404)
    thread = await resolve_thread(bot, ticket["thread_id"])
    if thread is None:
        return ticket, None, _error("The ticket's Discord thread is gone or the bot lost access to it.", 410)
    return ticket, thread, None


def register_ticket_routes(app: web.Application, bot, auth):
    async def reply(request: web.Request):
        auth(request)
        data = await request.json()
        message = str(data.get("message", "")).strip()
        if not message or len(message) > MAX_MESSAGE_LENGTH:
            return _error(f"Message must be 1-{MAX_MESSAGE_LENGTH} characters.", 400)

        ticket, thread, err = await _load_ticket_and_thread(bot, data.get("ticket_id"))
        if err:
            return err
        if ticket["status"] == TicketStatus.CLOSED:
            return _error("Ticket is closed. Reopen it before replying.", 409)

        try:
            # Ping the opener so a reply doesn't go unnoticed in a quiet thread.
            await thread.send(
                content=f"<@{ticket['opener_id']}>",
                embed=build_developer_reply_embed(message),
                components=build_ticket_buttons(ticket["id"]),
                allowed_mentions=disnake.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except disnake.HTTPException as e:
            logger.error(f"[Tickets] Panel reply to #{ticket['id']} failed to post: {e}")
            return _error(f"Discord rejected the message: {e}", 502)

        try:
            await add_ticket_message(
                ticket["id"], TicketAuthorKind.DEVELOPER, None, DEVELOPER_DISPLAY_NAME,
                message, TicketStatus.AWAITING_USER,
            )
        except DatabaseError:
            # Message is already visible in Discord — report it so it can be re-noted, not resent.
            logger.exception(f"[Tickets] Reply on #{ticket['id']} posted but not saved")
            return _error("Reply was posted in Discord but couldn't be saved to the database.", 500)

        logger.info(f"[Tickets] Developer replied on #{ticket['id']}")
        return web.json_response({"message": f"Reply sent to ticket #{ticket['id']}."})

    async def change_status(request: web.Request):
        auth(request)
        data = await request.json()
        new_status = data.get("status")
        if new_status not in TicketStatus.ALL:
            return _error(f"status must be one of {', '.join(TicketStatus.ALL)}.", 400)

        ticket, thread, err = await _load_ticket_and_thread(bot, data.get("ticket_id"))
        if err:
            return err
        old_status = ticket["status"]
        if new_status == old_status:
            return web.json_response({"message": "Status unchanged."})

        try:
            if new_status == TicketStatus.CLOSED:
                await close_thread(thread, closed_by="the developer")
            elif old_status == TicketStatus.CLOSED:
                await reopen_thread(thread, ticket["id"])
            else:
                # Open -> open transitions are panel bookkeeping; show it so nobody's confused.
                await thread.send(embed=build_status_embed(f"Status: **{STATUS_LABELS[new_status]}**"))
        except disnake.HTTPException as e:
            logger.error(f"[Tickets] Status change on #{ticket['id']} failed in Discord: {e}")
            return _error(f"Discord rejected the change: {e}", 502)

        await set_ticket_status(ticket["id"], new_status)
        logger.info(f"[Tickets] #{ticket['id']} status {old_status} -> {new_status} (panel)")
        return web.json_response({"message": f"Ticket #{ticket['id']} is now {STATUS_LABELS[new_status]}."})

    app.router.add_post("/internal/tickets/reply", reply)
    app.router.add_post("/internal/tickets/status", change_status)
