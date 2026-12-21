"""`/engage` -- group RP threads with one or more NPCs and, once accepted,
other players' characters. An engagement is a `Scene` (`SceneKind.
ENGAGEMENT`); ordinary proxying (`panem_bot.cogs.proxy`) already works
against any `Scene` by `thread_id`, so posting into one, pinning a
character's location to it, and RP/fatigue crediting all just work.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands, tasks
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from panem_bot import autocomplete, utils
from panem_bot.errors import ServiceError
from panem_bot.services import characters as characters_svc
from panem_bot.services import dialogue as dialogue_svc
from panem_bot.services import engagements as engagements_svc
from panem_bot.services import proxy as proxy_svc
from panem_bot.services import travel as travel_svc
from panem_bot.services import voice as voice_svc
from panem_bot.strings import t
from panem_shared import constants, simtime
from panem_shared import feature_flags as feature_flags_svc
from panem_shared.db.models import (
    Character,
    DialogueSettings,
    DiscordChannel,
    EngagementSettings,
    Npc,
    RelationshipRow,
    Scene,
    SceneMessage,
    User,
    WorldClock,
)
from panem_shared.enums import (
    ChannelKind,
    CharacterStatus,
    OwnerKind,
    RpMode,
    SceneKind,
    SceneStatus,
    Stance,
)
from panem_shared.relationships import relationship_key

from .scenes import CLOSED_TAG, OPEN_TAG, _find_tag


class _InviteResponseButton(discord.ui.Button["discord.ui.View"]):
    """A plain callback button restricted to the one player it's for --
    same injected-coroutine shape as `cogs/jobs.py`'s `_SkipButton`."""

    def __init__(
        self,
        *,
        label: str,
        style: discord.ButtonStyle,
        target_discord_id: int,
        on_click: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__(label=label, style=style)
        self._target_discord_id = target_discord_id
        self._on_click = on_click

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self._target_discord_id:
            await interaction.response.send_message(
                t("engagement_invite_not_yours"), ephemeral=True
            )
            return
        await self._on_click(interaction)


class EngagementCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.close_idle_engagements.start()

    async def cog_unload(self) -> None:
        self.close_idle_engagements.cancel()

    # ------------------------------------------------------------- helpers

    async def _current_tick(self, session: AsyncSession) -> int:
        clock = await session.get(WorldClock, 1)
        return clock.tick if clock is not None else 0

    async def _forum_for_district(
        self, session: AsyncSession, district_id: int
    ) -> DiscordChannel | None:
        return (
            await session.execute(
                select(DiscordChannel).where(
                    DiscordChannel.district_id == district_id,
                    DiscordChannel.kind == ChannelKind.FORUM.value,
                )
            )
        ).scalar_one_or_none()

    async def _actor_can_manage(
        self, session: AsyncSession, *, discord_user_id: int, scene: Scene, is_staff: bool
    ) -> bool:
        """Creator-or-staff, like `SceneCog._actor_can_manage`, but also
        honors whoever most recently ran `/engage start` in this scene
        (`participants["engaged_by_character_id"]`, set below). Those two
        can differ: `/engage start` attaches NPCs to *any* existing scene
        an ambient thread, an open `/scene` -- not just a dedicated
        engagement thread it created itself, so `created_by_character_id`
        is frequently `None` or belongs to someone else entirely. Without
        this, the person who just ran `/engage start` and was told "only
        the person who started it or staff can end it" could never
        actually satisfy that check themselves."""
        if is_staff:
            return True
        character_ids = {
            scene.created_by_character_id,
            scene.participants.get("engaged_by_character_id"),
        }
        character_ids.discard(None)
        if not character_ids:
            return False
        user = await characters_svc.get_or_create_user(session, discord_user_id)
        owned = (
            await session.execute(
                select(Character.id).where(
                    Character.id.in_(character_ids), Character.user_id == user.id
                )
            )
        ).scalar_one_or_none()
        return owned is not None

    async def _persist_engagement_summaries(self, session: AsyncSession, scene: Scene) -> None:
        """Folds this closing engagement's transcript into `RelationshipRow.
        summary` for every joined NPC, from that NPC's own perspective, so
        the next time any of these characters approach them again the NPC
        still remembers -- not just the event-derived `Memory` bullets
        `panem_sim` forms on its own. One `summarize_engagement` call per
        NPC (not per character): the result is a same-scene recap from
        that NPC's single point of view, so it's written identically onto
        every joined character's relationship row with them. When more
        than one of those characters already has a stored summary with
        this NPC, only the first one found seeds `previous_summary` --
        picking one is unavoidable since the call produces one merged
        recap, and which pre-existing summary is used to seed it barely
        matters once the fresh transcript folds in. A no-op for an
        NPC-only scene (nobody to remember) or one nobody ever spoke in."""
        participants = scene.participants
        npc_ids = participants.get("npcs", [])
        character_ids = participants.get("characters", [])
        if not npc_ids or not character_ids:
            return
        message_rows = (
            (
                await session.execute(
                    select(SceneMessage)
                    .where(SceneMessage.scene_id == scene.id)
                    .order_by(SceneMessage.ts.asc())
                )
            )
            .scalars()
            .all()
        )
        if not message_rows:
            return
        transcript = [f"{row.author_name}: {row.content}" for row in message_rows]
        characters = (
            (await session.execute(select(Character).where(Character.id.in_(character_ids))))
            .scalars()
            .all()
        )
        if not characters:
            return

        dialogue_settings = await session.get(DialogueSettings, 1)
        dialogue_enabled = dialogue_settings is None or dialogue_settings.enabled

        for npc_id in npc_ids:
            npc_row = await session.get(Npc, npc_id)
            if npc_row is None:
                continue
            keys = {
                character.id: relationship_key(
                    (OwnerKind.CHARACTER.value, str(character.id)), (OwnerKind.NPC.value, npc_id)
                )
                for character in characters
            }
            existing = {
                character_id: await session.get(RelationshipRow, key)
                for character_id, key in keys.items()
            }
            previous_summary = next(
                (row.summary for row in existing.values() if row is not None and row.summary),
                None,
            )
            summary = await dialogue_svc.summarize_engagement(
                npc=npc_row,
                transcript=transcript,
                previous_summary=previous_summary,
                settings=self.bot.settings,  # type: ignore[attr-defined]
                dialogue_enabled=dialogue_enabled,
            )
            if summary is None:
                continue
            for character_id, key in keys.items():
                relationship = existing[character_id]
                if relationship is None:
                    # Column defaults only apply at flush, not on a plain
                    # transient object (see `panem_sim.systems.social.
                    # _get_or_create`'s own note) -- spelled out
                    # explicitly since nothing else in this request
                    # touches these fields before the session commits.
                    relationship = RelationshipRow(
                        subject_kind=key[0],
                        subject_id=key[1],
                        object_kind=key[2],
                        object_id=key[3],
                        affinity=0,
                        trust=0.0,
                        interaction_count=0,
                        stance=Stance.NEUTRAL.value,
                    )
                    session.add(relationship)
                relationship.summary = summary

    def _invite_view(
        self, *, scene_id: int, character_id: int, character_name: str, target_discord_id: int
    ) -> discord.ui.View:
        """Two buttons, only clickable by the invited player. Accept moves
        the character from `pending_characters` to `characters` in the
        scene's roster; decline just drops them from `pending_characters`.
        Not persisted across a bot restart (no custom_id registration,
        matching every other button in this codebase) -- an invite that
        outlives a restart just needs to be re-sent."""

        async def _respond(interaction: discord.Interaction, *, accepted: bool) -> None:
            async with self.bot.db() as session:  # type: ignore[attr-defined]
                scene = await session.get(Scene, scene_id)
                if scene is None:
                    await interaction.response.edit_message(
                        content=t("engagement_invite_gone"), view=None
                    )
                    return
                participants = dict(scene.participants)
                pending = list(participants.get("pending_characters", []))
                if character_id not in pending:
                    await interaction.response.edit_message(
                        content=t("engagement_invite_already_handled"), view=None
                    )
                    return
                pending.remove(character_id)
                participants["pending_characters"] = pending
                if accepted:
                    participants["characters"] = [
                        *participants.get("characters", []),
                        character_id,
                    ]
                    # The invitee doesn't need to have already traveled here
                    # (`can_rp_in_district` at invite time only required
                    # their home district or wherever they'd last traveled
                    # to match) -- accepting relocates them the same free,
                    # instant way `/travel location:<id>` moves someone
                    # within a district, and pins current_district_id to
                    # match since they may not have been considered "in"
                    # this district at all until now.
                    character = await session.get(Character, character_id)
                    if character is not None:
                        content_bundle = self.bot.content  # type: ignore[attr-defined]
                        district = content_bundle.district(scene.district_id)
                        loc = next(
                            (loc_ for loc_ in district.locations if loc_.id == scene.location_id),
                            None,
                        )
                        if loc is not None:
                            placed = travel_svc.place(district, loc)
                            character.current_district_id = scene.district_id
                            character.location_id = scene.location_id
                            if placed is not None:
                                character.x, character.y = placed
                scene.participants = participants
            key = "engagement_invite_accepted" if accepted else "engagement_invite_declined"
            await interaction.response.edit_message(
                content=t(key, character=character_name), view=None
            )

        view = discord.ui.View(timeout=None)
        view.add_item(
            _InviteResponseButton(
                label="Accept",
                style=discord.ButtonStyle.success,
                target_discord_id=target_discord_id,
                on_click=lambda i: _respond(i, accepted=True),
            )
        )
        view.add_item(
            _InviteResponseButton(
                label="Decline",
                style=discord.ButtonStyle.danger,
                target_discord_id=target_discord_id,
                on_click=lambda i: _respond(i, accepted=False),
            )
        )
        return view

    # -------------------------------------------------------------- /engage

    group = app_commands.Group(
        name="engage",
        description="Start or manage a group RP engagement with NPCs and/or players",
    )

    @group.command(name="start", description="Start an engagement with NPCs and/or players")
    @app_commands.describe(
        character="Your character",
        participant_1="An NPC or character name to include",
        title="Thread title",
        location="Location id (defaults to your character's current location)",
        participant_2="Another NPC or character name to include",
        participant_3="Another NPC or character name to include",
        participant_4="Another NPC or character name to include",
        participant_5="Another NPC or character name to include",
    )
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def start(
        self,
        interaction: discord.Interaction,
        character: str,
        participant_1: str,
        title: str,
        location: str | None = None,
        participant_2: str | None = None,
        participant_3: str | None = None,
        participant_4: str | None = None,
        participant_5: str | None = None,
    ) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            char = await utils.get_character_case_insensitive(
                session, interaction.user.id, character
            )
            if char is None:
                await interaction.followup.send(t("character_not_found"), ephemeral=True)
                return
            try:
                engagements_svc.check_can_start(character=char)
            except ServiceError as exc:
                await interaction.followup.send(t(exc.reason_key, **exc.fmt), ephemeral=True)
                return

            # If this is run from inside a thread that already has a scene
            # registered (an ambient thread, an open /scene, or a prior
            # engagement), pull the named NPCs/characters into *that*
            # conversation instead of spinning up a separate thread -- the
            # player is already there. `location` is ignored in that case;
            # the existing scene's own location is what counts. Only when
            # there's no such thread do we fall back to creating a
            # dedicated engagement thread at the given (or default) location.
            here_scene = None
            if isinstance(interaction.channel, discord.Thread):
                here_scene = (
                    await session.execute(
                        select(Scene).where(Scene.thread_id == interaction.channel.id)
                    )
                ).scalar_one_or_none()

            if here_scene is not None:
                district_id = here_scene.district_id
                district = self.bot.content.district(district_id)  # type: ignore[attr-defined]
                loc_id = here_scene.location_id
            else:
                district_id = char.current_district_id
                district = self.bot.content.district(district_id)  # type: ignore[attr-defined]
                loc_id = location or char.location_id
                if loc_id is None:
                    await interaction.followup.send(
                        t("engagement_no_location", name=char.name), ephemeral=True
                    )
                    return
            loc = next((loc_ for loc_ in district.locations if loc_.id == loc_id), None)
            if loc is None:
                await interaction.followup.send(f"Unknown location `{loc_id}`.", ephemeral=True)
                return
            if not proxy_svc.can_rp_at_location(char, loc_id):
                await interaction.followup.send(
                    t("engagement_not_traveled", name=char.name, location=loc.name),
                    ephemeral=True,
                )
                return

            names = [
                name.strip()
                for name in (
                    participant_1,
                    participant_2,
                    participant_3,
                    participant_4,
                    participant_5,
                )
                if name and name.strip()
            ]
            if not names:
                await interaction.followup.send(t("engagement_needs_participants"), ephemeral=True)
                return

            npc_candidates = (
                (await session.execute(select(Npc).where(Npc.district_id == district_id)))
                .scalars()
                .all()
            )
            matched_npcs, remaining_names = engagements_svc.resolve_npc_participants(
                names, list(npc_candidates)
            )
            if matched_npcs and char.rp_mode == RpMode.STORY.value:
                # Story mode can still /engage with other players -- "can't
                # interact at all with NPCs" only rules out this branch.
                await interaction.followup.send(
                    t("npc_interaction_mode_forbidden", name=char.name), ephemeral=True
                )
                return

            if matched_npcs:
                is_staff = isinstance(interaction.user, discord.Member) and await self.bot.is_staff(  # type: ignore[attr-defined]
                    interaction.user
                )
                flag_state = await feature_flags_svc.get_state(
                    session, feature_flags_svc.NPC_INTERACTION
                )
                if not feature_flags_svc.is_allowed(flag_state, is_staff=is_staff):
                    reason = (
                        "npc_interaction_staff_only"
                        if flag_state is feature_flags_svc.FlagState.STAFF_ONLY
                        else "npc_interaction_disabled"
                    )
                    await interaction.followup.send(t(reason, name=char.name), ephemeral=True)
                    return

            char_rows = (
                (
                    await session.execute(
                        select(Character).where(
                            Character.status == CharacterStatus.APPROVED.value,
                            Character.id != char.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            # A named character doesn't need to already be standing at the
            # location -- same district-eligibility rule `/travel`/proxying
            # already use (`can_rp_in_district`: their home district, or
            # wherever `/travel district:<id>` last took them). They still
            # must accept before joining either way; on accept they're
            # relocated to the engagement's location the same free, instant
            # way `/travel location:<id>` already works within a district.
            char_candidates = [c for c in char_rows if proxy_svc.can_rp_in_district(c, district_id)]
            matched_chars, unresolved_names = engagements_svc.resolve_character_participants(
                remaining_names, char_candidates
            )

            forum_channel_id: int | None = None
            if here_scene is None:
                forum_row = await self._forum_for_district(session, district_id)
                if forum_row is None:
                    await interaction.followup.send(
                        "This district has no forum configured.", ephemeral=True
                    )
                    return
                forum_channel_id = forum_row.channel_id

            current_tick = await self._current_tick(session)
            _tick, phase, _day, _month = simtime.current(current_tick)
            content = self.bot.content  # type: ignore[attr-defined]

            free_npc_ids: list[str] = []
            busy_lines: list[str] = []
            for npc in matched_npcs:
                # An NPC only converses in its own assigned district, and
                # never in a location their profession doesn't grant them
                # access to (e.g. a restricted Justice Building) -- unlike
                # a player's character, an NPC has no travel system to
                # justify appearing somewhere they otherwise couldn't.
                if not proxy_svc.npc_has_location_access(npc, loc):
                    busy_lines.append(
                        t("engagement_npc_no_access", name=npc.name, location=loc.name)
                    )
                    continue
                job = content.jobs.get(npc.job_id) if npc.job_id else None
                reason = engagements_svc.npc_is_busy(npc, job, phase, at_location_id=loc_id)
                if reason is None:
                    free_npc_ids.append(npc.id)
                elif reason == "shift" and job is not None:
                    workplace = next(
                        (loc_.name for loc_ in district.locations if loc_.id == job.workplace),
                        job.workplace,
                    )
                    busy_lines.append(
                        t("engagement_npc_busy_shift", name=npc.name, location=workplace)
                    )
                else:
                    busy_lines.append(t("engagement_npc_busy_sleep", name=npc.name))

            if not free_npc_ids and not matched_chars:
                summary = "\n".join(busy_lines) or t("engagement_nobody_available")
                await interaction.followup.send(summary, ephemeral=True)
                return

            joined_npc_names = [npc.name for npc in matched_npcs if npc.id in free_npc_ids]
            char_name, char_id = char.name, char.id
            here_scene_id = here_scene.id if here_scene is not None else None

        if here_scene_id is not None:
            assert isinstance(interaction.channel, discord.Thread)
            thread = interaction.channel
            async with self.bot.db() as session:  # type: ignore[attr-defined]
                scene = await session.get(Scene, here_scene_id)
                assert scene is not None
                participants = dict(scene.participants or {})
                npcs_here = list(participants.get("npcs", []))
                for npc_id in free_npc_ids:
                    if npc_id not in npcs_here:
                        npcs_here.append(npc_id)
                participants["npcs"] = npcs_here
                chars_here = list(participants.get("characters", []))
                if char_id not in chars_here:
                    chars_here.append(char_id)
                participants["characters"] = chars_here
                pending_here = list(participants.get("pending_characters", []))
                for c in matched_chars:
                    if c.id not in pending_here and c.id not in chars_here:
                        pending_here.append(c.id)
                participants["pending_characters"] = pending_here
                # Whoever most recently ran `/engage start` here -- distinct
                # from `scene.created_by_character_id`, since this branch by
                # definition attaches NPCs to a scene this character didn't
                # create (an ambient thread, an open `/scene`). `end`'s
                # ownership check (`_actor_can_manage`) reads this so the
                # person who just started the engagement can also end it.
                participants["engaged_by_character_id"] = char_id
                scene.participants = participants

                for npc_id in free_npc_ids:
                    npc_row = await session.get(Npc, npc_id)
                    if npc_row is None:
                        continue
                    placed = travel_svc.place(district, loc)
                    npc_row.location_id = loc_id
                    if placed is not None:
                        npc_row.x, npc_row.y = placed
                    npc_row.engagement_id = scene.id

                scene_id = scene.id
                pending_chars = [(c.id, c.name, c.user_id) for c in matched_chars]
        else:
            assert forum_channel_id is not None
            forum = interaction.guild.get_channel(forum_channel_id)
            if not isinstance(forum, discord.ForumChannel):
                await interaction.followup.send("Forum channel not found.", ephemeral=True)
                return

            tags = [
                t_
                for t_ in (_find_tag(forum, loc.name), _find_tag(forum, OPEN_TAG))
                if t_ is not None
            ]
            thread_with_message = await forum.create_thread(
                name=title,
                content=f"*{char_name} arrives at {loc.name}.*",
                applied_tags=tags,
            )
            thread = thread_with_message.thread

            async with self.bot.db() as session:  # type: ignore[attr-defined]
                participants_json: dict[str, list[object]] = {
                    "characters": [char_id],
                    "pending_characters": [c.id for c in matched_chars],
                    "npcs": list(free_npc_ids),
                }
                # forum.create_thread() dispatches a gateway `on_thread_create`
                # event the moment the thread exists on Discord's side
                # (`SceneCog.on_thread_create`), which races this insert and can
                # get there first, registering the thread as an ordinary
                # SceneKind.PLAYER scene -- upsert, exactly like `/scene start`
                # does, so this command's data (the real kind, creator, title,
                # and participants) always wins regardless of which one lands
                # first. (This used to be a plain insert that crashed with a
                # duplicate-key error when the listener won the race; worse, an
                # earlier fix that merely adopted the existing row left `kind`
                # wrong, so `/engage end`/`/engage join` and NPC replies all
                # silently treated the thread as a non-engagement scene.)
                values = {
                    "district_id": district_id,
                    "location_id": loc_id,
                    "thread_id": thread.id,
                    "forum_channel_id": forum.id,
                    "kind": SceneKind.ENGAGEMENT.value,
                    "title": title,
                    "created_by_character_id": char_id,
                    "status": SceneStatus.OPEN.value,
                    "last_message_at": dt.datetime.now(dt.UTC),
                    "participants": participants_json,
                }
                stmt = pg_insert(Scene).values(**values)
                stmt = stmt.on_conflict_do_update(index_elements=["thread_id"], set_=values)
                await session.execute(stmt)
                scene = (
                    await session.execute(select(Scene).where(Scene.thread_id == thread.id))
                ).scalar_one()

                for npc_id in free_npc_ids:
                    npc_row = await session.get(Npc, npc_id)
                    if npc_row is None:
                        continue
                    placed = travel_svc.place(district, loc)
                    npc_row.location_id = loc_id
                    if placed is not None:
                        npc_row.x, npc_row.y = placed
                    npc_row.engagement_id = scene.id

                scene_id = scene.id
                pending_chars = [(c.id, c.name, c.user_id) for c in matched_chars]

        lines = [t("engagement_started_ok", thread=thread.mention)]
        if joined_npc_names:
            lines.append("Joined: " + ", ".join(joined_npc_names))
        if pending_chars:
            lines.append("Invited (awaiting accept): " + ", ".join(c[1] for c in pending_chars))
        lines.extend(busy_lines)
        if unresolved_names:
            lines.append("Not found here: " + ", ".join(unresolved_names))
        await interaction.followup.send("\n".join(lines), ephemeral=True)

        if not pending_chars:
            return
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            user_rows = (
                await session.execute(
                    select(User).where(User.id.in_({uid for _, _, uid in pending_chars}))
                )
            ).scalars()
            discord_ids = {row.id: row.discord_id for row in user_rows}
        for pending_char_id, pending_char_name, user_id in pending_chars:
            target_discord_id = discord_ids.get(user_id)
            if target_discord_id is None:
                continue
            view = self._invite_view(
                scene_id=scene_id,
                character_id=pending_char_id,
                character_name=pending_char_name,
                target_discord_id=target_discord_id,
            )
            await thread.send(
                t(
                    "engagement_invite_prompt",
                    mention=f"<@{target_discord_id}>",
                    character=pending_char_name,
                ),
                view=view,
            )

    @start.autocomplete("location")
    async def start_location_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        character_name = getattr(interaction.namespace, "character", None)
        if not character_name:
            return []
        session_factory = getattr(self.bot, "session_factory", None)
        ctx_mgr = session_factory() if session_factory is not None else self.bot.db()
        async with ctx_mgr as session:
            district_id = (
                await session.execute(
                    select(Character.current_district_id)
                    .join(User, Character.user_id == User.id)
                    .where(
                        User.discord_id == interaction.user.id,
                        func.lower(Character.name) == character_name.strip().lower(),
                    )
                )
            ).scalar_one_or_none()
        if district_id is None:
            return []
        district = self.bot.content.districts.get(district_id)
        if district is None:
            return []
        current_lower = current.lower()
        matches = [
            loc
            for loc in district.locations
            if not current_lower
            or current_lower in loc.name.lower()
            or current_lower in loc.id.lower()
        ]
        return [
            app_commands.Choice(name=f"{loc.name} ({loc.id})", value=loc.id) for loc in matches[:25]
        ]

    @start.autocomplete("participant_1")
    @start.autocomplete("participant_2")
    @start.autocomplete("participant_3")
    @start.autocomplete("participant_4")
    @start.autocomplete("participant_5")
    async def start_participant_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """One callback shared by every `participant_N` slot -- suggests
        both NPC names in the character's district and other approved
        characters physically at the (already-picked-or-defaulted)
        location, excluding whichever names are already sitting in the
        *other* slots so the same person can't be picked twice."""
        character_name = getattr(interaction.namespace, "character", None)
        if not character_name:
            return []
        session_factory = getattr(self.bot, "session_factory", None)
        ctx_mgr = session_factory() if session_factory is not None else self.bot.db()
        async with ctx_mgr as session:
            char_info = (
                await session.execute(
                    select(Character.id, Character.current_district_id, Character.location_id)
                    .join(User, Character.user_id == User.id)
                    .where(
                        User.discord_id == interaction.user.id,
                        func.lower(Character.name) == character_name.strip().lower(),
                    )
                )
            ).first()
            if char_info is None:
                return []
            char_id, district_id, char_loc_id = char_info
            loc_id = getattr(interaction.namespace, "location", None) or char_loc_id
            npc_names = (
                (await session.execute(select(Npc.name).where(Npc.district_id == district_id)))
                .scalars()
                .all()
            )
            char_names: list[str] = []
            if loc_id is not None:
                char_names = (
                    (
                        await session.execute(
                            select(Character.name).where(
                                Character.status == CharacterStatus.APPROVED.value,
                                Character.location_id == loc_id,
                                Character.id != char_id,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
        already_chosen = {
            getattr(interaction.namespace, f"participant_{i}", None) for i in range(1, 6)
        }
        already_chosen.discard(None)
        already_chosen.discard(current)
        current_lower = current.lower()
        matches = sorted(
            name
            for name in {*npc_names, *char_names}
            if (not current_lower or current_lower in name.lower()) and name not in already_chosen
        )
        return [app_commands.Choice(name=name, value=name) for name in matches[:25]]

    @group.command(name="end", description="End this engagement")
    async def end(self, interaction: discord.Interaction) -> None:
        # Deferred immediately: `_persist_engagement_summaries` below makes
        # an LLM call per NPC, which routinely takes longer than Discord's
        # 3-second interaction-response window -- without deferring first,
        # the later `interaction.response.send_message` calls raced (and
        # regularly lost to) that window, dying with `discord.errors.
        # NotFound: 404 ... Unknown interaction` for everyone, staff
        # included, once the token had already expired. Deferring buys the
        # full 15-minute followup window instead.
        await interaction.response.defer(ephemeral=True, thinking=True)
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.followup.send("Use this inside an engagement.", ephemeral=True)
            return

        is_staff = isinstance(interaction.user, discord.Member) and await self.bot.is_staff(  # type: ignore[attr-defined]
            interaction.user
        )
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            scene = (
                await session.execute(select(Scene).where(Scene.thread_id == thread.id))
            ).scalar_one_or_none()
            # "Engaged" means NPC participants are actually present, not
            # merely `kind == ENGAGEMENT` -- `/talk`/`/engage start` can
            # attach NPCs to any scene (an ambient thread, an open
            # `/scene`), not just a dedicated engagement thread.
            if scene is None or not scene.participants.get("npcs"):
                await interaction.followup.send("Not a registered engagement.", ephemeral=True)
                return
            if not await self._actor_can_manage(
                session, discord_user_id=interaction.user.id, scene=scene, is_staff=is_staff
            ):
                await interaction.followup.send(t("engagement_not_yours"), ephemeral=True)
                return

            await self._persist_engagement_summaries(session, scene)

            for npc_id in scene.participants.get("npcs", []):
                npc_row = await session.get(Npc, npc_id)
                if npc_row is not None:
                    npc_row.engagement_id = None
            participants = dict(scene.participants)
            participants["npcs"] = []
            scene.participants = participants
            # Only a dedicated engagement thread gets archived -- an
            # ambient thread or an ordinary `/scene` that merely had NPCs
            # attached is permanent and stays open once they're released.
            is_dedicated_engagement = scene.kind == SceneKind.ENGAGEMENT.value
            if is_dedicated_engagement:
                scene.status = SceneStatus.ARCHIVED.value

        # The NPCs are gone; a later `/engage start` here shouldn't inherit
        # last time's voice opt-in.
        await voice_svc.set_scene_voice(self.bot.redis, thread.id, enabled=False)  # type: ignore[attr-defined]
        await thread.send(t("engagement_closing_line"))
        if not is_dedicated_engagement:
            await interaction.followup.send(t("engagement_ended_ok"), ephemeral=True)
            return

        closed_tag = (
            _find_tag(thread.parent, CLOSED_TAG)
            if isinstance(thread.parent, discord.ForumChannel)
            else None
        )
        new_tags = [tg for tg in thread.applied_tags if tg.name != OPEN_TAG]
        if closed_tag is not None:
            new_tags.append(closed_tag)
        await interaction.followup.send(t("engagement_ended_ok"), ephemeral=True)
        await thread.edit(archived=True, applied_tags=new_tags, reason="Engagement ended")

    @group.command(
        name="voice", description="Have NPCs in this scene speak their lines aloud (Kokoro TTS)"
    )
    @app_commands.describe(enabled="On: NPC replies come with an audio clip. Off: text only.")
    async def voice(self, interaction: discord.Interaction, enabled: bool) -> None:
        """Per-scene opt-in for text-to-speech. Voices are an extra file on
        every NPC line, so they're off unless someone in the scene asks --
        and only when the server has TTS switched on at all
        (`Settings.tts_enabled`)."""
        if not self.bot.settings.tts_enabled:  # type: ignore[attr-defined]
            await interaction.response.send_message(
                t("engagement_voice_unavailable"), ephemeral=True
            )
            return
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message(
                "Use this inside an engagement.", ephemeral=True
            )
            return
        is_staff = isinstance(interaction.user, discord.Member) and await self.bot.is_staff(  # type: ignore[attr-defined]
            interaction.user
        )
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            scene = (
                await session.execute(select(Scene).where(Scene.thread_id == thread.id))
            ).scalar_one_or_none()
            if scene is None or not scene.participants.get("npcs"):
                await interaction.response.send_message(
                    "Not a registered engagement.", ephemeral=True
                )
                return
            allowed = is_staff or await self._actor_can_manage(
                session, discord_user_id=interaction.user.id, scene=scene, is_staff=is_staff
            )
            if not allowed:
                user = await characters_svc.get_or_create_user(session, interaction.user.id)
                in_scene = list(scene.participants.get("characters", []))
                allowed = (
                    bool(in_scene)
                    and (
                        await session.execute(
                            select(Character.id).where(
                                Character.id.in_(in_scene), Character.user_id == user.id
                            )
                        )
                    ).first()
                    is not None
                )
        if not allowed:
            await interaction.response.send_message(
                t("engagement_voice_not_in_scene"), ephemeral=True
            )
            return
        await voice_svc.set_scene_voice(self.bot.redis, thread.id, enabled=enabled)  # type: ignore[attr-defined]
        await interaction.response.send_message(
            t("engagement_voice_on" if enabled else "engagement_voice_off"), ephemeral=False
        )

    @group.command(name="join", description="Join an engagement you're physically present for")
    @app_commands.describe(character="Which character")
    @app_commands.autocomplete(character=autocomplete.own_approved)
    async def join(self, interaction: discord.Interaction, character: str) -> None:
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            await interaction.response.send_message(
                "Use this inside an engagement.", ephemeral=True
            )
            return
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            scene = (
                await session.execute(select(Scene).where(Scene.thread_id == thread.id))
            ).scalar_one_or_none()
            if scene is None or not scene.participants.get("npcs"):
                await interaction.response.send_message(
                    "Not a registered engagement.", ephemeral=True
                )
                return
            char = await utils.get_character_case_insensitive(
                session, interaction.user.id, character
            )
            if char is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return
            if not proxy_svc.can_rp_at_location(char, scene.location_id):
                district = self.bot.content.district(scene.district_id)  # type: ignore[attr-defined]
                loc = next(
                    (loc_ for loc_ in district.locations if loc_.id == scene.location_id), None
                )
                await interaction.response.send_message(
                    t(
                        "engagement_join_not_here",
                        name=char.name,
                        location=loc.name if loc is not None else scene.location_id,
                    ),
                    ephemeral=True,
                )
                return
            participants = dict(scene.participants)
            already_in = participants.get("characters", [])
            if char.id in already_in:
                await interaction.response.send_message(
                    t("engagement_join_already_in", name=char.name), ephemeral=True
                )
                return
            participants["characters"] = [*already_in, char.id]
            scene.participants = participants
            name = char.name
        await interaction.response.send_message(t("engagement_join_ok", name=name))

    # --------------------------------------------------------------- upkeep

    @tasks.loop(minutes=constants.ENGAGEMENT_IDLE_CHECK_INTERVAL_MINUTES)
    async def close_idle_engagements(self) -> None:
        """Mirrors `SceneCog.archive_idle_scenes`'s `tasks.loop` pattern,
        but closes *every* idle engagement (no district cap) once no
        player has spoken in `EngagementSettings.idle_timeout_minutes` --
        read fresh every pass, so a staff change via `/staff engagement
        set-timeout` takes effect on the very next check, not just for
        engagements started afterward."""
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            settings_row = await session.get(EngagementSettings, 1)
            timeout_minutes = (
                settings_row.idle_timeout_minutes
                if settings_row is not None
                else constants.ENGAGEMENT_DEFAULT_IDLE_TIMEOUT_MINUTES
            )
            # Not filtered to `kind == ENGAGEMENT` -- `/talk`/`/engage
            # start` can attach NPCs to any open scene (an ambient thread,
            # an open `/scene`), so idle-release has to scan all of them;
            # `scenes_to_close` itself is what actually checks for NPC
            # participants.
            scenes = (
                (await session.execute(select(Scene).where(Scene.status == SceneStatus.OPEN.value)))
                .scalars()
                .all()
            )
            to_close = engagements_svc.scenes_to_close(
                list(scenes), timeout_minutes=timeout_minutes, now=dt.datetime.now(dt.UTC)
            )
            for scene_id in to_close:
                scene = next(s for s in scenes if s.id == scene_id)
                await self._persist_engagement_summaries(session, scene)
                for npc_id in scene.participants.get("npcs", []):
                    npc_row = await session.get(Npc, npc_id)
                    if npc_row is not None:
                        npc_row.engagement_id = None
                participants = dict(scene.participants)
                participants["npcs"] = []
                scene.participants = participants
                # Only a dedicated engagement thread gets archived -- an
                # ambient thread or an ordinary `/scene` that merely had
                # NPCs attached is permanent and stays open once released.
                is_dedicated_engagement = scene.kind == SceneKind.ENGAGEMENT.value
                if is_dedicated_engagement:
                    scene.status = SceneStatus.ARCHIVED.value

                thread = self.bot.get_channel(scene.thread_id)
                if not isinstance(thread, discord.Thread):
                    continue
                try:
                    await thread.send(t("engagement_closing_line"))
                    if not is_dedicated_engagement:
                        continue
                    closed_tag = (
                        _find_tag(thread.parent, CLOSED_TAG)
                        if isinstance(thread.parent, discord.ForumChannel)
                        else None
                    )
                    new_tags = [tg for tg in thread.applied_tags if tg.name != OPEN_TAG]
                    if closed_tag is not None:
                        new_tags.append(closed_tag)
                    await thread.edit(
                        archived=True, applied_tags=new_tags, reason="Engagement idle timeout"
                    )
                except discord.HTTPException:
                    continue

    @close_idle_engagements.before_loop
    async def _before_close_idle_engagements(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EngagementCog(bot))
