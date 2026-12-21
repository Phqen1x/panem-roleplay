"""`/rp`, `/ooc`, and proxy posting (FR-PRX)."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import io

import discord
import structlog
from discord import app_commands
from discord.ext import commands
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from panem_bot import redis_keys
from panem_bot.errors import NotAllowed
from panem_bot.narrator import send_vitals_low_dm
from panem_bot.outbound import OutboundMessage, SendPriority
from panem_bot.services import dialogue as dialogue_svc
from panem_bot.services import engagements as engagements_svc
from panem_bot.services import housing as housing_svc
from panem_bot.services import jail as jail_svc
from panem_bot.services import memory_recall as memory_recall_svc
from panem_bot.services import proxy as proxy_svc
from panem_bot.services import shifts as shifts_svc
from panem_bot.services import voice as voice_svc
from panem_bot.strings import t
from panem_shared import audio, constants, hostility, relationships
from panem_shared import feature_flags as feature_flags_svc
from panem_shared.db.models import (
    Character,
    DialogueLog,
    DialogueSettings,
    DiscordChannel,
    DistrictLore,
    DistrictState,
    Npc,
    PanemHistoryEntry,
    RelationshipRow,
    Scene,
    SceneMessage,
    User,
    WorldClock,
    WorldLoreSettings,
)
from panem_shared.enums import ChannelKind, CharacterStatus, OwnerKind, RpMode
from panem_shared.relationships import relationship_key
from panem_shared.vitals import Severity

logger = structlog.get_logger()


class ProxyCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # Strong references to fire-and-forget NPC voice tasks -- the event
        # loop only keeps weak ones, so an unreferenced task can be garbage
        # collected mid-flight.
        self._voice_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------ commands

    @app_commands.command(name="rp", description="Set your active character for this scene")
    @app_commands.describe(character="Character name")
    async def rp(self, interaction: discord.Interaction, character: str) -> None:
        if not isinstance(interaction.channel, discord.Thread) or not isinstance(
            interaction.channel.parent, discord.ForumChannel
        ):
            await interaction.response.send_message(t("rp_needs_thread"), ephemeral=True)
            return
        async with self.bot.db() as session:
            forum_registered = (
                await session.execute(
                    select(DiscordChannel).where(
                        DiscordChannel.channel_id == interaction.channel.parent_id,
                        DiscordChannel.kind == ChannelKind.FORUM.value,
                    )
                )
            ).scalar_one_or_none()
            if forum_registered is None:
                await interaction.response.send_message(t("rp_needs_thread"), ephemeral=True)
                return

            user = await session.execute(select(User).where(User.discord_id == interaction.user.id))
            user_row = user.scalar_one_or_none()
            row = None
            if user_row is not None:
                row = (
                    await session.execute(
                        select(Character).where(
                            Character.user_id == user_row.id,
                            Character.name == character,
                            Character.status == CharacterStatus.APPROVED.value,
                        )
                    )
                ).scalar_one_or_none()
            if row is None:
                await interaction.response.send_message(t("character_not_found"), ephemeral=True)
                return

            scene = (
                await session.execute(
                    select(Scene).where(Scene.thread_id == interaction.channel.id)
                )
            ).scalar_one_or_none()
            district = self.bot.content.district(forum_registered.district_id)
            refusal = proxy_svc.check_can_proxy(
                character=row,
                district=district,
                location_id=proxy_svc.scene_location_id(scene),
                current_tick=0,
            )
            if refusal is not None:
                await interaction.response.send_message(
                    t("proxy_no_access", name=row.name, reason=t(refusal.reason_key)),
                    ephemeral=True,
                )
                return

        await self.bot.redis.set(
            redis_keys.session_key(interaction.user.id, interaction.channel.id),
            str(row.id),
            ex=redis_keys.SESSION_TTL_S,
        )
        await interaction.response.send_message(t("rp_session_set", name=row.name), ephemeral=True)

    @rp.autocomplete("character")
    async def rp_character_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not isinstance(interaction.channel, discord.Thread):
            return []
        session_factory = getattr(self.bot, "session_factory", None)
        ctx_mgr = session_factory() if session_factory is not None else self.bot.db()
        async with ctx_mgr as session:
            forum_registered = (
                await session.execute(
                    select(DiscordChannel).where(
                        DiscordChannel.channel_id == interaction.channel.parent_id,
                        DiscordChannel.kind == ChannelKind.FORUM.value,
                    )
                )
            ).scalar_one_or_none()
            if forum_registered is None:
                return []
            stmt = (
                select(Character)
                .join(User, Character.user_id == User.id)
                .where(
                    User.discord_id == interaction.user.id,
                    Character.status == CharacterStatus.APPROVED.value,
                )
            )
            if current:
                stmt = stmt.where(Character.name.ilike(f"%{current}%"))
            rows = (await session.execute(stmt)).scalars().all()
            names = [
                c.name
                for c in rows
                if proxy_svc.can_rp_in_district(c, forum_registered.district_id)
            ][:25]
        return [app_commands.Choice(name=name, value=name) for name in names]

    @app_commands.command(name="ooc", description="Clear your active character for this scene")
    async def ooc(self, interaction: discord.Interaction) -> None:
        if isinstance(interaction.channel, discord.Thread):
            await self.bot.redis.delete(
                redis_keys.session_key(interaction.user.id, interaction.channel.id)
            )
        await interaction.response.send_message(t("ooc_cleared"), ephemeral=True)

    # ------------------------------------------------------------ proxying

    async def _apply_rp_credit(
        self, session: AsyncSession, character: Character, scene: Scene, content: str
    ) -> tuple[Severity, float] | None:
        """FR-PRX-7: a long-enough proxied message completes an open shift
        with no separate command needed, counted as a win. Jobs are
        free-typed now (no catalog `workplace` to tag a scene against), so
        this no longer gates on `scene`/location -- any proxied RP while a
        shift is open counts, same as `can_earn_rp_credit_anywhere` already
        gave Gamemakers before the rework. Also touches `last_active_tick`
        (the district economy's active-player signal) regardless of
        whether there's an open shift to credit -- proxying at all counts
        as "active".

        A qualifying message also docks `FATIGUE_COST_PER_INTERACTION`
        regardless of whether there's an open shift to credit -- fatigue
        "goes down... based on how many times they work and interact with
        other players and NPCs," and RP is the interaction signal this
        codebase already has a length gate for (`meets_rp_credit`), so it
        doubles as the fatigue-interaction gate too rather than inventing
        a second threshold. Returns the `(severity, percent_remaining)`
        `dock_fatigue` reports if this dock crossed a new low-vitals
        threshold, so `on_message` can DM the owner once the DB session
        it's running inside has closed -- `None` otherwise, including
        every early-return path below (there's nothing left to report by
        then, `dock_fatigue` already ran).

        Same qualifying message also trickles `sanity` back up by
        `SANITY_GAIN_PER_INTERACTION` (Simulation mode only -- Life/Story
        characters don't track sanity) -- "sending role play messages...
        should replenish a little sanity each time" (Vitals tab feature)."""
        clock = await session.get(WorldClock, 1)
        current_tick = clock.tick if clock is not None else 0
        character.last_active_tick = current_tick

        qualifies = shifts_svc.meets_rp_credit(content)
        fatigue_crossing: tuple[Severity, float] | None = None
        if qualifies:
            fatigue_crossing = housing_svc.dock_fatigue(
                character, constants.FATIGUE_COST_PER_INTERACTION
            )
            if character.rp_mode == RpMode.SIMULATION.value:
                character.sanity = min(
                    constants.SANITY_MAX,
                    character.sanity + constants.SANITY_GAIN_PER_INTERACTION,
                )

        if not qualifies:
            return fatigue_crossing

        open_shift = await shifts_svc.get_or_open_shift_for_character(
            session, character, current_tick
        )
        if open_shift is None:
            return fatigue_crossing
        if not shifts_svc.can_earn_rp_credit_anywhere(
            character
        ) and not shifts_svc.can_work_from_current_location(character, current_tick):
            # FR-LOC: proxying is allowed from either the character's home
            # district or wherever they've actually traveled to
            # (`can_rp_in_district`) -- but crediting a *shift* still
            # requires actually being home, the same gate `/work` itself
            # enforces. A character RPing away from home still gets the
            # fatigue/sanity credit above; their open shift just isn't
            # silently completed by it.
            return fatigue_crossing

        bot_content = self.bot.content  # type: ignore[attr-defined]
        district = bot_content.district(character.district_id)
        market_multiplier = await shifts_svc.market_multiplier_for_district(
            session, bot_content, district
        )
        outcome = shifts_svc.resolve_shift_game(
            character, district, won=True, market_multiplier=market_multiplier
        )
        shifts_svc.apply_shift_outcome(open_shift, character, outcome, won=True, tick=current_tick)
        return fatigue_crossing

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        if not isinstance(message.channel.parent, discord.ForumChannel):
            return

        thread = message.channel

        # A Discord voice message has no text of its own: Whisper turns it
        # into the words the character says, and everything downstream
        # (NPC replies, hostile-action detection, RP credit) reads that
        # transcript exactly as if it had been typed. Done *before* the DB
        # session below opens, since a transcription can take many seconds
        # and must not hold a connection. A voice message can only be proxied
        # through an active `/rp` session (there's no text to carry a proxy
        # tag), so that's checked first to skip transcribing messages that
        # are about to be ignored anyway.
        transcript: str | None = None
        voice_attachment = voice_svc.find_voice_message(message.attachments)
        if voice_attachment is not None and self.bot.settings.stt_enabled:  # type: ignore[attr-defined]
            has_session = await self.bot.redis.get(
                redis_keys.session_key(message.author.id, thread.id)
            )
            if has_session is not None:
                transcript = await self._transcribe_voice_message(thread, message, voice_attachment)
                if transcript is None:
                    return  # failure notice already sent; the original stays put

        async with self.bot.db() as session:
            forum_registered = (
                await session.execute(
                    select(DiscordChannel).where(
                        DiscordChannel.channel_id == thread.parent_id,
                        DiscordChannel.kind == ChannelKind.FORUM.value,
                    )
                )
            ).scalar_one_or_none()
            if forum_registered is None:
                return

            scene = (
                await session.execute(select(Scene).where(Scene.thread_id == thread.id))
            ).scalar_one_or_none()

            session_raw = await self.bot.redis.get(
                redis_keys.session_key(message.author.id, thread.id)
            )
            session_character_id = int(session_raw) if session_raw is not None else None

            user_row = (
                await session.execute(select(User).where(User.discord_id == message.author.id))
            ).scalar_one_or_none()
            user_tags: dict[str, int] = {}
            if user_row is not None:
                tagged = (
                    await session.execute(
                        select(Character.proxy_tag, Character.id).where(
                            Character.user_id == user_row.id, Character.proxy_tag.is_not(None)
                        )
                    )
                ).all()
                user_tags = {tag: cid for tag, cid in tagged if tag}

            target = proxy_svc.resolve_proxy_target(
                content=message.content,
                session_character_id=session_character_id,
                user_tags=user_tags,
            )
            if target is None:
                # Never delete a forum post's own starter message -- doing so
                # deletes the whole thread, and `/rp` can't be run before the
                # thread (and this message) already exist.
                if not proxy_svc.is_ooc(message.content) and message.id != thread.id:
                    with contextlib.suppress(discord.HTTPException):
                        await message.delete()
                    # A DM keeps this private to the one person who needs to
                    # see it, rather than flashing a public reminder in front
                    # of everyone else in the scene (Discord has no
                    # "ephemeral" outside of interaction responses, so a DM
                    # is the closest equivalent for a plain message event).
                    try:
                        await message.author.send(t("rp_character_required"))
                    except discord.Forbidden:
                        notice = await thread.send(
                            f"{message.author.mention} {t('rp_character_required')}"
                        )
                        await notice.delete(delay=8)
                return

            character = await session.get(Character, target.character_id)
            if character is None:
                return

            district = self.bot.content.district(forum_registered.district_id)
            refusal = proxy_svc.check_can_proxy(
                character=character,
                district=district,
                location_id=proxy_svc.scene_location_id(scene),
                current_tick=0,
            )
            if refusal is not None:
                notice = await thread.send(
                    f"{message.author.mention} {t('proxy_no_access', name=character.name, reason=t(refusal.reason_key))}"
                )
                await notice.delete(delay=8)
                return

            content = transcript if transcript is not None else message.content
            if target.via_tag:
                tag = next(tag for tag, cid in user_tags.items() if cid == character.id)
                content = proxy_svc.strip_tag_prefix(content, tag)

            webhook_row = forum_registered
            attachments = [await a.to_file() for a in message.attachments]

            fatigue_crossing: tuple[Severity, float] | None = None
            if scene is not None:
                scene.last_message_at = dt.datetime.now(dt.UTC)
                pinned_location = proxy_svc.scene_location_id(scene)
                if pinned_location is not None:
                    character.location_id = pinned_location
                fatigue_crossing = await self._apply_rp_credit(session, character, scene, content)
            character_id = character.id

        if fatigue_crossing is not None:
            severity, percent_remaining = fatigue_crossing
            await send_vitals_low_dm(
                self.bot,  # type: ignore[arg-type]
                character_id=character_id,
                vital="fatigue",
                severity=severity,
                percent_remaining=percent_remaining,
            )

        with contextlib.suppress(discord.HTTPException):
            await message.delete()

        if webhook_row.webhook_id is None or webhook_row.webhook_token is None:
            return
        webhook = discord.Webhook.partial(
            webhook_row.webhook_id, webhook_row.webhook_token, client=self.bot
        )
        display = voice_svc.format_transcript(content) if transcript is not None else content
        chunks = proxy_svc.split_for_webhook(display or "​")
        # "Engaged" means this scene currently has NPC participants
        # (`/talk`/`/engage` can attach NPCs to *any* scene -- an ambient
        # thread, an open `/scene`, not just a dedicated `SceneKind.
        # ENGAGEMENT` thread -- see `cogs/dialogue.py`'s docstring), not
        # merely that the scene's `kind` is ENGAGEMENT. If an admin has
        # since disabled/restricted NPC interaction (`/staff feature set
        # npc_interaction`), an already-joined NPC just goes quiet rather
        # than erroring on every message in what's likely an old thread --
        # the flag's real job is stopping *new* `/talk`/`/engage` NPC
        # invites, which are gated loudly at their own command instead.
        npc_scene = scene is not None and bool(scene.participants.get("npcs"))
        npc_interaction_ok = True
        if npc_scene:
            author_is_staff = isinstance(
                message.author, discord.Member
            ) and await self.bot.is_staff(message.author)  # type: ignore[attr-defined]
            flag_state = await feature_flags_svc.get_state(
                session, feature_flags_svc.NPC_INTERACTION
            )
            npc_interaction_ok = feature_flags_svc.is_allowed(flag_state, is_staff=author_is_staff)
        is_engagement = npc_scene and npc_interaction_ok

        async def send_chunk(chunk: str, files: list[discord.File], *, is_last: bool) -> None:
            sent = await webhook.send(
                chunk,
                username=character.name,
                avatar_url=character.avatar_url or discord.utils.MISSING,
                thread=thread,
                files=files,
                wait=True,
            )
            await self.bot.redis.set(
                redis_keys.proxy_key(sent.id),
                f"{message.author.id},{character.id}",
                ex=redis_keys.PROXY_TTL_S,
            )
            await self.bot.redis.sadd(redis_keys.scene_presence_key(thread.id), str(character.id))
            await self.bot.redis.expire(
                redis_keys.scene_presence_key(thread.id), redis_keys.PRESENCE_TTL_S
            )
            if is_last and is_engagement:
                assert scene is not None
                await self.post_engagement_replies(
                    webhook=webhook,
                    thread=thread,
                    scene_id=scene.id,
                    speaker_character_id=character.id,
                    speaker_message_id=sent.id,
                    message_content=content,
                )

        for i, chunk in enumerate(chunks):
            is_last = i == len(chunks) - 1
            files = attachments if is_last else []
            await self.bot.outbound.enqueue(
                OutboundMessage(
                    thread_id=thread.id,
                    forum_channel_id=thread.parent_id,
                    priority=SendPriority.PLAYER,
                    send=(lambda c=chunk, f=files, last=is_last: send_chunk(c, f, is_last=last)),
                )
            )

    async def _transcribe_voice_message(
        self,
        thread: discord.Thread,
        message: discord.Message,
        attachment: voice_svc.VoiceAttachment,
    ) -> str | None:
        """Whisper transcript of `message`'s voice attachment, or `None`
        after telling the author why it couldn't be used (a short-lived
        notice in the thread -- the same channel-level idiom the proxy uses
        for `rp_character_required`)."""
        settings = self.bot.settings  # type: ignore[attr-defined]
        try:
            return await voice_svc.transcribe_attachment(attachment, settings)
        except voice_svc.VoiceTooLong as exc:
            text = t("voice_too_long", seconds=exc.limit_seconds)
        except audio.AudioError as exc:
            logger.warning("stt_failed", error=str(exc))
            text = t("voice_transcribe_failed")
        notice = await thread.send(f"{message.author.mention} {text}")
        await notice.delete(delay=10)
        return None

    async def _post_npc_voice(
        self,
        *,
        webhook: discord.Webhook,
        thread: discord.Thread,
        npc_id: str,
        npc_name: str,
        avatar_url: str | None,
        gender: str | None,
        district_id: int,
        reply: str,
    ) -> None:
        """Kokoro audio of an NPC's reply, posted as a follow-up message
        under the NPC's own name once it's ready. Runs as a background task
        so text replies (and the other NPCs in a group scene) never wait on
        speech synthesis; every failure is swallowed -- the text already
        landed."""
        spoken = await voice_svc.speak_reply(
            npc_id=npc_id,
            npc_name=npc_name,
            gender=gender,
            district_id=district_id,
            reply=reply,
            settings=self.bot.settings,  # type: ignore[attr-defined]
        )
        if spoken is None:
            return
        try:
            await webhook.send(
                "🔊",
                username=npc_name,
                avatar_url=avatar_url or discord.utils.MISSING,
                thread=thread,
                file=discord.File(io.BytesIO(spoken.audio), filename=spoken.filename),
            )
        except discord.HTTPException as exc:
            logger.warning("tts_post_failed", npc_id=npc_id, error=str(exc))

    def _spawn_voice_task(self, coro: object) -> None:
        task = asyncio.ensure_future(coro)  # type: ignore[arg-type]
        self._voice_tasks.add(task)
        task.add_done_callback(self._voice_tasks.discard)

    async def post_engagement_replies(
        self,
        *,
        webhook: discord.Webhook,
        thread: discord.Thread,
        scene_id: int,
        speaker_character_id: int,
        speaker_message_id: int,
        message_content: str,
    ) -> None:
        """After a player's line lands in an `ENGAGEMENT`-kind scene, let
        whichever NPCs should respond (`engagements_svc.npcs_that_should_
        reply` -- every joined NPC in a strict 1:1, only the ones actually
        named otherwise) generate and post a reply through the same
        webhook, as themselves -- exactly how the player's own line was
        just proxied, only NPC-authored. Not underscore-private: `/talk`
        (`panem_bot.cogs.dialogue`) posts its own player line directly
        (it isn't a raw channel message `on_message` can intercept) and
        calls this via `bot.get_cog("ProxyCog")` to trigger the NPC's
        reply the same way, rather than duplicating this whole method.
        Records both the player's line and each reply as a `SceneMessage`
        (read back as `history` for the next reply) and each NPC reply as
        a `DialogueLog` row -- the first
        real use of either table. Deliberately never touches `scene.
        last_message_at`: that column means "last time a *player* spoke"
        for `EngagementCog`'s idle-timeout background task, and an NPC
        replying forever must not keep an empty engagement alive."""
        async with self.bot.db() as session:  # type: ignore[attr-defined]
            scene = await session.get(Scene, scene_id)
            speaker = await session.get(Character, speaker_character_id)
            if scene is None or speaker is None:
                return

            session.add(
                SceneMessage(
                    scene_id=scene.id,
                    thread_id=thread.id,
                    district_id=scene.district_id,
                    discord_message_id=speaker_message_id,
                    author_kind="character",
                    author_id=str(speaker.id),
                    author_name=speaker.name,
                    avatar_url=speaker.avatar_url,
                    content=message_content,
                    ts=dt.datetime.now(dt.UTC),
                )
            )

            participants = scene.participants
            npc_ids = participants.get("npcs", [])
            if not npc_ids:
                return
            npcs = (await session.execute(select(Npc).where(Npc.id.in_(npc_ids)))).scalars().all()
            is_one_on_one = len(participants.get("characters", [])) == 1 and len(npc_ids) == 1
            speaking = engagements_svc.npcs_that_should_reply(
                list(npcs), message_content, is_one_on_one=is_one_on_one
            )
            if not speaking:
                return

            other_character_ids = [
                cid for cid in participants.get("characters", []) if cid != speaker.id
            ]
            other_character_names = (
                (
                    await session.execute(
                        select(Character.name).where(Character.id.in_(other_character_ids))
                    )
                )
                .scalars()
                .all()
                if other_character_ids
                else []
            )

            history_rows = list(
                reversed(
                    (
                        await session.execute(
                            select(SceneMessage)
                            .where(SceneMessage.scene_id == scene.id)
                            .order_by(SceneMessage.ts.desc())
                            .limit(constants.ENGAGEMENT_HISTORY_WINDOW)
                        )
                    )
                    .scalars()
                    .all()
                )
            )

            clock = await session.get(WorldClock, 1)
            current_tick = clock.tick if clock is not None else 0
            content_bundle = self.bot.content  # type: ignore[attr-defined]
            district = content_bundle.district(scene.district_id)
            location = next(
                (loc for loc in district.locations if loc.id == scene.location_id), None
            )
            if location is None:
                return

            # Everything an NPC's reply should actually be shaped by
            # beyond stance -- their own background, the speaker's
            # standing, and the district's state -- gathered once per
            # message rather than per NPC, since none of it changes
            # between the NPCs replying to the same line.
            district_state = await session.get(DistrictState, scene.district_id)
            district_lore = await session.get(DistrictLore, scene.district_id)
            character_job_title = speaker.job_title
            character_home_district = content_bundle.district(speaker.district_id)

            # Panem-wide staff lore (`/staff lore ...`) -- fetched once per
            # message, same as `district_state` above, since it doesn't
            # vary between the NPCs replying to the same line. Keyword
            # matching against `message_content` happens per-NPC inside
            # `dialogue_svc.build_request_context` (mirrors how `memories`
            # is likewise fetched once and filtered per-NPC there).
            history_entries = (await session.execute(select(PanemHistoryEntry))).scalars().all()
            world_lore = await session.get(WorldLoreSettings, 1)
            world_notes = world_lore.alternate_universe_notes if world_lore is not None else None
            dialogue_settings = await session.get(DialogueSettings, 1)
            dialogue_enabled = dialogue_settings is None or dialogue_settings.enabled

            # A hostile action (spitting on, hitting, attacking, or
            # otherwise harming/annoying an NPC) tanks that NPC's opinion
            # of the speaker immediately, independent of whether they end
            # up replying at all -- `speaking` is reused as the targeting
            # set (every joined NPC in a strict 1:1, only the ones
            # actually named otherwise) since "who does this message
            # concern" is exactly the same question `npcs_that_should_
            # reply` already answers for the reply itself.
            if hostility.is_hostile_action(message_content):
                for npc in speaking:
                    relationship = await relationships.get_or_create_relationship(
                        session,
                        (OwnerKind.CHARACTER.value, str(speaker.id)),
                        (OwnerKind.NPC.value, npc.id),
                    )
                    relationships.apply_affinity_delta(
                        relationship,
                        -constants.HOSTILE_ACTION_AFFINITY_PENALTY,
                        current_tick=current_tick,
                    )

            for npc in speaking:
                try:
                    await dialogue_svc.check_and_spend_stamina(
                        self.bot.redis,  # type: ignore[attr-defined]
                        npc=npc,
                        tick=current_tick,
                        ttl_seconds=self.bot.settings.tick_interval_seconds * 2,  # type: ignore[attr-defined]
                    )
                except NotAllowed:
                    continue

                if not dialogue_enabled:
                    continue

                key = relationship_key(
                    (OwnerKind.CHARACTER.value, str(speaker.id)), (OwnerKind.NPC.value, npc.id)
                )
                relationship = await session.get(RelationshipRow, key)
                stance = relationship.stance if relationship is not None else "stranger"
                known = relationship.summary if relationship is not None else None
                # Semantic recall: the memories closest in meaning to what
                # was just said (nomic-embed et al.), falling back to the
                # old importance/recency pick when embeddings are off or
                # unreachable -- see `memory_recall`.
                recalled_memories = await memory_recall_svc.recall(
                    session,
                    npc_id=npc.id,
                    message=message_content,
                    settings=self.bot.settings,  # type: ignore[attr-defined]
                    provider=dialogue_svc.resolve_provider(
                        npc,
                        self.bot.settings,  # type: ignore[attr-defined]
                    ),
                )

                history = [
                    {
                        "role": "assistant"
                        if row.author_kind == "npc" and row.author_id == npc.id
                        else "user",
                        "content": row.content
                        if row.author_kind == "npc" and row.author_id == npc.id
                        else f"{row.author_name}: {row.content}",
                    }
                    for row in history_rows
                ]
                present = [other.name for other in npcs if other.id != npc.id] + list(
                    other_character_names
                )

                npc_job = content_bundle.jobs.get(npc.job_id) if npc.job_id else None
                npc_content = content_bundle.npcs.get(npc.id)
                # A staff edit (`/staff npc set-background`) always wins
                # over the authored content -- a staff-created NPC
                # (`/staff npc add`) has no authored entry at all.
                raw_background = npc.backstory_override or (
                    npc_content.backstory if npc_content is not None else None
                )
                npc_background = None
                if raw_background:
                    npc_background = raw_background[: constants.NPC_BACKGROUND_PROMPT_MAX_LEN]
                    if len(raw_background) > constants.NPC_BACKGROUND_PROMPT_MAX_LEN:
                        npc_background += "…"

                is_black_market_contact = bool(
                    npc_content is not None and npc_content.black_market_contact
                )
                reply = await dialogue_svc.generate_reply(
                    npc=npc,
                    district=district,
                    location=location,
                    character=speaker,
                    stance=stance,
                    memories=[],
                    recalled=recalled_memories,
                    message=message_content,
                    settings=self.bot.settings,  # type: ignore[attr-defined]
                    history=history,
                    history_entries=history_entries,
                    world_notes=world_notes,
                    present=present,
                    npc_job_title=npc_job.title if npc_job is not None else None,
                    npc_background=npc_background,
                    district_state=district_state,
                    character_job_title=character_job_title,
                    character_home_district=character_home_district,
                    known=known,
                    district_on_edge=jail_svc.is_crackdown_active(district_state, current_tick),
                    district_lore=district_lore,
                    is_black_market_contact=is_black_market_contact,
                    dialogue_enabled=dialogue_enabled,
                )
                if reply is None:
                    continue

                sent = await webhook.send(
                    reply,
                    username=npc.name,
                    avatar_url=npc.avatar_url or discord.utils.MISSING,
                    thread=thread,
                    wait=True,
                )
                reply_row = SceneMessage(
                    scene_id=scene.id,
                    thread_id=thread.id,
                    district_id=scene.district_id,
                    discord_message_id=sent.id,
                    author_kind="npc",
                    author_id=npc.id,
                    author_name=npc.name,
                    avatar_url=npc.avatar_url,
                    content=reply,
                    ts=dt.datetime.now(dt.UTC),
                )
                session.add(reply_row)
                history_rows.append(reply_row)
                if self.bot.settings.tts_enabled and await voice_svc.scene_voice_enabled(  # type: ignore[attr-defined]
                    self.bot.redis,  # type: ignore[attr-defined]
                    thread.id,
                ):
                    self._spawn_voice_task(
                        self._post_npc_voice(
                            webhook=webhook,
                            thread=thread,
                            npc_id=npc.id,
                            npc_name=npc.name,
                            avatar_url=npc.avatar_url,
                            gender=npc.gender,
                            district_id=npc.district_id,
                            reply=reply,
                        )
                    )
                session.add(
                    DialogueLog(
                        tick=current_tick,
                        npc_id=npc.id,
                        character_id=speaker.id,
                        scene_id=scene.id,
                        provider=dialogue_svc.resolve_provider(
                            npc,
                            self.bot.settings,  # type: ignore[attr-defined]
                        ),
                        context={"message": message_content},
                        output=reply,
                    )
                )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if str(payload.emoji) != "❌":
            return
        if self.bot.user is not None and payload.user_id == self.bot.user.id:
            return

        mapping = await self.bot.redis.get(redis_keys.proxy_key(payload.message_id))
        if mapping is None:
            return
        origin_user_id_str, _character_id_str = mapping.split(",")
        origin_user_id = int(origin_user_id_str)

        is_origin_author = payload.user_id == origin_user_id
        is_staff = False
        guild = self.bot.get_guild(payload.guild_id) if payload.guild_id else None
        member = guild.get_member(payload.user_id) if guild else None
        if member is not None:
            is_staff = await self.bot.is_staff(member)

        if not (is_origin_author or is_staff):
            return

        channel = self.bot.get_channel(payload.channel_id)
        if not isinstance(channel, discord.Thread):
            return
        try:
            message = await channel.fetch_message(payload.message_id)
            await message.delete()
        except discord.HTTPException:
            return
        await self.bot.redis.delete(redis_keys.proxy_key(payload.message_id))

        if is_staff and not is_origin_author:
            from panem_bot.services.staff import log_staff_action

            async with self.bot.db() as session:
                await log_staff_action(
                    session,
                    bot=self.bot,
                    staff_discord_id=payload.user_id,
                    action="proxy_delete",
                    target=str(payload.message_id),
                    target_label=channel.mention,
                    payload={"thread_id": payload.channel_id},
                )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ProxyCog(bot))
