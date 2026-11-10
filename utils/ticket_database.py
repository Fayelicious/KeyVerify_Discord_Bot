"""
Database layer for support tickets (server owner <-> developer conversations).

Tables:
  ticket_channels  - per-guild channel where private ticket threads get created
  tickets          - one row per ticket: who opened it, subject, status, its thread
  ticket_messages  - the full conversation, from Discord ("user") or the panel ("developer")

The admin backend mirrors these CREATE statements so the panel works on a fresh DB.
Keep both copies identical when changing the schema.
"""
import asyncpg
# Module import (not `from ... import`) because utils.database imports this file
# during its own import — a name import here would hit a half-initialised module.
import utils.database as database_module
from utils.errors import DatabaseError


class TicketStatus:
    # Status is always from the developer's point of view, matching the panel.
    AWAITING_DEVELOPER = "awaiting_dev"   # new ticket, or the server replied last
    AWAITING_USER = "awaiting_user"       # the developer replied last
    CLOSED = "closed"

    ALL = (AWAITING_DEVELOPER, AWAITING_USER, CLOSED)


class TicketAuthorKind:
    USER = "user"            # someone in a Discord server
    DEVELOPER = "developer"  # Faye, via the admin panel


async def create_ticket_tables(conn: asyncpg.Connection):
    # Called from initialize_database() inside its schema block.
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS ticket_channels (
        guild_id   TEXT PRIMARY KEY,
        channel_id TEXT NOT NULL
    )
    """)
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS tickets (
        id          SERIAL PRIMARY KEY,
        guild_id    TEXT NOT NULL,
        guild_name  TEXT,
        opener_id   TEXT NOT NULL,
        opener_name TEXT,
        subject     TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'awaiting_dev'
                    CHECK (status IN ('awaiting_dev', 'awaiting_user', 'closed')),
        thread_id   TEXT,
        created_at  TIMESTAMPTZ DEFAULT NOW(),
        updated_at  TIMESTAMPTZ DEFAULT NOW()
    )
    """)
    await conn.execute("""
    CREATE TABLE IF NOT EXISTS ticket_messages (
        id          SERIAL PRIMARY KEY,
        ticket_id   INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        author_kind TEXT NOT NULL CHECK (author_kind IN ('user', 'developer')),
        author_id   TEXT,
        author_name TEXT,
        content     TEXT NOT NULL,
        created_at  TIMESTAMPTZ DEFAULT NOW()
    )
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS ticket_messages_ticket_idx ON ticket_messages (ticket_id)")
    await conn.execute("CREATE INDEX IF NOT EXISTS tickets_guild_status_idx ON tickets (guild_id, status)")


async def _pool() -> asyncpg.Pool:
    return await database_module.get_database_pool()


async def set_ticket_channel(guild_id, channel_id):
    try:
        async with (await _pool()).acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ticket_channels (guild_id, channel_id) VALUES ($1, $2)
                ON CONFLICT (guild_id) DO UPDATE SET channel_id = $2
                """,
                str(guild_id), str(channel_id)
            )
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to set ticket channel for guild {guild_id}.") from e


async def get_ticket_channel_id(guild_id) -> str | None:
    try:
        async with (await _pool()).acquire() as conn:
            return await conn.fetchval(
                "SELECT channel_id FROM ticket_channels WHERE guild_id = $1", str(guild_id)
            )
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to read ticket channel for guild {guild_id}.") from e


async def count_open_tickets(guild_id) -> int:
    # Used to cap how many unresolved tickets one server can have at once.
    try:
        async with (await _pool()).acquire() as conn:
            return await conn.fetchval(
                "SELECT COUNT(*) FROM tickets WHERE guild_id = $1 AND status <> $2",
                str(guild_id), TicketStatus.CLOSED
            )
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to count open tickets for guild {guild_id}.") from e


async def create_ticket(guild_id, guild_name, opener_id, opener_name, subject, first_message) -> int:
    """Insert the ticket and its opening message atomically. Returns the new ticket id.
    The thread id is filled in afterwards by set_ticket_thread() once Discord created it."""
    try:
        async with (await _pool()).acquire() as conn:
            async with conn.transaction():
                ticket_id = await conn.fetchval(
                    """
                    INSERT INTO tickets (guild_id, guild_name, opener_id, opener_name, subject)
                    VALUES ($1, $2, $3, $4, $5) RETURNING id
                    """,
                    str(guild_id), guild_name, str(opener_id), opener_name, subject
                )
                await conn.execute(
                    """
                    INSERT INTO ticket_messages (ticket_id, author_kind, author_id, author_name, content)
                    VALUES ($1, $2, $3, $4, $5)
                    """,
                    ticket_id, TicketAuthorKind.USER, str(opener_id), opener_name, first_message
                )
        return ticket_id
    except asyncpg.PostgresError as e:
        raise DatabaseError("Failed to create ticket.") from e


async def set_ticket_thread(ticket_id: int, thread_id):
    try:
        async with (await _pool()).acquire() as conn:
            await conn.execute("UPDATE tickets SET thread_id = $1 WHERE id = $2", str(thread_id), ticket_id)
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to link thread to ticket {ticket_id}.") from e


async def delete_ticket(ticket_id: int):
    # Only used to roll back a ticket whose Discord thread could not be created.
    try:
        async with (await _pool()).acquire() as conn:
            await conn.execute("DELETE FROM tickets WHERE id = $1", ticket_id)
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to delete ticket {ticket_id}.") from e


async def get_ticket(ticket_id: int) -> asyncpg.Record | None:
    try:
        async with (await _pool()).acquire() as conn:
            return await conn.fetchrow("SELECT * FROM tickets WHERE id = $1", ticket_id)
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to fetch ticket {ticket_id}.") from e


async def add_ticket_message(ticket_id: int, author_kind: str, author_id, author_name, content: str, new_status: str):
    """Append a message and move the ticket to new_status in one transaction,
    so the panel never shows a reply without the matching status (or vice versa)."""
    try:
        async with (await _pool()).acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO ticket_messages (ticket_id, author_kind, author_id, author_name, content)
                    VALUES ($1, $2, $3, $4, $5)
                    """,
                    ticket_id, author_kind, str(author_id) if author_id else None, author_name, content
                )
                await conn.execute(
                    "UPDATE tickets SET status = $1, updated_at = NOW() WHERE id = $2",
                    new_status, ticket_id
                )
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to add message to ticket {ticket_id}.") from e


async def set_ticket_status(ticket_id: int, status: str):
    try:
        async with (await _pool()).acquire() as conn:
            await conn.execute(
                "UPDATE tickets SET status = $1, updated_at = NOW() WHERE id = $2", status, ticket_id
            )
    except asyncpg.PostgresError as e:
        raise DatabaseError(f"Failed to set status on ticket {ticket_id}.") from e
