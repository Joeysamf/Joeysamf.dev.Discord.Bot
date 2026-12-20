"""Modular slash-command registration packages for the ER:LC Discord bot."""

from erlc_bot.cogs.admin import register_admin_commands
from erlc_bot.cogs.erlc_commands import register_erlc_commands
from erlc_bot.cogs.music_cog import register_music_commands
from erlc_bot.cogs.sessions import register_session_commands

__all__ = [
    "register_admin_commands",
    "register_erlc_commands",
    "register_music_commands",
    "register_session_commands",
]
