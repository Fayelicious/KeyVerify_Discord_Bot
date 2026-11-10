"""
One place where unexpected exceptions end up, whatever raised them: slash commands,
modals, views, or event listeners (e.g. ticket button clicks).

Before this, disnake's defaults printed tracebacks to raw stderr only. They never
reached bot.log (so the panel's log viewer never showed them), they vanished when
the container was recreated, and the user just got "The app did not respond".

Now every such error:
  1. is logged with its full traceback through the normal logger -> bot.log
  2. gets a short ephemeral reply, so the user isn't left staring at a timeout
"""
import logging
import sys
import disnake
from disnake.ext import commands

logger = logging.getLogger(__name__)

USER_FACING_ERROR = "❌ Something went wrong on our side. It has been logged; please try again in a moment."


def _describe(inter: disnake.Interaction) -> str:
    # Enough context in the log line to find the server/user without a traceback dive.
    guild = f"'{inter.guild.name}' ({inter.guild.id})" if inter.guild else "DM"
    return f"user {inter.author} ({inter.author.id}) in {guild}"


async def report_interaction_error(inter: disnake.Interaction, error: BaseException, source: str):
    logger.error(f"[Unhandled] {source} failed for {_describe(inter)}", exc_info=error)
    try:
        if inter.response.is_done():
            await inter.followup.send(USER_FACING_ERROR, ephemeral=True)
        else:
            await inter.response.send_message(USER_FACING_ERROR, ephemeral=True)
    except disnake.HTTPException:
        # Interaction token expired or Discord is down; the log entry is what matters.
        pass


class LoggedModal(disnake.ui.Modal):
    """Use instead of disnake.ui.Modal so callback crashes are logged and answered."""
    async def on_error(self, error: Exception, interaction: disnake.ModalInteraction):
        await report_interaction_error(interaction, error, f"modal {type(self).__name__}")


class LoggedView(disnake.ui.View):
    """Use instead of disnake.ui.View so button/select crashes are logged and answered."""
    async def on_error(self, error: Exception, item: disnake.ui.Item, interaction: disnake.MessageInteraction):
        await report_interaction_error(interaction, error, f"view {type(self).__name__}")


def register_global_error_handlers(bot: commands.InteractionBot):
    @bot.event
    async def on_slash_command_error(inter: disnake.ApplicationCommandInteraction, error: commands.CommandError):
        # CommandInvokeError wraps the real exception; log the original, not the wrapper.
        original = getattr(error, "original", error)
        await report_interaction_error(inter, original, f"/{inter.application_command.qualified_name}")

    @bot.event
    async def on_error(event_method: str, *args, **kwargs):
        # Exceptions from event listeners (on_button_click etc.). disnake calls this from
        # inside the except block, so sys.exc_info() holds the active exception.
        error = sys.exc_info()[1]
        interaction = next((a for a in args if isinstance(a, disnake.Interaction)), None)
        if interaction is not None:
            await report_interaction_error(interaction, error, f"event {event_method}")
        else:
            logger.error(f"[Unhandled] event {event_method} failed", exc_info=error)
