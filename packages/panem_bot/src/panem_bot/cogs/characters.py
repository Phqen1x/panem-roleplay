"""`/character ...` commands and the create -> approve/reject flow (FR-CHR)."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt

import discord
import httpx
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy import func, select

from panem_bot import autocomplete
from panem_bot.errors import ServiceError, ValidationFailed
from panem_bot.services import afflictions as afflictions_svc
from panem_bot.services import characters as characters_svc
from panem_bot.services import profile_edits as profile_edits_svc
from panem_bot.services import rp_modes as rp_modes_svc
from panem_bot.services import shifts as shifts_svc
from panem_bot.strings import t
from panem_bot.views import (
    CHAR_ID_FOOTER_PREFIX,
    GENDER_LABELS,
    RP_MODE_DESCRIPTIONS,
    SHIFT_PHASE_LABELS,
    ApprovalView,
    CharacterListView,
    ConfirmView,
    GenderSelectView,
    IllicitDeclareView,
    ModeSwitchApprovalView,
    ProfileEditApprovalView,
    RpModeSelectView,
    ShiftPhaseSelectView,
)
from panem_shared import constants, job_levels
from panem_shared.db.models import (
    AfflictionType,
    Character,
    CharacterAffliction,
    DiscordChannel,
    Shift,
    User,
    WorldClock,
)
from panem_shared.enums import ChannelKind, CharacterStatus, DayPhase, RpMode, ShiftResult
from panem_shared.logging import get_logger
from panem_shared.redis_keys import (
    CHARACTER_MODE_SWITCH_PENDING_CHANNEL,
    CHARACTER_PENDING_CHANNEL,
    CHARACTER_PROFILE_EDIT_PENDING_CHANNEL,
)
from panem_shared.simtime import clock_string, phase_time_range

logger = get_logger(component="characters")

EMBED_FIELD_VALUE_LIMIT = 1024

_TERMINAL_STATUSES = {CharacterStatus.DEAD.value, CharacterStatus.RETIRED.value}
"""`/character list` never deletes a dead/retired character -- these just
sink to the bottom of the list (`_render_character_list`) and can be
filtered out entirely with `CharacterListView`'s toggle."""


def _field_value(text: str, limit: int = EMBED_FIELD_VALUE_LIMIT) -> str:
    """Truncates `text` to `limit` characters rather than let
    `channel.send` raise over Discord's 1024-char field-value cap. Used
    where a field is inherently short (a rejection reason) or where
    losing the tail is acceptable; `_add_long_field` below is preferred
    for backstory, which allows more characters (1500) than a single
    field can hold and shouldn't be cut off."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _chunk_text(text: str, limit: int) -> list[str]:
    """Splits `text` into pieces of at most `limit` characters, breaking
    on a space where possible so words aren't cut mid-way."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _add_long_field(embed: discord.Embed, name: str, value: str) -> None:
    """Adds `value` as one or more `inline=False` fields instead of one
    -- a backstory (up to 1500 chars) can run past Discord's 1024-char
    field-value cap, and truncating it would silently drop content the
    applicant and staff both need to see. Further chunks are labelled
    "{name} (cont.)"."""
    for index, chunk in enumerate(_chunk_text(value, EMBED_FIELD_VALUE_LIMIT)):
        label = name if index == 0 else f"{name} (cont.)"
        embed.add_field(name=label, value=chunk, inline=False)


def _diff_field_value(before: str, after: str) -> str:
    """Formats a profile-edit diff field's value, truncating each side
    so the combined "**Before:** ...\\n**After:** ..." string can't push
    past Discord's 1024-char field-value cap -- backstory allows up to
    1500 chars on each side, which would otherwise make the whole embed
    fail to send."""
    overhead = len("**Before:** ") + len("\n**After:** ")
    budget = max((EMBED_FIELD_VALUE_LIMIT - overhead) // 2, 1)
    return f"**Before:** {_field_value(before, budget)}\n**After:** {_field_value(after, budget)}"


def _job_value(character: Character, *, desired: bool) -> str:
    """Shared by `_build_character_embed` ("Desired Job" -- it's still
    only an application at that point) and `_build_profile_embed`
    ("Occupation", post-approval) -- same shift/illicit formatting
    either way, just a different field label and the Story-mode
    fallback's wording."""
    if character.job_title is None:
        return "-- (Story mode)" if desired else "None (Story mode)"
    shift_label = SHIFT_PHASE_LABELS.get(character.shift_phase or "", character.shift_phase)
    illicit_suffix = " [illicit]" if character.job_is_illicit else ""
    return f"{character.job_title} ({shift_label} shift){illicit_suffix}"


def _build_character_embed(
    character: Character, *, district_name: str, applicant_discord_id: int
) -> discord.Embed:
    """The full character-application embed -- shared by `_post_approval_
    embed` (the staff-only approval-channel post, paired with `self.
    approval_view`'s buttons) and `_handle_approve` (the same embed,
    unchanged, posted to `Settings.character_announce_channel_id` once
    approved, with no buttons -- there's nothing left to approve)."""
    embed = discord.Embed(
        title=f"Character Application: {character.name}", color=discord.Color.blurple()
    )
    embed.add_field(name="Applicant", value=f"<@{applicant_discord_id}>", inline=True)
    embed.add_field(name="District", value=district_name, inline=True)
    embed.add_field(name="Age", value=str(character.age), inline=True)
    embed.add_field(name="RP Mode", value=character.rp_mode.title(), inline=True)
    embed.add_field(name="Desired Job", value=_job_value(character, desired=True), inline=True)
    embed.add_field(name="Appearance", value=character.appearance or "-", inline=False)
    _add_long_field(embed, "Backstory", character.backstory or "-")
    if character.avatar_url:
        # `set_image` (full-width, below the fields) rather than
        # `set_thumbnail` (a small corner icon) -- both audiences (staff
        # approving it, and everyone seeing the public announcement) need
        # to actually see the faceclaim, not just notice one is attached.
        embed.set_image(url=character.avatar_url)
    embed.set_footer(text=f"{CHAR_ID_FOOTER_PREFIX}{character.id}")
    return embed


def _build_profile_embed(character: Character, *, district_name: str) -> discord.Embed:
    """`/profile`'s embed -- everything submitted at creation (age,
    gender, occupation, appearance, backstory, faceclaim), as opposed to
    `_build_character_embed`'s staff/announcement framing (an
    "Applicant" field, "Desired Job" before it's even approved) or
    `/character status`'s live gameplay stats. The Activity's own
    profile popup mirrors this same field set from `CharacterDetail`
    (`panem_api.dashboard_routes`) -- keep the two in sync if either
    changes."""
    embed = discord.Embed(title=f"{character.name}'s Profile", color=discord.Color.blurple())
    embed.add_field(name="District", value=district_name, inline=True)
    embed.add_field(name="Age", value=str(character.age), inline=True)
    embed.add_field(
        name="Gender", value=GENDER_LABELS.get(character.gender or "", "-"), inline=True
    )
    embed.add_field(name="RP Mode", value=character.rp_mode.title(), inline=True)
    embed.add_field(name="Occupation", value=_job_value(character, desired=False), inline=True)
    embed.add_field(name="Appearance", value=character.appearance or "-", inline=False)
    _add_long_field(embed, "Backstory", character.backstory or "-")
    if character.avatar_url:
        embed.set_image(url=character.avatar_url)
    embed.set_footer(text=f"{CHAR_ID_FOOTER_PREFIX}{character.id}")
    return embed


def _render_character_list(bot: commands.Bot, rows: list[Character], *, hide_dead: bool) -> str:
    visible = [c for c in rows if not (hide_dead and c.status in _TERMINAL_STATUSES)]
    if not visible:
        return "No characters to show." if hide_dead else "You have no characters yet."
    ordered = sorted(visible, key=lambda c: c.status in _TERMINAL_STATUSES)
    lines = [
        f"**{c.name}** — {bot.content.district(c.district_id).name} — {c.status}" for c in ordered
    ]
    return "\n".join(lines)


class CharacterCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        # `add_view` alone only makes the bot route interactions for these
        # static custom_ids; a message still needs `view=self.approval_view`
        # passed explicitly when sent, or it has no components at all.
        self.approval_view = ApprovalView(
            is_staff=self._interaction_is_staff,
            on_approve=self._handle_approve,
            on_changes=self._handle_changes,
            on_reject=self._handle_reject,
        )
        self.bot.add_view(self.approval_view)
        self.mode_switch_approval_view = ModeSwitchApprovalView(
            is_staff=self._interaction_is_staff,
            on_approve=self._handle_mode_switch_approve,
            on_decline=self._handle_mode_switch_decline,
        )
        self.bot.add_view(self.mode_switch_approval_view)
        self.profile_edit_approval_view = ProfileEditApprovalView(
            is_staff=self._interaction_is_staff,
            on_approve=self._handle_profile_edit_approve,
            on_decline=self._handle_profile_edit_decline,
        )
        self.bot.add_view(self.profile_edit_approval_view)
        self._announce_pending_characters.start()
        self._announce_pending_mode_switches.start()
        self._announce_pending_profile_edits.start()
        self._pending_listener_task = asyncio.create_task(self._listen_for_pending_characters())
        self._mode_switch_listener_task = asyncio.create_task(
            self._listen_for_pending_mode_switches()
        )
        self._profile_edit_listener_task = asyncio.create_task(
            self._listen_for_pending_profile_edits()
        )

    async def cog_unload(self) -> None:
        self._announce_pending_characters.cancel()
        self._announce_pending_mode_switches.cancel()
        self._announce_pending_profile_edits.cancel()
        self._pending_listener_task.cancel()
        self._mode_switch_listener_task.cancel()
        self._profile_edit_listener_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._pending_listener_task
        with contextlib.suppress(asyncio.CancelledError):
            await self._mode_switch_listener_task
        with contextlib.suppress(asyncio.CancelledError):
            await self._profile_edit_listener_task

    async def _interaction_is_staff(self, interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member):
            return False
        return await self.bot.is_staff(interaction.user)

    # ---------------------------------------------------------------- create

    group = app_commands.Group(name="character", description="Manage your characters")

    @group.command(name="create", description="Create a new character")
    @app_commands.describe(
        district="Which district to create this character in",
        avatar="Upload a faceclaim image -- required unless you give avatar_url instead",
        avatar_url=(
            "A working image URL (https, .png/.jpg/.jpeg/.webp/.gif) -- required unless you "
            "upload avatar instead"
        ),
    )
    @app_commands.autocomplete(district=autocomplete.districts)
    async def create(
        self,
        interaction: discord.Interaction,
        district: int,
        avatar: discord.Attachment | None = None,
        avatar_url: str | None = None,
    ) -> None:
        assert interaction.guild is not None
        assert isinstance(interaction.user, discord.Member)

        # `avatar_url`'s reachability check below is a real network round
        # trip -- well past the 3-second window Discord gives an
        # un-deferred interaction to produce its first response -- so this
        # always defers immediately and uses `interaction.followup` for
        # every reply from here down, including the early-return checks
        # that used to respond directly before this requirement existed.
        await interaction.response.defer(ephemeral=True)

        if district not in self.bot.content.districts:
            await interaction.followup.send(t("invalid_district"), ephemeral=True)
            return
        district_id = district

        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            if user.banned_at is not None:
                await interaction.followup.send(t("banned"), ephemeral=True)
                return
            if (
                district_id == constants.CAPITOL_DISTRICT_ID
                and not characters_svc.is_capitol_authorized(user)
            ):
                await interaction.followup.send(t("capitol_requires_authorization"), ephemeral=True)
                return
            max_characters = characters_svc.effective_max_characters(user, self.bot.settings)
            count = await session.execute(
                select(func.count())
                .select_from(Character)
                .where(
                    Character.user_id == user.id,
                    Character.status.in_(
                        [CharacterStatus.PENDING.value, CharacterStatus.APPROVED.value]
                    ),
                )
            )
            if int(count.scalar_one()) >= max_characters:
                await interaction.followup.send(
                    t("too_many_characters", limit=max_characters), ephemeral=True
                )
                return

        # FR-CHR-2: no character without a faceclaim -- exactly one of an
        # uploaded image or a working URL, checked here (before the wizard
        # even starts) rather than left to `/character avatar` afterward,
        # so it's never possible to end up with a pending character that
        # has none.
        if avatar is not None and avatar_url is not None:
            await interaction.followup.send(
                "Provide either a faceclaim image upload or an image URL, not both.",
                ephemeral=True,
            )
            return
        if avatar is None and avatar_url is None:
            await interaction.followup.send(t("avatar_required"), ephemeral=True)
            return
        if avatar is not None and (
            avatar.content_type is None or not avatar.content_type.startswith("image/")
        ):
            await interaction.followup.send(t("invalid_avatar_url"), ephemeral=True)
            return
        if avatar_url is not None:
            try:
                characters_svc.validate_avatar_url(avatar_url)
            except ValidationFailed as exc:
                await interaction.followup.send(t(exc.reason_key, **exc.fmt), ephemeral=True)
                return
            if not await characters_svc.verify_avatar_url_reachable(avatar_url):
                await interaction.followup.send(t("avatar_url_unreachable"), ephemeral=True)
                return

        await self._prompt_mode(interaction, district_id, avatar, avatar_url)

    async def _prompt_mode(
        self,
        interaction: discord.Interaction,
        district_id: int,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        async def on_mode_chosen(mode_interaction: discord.Interaction, rp_mode: str) -> None:
            await self._prompt_gender(mode_interaction, district_id, rp_mode, avatar, avatar_url)

        mode_lines = "\n".join(
            f"**{mode.title()}** -- {desc}" for mode, desc in RP_MODE_DESCRIPTIONS.items()
        )
        # `create()` already deferred its (only) interaction above -- this
        # is the first reply to it, so it has to go through `followup`,
        # not `response.send_message` (which would raise, already
        # acknowledged). Every step after this one gets a fresh
        # interaction of its own (the select/modal/button the player just
        # used), so none of them need this.
        await interaction.followup.send(
            "**Choose your character's roleplay mode** (changeable later, with a "
            f"{constants.MODE_SWITCH_COOLDOWN_DAYS}-real-day cooldown):\n{mode_lines}",
            view=RpModeSelectView(on_mode_chosen),
            ephemeral=True,
        )

    async def _prompt_gender(
        self,
        interaction: discord.Interaction,
        district_id: int,
        rp_mode: str,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        async def on_gender_chosen(
            gender_interaction: discord.Interaction, gender: str | None
        ) -> None:
            await self._prompt_details(
                gender_interaction, district_id, rp_mode, gender, avatar, avatar_url
            )

        await interaction.response.send_message(
            "**Choose your character's gender** (changeable later with `/character gender`) -- "
            "NPCs will use it when addressing or talking about them:",
            view=GenderSelectView(on_gender_chosen),
            ephemeral=True,
        )

    async def _prompt_details(
        self,
        interaction: discord.Interaction,
        district_id: int,
        rp_mode: str,
        gender: str | None,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        from panem_bot.modals import CharacterDetailsModal

        async def on_submit(
            modal_interaction: discord.Interaction,
            name: str,
            age_str: str,
            appearance: str,
            backstory: str,
            job_title: str,
        ) -> None:
            await self._validate_details_and_prompt_shift_phase(
                modal_interaction,
                district_id,
                rp_mode,
                gender,
                name,
                age_str,
                appearance,
                backstory,
                job_title,
                avatar,
                avatar_url,
            )

        max_age = characters_svc.max_age_for_district(district_id)
        placeholder = f"{constants.CHARACTER_AGE_MIN}-{max_age}"
        is_story = rp_mode == RpMode.STORY.value
        await interaction.response.send_modal(
            CharacterDetailsModal(
                on_submit=on_submit, age_placeholder=placeholder, is_story=is_story
            )
        )

    async def _validate_details_and_prompt_shift_phase(
        self,
        interaction: discord.Interaction,
        district_id: int,
        rp_mode: str,
        gender: str | None,
        name: str,
        age_str: str,
        appearance: str,
        backstory: str,
        job_title: str,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        try:
            age = int(age_str)
        except ValueError:
            max_age = characters_svc.max_age_for_district(district_id)
            await interaction.response.send_message(
                t("invalid_age", min=constants.CHARACTER_AGE_MIN, max=max_age), ephemeral=True
            )
            return
        is_story = rp_mode == RpMode.STORY.value
        try:
            characters_svc.validate_character_fields(
                district_id=district_id,
                name=name,
                age=age,
                appearance=appearance,
                backstory=backstory,
            )
            if not is_story:
                characters_svc.validate_job_title(job_title)
        except ValidationFailed as exc:
            await interaction.response.send_message(t(exc.reason_key, **exc.fmt), ephemeral=True)
            return

        async with self.bot.db() as session:
            try:
                await characters_svc.ensure_name_available(session, name)
            except ValidationFailed as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return

        if is_story:
            # Story-mode characters never work -- skip both the shift-phase
            # and illicit-declaration steps entirely.
            await self._finish_create(
                interaction,
                district_id,
                rp_mode,
                gender,
                name,
                age,
                appearance,
                backstory,
                None,
                None,
                False,
                avatar,
                avatar_url,
            )
            return

        async def on_phase_chosen(phase_interaction: discord.Interaction, shift_phase: str) -> None:
            await self._prompt_illicit(
                phase_interaction,
                district_id,
                rp_mode,
                gender,
                name,
                age,
                appearance,
                backstory,
                job_title,
                shift_phase,
                avatar,
                avatar_url,
            )

        await interaction.response.send_message(
            "When does your character work their shift?",
            view=ShiftPhaseSelectView(on_phase_chosen),
            ephemeral=True,
        )

    async def _prompt_illicit(
        self,
        interaction: discord.Interaction,
        district_id: int,
        rp_mode: str,
        gender: str | None,
        name: str,
        age: int,
        appearance: str,
        backstory: str,
        job_title: str,
        shift_phase: str,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        async def on_illicit_chosen(
            illicit_interaction: discord.Interaction, job_is_illicit: bool
        ) -> None:
            await self._finish_create(
                illicit_interaction,
                district_id,
                rp_mode,
                gender,
                name,
                age,
                appearance,
                backstory,
                job_title,
                shift_phase,
                job_is_illicit,
                avatar,
                avatar_url,
            )

        await interaction.response.send_message(
            "Is this job illicit -- under-the-table work the Capitol doesn't sanction "
            "(smuggling, black-market trading, and the like)?",
            view=IllicitDeclareView(on_illicit_chosen),
            ephemeral=True,
        )

    async def _finish_create(
        self,
        interaction: discord.Interaction,
        district_id: int,
        rp_mode: str,
        gender: str | None,
        name: str,
        age: int,
        appearance: str,
        backstory: str,
        job_title: str | None,
        shift_phase: str | None,
        job_is_illicit: bool,
        avatar: discord.Attachment | None,
        avatar_url: str | None,
    ) -> None:
        # An uploaded attachment's own Discord CDN URL already "works" --
        # Discord is serving it right now -- so it's a fine `avatar_url`
        # to create the character with immediately; the block below then
        # tries to upgrade it to a permanent URL exactly the way
        # `/character avatar`'s own attachment option does (`_persist_
        # avatar_upload`), without blocking creation on that upgrade
        # succeeding -- `create()` already confirmed this is one or the
        # other, never neither.
        initial_avatar_url = avatar.url if avatar is not None else avatar_url
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            try:
                character = await characters_svc.create_character(
                    session,
                    user=user,
                    district_id=district_id,
                    name=name,
                    age=age,
                    gender=gender,
                    appearance=appearance,
                    backstory=backstory,
                    job_title=job_title,
                    shift_phase=shift_phase,
                    job_is_illicit=job_is_illicit,
                    max_characters=characters_svc.effective_max_characters(user, self.bot.settings),
                    rp_mode=rp_mode,
                    avatar_url=initial_avatar_url,
                )
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            character_id = character.id

        if avatar is not None:
            data = await avatar.read()
            persisted_url = await self._persist_avatar_upload(
                character_id=character_id,
                discord_id=interaction.user.id,
                data=data,
                content_type=avatar.content_type or "",
                filename=avatar.filename,
            )
            if persisted_url is not None:
                async with self.bot.db() as session:
                    row = await session.get(Character, character_id)
                    assert row is not None
                    row.avatar_url = persisted_url

        await interaction.response.send_message(t("character_created", name=name), ephemeral=True)
        await self._post_approval_embed(character_id, applicant_discord_id=interaction.user.id)

    async def _post_approval_embed(self, character_id: int, *, applicant_discord_id: int) -> None:
        """Posts the staff-approval embed and stamps `approval_notified_at`
        so `_announce_pending_characters` doesn't post it again. Takes a
        bare `applicant_discord_id` rather than an `interaction` so the
        background task (announcing a character the web dashboard created,
        with no interaction of its own) can call this too."""
        channel = self.bot.get_channel(self.bot.settings.approval_channel_id)
        if channel is None:
            return
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if character.approval_notified_at is not None:
                # Already posted -- both the poll and the instant Redis
                # listener below can end up calling this for the same
                # character in a rare near-simultaneous race; this makes
                # the method idempotent regardless of caller.
                return
            district = self.bot.content.district(character.district_id)
            embed = _build_character_embed(
                character, district_name=district.name, applicant_discord_id=applicant_discord_id
            )
            character.approval_notified_at = dt.datetime.now(dt.UTC)

        await channel.send(embed=embed, view=self.approval_view)

    @tasks.loop(minutes=constants.CHARACTER_APPROVAL_POLL_INTERVAL_MINUTES)
    async def _announce_pending_characters(self) -> None:
        """Picks up characters the web dashboard created (`panem_api.
        dashboard_routes`, no bot token of its own to post an embed with)
        and announces them exactly like `/character create` announces its
        own -- everything else about approval (the buttons, `/staff
        approve`, ...) is unchanged either way."""
        async with self.bot.db() as session:
            rows = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.status == CharacterStatus.PENDING.value,
                        Character.approval_notified_at.is_(None),
                    )
                )
            ).all()
        for character_id, discord_id in rows:
            await self._post_approval_embed(character_id, applicant_discord_id=discord_id)

    @_announce_pending_characters.before_loop
    async def _before_announce_pending_characters(self) -> None:
        await self.bot.wait_until_ready()

    async def _try_announce(self, character_id: int) -> None:
        """`_listen_for_pending_characters`'s per-message handler: looks up
        the applicant's `discord_id` and confirms the character is still
        pending and unannounced before calling `_post_approval_embed` --
        same shape as `_announce_pending_characters`'s own query, just for
        one character instead of every outstanding one."""
        async with self.bot.db() as session:
            row = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.id == character_id,
                        Character.status == CharacterStatus.PENDING.value,
                        Character.approval_notified_at.is_(None),
                    )
                )
            ).first()
        if row is None:
            return
        _, discord_id = row
        await self._post_approval_embed(character_id, applicant_discord_id=discord_id)

    async def _listen_for_pending_characters(self) -> None:
        """Instant counterpart to `_announce_pending_characters`'s poll:
        `panem_api.dashboard_routes`'s character-creation endpoint
        publishes the new character's id on `CHARACTER_PENDING_CHANNEL`
        the moment it's created, so a dashboard-made character gets
        announced right away instead of waiting up to `constants.
        CHARACTER_APPROVAL_POLL_INTERVAL_MINUTES` for the poll's next
        pass (which stays running as a fallback for a publish that never
        reaches a listening bot, e.g. it was down at that moment)."""
        await self.bot.wait_until_ready()
        pubsub = self.bot.redis.pubsub()
        await pubsub.subscribe(CHARACTER_PENDING_CHANNEL)
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                try:
                    character_id = int(message["data"])
                except (TypeError, ValueError):
                    logger.warning("pending_character_bad_payload", data=message["data"])
                    continue
                try:
                    await self._try_announce(character_id)
                except Exception:
                    logger.exception("pending_character_announce_failed", character_id=character_id)
        finally:
            await pubsub.unsubscribe(CHARACTER_PENDING_CHANNEL)
            await pubsub.aclose()

    # ------------------------------------------------------- mode-switch flow

    async def _post_mode_switch_approval_embed(
        self, character_id: int, *, applicant_discord_id: int
    ) -> None:
        """Mode-switch equivalent of `_post_approval_embed` -- posts the
        staff embed for a staged mode switch
        (`panem_shared.rp_modes.stage_mode_switch`) and stamps
        `pending_mode_switch_notified_at` so this stays idempotent the same
        way `_post_approval_embed` is against its own poll/listener race."""
        channel = self.bot.get_channel(self.bot.settings.approval_channel_id)
        if channel is None:
            return
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if (
                character.pending_rp_mode is None
                or character.pending_mode_switch_notified_at is not None
            ):
                return
            district = self.bot.content.district(character.district_id)
            embed = discord.Embed(
                title=f"Mode Switch Request: {character.name}", color=discord.Color.gold()
            )
            embed.add_field(name="Applicant", value=f"<@{applicant_discord_id}>", inline=True)
            embed.add_field(name="District", value=district.name, inline=True)
            embed.add_field(name="Current Mode", value=character.rp_mode.title(), inline=True)
            embed.add_field(
                name="Requested Mode", value=character.pending_rp_mode.title(), inline=True
            )
            shift_label = SHIFT_PHASE_LABELS.get(
                character.pending_shift_phase or "", character.pending_shift_phase
            )
            illicit_suffix = " [illicit]" if character.pending_job_is_illicit else ""
            embed.add_field(
                name="Desired Job",
                value=f"{character.pending_job_title} ({shift_label} shift){illicit_suffix}",
                inline=True,
            )
            embed.set_footer(text=f"{CHAR_ID_FOOTER_PREFIX}{character.id}")
            character.pending_mode_switch_notified_at = dt.datetime.now(dt.UTC)

        await channel.send(embed=embed, view=self.mode_switch_approval_view)

    @tasks.loop(minutes=constants.CHARACTER_APPROVAL_POLL_INTERVAL_MINUTES)
    async def _announce_pending_mode_switches(self) -> None:
        """Mode-switch equivalent of `_announce_pending_characters` -- picks
        up a switch staged by the web dashboard (no bot token of its own to
        post with) that the instant listener below missed."""
        async with self.bot.db() as session:
            rows = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.pending_rp_mode.is_not(None),
                        Character.pending_mode_switch_notified_at.is_(None),
                    )
                )
            ).all()
        for character_id, discord_id in rows:
            await self._post_mode_switch_approval_embed(
                character_id, applicant_discord_id=discord_id
            )

    @_announce_pending_mode_switches.before_loop
    async def _before_announce_pending_mode_switches(self) -> None:
        await self.bot.wait_until_ready()

    async def _try_announce_mode_switch(self, character_id: int) -> None:
        async with self.bot.db() as session:
            row = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.id == character_id,
                        Character.pending_rp_mode.is_not(None),
                        Character.pending_mode_switch_notified_at.is_(None),
                    )
                )
            ).first()
        if row is None:
            return
        _, discord_id = row
        await self._post_mode_switch_approval_embed(character_id, applicant_discord_id=discord_id)

    async def _listen_for_pending_mode_switches(self) -> None:
        """Instant counterpart to `_announce_pending_mode_switches`'s poll,
        mirroring `_listen_for_pending_characters` exactly but on its own
        channel (`CHARACTER_MODE_SWITCH_PENDING_CHANNEL`) since a mode
        switch and a fresh application announce different things."""
        await self.bot.wait_until_ready()
        pubsub = self.bot.redis.pubsub()
        await pubsub.subscribe(CHARACTER_MODE_SWITCH_PENDING_CHANNEL)
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                try:
                    character_id = int(message["data"])
                except (TypeError, ValueError):
                    logger.warning("pending_mode_switch_bad_payload", data=message["data"])
                    continue
                try:
                    await self._try_announce_mode_switch(character_id)
                except Exception:
                    logger.exception(
                        "pending_mode_switch_announce_failed", character_id=character_id
                    )
        finally:
            await pubsub.unsubscribe(CHARACTER_MODE_SWITCH_PENDING_CHANNEL)
            await pubsub.aclose()

    async def _handle_mode_switch_approve(
        self, interaction: discord.Interaction, character_id: int
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if character.pending_rp_mode is None:
                await interaction.response.send_message("Already handled.", ephemeral=True)
                return
            new_mode_label = character.pending_rp_mode.title()
            rp_modes_svc.apply_staged_mode_switch(character, dt.datetime.now(dt.UTC))
            clock = await session.get(WorldClock, 1)
            if clock is not None:
                await shifts_svc.get_or_open_shift_for_character(session, character, clock.tick)
            user = await session.get(User, character.user_id)
            char_name, discord_id = character.name, user.discord_id

        await self._disable_approval_message(interaction, f"Approved by {interaction.user.mention}")
        await interaction.response.send_message(
            f"Approved **{char_name}**'s switch to {new_mode_label} mode.", ephemeral=True
        )

        guild = interaction.guild
        member = guild.get_member(discord_id) if guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(t("mode_switch_approved_dm", name=char_name, mode=new_mode_label))

    async def _handle_mode_switch_decline(
        self, interaction: discord.Interaction, character_id: int, reason: str
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if character.pending_rp_mode is None:
                await interaction.response.send_message("Already handled.", ephemeral=True)
                return
            new_mode_label = character.pending_rp_mode.title()
            char_name = character.name
            discord_id = (await session.get(User, character.user_id)).discord_id
            rp_modes_svc.discard_staged_mode_switch(character)

        await self._disable_approval_message(interaction, f"Declined by {interaction.user.mention}")
        await interaction.response.send_message("Declined.", ephemeral=True)

        member = interaction.guild.get_member(discord_id) if interaction.guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(
                    t("mode_switch_declined_dm", name=char_name, mode=new_mode_label, note=reason)
                )

    # --------------------------------------------------------- approval flow

    async def _handle_approve(self, interaction: discord.Interaction, character_id: int) -> None:
        async with self.bot.db() as session:
            try:
                character = await characters_svc.get_character(session, character_id)
                district = self.bot.content.district(character.district_id)
                await characters_svc.approve_character(session, character, district=district)
            except ServiceError:
                await interaction.response.send_message("Already handled.", ephemeral=True)
                return
            user = await session.get(User, character.user_id)
            char_name, discord_id, district_id = character.name, user.discord_id, district.id
            forum_row = (
                await session.execute(
                    select(DiscordChannel).where(
                        DiscordChannel.district_id == district_id,
                        DiscordChannel.kind == ChannelKind.FORUM.value,
                    )
                )
            ).scalar_one_or_none()
            forum_channel_id = forum_row.channel_id if forum_row is not None else None
            announce_embed = _build_character_embed(
                character, district_name=district.name, applicant_discord_id=discord_id
            )

        await self._disable_approval_message(interaction, f"Approved by {interaction.user.mention}")
        await interaction.response.send_message(f"Approved **{char_name}**.", ephemeral=True)

        # Public "new citizen" announcement -- same embed the staff-only
        # approval channel got (district/age/RP mode/job/appearance/
        # backstory/faceclaim), minus the Approve/Reject buttons, for
        # whichever channel `CHARACTER_ANNOUNCE_CHANNEL_ID` names (meant
        # to be one the roleplay role can see). Unset or unreachable just
        # skips this -- it's an announcement, never something approval
        # itself should fail over.
        announce_channel_id = self.bot.settings.character_announce_channel_id  # type: ignore[attr-defined]
        if announce_channel_id:
            announce_channel = self.bot.get_channel(announce_channel_id)
            if announce_channel is not None:
                with contextlib.suppress(discord.HTTPException):
                    await announce_channel.send(embed=announce_embed)
            else:
                logger.warning(
                    "character_announce_channel_missing",
                    character_id=character_id,
                    channel_id=announce_channel_id,
                )

        guild = interaction.guild
        assert guild is not None
        member = guild.get_member(discord_id)
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(
                    t("character_approved_dm", name=char_name, district=district.name)
                )
            await self._grant_district_forum_access(
                guild,
                member=member,
                forum_channel_id=forum_channel_id,
                character_id=character_id,
                district_id=district_id,
                char_name=char_name,
            )

    async def _grant_district_forum_access(
        self,
        guild: discord.Guild,
        *,
        member: discord.Member,
        forum_channel_id: int | None,
        character_id: int,
        district_id: int,
        char_name: str,
    ) -> None:
        """Per-user, not per-role: there's no district role anymore for a
        channel's own overwrites to key off of (see the module docstring),
        so an approved character's own district forum grants its member
        view+post access directly, same permission shape `/staff channel
        unlock` grants a role -- except this one is only ever view+post
        for exactly this one member on exactly this one forum, never a
        standing role-wide grant. A role unlocked onto the forum (e.g. the
        configured roleplay role, `ROLEPLAY_ROLE_ID`) still only ever gives
        *view* access (`StaffCog.channel_unlock`/`channel_unlock_all`) --
        posting stays exclusively this per-member path."""
        if forum_channel_id is None:
            logger.warning(
                "character_approve_forum_not_registered",
                character_id=character_id,
                district_id=district_id,
            )
            return
        forum = guild.get_channel(forum_channel_id)
        if forum is None:
            logger.warning(
                "character_approve_forum_missing",
                character_id=character_id,
                district_id=district_id,
                channel_id=forum_channel_id,
            )
            return
        overwrite = forum.overwrites_for(member)
        overwrite.view_channel = True
        overwrite.send_messages = True
        overwrite.send_messages_in_threads = True
        try:
            await forum.set_permissions(
                member,
                overwrite=overwrite,
                reason=f"Character approved: {char_name}",
            )
        except discord.HTTPException:
            logger.warning(
                "character_approve_forum_grant_failed",
                character_id=character_id,
                district_id=district_id,
            )

    async def _handle_changes(
        self, interaction: discord.Interaction, character_id: int, note: str
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            characters_svc.request_changes(character)
            char_name, discord_id = (
                character.name,
                (await session.get(User, character.user_id)).discord_id,
            )

        await self._disable_approval_message(
            interaction, f"Changes requested by {interaction.user.mention}"
        )
        await interaction.response.send_message("Requested changes.", ephemeral=True)

        member = interaction.guild.get_member(discord_id) if interaction.guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(t("character_changes_dm", name=char_name, note=note))

    async def _handle_reject(
        self, interaction: discord.Interaction, character_id: int, reason: str
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            characters_svc.reject_character(character)
            district = self.bot.content.district(character.district_id)
            discord_id = (await session.get(User, character.user_id)).discord_id
            char_name = character.name

            log_embed = discord.Embed(
                title=f"Character Rejected: {char_name}", color=discord.Color.red()
            )
            log_embed.add_field(name="Applicant", value=f"<@{discord_id}>", inline=True)
            log_embed.add_field(name="District", value=district.name, inline=True)
            log_embed.add_field(name="Age", value=str(character.age), inline=True)
            log_embed.add_field(
                name="Appearance", value=_field_value(character.appearance or "-"), inline=False
            )
            _add_long_field(log_embed, "Backstory", character.backstory or "-")
            log_embed.add_field(name="Rejected by", value=interaction.user.mention, inline=True)
            log_embed.add_field(name="Reason", value=_field_value(reason or "-"), inline=True)

            # Rejected applications never became real characters -- log the
            # details to #panem-log for the record, then drop the row rather
            # than keeping a `rejected` character around forever.
            await session.delete(character)

        log_channel = interaction.client.get_channel(self.bot.settings.log_channel_id)
        if isinstance(log_channel, discord.TextChannel):
            await log_channel.send(embed=log_embed)

        await self._disable_approval_message(interaction, f"Rejected by {interaction.user.mention}")
        await interaction.response.send_message("Rejected.", ephemeral=True)

        member = interaction.guild.get_member(discord_id) if interaction.guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(t("character_rejected_dm", name=char_name, note=reason))

    async def _disable_approval_message(self, interaction: discord.Interaction, note: str) -> None:
        message = interaction.message
        if message is None:
            return
        embed = message.embeds[0] if message.embeds else discord.Embed()
        embed.add_field(name="Resolution", value=note, inline=False)
        await message.edit(embed=embed, view=None)

    # ------------------------------------------------------------ commands

    @group.command(name="list", description="List your characters")
    async def list_characters(self, interaction: discord.Interaction) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            rows = (
                (
                    await session.execute(
                        select(Character).where(Character.user_id == user.id).order_by(Character.id)
                    )
                )
                .scalars()
                .all()
            )
        if not rows:
            await interaction.response.send_message("You have no characters yet.", ephemeral=True)
            return

        async def on_toggle(toggle_interaction: discord.Interaction, hide_dead: bool) -> None:
            await toggle_interaction.response.edit_message(
                content=_render_character_list(self.bot, list(rows), hide_dead=hide_dead),
                view=CharacterListView(
                    target_discord_id=interaction.user.id,
                    on_toggle=on_toggle,
                    hide_dead=hide_dead,
                ),
            )

        await interaction.response.send_message(
            _render_character_list(self.bot, list(rows), hide_dead=False),
            view=CharacterListView(
                target_discord_id=interaction.user.id, on_toggle=on_toggle, hide_dead=False
            ),
            ephemeral=True,
        )

    @group.command(name="edit", description="Edit a pending character and resubmit for approval")
    @app_commands.describe(character="Character name")
    @app_commands.autocomplete(character=autocomplete.own_pending)
    async def edit(self, interaction: discord.Interaction, character: str) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            if row.status != CharacterStatus.PENDING.value:
                await interaction.response.send_message(t("not_pending"), ephemeral=True)
                return
            character_id = row.id
            district_id = row.district_id
            current_shift_phase = row.shift_phase
            prefill = {
                "name": row.name,
                "age": str(row.age),
                "appearance": row.appearance,
                "backstory": row.backstory,
                "job_title": row.job_title or "",
            }

        from panem_bot.modals import CharacterDetailsModal

        async def on_submit(
            modal_interaction: discord.Interaction,
            name: str,
            age_str: str,
            appearance: str,
            backstory: str,
            job_title: str,
        ) -> None:
            await self._validate_edit_and_prompt_shift_phase(
                modal_interaction,
                character_id,
                district_id,
                name,
                age_str,
                appearance,
                backstory,
                job_title,
                current_shift_phase,
            )

        max_age = characters_svc.max_age_for_district(district_id)
        placeholder = f"{constants.CHARACTER_AGE_MIN}-{max_age}"
        await interaction.response.send_modal(
            CharacterDetailsModal(on_submit=on_submit, age_placeholder=placeholder, prefill=prefill)
        )

    async def _validate_edit_and_prompt_shift_phase(
        self,
        interaction: discord.Interaction,
        character_id: int,
        district_id: int,
        name: str,
        age_str: str,
        appearance: str,
        backstory: str,
        job_title: str,
        current_shift_phase: str | None,
    ) -> None:
        try:
            age = int(age_str)
        except ValueError:
            max_age = characters_svc.max_age_for_district(district_id)
            await interaction.response.send_message(
                t("invalid_age", min=constants.CHARACTER_AGE_MIN, max=max_age), ephemeral=True
            )
            return
        try:
            characters_svc.validate_character_fields(
                district_id=district_id,
                name=name,
                age=age,
                appearance=appearance,
                backstory=backstory,
            )
            characters_svc.validate_job_title(job_title)
        except ValidationFailed as exc:
            await interaction.response.send_message(t(exc.reason_key, **exc.fmt), ephemeral=True)
            return

        async with self.bot.db() as session:
            row = await characters_svc.get_character(session, character_id)
            if row.status != CharacterStatus.PENDING.value:
                await interaction.response.send_message(t("not_pending"), ephemeral=True)
                return
            try:
                await characters_svc.ensure_name_available(
                    session, name, exclude_character_id=character_id
                )
            except ValidationFailed as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return

        async def on_phase_chosen(phase_interaction: discord.Interaction, shift_phase: str) -> None:
            await self._handle_edit_submit(
                phase_interaction,
                character_id,
                name,
                age,
                appearance,
                backstory,
                job_title,
                shift_phase,
            )

        await interaction.response.send_message(
            "When does your character work their shift?",
            view=ShiftPhaseSelectView(on_phase_chosen, current_phase=current_shift_phase),
            ephemeral=True,
        )

    async def _handle_edit_submit(
        self,
        interaction: discord.Interaction,
        character_id: int,
        name: str,
        age: int,
        appearance: str,
        backstory: str,
        job_title: str,
        shift_phase: str,
    ) -> None:
        async with self.bot.db() as session:
            row = await characters_svc.get_character(session, character_id)
            if row.status != CharacterStatus.PENDING.value:
                await interaction.response.send_message(t("not_pending"), ephemeral=True)
                return
            row.name = name
            row.age = age
            row.appearance = appearance
            row.backstory = backstory
            row.job_title = job_title
            row.shift_phase = shift_phase
            # `_post_approval_embed` is a no-op once this is set (its
            # idempotency guard against the poll/Redis-listener race) --
            # a first-time submission leaves it unset until that initial
            # post, but a character staff sent back via "Request Changes"
            # already has it set from *that* post, so without clearing it
            # here every resubmission after the first one silently
            # wouldn't repost at all.
            row.approval_notified_at = None

        await interaction.response.send_message(
            f"**{name}** updated and resubmitted for approval.", ephemeral=True
        )
        await self._post_approval_embed(character_id, applicant_discord_id=interaction.user.id)

    @group.command(name="retire", description="Retire an approved character")
    @app_commands.describe(character="Character name")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def retire(self, interaction: discord.Interaction, character: str) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            try:
                await characters_svc.retire_character(session, row)
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            name = row.name

        await interaction.response.send_message(t("character_retired", name=name), ephemeral=True)

    @group.command(name="mode", description="Switch a character's RP mode (real-day cooldown)")
    @app_commands.describe(character="Character name", new_mode="The mode to switch to")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def mode(
        self, interaction: discord.Interaction, character: str, new_mode: RpMode
    ) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            try:
                rp_modes_svc.check_can_switch_mode(row, new_mode, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            character_id, current_mode, name = row.id, row.rp_mode, row.name
            needs_job_info = rp_modes_svc.mode_switch_needs_job_info(row, new_mode)

        if needs_job_info:
            # Never been Life/Simulation before -- no job on file to fall
            # back to, so this needs the same job-title/shift-phase/illicit
            # prompts character creation uses, then staff sign-off, same as
            # a fresh application. `current_mode` stays in effect (and
            # playable) the whole time this is pending -- see
            # `Character.pending_rp_mode`'s docstring.
            await self._prompt_mode_switch_job_info(interaction, character_id, name, new_mode)
            return

        async def on_confirm(confirm_interaction: discord.Interaction) -> None:
            async with self.bot.db() as confirm_session:
                char = await confirm_session.get(Character, character_id)
                if char is None:
                    await confirm_interaction.response.edit_message(
                        content=t("character_not_found"), view=None
                    )
                    return
                try:
                    rp_modes_svc.switch_mode(char, new_mode, dt.datetime.now(dt.UTC))
                except ServiceError as exc:
                    await confirm_interaction.response.edit_message(
                        content=t(exc.reason_key, **exc.fmt), view=None
                    )
                    return
            await confirm_interaction.response.edit_message(
                content=(
                    f"**{name}** is now in **{new_mode.value.title()}** mode. "
                    f"Next switch available in {constants.MODE_SWITCH_COOLDOWN_DAYS} real days."
                ),
                view=None,
            )

        description = RP_MODE_DESCRIPTIONS[new_mode.value]
        await interaction.response.send_message(
            f"**{name}** is currently in **{current_mode.title()}** mode.\n"
            f"Switching to **{new_mode.value.title()}** mode: {description}\n\n"
            f"This locks in for {constants.MODE_SWITCH_COOLDOWN_DAYS} real days before you can "
            "switch again. Are you sure?",
            view=ConfirmView(target_discord_id=interaction.user.id, on_confirm=on_confirm),
            ephemeral=True,
        )

    async def _prompt_mode_switch_job_info(
        self,
        interaction: discord.Interaction,
        character_id: int,
        name: str,
        new_mode: RpMode,
    ) -> None:
        from panem_bot.modals import JobInfoModal

        async def on_submit(modal_interaction: discord.Interaction, job_title: str) -> None:
            try:
                characters_svc.validate_job_title(job_title)
            except ValidationFailed as exc:
                await modal_interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return

            async def on_phase_chosen(
                phase_interaction: discord.Interaction, shift_phase: str
            ) -> None:
                await self._prompt_mode_switch_illicit(
                    phase_interaction, character_id, name, new_mode, job_title, shift_phase
                )

            await modal_interaction.response.send_message(
                "When will your character work their shift?",
                view=ShiftPhaseSelectView(on_phase_chosen),
                ephemeral=True,
            )

        await interaction.response.send_modal(JobInfoModal(on_submit=on_submit))

    async def _prompt_mode_switch_illicit(
        self,
        interaction: discord.Interaction,
        character_id: int,
        name: str,
        new_mode: RpMode,
        job_title: str,
        shift_phase: str,
    ) -> None:
        async def on_illicit_chosen(
            illicit_interaction: discord.Interaction, job_is_illicit: bool
        ) -> None:
            await self._finish_mode_switch_request(
                illicit_interaction,
                character_id,
                name,
                new_mode,
                job_title,
                shift_phase,
                job_is_illicit,
            )

        await interaction.response.send_message(
            "Is this job illicit -- under-the-table work the Capitol doesn't sanction "
            "(smuggling, black-market trading, and the like)?",
            view=IllicitDeclareView(on_illicit_chosen),
            ephemeral=True,
        )

    async def _finish_mode_switch_request(
        self,
        interaction: discord.Interaction,
        character_id: int,
        name: str,
        new_mode: RpMode,
        job_title: str,
        shift_phase: str,
        job_is_illicit: bool,
    ) -> None:
        async with self.bot.db() as session:
            char = await session.get(Character, character_id)
            if char is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            try:
                rp_modes_svc.check_can_switch_mode(char, new_mode, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            rp_modes_svc.stage_mode_switch(
                char,
                new_mode,
                job_title=job_title,
                shift_phase=shift_phase,
                job_is_illicit=job_is_illicit,
            )

        await interaction.response.send_message(
            f"**{name}**'s switch to **{new_mode.value.title()}** mode has been sent to staff "
            f"for approval -- **{name}** stays in their current mode until then.",
            ephemeral=True,
        )
        await self._post_mode_switch_approval_embed(
            character_id, applicant_discord_id=interaction.user.id
        )

    @group.command(name="crime", description="Enable or disable committing/being targeted by crime")
    @app_commands.describe(character="Character name", enabled="Whether crime should be enabled")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def crime(self, interaction: discord.Interaction, character: str, enabled: bool) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            try:
                rp_modes_svc.check_can_toggle_crime(row, enabled, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            character_id, name = row.id, row.name

        async def on_confirm(confirm_interaction: discord.Interaction) -> None:
            async with self.bot.db() as confirm_session:
                char = await confirm_session.get(Character, character_id)
                if char is None:
                    await confirm_interaction.response.edit_message(
                        content=t("character_not_found"), view=None
                    )
                    return
                try:
                    rp_modes_svc.toggle_crime(char, enabled, dt.datetime.now(dt.UTC))
                except ServiceError as exc:
                    await confirm_interaction.response.edit_message(
                        content=t(exc.reason_key, **exc.fmt), view=None
                    )
                    return
            verb = "enabled" if enabled else "disabled"
            await confirm_interaction.response.edit_message(
                content=(
                    f"**{name}** has crime {verb}. Next toggle available in "
                    f"{constants.CRIME_TOGGLE_COOLDOWN_DAYS} real day."
                ),
                view=None,
            )

        verb = "enable" if enabled else "disable"
        consequence = (
            "You won't be able to commit crime, and no one will be able to commit crime "
            "against you."
            if not enabled
            else "You'll be able to commit crime again, and others will be able to target you."
        )
        await interaction.response.send_message(
            f"{verb.title()} crime for **{name}**? {consequence}\n\n"
            f"This locks in for {constants.CRIME_TOGGLE_COOLDOWN_DAYS} real day before you can "
            "toggle again. Are you sure?",
            view=ConfirmView(target_discord_id=interaction.user.id, on_confirm=on_confirm),
            ephemeral=True,
        )

    @group.command(
        name="afflict", description="Self-inflict an injury or affliction (Life mode only)"
    )
    @app_commands.describe(
        character="Character name",
        type="Affliction type (from the staff-authored catalog)",
        cause="What happened, and how",
    )
    @app_commands.autocomplete(
        character=autocomplete.own_approved, type=autocomplete.affliction_types
    )
    async def afflict(
        self, interaction: discord.Interaction, character: str, type: str, cause: str
    ) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            if row.rp_mode != RpMode.LIFE.value:
                await interaction.response.send_message(t("affliction_wrong_mode"), ephemeral=True)
                return
            affliction_type = (
                await session.execute(select(AfflictionType).where(AfflictionType.name == type))
            ).scalar_one_or_none()
            if affliction_type is None:
                await interaction.response.send_message(
                    t("affliction_type_not_found"), ephemeral=True
                )
                return
            character_id, affliction_type_id, name = row.id, affliction_type.id, row.name
            affliction_name, description = affliction_type.name, affliction_type.description
            cure_note = (
                "PERMANENT -- cannot be cured."
                if affliction_type.is_permanent
                else (
                    f"Cured once {affliction_type.cure_stat} rises above "
                    f"{affliction_type.cure_threshold:g}."
                    if affliction_type.cure_stat is not None
                    else "No automatic cure condition set -- ask staff."
                )
            )

        async def on_confirm(confirm_interaction: discord.Interaction) -> None:
            async with self.bot.db() as confirm_session:
                char = await confirm_session.get(Character, character_id)
                affliction_type_row = await confirm_session.get(AfflictionType, affliction_type_id)
                if char is None or affliction_type_row is None:
                    await confirm_interaction.response.edit_message(
                        content=t("character_not_found"), view=None
                    )
                    return
                try:
                    await afflictions_svc.apply_manual_affliction(
                        confirm_session,
                        character=char,
                        affliction_type=affliction_type_row,
                        cause=cause,
                    )
                except ServiceError as exc:
                    await confirm_interaction.response.edit_message(
                        content=t(exc.reason_key, **exc.fmt), view=None
                    )
                    return
            await confirm_interaction.response.edit_message(
                content=t("affliction_ok", name=name, affliction=affliction_name, cause=cause),
                view=None,
            )

        await interaction.response.send_message(
            f"Afflict **{name}** with **{affliction_name}**? {description}\n"
            f"{cure_note}\n\nCause: {cause}\n\nThis can't be undone by yourself -- are you sure?",
            view=ConfirmView(target_discord_id=interaction.user.id, on_confirm=on_confirm),
            ephemeral=True,
        )

    @group.command(name="die", description="End your character's life (Life mode only)")
    @app_commands.describe(character="Character name", cause="How it happened (optional)")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def die(
        self, interaction: discord.Interaction, character: str, cause: str | None = None
    ) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            if row.rp_mode != RpMode.LIFE.value:
                await interaction.response.send_message(t("death_wrong_mode"), ephemeral=True)
                return
            if row.status == CharacterStatus.DEAD.value:
                await interaction.response.send_message(
                    t("character_already_dead", name=row.name), ephemeral=True
                )
                return
            character_id, name = row.id, row.name

        async def on_confirm(confirm_interaction: discord.Interaction) -> None:
            async with self.bot.db() as confirm_session:
                char = await confirm_session.get(Character, character_id)
                if char is None:
                    await confirm_interaction.response.edit_message(
                        content=t("character_not_found"), view=None
                    )
                    return
                try:
                    afflictions_svc.mark_dead(char, cause)
                except ServiceError as exc:
                    await confirm_interaction.response.edit_message(
                        content=t(exc.reason_key, **exc.fmt), view=None
                    )
                    return
                discord_id = (await confirm_session.get(User, char.user_id)).discord_id
                death_cause = char.death_cause
            await confirm_interaction.response.edit_message(
                content=t("death_ok", name=name), view=None
            )

            member = (
                confirm_interaction.guild.get_member(discord_id)
                if confirm_interaction.guild
                else None
            )
            if member:
                with contextlib.suppress(discord.Forbidden):
                    await member.send(
                        t(
                            "character_death_dm",
                            name=name,
                            cause=death_cause or "No cause given.",
                        )
                    )

        await interaction.response.send_message(
            f"End **{name}**'s life permanently? This cannot be undone.\n\n"
            + (f"Cause: {cause}" if cause else "No cause given."),
            view=ConfirmView(
                target_discord_id=interaction.user.id,
                on_confirm=on_confirm,
                confirm_label="End character",
            ),
            ephemeral=True,
        )

    @group.command(name="status", description="Show a character's status")
    @app_commands.describe(character="Character name")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def status(self, interaction: discord.Interaction, character: str) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            job_name = row.job_title or "Unemployed"
            if row.job_title and row.job_is_illicit:
                job_name += " (illicit)"
            location_name = "-"
            if row.location_id:
                district = self.bot.content.district(row.current_district_id)
                location = next(
                    (loc for loc in district.locations if loc.id == row.location_id), None
                )
                location_name = location.name if location else row.location_id

            clock = await session.get(WorldClock, 1)
            current_tick = clock.tick if clock is not None else 0
            open_shift = await shifts_svc.get_or_open_shift_for_character(
                session, row, current_tick
            )
            if open_shift is not None:
                due_time = clock_string(open_shift.tick_due)
                if current_tick >= open_shift.tick_due:
                    shift_value = f"Overdue since {due_time} -- work it now!"
                else:
                    shift_value = f"Open, due by {due_time}"
            elif row.shift_phase is not None:
                _phase_start, phase_end = shifts_svc.phase_window_for_tick(current_tick)
                prior_shift = (
                    await session.execute(
                        select(Shift).where(
                            Shift.character_id == row.id,
                            Shift.tick_due == phase_end,
                        )
                    )
                ).scalar_one_or_none()
                if prior_shift is not None and prior_shift.result == ShiftResult.COMPLETED.value:
                    shift_value = f"Shift completed for today -- works {phase_time_range(DayPhase(row.shift_phase))}"
                elif prior_shift is not None and prior_shift.result == ShiftResult.MISSED.value:
                    shift_value = f"Shift missed for today -- works {phase_time_range(DayPhase(row.shift_phase))}"
                else:
                    shift_value = (
                        f"No shift open -- works {phase_time_range(DayPhase(row.shift_phase))}"
                    )
            else:
                shift_value = "No job"

            level = job_levels.job_level_for_shifts(row.shifts_completed)
            shifts_left = job_levels.shifts_to_next_level(row.shifts_completed)
            level_value = (
                f"{level.value.title()} ({shifts_left} shifts to next level)"
                if shifts_left is not None
                else f"{level.value.title()} (max level)"
            )

            district_value = self._district_status_value(row)
            jailed_value = (
                f"Until {clock_string(row.jailed_until_tick)}" if row.jailed_until_tick else "No"
            )
            passed_out_value = (
                f"Until {clock_string(row.passed_out_until_tick)}"
                if row.passed_out_until_tick
                else "No"
            )
            active_afflictions = (
                await session.execute(
                    select(CharacterAffliction, AfflictionType)
                    .join(
                        AfflictionType, CharacterAffliction.affliction_type_id == AfflictionType.id
                    )
                    .where(
                        CharacterAffliction.character_id == row.id,
                        CharacterAffliction.cured_at.is_(None),
                    )
                    .order_by(CharacterAffliction.applied_at)
                )
            ).all()
        embed = discord.Embed(title=row.name)
        embed.add_field(name="Status", value=row.status)
        embed.add_field(name="RP Mode", value=row.rp_mode.title())
        embed.add_field(name="Money", value=str(row.money))
        embed.add_field(name="Hunger", value=str(row.hunger))
        embed.add_field(name="Health", value=str(row.health))
        if row.rp_mode == RpMode.SIMULATION.value:
            embed.add_field(name="Thirst", value=str(row.thirst))
            embed.add_field(name="Sanity", value=str(row.sanity))
        embed.add_field(name="Job", value=job_name)
        embed.add_field(name="Level", value=level_value)
        embed.add_field(name="Shift", value=shift_value)
        embed.add_field(name="District", value=district_value)
        embed.add_field(name="Location", value=location_name)
        embed.add_field(name="Reputation", value=f"{row.reputation:.1f}")
        embed.add_field(name="Jailed", value=jailed_value)
        embed.add_field(name="Passed Out", value=passed_out_value)
        if row.positions:
            embed.add_field(
                name="Positions", value=", ".join(p.title() for p in sorted(row.positions))
            )
        if row.status == CharacterStatus.DEAD.value and row.death_cause:
            embed.add_field(name="Cause of death", value=row.death_cause, inline=False)
        if active_afflictions:
            embed.add_field(
                name="Afflictions",
                value="\n".join(
                    f"**{affliction_type.name}**"
                    + (" (permanent)" if affliction_type.is_permanent else "")
                    for _affliction, affliction_type in active_afflictions
                ),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    profile_group = app_commands.Group(
        name="profile", description="View or edit your character's profile"
    )

    @profile_group.command(name="view", description="View a character's submitted profile")
    @app_commands.describe(character="Character name")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def profile_view(self, interaction: discord.Interaction, character: str) -> None:
        """The submission content itself (age/gender/occupation/appearance/
        backstory/faceclaim) -- everything a player wrote or chose when
        creating this character, as opposed to `/character status`'s
        live gameplay stats (money, hunger, job level, location, ...).
        The Activity's own profile popup (the faceclaim button in the
        dashboard header) shows exactly this same information, from
        `GET /activity/dashboard/characters` -- both read straight off
        the `Character` row, so neither can drift from the other."""
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            district = self.bot.content.district(row.district_id)  # type: ignore[attr-defined]
            embed = _build_profile_embed(row, district_name=district.name)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @profile_group.command(
        name="edit", description="Edit your character's profile -- staff review the changes first"
    )
    @app_commands.describe(
        character="Character name",
        avatar="Upload a new faceclaim image -- leave blank to keep your current one",
        avatar_url="A working image URL for your new faceclaim -- leave blank to keep your current one",
    )
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def profile_edit(
        self,
        interaction: discord.Interaction,
        character: str,
        avatar: discord.Attachment | None = None,
        avatar_url: str | None = None,
    ) -> None:
        """Nothing here ever touches the character's real, currently-live
        fields -- every edit is staged (`Character.pending_profile_*`,
        `panem_shared.profile_edits.stage_profile_edit`) and only applied
        once staff approve it, so the character keeps playing with its
        current submission the whole time an edit is awaiting review.
        Reuses `/character create`'s own wizard steps (`GenderSelectView`,
        `CharacterDetailsModal`) rather than inventing new ones -- same
        fields, prefilled with what's live right now instead of blank."""
        await interaction.response.defer(ephemeral=True)
        if avatar is not None and avatar_url is not None:
            await interaction.followup.send(
                "Provide either a new faceclaim upload or an image URL, not both.", ephemeral=True
            )
            return
        if avatar is not None and (
            avatar.content_type is None or not avatar.content_type.startswith("image/")
        ):
            await interaction.followup.send(t("invalid_avatar_url"), ephemeral=True)
            return
        if avatar_url is not None:
            try:
                characters_svc.validate_avatar_url(avatar_url)
            except ValidationFailed as exc:
                await interaction.followup.send(t(exc.reason_key, **exc.fmt), ephemeral=True)
                return
            if not await characters_svc.verify_avatar_url_reachable(avatar_url):
                await interaction.followup.send(t("avatar_url_unreachable"), ephemeral=True)
                return

        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.followup.send(t("character_not_found"), ephemeral=True)
                return
            try:
                profile_edits_svc.check_can_stage_profile_edit(row)
            except ServiceError as exc:
                await interaction.followup.send(t(exc.reason_key, **exc.fmt), ephemeral=True)
                return
            character_id = row.id
            prefill = {
                "name": row.name,
                "age": str(row.age),
                "appearance": row.appearance,
                "backstory": row.backstory,
                "job_title": row.job_title or "",
            }
            is_story = row.rp_mode == RpMode.STORY.value
            current_avatar_url = row.avatar_url

        # An uploaded attachment's own Discord CDN URL expires in ~24h, far
        # sooner than staff approval is guaranteed to happen -- persisted
        # to permanent storage immediately (the same character-less
        # upload endpoint `/character create`'s own attachment path uses
        # before a character exists, since this edit isn't live on the
        # character yet either) rather than only once approved.
        final_avatar_url = current_avatar_url
        if avatar is not None:
            data = await avatar.read()
            persisted_url = await self._persist_avatar_upload_standalone(
                discord_id=interaction.user.id,
                data=data,
                content_type=avatar.content_type or "",
                filename=avatar.filename,
            )
            final_avatar_url = persisted_url or avatar.url
        elif avatar_url is not None:
            final_avatar_url = avatar_url

        await self._prompt_profile_edit_gender(
            interaction, character_id, prefill, is_story, final_avatar_url
        )

    async def _prompt_profile_edit_gender(
        self,
        interaction: discord.Interaction,
        character_id: int,
        prefill: dict[str, str],
        is_story: bool,
        avatar_url: str,
    ) -> None:
        async def on_gender_chosen(
            gender_interaction: discord.Interaction, gender: str | None
        ) -> None:
            await self._prompt_profile_edit_details(
                gender_interaction, character_id, prefill, is_story, avatar_url, gender
            )

        await interaction.followup.send(
            "**Choose your character's gender** (skip to leave it unchanged):",
            view=GenderSelectView(on_gender_chosen),
            ephemeral=True,
        )

    async def _prompt_profile_edit_details(
        self,
        interaction: discord.Interaction,
        character_id: int,
        prefill: dict[str, str],
        is_story: bool,
        avatar_url: str,
        gender: str | None,
    ) -> None:
        from panem_bot.modals import CharacterDetailsModal

        async def on_submit(
            modal_interaction: discord.Interaction,
            name: str,
            age_str: str,
            appearance: str,
            backstory: str,
            job_title: str,
        ) -> None:
            await self._finish_profile_edit(
                modal_interaction,
                character_id,
                name,
                age_str,
                gender,
                appearance,
                backstory,
                job_title,
                is_story,
                avatar_url,
            )

        await interaction.response.send_modal(
            CharacterDetailsModal(on_submit=on_submit, prefill=prefill, is_story=is_story)
        )

    async def _finish_profile_edit(
        self,
        interaction: discord.Interaction,
        character_id: int,
        name: str,
        age_str: str,
        gender: str | None,
        appearance: str,
        backstory: str,
        job_title: str,
        is_story: bool,
        avatar_url: str,
    ) -> None:
        try:
            age = int(age_str)
        except ValueError:
            await interaction.response.send_message(
                t("invalid_age", min=constants.CHARACTER_AGE_MIN, max=constants.CHARACTER_AGE_MAX),
                ephemeral=True,
            )
            return
        final_job_title = None if is_story else (job_title or None)

        async with self.bot.db() as session:
            character = await session.get(Character, character_id)
            if character is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            # Gender's own "skip" means "leave unchanged" here (unlike
            # creation, where it means "no preference at all") -- `None`
            # from `GenderSelectView` only overwrites the real field at
            # `/character gender`'s hands, never implicitly through this
            # wizard.
            final_gender = character.gender if gender is None else gender
            try:
                await profile_edits_svc.stage_profile_edit(
                    session,
                    character,
                    name=name,
                    age=age,
                    gender=final_gender,
                    appearance=appearance,
                    backstory=backstory,
                    job_title=final_job_title,
                    avatar_url=avatar_url,
                )
            except ServiceError as exc:
                await interaction.response.send_message(
                    t(exc.reason_key, **exc.fmt), ephemeral=True
                )
                return
            char_name = character.name

        await interaction.response.send_message(
            t("profile_edit_submitted", name=char_name), ephemeral=True
        )
        await self._post_profile_edit_approval_embed(
            character_id, applicant_discord_id=interaction.user.id
        )

    async def _post_profile_edit_approval_embed(
        self, character_id: int, *, applicant_discord_id: int
    ) -> None:
        """`/profile edit` (Discord) calls this synchronously right after
        staging, same as every other instant caller; the Activity's own
        edit form has no bot token to post with, so it stages one through
        `panem_api.dashboard_routes` and relies on `_announce_pending_
        profile_edits`'s poll or the instant listener on `CHARACTER_
        PROFILE_EDIT_PENDING_CHANNEL` to call this instead -- same shape
        as `_post_approval_embed`/`_post_mode_switch_approval_embed`,
        right down to `pending_profile_edit_notified_at` being the
        idempotency guard against both paths racing for the same edit."""
        channel = self.bot.get_channel(self.bot.settings.approval_channel_id)
        if channel is None:
            return
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if (
                character.pending_profile_name is None
                or character.pending_profile_edit_notified_at is not None
            ):
                return
            diff = profile_edits_svc.profile_edit_diff(character)
            embed = discord.Embed(
                title=f"Profile Edit Request: {character.name}", color=discord.Color.gold()
            )
            embed.add_field(name="Applicant", value=f"<@{applicant_discord_id}>", inline=False)
            for label, before, after in diff:
                embed.add_field(name=label, value=_diff_field_value(before, after), inline=False)
            if character.pending_profile_avatar_url != character.avatar_url:
                embed.set_image(url=character.pending_profile_avatar_url)
            embed.set_footer(text=f"{CHAR_ID_FOOTER_PREFIX}{character.id}")
            character.pending_profile_edit_notified_at = dt.datetime.now(dt.UTC)

        await channel.send(embed=embed, view=self.profile_edit_approval_view)

    @tasks.loop(minutes=constants.CHARACTER_APPROVAL_POLL_INTERVAL_MINUTES)
    async def _announce_pending_profile_edits(self) -> None:
        """Profile-edit equivalent of `_announce_pending_mode_switches` --
        picks up an edit staged by the Activity's dashboard (no bot token
        of its own to post with) that the instant listener below missed."""
        async with self.bot.db() as session:
            rows = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.pending_profile_name.is_not(None),
                        Character.pending_profile_edit_notified_at.is_(None),
                    )
                )
            ).all()
        for character_id, discord_id in rows:
            await self._post_profile_edit_approval_embed(
                character_id, applicant_discord_id=discord_id
            )

    @_announce_pending_profile_edits.before_loop
    async def _before_announce_pending_profile_edits(self) -> None:
        await self.bot.wait_until_ready()

    async def _try_announce_profile_edit(self, character_id: int) -> None:
        async with self.bot.db() as session:
            row = (
                await session.execute(
                    select(Character.id, User.discord_id)
                    .join(User, User.id == Character.user_id)
                    .where(
                        Character.id == character_id,
                        Character.pending_profile_name.is_not(None),
                        Character.pending_profile_edit_notified_at.is_(None),
                    )
                )
            ).first()
        if row is None:
            return
        _, discord_id = row
        await self._post_profile_edit_approval_embed(character_id, applicant_discord_id=discord_id)

    async def _listen_for_pending_profile_edits(self) -> None:
        """Instant counterpart to `_announce_pending_profile_edits`'s poll,
        mirroring `_listen_for_pending_mode_switches` exactly but on its
        own channel (`CHARACTER_PROFILE_EDIT_PENDING_CHANNEL`)."""
        await self.bot.wait_until_ready()
        pubsub = self.bot.redis.pubsub()
        await pubsub.subscribe(CHARACTER_PROFILE_EDIT_PENDING_CHANNEL)
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                try:
                    character_id = int(message["data"])
                except (TypeError, ValueError):
                    logger.warning("pending_profile_edit_bad_payload", data=message["data"])
                    continue
                try:
                    await self._try_announce_profile_edit(character_id)
                except Exception:
                    logger.exception(
                        "pending_profile_edit_announce_failed", character_id=character_id
                    )
        finally:
            await pubsub.unsubscribe(CHARACTER_PROFILE_EDIT_PENDING_CHANNEL)
            await pubsub.aclose()

    async def _handle_profile_edit_approve(
        self, interaction: discord.Interaction, character_id: int
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if character.pending_profile_name is None:
                await interaction.response.send_message("Already handled.", ephemeral=True)
                return
            char_name = character.pending_profile_name
            profile_edits_svc.apply_staged_profile_edit(character)
            user = await session.get(User, character.user_id)
            discord_id = user.discord_id

        await self._disable_approval_message(interaction, f"Approved by {interaction.user.mention}")
        await interaction.response.send_message(
            f"Approved **{char_name}**'s profile edit.", ephemeral=True
        )

        guild = interaction.guild
        member = guild.get_member(discord_id) if guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(t("profile_edit_approved_dm", name=char_name))

    async def _handle_profile_edit_decline(
        self, interaction: discord.Interaction, character_id: int, reason: str
    ) -> None:
        async with self.bot.db() as session:
            character = await characters_svc.get_character(session, character_id)
            if character.pending_profile_name is None:
                await interaction.response.send_message("Already handled.", ephemeral=True)
                return
            char_name = character.name
            profile_edits_svc.discard_staged_profile_edit(character)
            user = await session.get(User, character.user_id)
            discord_id = user.discord_id

        await self._disable_approval_message(interaction, f"Declined by {interaction.user.mention}")
        await interaction.response.send_message("Declined.", ephemeral=True)

        guild = interaction.guild
        member = guild.get_member(discord_id) if guild else None
        if member:
            with contextlib.suppress(discord.Forbidden):
                await member.send(t("profile_edit_declined_dm", name=char_name, note=reason))

    async def _persist_avatar_upload_standalone(
        self, *, discord_id: int, data: bytes, content_type: str, filename: str
    ) -> str | None:
        """Character-less counterpart to `_persist_avatar_upload` -- used
        wherever an attachment needs persisting before/without touching
        any character's *live* `avatar_url` (`/profile edit`'s staged
        faceclaim; `/character create`'s own attachment path uses the
        per-character one instead, since by the time it uploads, the
        character row already exists and persisting there doubles as
        setting it). Hits `panem_api`'s character-less `/avatar-upload`
        endpoint (the same one the dashboard's creation form uses before
        a character exists) rather than the per-character one, which
        would overwrite the character's real `avatar_url` immediately --
        exactly what staging is supposed to not do yet."""
        base_url = self.bot.settings.resolved_api_internal_url()  # type: ignore[attr-defined]
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{base_url.rstrip('/')}/activity/dashboard/characters/avatar-upload",
                    data={"discord_id": str(discord_id)},
                    files={"file": (filename, data, content_type)},
                )
                response.raise_for_status()
                avatar_url = response.json().get("avatar_url")
                return avatar_url if isinstance(avatar_url, str) else None
        except httpx.HTTPError:
            logger.warning("avatar_upload_persist_failed")
            return None

    def _district_status_value(self, character: Character) -> str:
        """FR-LOC-9: distinguishes "on a train," "visiting away from
        home," and "home" -- `/travel`'s "already on a train, check
        `/character status`" refusal specifically promises this exists."""
        current_district = self.bot.content.district(character.current_district_id)  # type: ignore[attr-defined]
        if character.in_transit_until_tick is not None:
            destination_name = "?"
            if character.transit_destination_id is not None:
                destination = self.bot.content.district(  # type: ignore[attr-defined]
                    character.transit_destination_id
                )
                destination_name = destination.name
            eta = clock_string(character.in_transit_until_tick)
            return f"On a train to **{destination_name}** -- arriving by {eta}"
        if character.current_district_id != character.district_id:
            home_district = self.bot.content.district(character.district_id)  # type: ignore[attr-defined]
            return f"Visiting **{current_district.name}** (home: {home_district.name})"
        return current_district.name

    async def _persist_avatar_upload(
        self, *, character_id: int, discord_id: int, data: bytes, content_type: str, filename: str
    ) -> str | None:
        """Best-effort: relays an uploaded `/character avatar` attachment's
        bytes to `panem_api`'s avatar-upload endpoint (`panem_shared.
        avatars`) so the resulting URL doesn't expire the way Discord's own
        CDN URL for the attachment does -- `panem_bot` has no filesystem of
        its own to write it to directly. Returns `None` on any failure
        (`panem_api` unreachable, upload refused, no `ACTIVITY_PUBLIC_URL`
        configured there); the caller falls back to the attachment's own
        transient URL rather than failing the command over it."""
        base_url = self.bot.settings.resolved_api_internal_url()  # type: ignore[attr-defined]
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    f"{base_url.rstrip('/')}/activity/dashboard/characters/{character_id}/avatar-upload",
                    data={"discord_id": str(discord_id)},
                    files={"file": (filename, data, content_type)},
                )
                response.raise_for_status()
                avatar_url = response.json().get("avatar_url")
                return avatar_url if isinstance(avatar_url, str) else None
        except httpx.HTTPError:
            logger.warning("avatar_upload_persist_failed", character_id=character_id)
            return None

    @group.command(name="avatar", description="Set a character's avatar image")
    @app_commands.describe(
        character="Character name",
        url="Image URL (https, .png/.jpg/.jpeg/.webp/.gif) -- omit if uploading a file",
        image="Upload an image file -- saved permanently when the dashboard is reachable",
    )
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def avatar(
        self,
        interaction: discord.Interaction,
        character: str,
        url: str | None = None,
        image: discord.Attachment | None = None,
    ) -> None:
        if (url is None) == (image is None):
            await interaction.response.send_message(
                "Provide either a URL or an uploaded image, not both.", ephemeral=True
            )
            return
        if image is not None and (
            image.content_type is None or not image.content_type.startswith("image/")
        ):
            await interaction.response.send_message(t("invalid_avatar_url"), ephemeral=True)
            return

        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            character_id = row.id

        persisted = False
        if image is not None:
            data = await image.read()
            persisted_url = await self._persist_avatar_upload(
                character_id=character_id,
                discord_id=interaction.user.id,
                data=data,
                content_type=image.content_type or "",
                filename=image.filename,
            )
            if persisted_url is not None:
                url = persisted_url
                persisted = True
            else:
                # Discord's CDN signs attachment URLs with a ~24h expiry
                # regardless of which message holds them -- the fallback
                # when panem_api couldn't be reached to persist the bytes
                # instead, warned about in the message sent below.
                url = image.url
        assert url is not None
        try:
            characters_svc.validate_avatar_url(url)
        except ValidationFailed as exc:
            await interaction.response.send_message(t(exc.reason_key, **exc.fmt), ephemeral=True)
            return

        async with self.bot.db() as session:
            row = await session.get(Character, character_id)
            assert row is not None
            row.avatar_url = url

        note = (
            ""
            if image is None or persisted
            else " (uploaded images expire in ~24h -- re-run this command with a fresh "
            "upload, or switch to a permanent URL, if it stops showing up)"
        )
        await interaction.response.send_message(f"Avatar updated.{note}", ephemeral=True)

    @group.command(name="gender", description="Set a character's gender")
    @app_commands.describe(character="Character name", gender="Feeds pronouns into NPC dialogue")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    @app_commands.choices(
        gender=[
            app_commands.Choice(name=label, value=value) for value, label in GENDER_LABELS.items()
        ]
    )
    async def gender(
        self, interaction: discord.Interaction, character: str, gender: app_commands.Choice[str]
    ) -> None:
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            row.gender = gender.value
        await interaction.response.send_message(
            f"**{character}**'s gender is now **{gender.name}**.", ephemeral=True
        )

    @group.command(
        name="tag", description="Set a character's proxy tag (e.g. `md:` messages post as them)"
    )
    @app_commands.describe(
        character="Character name", prefix="1-12 chars, can't start with / or (("
    )
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def tag(self, interaction: discord.Interaction, character: str, prefix: str) -> None:
        try:
            characters_svc.validate_proxy_tag(prefix)
        except ValidationFailed as exc:
            await interaction.response.send_message(t(exc.reason_key, **exc.fmt), ephemeral=True)
            return
        async with self.bot.db() as session:
            user = await characters_svc.get_or_create_user(session, interaction.user.id)
            row = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id, Character.name == character
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            existing = (
                await session.execute(
                    select(Character).where(
                        Character.user_id == user.id,
                        Character.proxy_tag == prefix,
                        Character.id != row.id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                await interaction.response.send_message(t("proxy_tag_taken"), ephemeral=True)
                return
            row.proxy_tag = prefix
        await interaction.response.send_message(f"Tag set to `{prefix}:`.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CharacterCog(bot))
