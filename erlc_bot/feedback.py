from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import DEFAULT_EMBED_ACCENT_COLOUR, GuildConfig, resolve_embed_colour
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.permissions import is_erlc_mod, is_mod_manager
from erlc_bot.utils import is_bot_owner
from erlc_bot.utils import is_valid_http_url as _is_valid_http_url

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

FEEDBACK_ACCENT_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR
SPAM_ACCENT_COLOUR = discord.Colour.from_rgb(218, 55, 60)

PANEL_TITLE = "Staff Feedback"
PANEL_DESCRIPTION = (
    '> To leave a feedback on a staff member feel free to use: "/staff feedback"'
)
PANEL_FOOTER = "Any troll feedback will be marked as spam"

REVIEW_TITLE = "Staff Review"
MAX_REVIEW_LENGTH = 3500
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FOOTER_LIMIT = 2048

__all__ = [
    "FEEDBACK_ACCENT_COLOUR",
    "SPAM_ACCENT_COLOUR",
    "SpamReportButton",
    "StaffReviewView",
    "build_staff_feedback_panel_embed",
    "build_staff_group",
    "build_staff_review_embed",
    "post_or_update_feedback_panel",
    "sticky_repost_feedback_panel",
]


def _has_three_tier_permissions(config: GuildConfig | None) -> bool:
    if config is None:
        return False
    return bool(
        config.mod_manager_role_ids
        or config.mod_manager_user_ids
        or config.admin_role_ids
        or config.admin_user_ids
        or config.mod_role_ids
        or config.mod_user_ids
    )


def _is_staff_authorized(
    member: object,
    config: GuildConfig | None,
    bot: Any = None,
    *,
    require_mod_manager: bool = False,
) -> bool:
    if require_mod_manager:
        if is_mod_manager(member, config, bot=bot):
            return True
        if (
            config is not None
            and not _has_three_tier_permissions(config)
            and isinstance(member, discord.Member)
        ):
            return config.is_authorized(member)
        return False
    return is_erlc_mod(member, config, bot=bot)


def _resolve_guild_icon_url(
    guild: discord.Guild,
    config: GuildConfig | None = None,
) -> str | None:
    guild_icon = getattr(guild, "icon", None)
    if guild_icon is not None:
        icon_url = getattr(guild_icon, "url", None)
        if icon_url:
            return str(icon_url)
    if config is not None:
        candidate = getattr(config, "game_icon_url", None)
        if _is_valid_http_url(candidate):
            return str(candidate).strip()
    return None


def _resolve_feedback_channel(
    guild: discord.Guild,
    channel_id: int | None,
) -> Any | None:
    if not isinstance(channel_id, int) or isinstance(channel_id, bool):
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        get_thread = getattr(guild, "get_thread", None)
        if callable(get_thread):
            channel = get_thread(channel_id)
    if (
        channel is not None
        and hasattr(channel, "send")
        and not isinstance(channel, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return channel
    return None


def build_staff_feedback_panel_embed(
    guild: discord.Guild,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build the Staff Feedback informational panel embed."""
    embed = discord.Embed(
        title=PANEL_TITLE,
        description=PANEL_DESCRIPTION,
        colour=resolve_embed_colour(config, FEEDBACK_ACCENT_COLOUR),
    )
    icon_url = _resolve_guild_icon_url(guild, config)
    embed.set_footer(text=PANEL_FOOTER, icon_url=icon_url)
    return embed


async def post_or_update_feedback_panel(
    guild: discord.Guild,
    config: GuildConfig,
    channel: discord.abc.Messageable | None = None,
) -> discord.Message | None:
    """Post or edit the auto-updating Staff Feedback informational panel embed."""
    target: Any = channel
    if target is None:
        target = _resolve_feedback_channel(
            guild, getattr(config, "feedback_panel_channel_id", None)
        )
    if (
        target is None
        or not hasattr(target, "send")
        or isinstance(target, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return None

    embed = build_staff_feedback_panel_embed(guild, config)
    target_channel_id = getattr(target, "id", None)
    existing_channel_id = getattr(config, "feedback_panel_channel_id", None)
    existing_message_id = getattr(config, "feedback_panel_message_id", None)
    allowed = discord.AllowedMentions.none()

    if (
        isinstance(existing_message_id, int)
        and not isinstance(existing_message_id, bool)
        and (
            existing_channel_id is None
            or target_channel_id is None
            or existing_channel_id == target_channel_id
        )
    ):
        try:
            if hasattr(target, "get_partial_message"):
                partial = target.get_partial_message(existing_message_id)
                edited = await partial.edit(embed=embed, allowed_mentions=allowed)
                return edited
            if hasattr(target, "fetch_message"):
                fetched = await target.fetch_message(existing_message_id)
                edited = await fetched.edit(embed=embed, allowed_mentions=allowed)
                return edited
        except discord.NotFound:
            config.feedback_panel_message_id = None
        except discord.HTTPException as exc:
            logger.warning(
                "Could not edit Staff Feedback panel message %s in guild %s: %s",
                existing_message_id,
                guild.id,
                exc,
            )
            return None

    sent = await target.send(embed=embed, allowed_mentions=allowed)
    if isinstance(target_channel_id, int) and not isinstance(target_channel_id, bool):
        config.feedback_panel_channel_id = target_channel_id
    sent_id = getattr(sent, "id", None)
    if isinstance(sent_id, int) and not isinstance(sent_id, bool):
        config.feedback_panel_message_id = sent_id
    return sent


async def sticky_repost_feedback_panel(
    guild: discord.Guild,
    config: GuildConfig,
    channel: discord.abc.Messageable | None = None,
) -> discord.Message | None:
    """Delete the previous Staff Feedback embed and repost it as the newest message."""
    target: Any = channel
    if target is None:
        target = _resolve_feedback_channel(
            guild, getattr(config, "feedback_panel_channel_id", None)
        )
    if (
        target is None
        or not hasattr(target, "send")
        or isinstance(target, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return None

    target_channel_id = getattr(target, "id", None)
    existing_message_id = getattr(config, "feedback_panel_message_id", None)

    if isinstance(existing_message_id, int) and not isinstance(existing_message_id, bool):
        try:
            if hasattr(target, "get_partial_message"):
                await target.get_partial_message(existing_message_id).delete()
            elif hasattr(target, "fetch_message"):
                old_msg = await target.fetch_message(existing_message_id)
                await old_msg.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            logger.debug(
                "Could not delete previous sticky Staff Feedback panel %s in guild %s: %s",
                existing_message_id,
                guild.id,
                exc,
            )

    embed = build_staff_feedback_panel_embed(guild, config)
    allowed = discord.AllowedMentions.none()
    sent = await target.send(embed=embed, allowed_mentions=allowed)
    if isinstance(target_channel_id, int) and not isinstance(target_channel_id, bool):
        config.feedback_panel_channel_id = target_channel_id
    sent_id = getattr(sent, "id", None)
    if isinstance(sent_id, int) and not isinstance(sent_id, bool):
        config.feedback_panel_message_id = sent_id
    return sent


def build_staff_review_embed(
    staff_member: discord.Member,
    reviewer: discord.abc.User,
    rating: int,
    review: str | None,
    *,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build a Staff Review card embed for a submitted staff feedback entry."""
    clamped_rating = max(1, min(5, int(rating)))
    stars = "⭐" * clamped_rating

    cleaned_review = (review or "").strip()
    if not cleaned_review:
        review_text = "N/A"
    elif len(cleaned_review) > MAX_REVIEW_LENGTH:
        review_text = f"{cleaned_review[: MAX_REVIEW_LENGTH - 3]}..."
    else:
        review_text = cleaned_review

    description = (
        f"**Staff Member:** {staff_member.mention}\n"
        f"**Rating:** {stars}\n"
        f"**Review:** {review_text}"
    )

    embed = discord.Embed(
        title=REVIEW_TITLE,
        description=description,
        colour=resolve_embed_colour(config, FEEDBACK_ACCENT_COLOUR),
    )

    staff_avatar = getattr(staff_member, "display_avatar", None)
    if staff_avatar is not None and getattr(staff_avatar, "url", None):
        embed.set_thumbnail(url=str(staff_avatar.url))

    reviewer_avatar = getattr(reviewer, "display_avatar", None)
    reviewer_icon_url = (
        str(reviewer_avatar.url)
        if reviewer_avatar is not None and getattr(reviewer_avatar, "url", None)
        else None
    )
    embed.set_footer(
        text=f"Reviewer: @{reviewer.name} ({reviewer.id})",
        icon_url=reviewer_icon_url,
    )
    return embed


class SpamReportButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:feedback:spam:(?P<guild_id>\d+)",
):
    """Persistent button allowing authorized staff to flag a review as spam."""

    def __init__(
        self,
        guild_id: int,
        *,
        disabled: bool = False,
        label: str = "Report as Spam",
    ) -> None:
        super().__init__(
            ui.Button(
                label=label,
                emoji=btn_emoji("thumbsdown", "⚠️"),
                style=discord.ButtonStyle.danger,
                custom_id=f"erlc:feedback:spam:{guild_id}",
                disabled=disabled,
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> SpamReportButton:
        return cls(
            guild_id=int(match["guild_id"]),
            disabled=bool(getattr(item, "disabled", False)),
            label=getattr(item, "label", None) or "Report as Spam",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Only authorized staff can mark feedback as spam.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(self.guild_id, feature="feedback")
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return
        config_store = getattr(bot, "config_store", None)
        config: GuildConfig | None = (
            config_store.get(self.guild_id) if config_store is not None else None
        )

        if not _is_staff_authorized(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can mark feedback as spam.",
                ephemeral=True,
            )
            return

        message = interaction.message
        if message is None:
            await interaction.response.send_message(
                "Could not locate the review message to update.",
                ephemeral=True,
            )
            return

        existing_embed = message.embeds[0] if message.embeds else None
        existing_desc = (existing_embed.description or "") if existing_embed else ""
        existing_footer = (
            (existing_embed.footer.text or "")
            if existing_embed and existing_embed.footer
            else ""
        )
        if (
            self.item.disabled
            or "Marked as Spam" in existing_desc
            or "Marked as Spam" in existing_footer
        ):
            await interaction.response.send_message(
                "This feedback has already been marked as spam.",
                ephemeral=True,
            )
            return

        embed = (
            existing_embed.copy()
            if existing_embed is not None
            else discord.Embed(title=REVIEW_TITLE)
        )
        embed.colour = resolve_embed_colour(config, SPAM_ACCENT_COLOUR)

        spam_note = (
            f"{em('thumbsdown', '⚠️')} **Marked as Spam** by {interaction.user.mention} "
            f"(@{interaction.user.name})"
        )
        base_desc = (embed.description or "").rstrip()
        combined_desc = f"{base_desc}\n\n{spam_note}" if base_desc else spam_note
        if len(combined_desc) > EMBED_DESCRIPTION_LIMIT:
            max_base = EMBED_DESCRIPTION_LIMIT - len(spam_note) - 5
            combined_desc = f"{base_desc[:max_base]}...\n\n{spam_note}"
        embed.description = combined_desc

        footer_icon = embed.footer.icon_url if embed.footer else None
        footer_suffix = f"Marked as Spam by @{interaction.user.name}"
        new_footer = (
            f"{existing_footer} • {footer_suffix}"
            if existing_footer
            else footer_suffix
        )
        embed.set_footer(
            text=new_footer[:EMBED_FOOTER_LIMIT],
            icon_url=footer_icon,
        )

        disabled_view = StaffReviewView(self.guild_id, marked_as_spam=True)
        try:
            await interaction.response.edit_message(embed=embed, view=disabled_view)
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to mark feedback message %s as spam in guild %s: %s",
                getattr(message, "id", None),
                self.guild_id,
                exc,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Could not update this review message. Please try again.",
                    ephemeral=True,
                )
            return

        await interaction.followup.send(
            f"{em('thumbsdown', '⚠️')} This feedback has been marked as spam.",
            ephemeral=True,
        )


class StaffReviewView(ui.View):
    """Persistent view attached to staff review cards."""

    def __init__(self, guild_id: int, *, marked_as_spam: bool = False) -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.add_item(
            SpamReportButton(
                guild_id,
                disabled=marked_as_spam,
                label="Marked as Spam" if marked_as_spam else "Report as Spam",
            )
        )


def build_staff_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/staff` slash command group for staff feedback."""
    staff_group = app_commands.Group(
        name="staff",
        description="Staff feedback commands",
        guild_only=True,
    )

    @staff_group.command(
        name="feedback",
        description="Leave feedback and a star rating for a staff member",
    )
    @app_commands.describe(
        staff_member="The staff member you are reviewing",
        rating="Star rating from 1 to 5",
        review="Optional feedback text (defaults to N/A)",
    )
    async def feedback_cmd(
        interaction: discord.Interaction,
        staff_member: discord.Member,
        rating: app_commands.Range[int, 1, 5],
        review: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used in a server.",
                ephemeral=True,
            )
            return

        if staff_member.id == interaction.user.id:
            await interaction.response.send_message(
                "You cannot leave feedback for yourself.",
                ephemeral=True,
            )
            return

        if getattr(staff_member, "bot", False):
            await interaction.response.send_message(
                "You cannot leave feedback for a bot.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        feedback_channel_id = (
            getattr(config, "feedback_channel_id", None)
            if config is not None
            else None
        )
        if not feedback_channel_id:
            await interaction.response.send_message(
                "Staff feedback channel is not configured yet. An admin can set it in `/setup`.",
                ephemeral=True,
            )
            return

        target_channel = _resolve_feedback_channel(
            interaction.guild, feedback_channel_id
        )
        if target_channel is None:
            await interaction.response.send_message(
                "The configured Staff Feedback channel is missing or invalid. An admin can update it in `/setup`.",
                ephemeral=True,
            )
            return

        embed = build_staff_review_embed(
            staff_member=staff_member,
            reviewer=interaction.user,
            rating=rating,
            review=review,
            config=config,
        )
        view = StaffReviewView(interaction.guild.id)
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=True,
        )

        try:
            msg = await target_channel.send(
                embed=embed,
                view=view,
                allowed_mentions=allowed_mentions,
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Could not post staff review in channel %s (guild %s): %s",
                feedback_channel_id,
                interaction.guild.id,
                exc,
            )
            channel_mention = getattr(
                target_channel, "mention", f"<#{feedback_channel_id}>"
            )
            await interaction.response.send_message(
                f"Could not post your feedback in {channel_mention}. Check my channel permissions.",
                ephemeral=True,
            )
            return

        if getattr(bot, "db", None) is not None and hasattr(bot.db, "_conn"):
            try:
                from erlc_bot.staff_apps import get_staff_ops_store

                await bot.db.run(
                    get_staff_ops_store(bot.db).record_staff_feedback,
                    interaction.guild.id,
                    staff_member.id,
                    interaction.user.id,
                    rating,
                    review or "",
                )
            except Exception:
                logger.debug(
                    "Could not persist staff feedback record for guild %s",
                    interaction.guild.id,
                    exc_info=True,
                )

        if (
            config is not None
            and config.feedback_panel_channel_id == feedback_channel_id
            and hasattr(bot, "repost_sticky_feedback_panel")
        ):
            try:
                await bot.repost_sticky_feedback_panel(
                    interaction.guild.id, config, channel=target_channel
                )
            except Exception:
                logger.debug(
                    "Sticky feedback panel repost failed after review in guild %s",
                    interaction.guild.id,
                    exc_info=True,
                )

        jump_url = getattr(msg, "jump_url", None)
        channel_mention = getattr(
            target_channel, "mention", f"<#{feedback_channel_id}>"
        )
        if jump_url:
            confirmation = (
                f"{em('checkmark', '✅')} Your [staff feedback]({jump_url}) for {staff_member.mention} "
                f"has been submitted in {channel_mention}."
            )
        else:
            confirmation = (
                f"{em('checkmark', '✅')} Your staff feedback for {staff_member.mention} "
                f"has been submitted in {channel_mention}."
            )
        await interaction.response.send_message(confirmation, ephemeral=True)

    from erlc_bot.staff_apps import attach_staff_profile_command

    attach_staff_profile_command(staff_group, bot)
    return staff_group
