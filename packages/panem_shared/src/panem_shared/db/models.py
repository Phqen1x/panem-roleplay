"""ORM models for the full data model (Plan §2, Spec §2.4).

Districts, goods, jobs, and locations are content data (YAML, validated by
`panem_shared.content`), not DB tables — DB columns that reference them
(`district_id`, `good_id`, `job_id`, `location_id`) are plain scalars, not
foreign keys, since the content they point at lives outside Postgres.

Tables whose logic belongs to Phase 1+ (relationships, memories, market,
district_state, shifts, jobs_history, world_events, dialogue_log, npcs,
npc_schedule) are still defined here now: Phase 0's `characters` and
`scenes` tables reference or will be referenced by them, and having the
whole schema in one Alembic baseline avoids a churn of follow-up migrations
as later phases land.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from panem_shared import block_models
from panem_shared.db.base import Base, TimestampMixin
from panem_shared.enums import (
    CharacterStatus,
    EventChainStatus,
    GlobalEventStatus,
    OwnerKind,
    RpMode,
    SceneKind,
    SceneStatus,
    Stance,
    TradeStatus,
    WeatherEventStatus,
)


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    discord_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    tos_accepted_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    banned_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_characters_override: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """`/staff character_limit`; NULL means the guild default applies."""
    capitol_authorized_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """`/staff capitol authorize`; NULL means this user may not create a
    Capitol (district 0) character."""

    active_theme_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "theme_profiles.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_users_active_theme_profile_id",
        ),
        nullable=True,
    )
    """The donor dashboard's general/default `ThemeProfile` (`panem_shared.
    theme`) -- applied whenever the currently selected character (if any)
    has no `Character.theme_profile_id` of its own. NULL means the plain
    default style. Only ever *surfaced* while `is_donor` still holds
    (`dashboard_routes._resolve_theme`), so this stays set (not cleared) if
    a donor role is later revoked, in case it comes back.

    `use_alter=True` (+ an explicit `name=`, matching the migration's own
    `op.create_foreign_key` name): `ThemeProfile.user_id` points back at
    `users.id`, so without it `Base.metadata.create_all`/`drop_all` (every
    test's DB fixture) can't topologically sort the two tables -- same
    cyclic-FK situation, and the same fix, as `Character.
    housing_property_id`'s own docstring already explains in more depth."""

    characters: Mapped[list[Character]] = relationship(back_populates="user")
    theme_profiles: Mapped[list[ThemeProfile]] = relationship(
        back_populates="user",
        foreign_keys="ThemeProfile.user_id",
        cascade="all, delete-orphan",
    )


class ThemeProfile(TimestampMixin, Base):
    """A named, donor-saved set of the four dashboard colors (`panem_shared.
    theme`) -- `POST /activity/dashboard/theme/profiles`. A donor can save
    any number, set one as their account's general default
    (`User.active_theme_profile_id`) and/or assign different ones to
    different characters (`Character.theme_profile_id`) -- e.g. one look
    for one character, a different one for another. Deleting a profile
    (`POST .../profiles/{id}/delete`) just issues a plain `DELETE`;
    `ondelete="SET NULL"` on both referencing FKs is what clears any
    account/character still pointing at it rather than leaving a dangling
    id -- an unassigned character/account just falls back to the next
    theme in the resolution order (`dashboard_routes._resolve_theme`)."""

    __tablename__ = "theme_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    background_hex: Mapped[str] = mapped_column(String(7), nullable=False)
    accent_hex: Mapped[str] = mapped_column(String(7), nullable=False)
    panel_hex: Mapped[str] = mapped_column(String(7), nullable=False)
    text_hex: Mapped[str] = mapped_column(String(7), nullable=False)

    user: Mapped[User] = relationship(back_populates="theme_profiles", foreign_keys=[user_id])


class Character(TimestampMixin, Base):
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    current_district_id: Mapped[int] = mapped_column(Integer, nullable=False)
    """Where the character physically is now; `district_id` is home (FR-LOC-8)."""

    name: Mapped[str] = mapped_column(String(32), nullable=False)
    age: Mapped[int] = mapped_column(Integer, nullable=False)
    gender: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`Gender` -- chosen at creation (`GenderSelectView`), changeable any
    time via `/character gender`. `None` for a character that never set one
    (an older row, or the player skipped it) -- NPC dialogue
    (`panem_bot.services.dialogue`) falls back to "they/their" pronouns."""
    appearance: Mapped[str] = mapped_column(String(400), nullable=False, default="")
    backstory: Mapped[str] = mapped_column(String(1500), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CharacterStatus.PENDING.value, index=True
    )
    death_cause: Mapped[str | None] = mapped_column(String(400), nullable=True)
    """Set alongside `status = DEAD` -- either by `/character die` (Life
    mode, player-entered) or by `panem_shared.afflictions.apply_auto_death`
    (Simulation mode, a fixed message). Story characters are excluded from
    the affliction/death system entirely, so this is always `None` for
    them; Life characters can never reach `DEAD` any other way."""

    rp_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RpMode.SIMULATION.value
    )
    """`RpMode` -- chosen at creation, changed via `/character mode` (or the
    dashboard's mode-switch panel) subject to `rp_modes.check_can_switch_
    mode`'s real-day cooldown. Existing rows backfill to Simulation
    (the migration's `server_default`), preserving pre-feature behavior for
    every character that already existed."""
    rp_mode_changed_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """`None` means "never manually switched" -- a freshly approved
    character can pick a different mode immediately; the cooldown only
    starts counting from the first real switch."""
    crime_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    """Life-mode-only opt-out (`/character crime`), real-day-cooldown gated
    the same way as `rp_mode_changed_at`. Always `True` for Simulation
    (which can never disable it) and irrelevant for Story (already
    unreachable by crime regardless of this flag) -- `panem_shared.
    stealing`/`poaching` check both the actor's and, where a `Character`
    victim is involved, the victim's flag."""
    crime_toggle_changed_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    job_title: Mapped[str | None] = mapped_column(String(80), nullable=True)
    """Free-typed by the player at character creation (Spec rework: no more
    picking from a `jobs.yaml` catalog) -- staff sign off on it (or edit it)
    as part of approval, same as the rest of the application, and can change
    it any time after via `/staff give job`. Purely descriptive; wages and
    market production no longer key off it at all (see `shift_phase` and
    `panem_shared.shifts`)."""
    shift_phase: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`DayPhase` the player chose to work at creation (staff-editable the
    same way `job_title` is) -- replaces a catalog `Job.shift_phase`."""
    shifts_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """Total shifts ever completed (`/work`, win or lose) -- drives the
    Apprentice->Expert wage-multiplier ladder in `panem_shared.job_levels`,
    which replaced the old per-job ladder (`Job.ladder_next`)."""
    job_is_illicit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    """Self-declared by the player alongside `job_title`/`shift_phase` at
    character creation (staff-editable via `/staff give job`, same as
    those two) -- whether their free-typed job counts as illicit work for
    the contraband system (`panem_bot.cogs.jobs`'s illicit-production
    branch, heat accumulation, arrest-evasion). Unlike `job_title` there's
    no catalog to validate this against, so it's just what the player
    says it is."""
    job_started_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    consecutive_missed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consecutive_wins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    consecutive_losses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """Separate from `consecutive_missed` (attendance) -- these track the
    `/work` minigame's own win/lose streak, which
    `panem_shared.shifts.resolve_shift_game` reads to decide a reputation
    streak bonus/penalty. A `neutral` resolution (skipping the minigame)
    leaves both alone rather than resetting them, since it's neither a win
    nor a loss."""
    last_active_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Last tick this character did something active (`/work`, a proxied
    message) -- drives the district economy's active-player demand model
    (`panem_sim.systems.economy`), a proxy for "interacted in the past real
    week" since ticks run on a fixed real-time cadence."""

    reputation: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    money: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    archetype_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    """-100 (Evil) .. 100 (Good), moved by `panem_shared.reactions.apply_
    reaction_choice` every time a `ReactionEvent` pop-up is answered --
    see that module for the asymmetric-neutral-pull math. `panem_shared.
    reactions.archetype_label` reads it back as "Good"/"Neutral"/"Evil"
    for NPC dialogue/opinion hooks."""

    location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    x: Mapped[float | None] = mapped_column(Float, nullable=True)
    y: Mapped[float | None] = mapped_column(Float, nullable=True)

    block_parts: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, default=lambda: dict(block_models.DEFAULT_APPEARANCE)
    )
    """The 3D Capitol map's walkable avatar (`panem_api.map3d_routes`'s
    `/activity/dashboard/map3d/character/*` routes): `{"head": letter,
    "head_color": letter, "torso": ..., "arms": ..., "legs": ...}`, each
    letter `a`-`r` into the 18 vendored Blocky Characters meshes (shape)
    or the 18 vendored recolor textures (color) -- see `panem_shared.
    block_models`'s module docstring for why four independently-chosen
    parts work at all (they share one rig) and `static/map3d/character.js`
    for where a part actually gets cut from one outfit file and grafted
    onto another. Separate from `appearance_layers` above on purpose:
    that's the Picrew-style 2D portrait shown in Discord (an uploaded-art
    system with no 3D equivalent), this is the character's body on the
    live map, where there's no staff-uploaded-art option at all -- the
    only assets to render with are these vendored presets."""

    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    proxy_tag: Mapped[str | None] = mapped_column(String(12), nullable=True)
    theme_profile_id: Mapped[int | None] = mapped_column(
        ForeignKey("theme_profiles.id", ondelete="SET NULL"), nullable=True
    )
    """Overrides `User.active_theme_profile_id` while this character is the
    dashboard's currently selected one -- lets a donor give different
    characters different looks (`panem_shared.theme`). NULL falls back to
    the account's general profile."""
    appearance_layers: Mapped[dict[str, int] | None] = mapped_column(JSONB, nullable=True)
    """The dashboard's Picrew-style portrait: `{category_id (as a string,
    since JSON object keys always are): option_id}`, one selection per
    `LayerCategory` -- separate from `appearance` above, which stays the
    player's own free-text description. A category with no entry (or an
    option id that no longer exists, e.g. staff deleted it) just renders
    as nothing for that layer rather than erroring; see
    `panem_shared.layers`. Nullable rather than defaulted so existing rows
    read as "never customized" -- there is no fixed default selection to
    backfill, unlike the old fixed-palette trait system this replaced."""

    loyalty: Mapped[float] = mapped_column(Float, nullable=False, default=50.0)
    fear: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    health: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    hunger: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fatigue: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    """100 = fully rested. Drained by working a shift
    (`panem_shared.shifts.apply_shift_outcome`) and by proxied RP
    (`panem_bot.cogs.proxy`); restored automatically at the midnight
    sim-day rollover (`panem_sim.systems.needs`, via `panem_shared.
    housing.apply_nightly_fatigue_restoration`) by an amount that depends
    on housing status -- owning a home restores the most, a leased
    apartment next, a paid inn stay (`last_inn_stay_tick`) less, and no
    bed at all the least. A good with `fatigue_value > 0` (coffee, tea --
    `/use`, `panem_shared.sustenance`) restores more on top of that.
    If it bottoms out at `FATIGUE_EXHAUSTION_THRESHOLD` or below at that
    same midnight check, the character passes out
    (`passed_out_until_tick`, `panem_shared.exhaustion`) rather than
    taking a health hit."""
    hospitalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    thirst: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    """Simulation-mode only (see `panem_sim.systems.needs`); same 0=fine/
    100=parched direction as `hunger`. Relieved by `/drink`, docked nightly
    if `last_drank_tick` isn't today's sim-day; erodes `health` past
    `HEALTH_DECAY_THIRST_THRESHOLD`, same additive shape as the existing
    hunger/fatigue health penalties. Sits inert (never read/written) while
    the character isn't in Simulation mode -- switching back into it simply
    resumes decay from wherever it was left, no reset."""
    sanity: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    """Simulation-mode only; same 100=best/0=worst direction as `fatigue`.
    Relieved by `/entertain`, docked nightly if `last_entertained_tick`
    isn't today's sim-day; erodes `health` past
    `HEALTH_DECAY_SANITY_THRESHOLD`."""
    last_ate_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_drank_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_entertained_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Once-per-sim-day stamps for `/eat`/`/drink`/`/entertain`, same
    `tick // simtime.TICKS_PER_DAY` cooldown idiom as `last_steal_tick`'s
    `TICKS_PER_PHASE` division. `last_ate_tick` doesn't gate anything in
    `panem_sim.systems.needs` (hunger's own nightly resolution stays
    money-gated, unchanged) -- it only rate-limits `/eat` itself, added for
    symmetry with `/drink`/`/entertain` so a player has an explicit action
    for all three meters the feature asks for."""
    last_inn_stay_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The tick of this character's last paid `/housing inn-stay`. Same
    `tick // constants.TICKS_PER_DAY` day-match idiom as `last_entertained_
    tick` -- the nightly midnight fatigue restoration (`panem_shared.
    housing.nightly_fatigue_restore_amount`) reads this to tell "paid for
    an inn today" apart from owning a home, renting an apartment, or
    having no bed at all."""

    passed_out_until_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Mirrors `jailed_until_tick` exactly -- an absolute tick deadline,
    set by `panem_shared.exhaustion.apply_passed_out` once nightly fatigue
    bottoms out (`Character.fatigue <= constants.FATIGUE_EXHAUSTION_
    THRESHOLD` at the midnight needs check, `panem_sim.systems.needs`)
    instead of the flat health penalty that used to apply there. While
    this is in the future, `panem_shared.exhaustion.check_not_passed_out`
    blocks work, crime, market trades, and travel the same way `jail.
    check_not_jailed` does, and `panem_bot.services.proxy.check_can_proxy`
    refuses proxied RP outright (no jail-style location carve-out). The
    duration is staff-configurable (`ExhaustionSettings`, `/staff
    exhaustion set-duration`) rather than a redeploy-only constant."""

    jailed_until_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    jail_sentence_ticks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The *original* length of the current jailing, set once by
    `panem_bot.services.jail.commit_to_jail` and left alone while
    `jailed_until_tick` counts down -- lock-picking difficulty
    (`/lockpick`) reads this instead, so a longer sentence stays harder to
    pick for its whole duration rather than getting easier near release."""
    jail_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """Total times ever jailed -- scales both the next sentence length and
    its bail cost (`panem_bot.services.jail`), so repeat offenders serve
    longer and pay more."""
    jail_lockpick_tries_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """`/lockpick` attempts spent on the *current* jailing -- reset to 0
    whenever `panem_shared.jail.commit_to_jail` starts a fresh sentence;
    capped at `LOCKPICK_MAX_TRIES` (3) before bail/waiting it out are the
    only options left."""
    illicit_heat: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    """Per-character peacekeeper suspicion (0-100ish), separate from a
    district's own `DistrictState.peacekeeper_pressure` -- built up by
    working an illicit job (`Character.job_is_illicit`), decayed back
    toward 0 daily the same way district pressure decays toward its own
    baseline (`panem_sim.systems.crisis`). Crossing `ILLICIT_HEAT_ARREST_
    THRESHOLD` triggers an immediate arrest-evasion roll."""
    last_steal_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The tick of this character's last `/steal` attempt (success or
    not) -- gates the once-per-day-phase cooldown by comparing `tick //
    simtime.TICKS_PER_PHASE` to this same division of `last_steal_tick`."""
    last_poach_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The tick of this character's last `/poach` attempt (caught or
    not) -- same once-per-day-phase cooldown shape as `last_steal_tick`,
    gated in `panem_shared.poaching.check_can_poach`."""
    in_games: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    housing_property_id: Mapped[int | None] = mapped_column(
        ForeignKey("properties.id", use_alter=True, name="fk_characters_housing_property_id"),
        nullable=True,
    )
    """The character's home -- an owned `HOUSE`, or the `Property` behind
    their current `ApartmentLease`. `None` means no fixed home: sleeping
    (`/sleep`) falls back to the ground's reduced fatigue restoration and
    an inn stay is a one-off nightly transaction, not a lasting home.

    `use_alter=True` (+ an explicit `name=`, matching the migration's own
    `op.create_foreign_key` name): `Property.owner_id` points back at
    `characters.id`, so without it `Base.metadata.create_all`/`drop_all`
    (every test's DB fixture) can't topologically sort the two tables --
    this marks the constraint as addable/droppable via a separate `ALTER
    TABLE`, breaking the cycle for DDL ordering purposes only. Postgres
    needs a constraint name to `DROP CONSTRAINT` it, hence the name."""
    positions: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    """`Position` enum values (Victor/Gamemaker/Governor), staff-granted via
    `/staff give position` -- not content-authored or applied for like a
    `Job`. Was a single `is_victor` bool; a list since a character can hold
    more than one."""

    approval_notified_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """Stamped once the staff approval-request embed has been posted for
    this (still-`PENDING`) character -- `None` means it hasn't yet.
    `/character create` posts it inline and stamps this immediately, the
    same instant it creates the row, so this is always already set for a
    Discord-created character by the time anything else could see it. It
    only matters for a character created via the web dashboard
    (`panem_api.dashboard_routes`), which has no bot token and so can't
    post to Discord itself -- `panem_bot`'s `_announce_pending_characters`
    background task polls for `status == PENDING AND approval_notified_at
    IS NULL` and posts the same embed those get, then stamps this."""

    pending_rp_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """Set by `rp_modes.stage_mode_switch` when a mode switch needs staff
    sign-off before it takes effect -- specifically, switching into
    Life/Simulation for the first time (`job_title is None`, i.e. this
    character has never had job info on file) reopens the same job-title/
    shift-phase/illicit prompts character creation uses and requires
    re-approval, same as a fresh application. `None` means no switch is
    awaiting approval. `rp_mode`/`job_title`/`shift_phase`/`job_is_illicit`
    are left completely untouched while this is set -- the character keeps
    playing in their current mode, with whatever job info they already had
    (which is exactly what lets a character who *was* Life/Simulation in
    the past, and so already has `job_title` set, switch back and forth
    with Story instantly, no re-approval, per `rp_modes.mode_switch_needs_
    job_info`). `rp_modes.apply_staged_mode_switch` copies the staged
    fields below over the real ones (and clears all of them) on staff
    approval; `discard_staged_mode_switch` just clears them on decline.
    Unlike rejecting a fresh application, declining a staged switch must
    never delete the character -- it already exists and is playing -- so
    this can't reuse `CharacterStatus.PENDING`/`ApprovalView`'s reject-
    deletes-the-row shape at all."""
    pending_job_title: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pending_shift_phase: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pending_job_is_illicit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pending_mode_switch_notified_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pending_profile_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """Set by `panem_shared.profile_edits.stage_profile_edit` when `/profile
    edit` submits a change to any of name/age/gender/appearance/backstory/
    job_title/avatar_url for staff sign-off -- same "staged, never touching
    the real columns until approved" shape as `pending_rp_mode` above, just
    for the submission-content fields instead of RP mode. `None` means no
    edit is awaiting approval; checked (not any of the other `pending_
    profile_*` columns) as the one sentinel for "is an edit pending",
    exactly how `pending_rp_mode` is the sentinel for its own group --
    `name` is always required/non-empty for a real edit, submitted or not.
    `profile_edits.apply_staged_profile_edit` copies every staged field
    below over the real ones (and clears all of them, including this one)
    on approval; `discard_staged_profile_edit` just clears them on decline.
    Posted synchronously at submission time (the approval channel is
    always reachable from the same interaction that staged this, unlike a
    dashboard-created application with no bot token of its own) -- there's
    no announce-reliability poll/notified-at column pairing this the way
    `approval_notified_at`/`pending_mode_switch_notified_at` have one."""
    pending_profile_age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pending_profile_gender: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pending_profile_appearance: Mapped[str | None] = mapped_column(String(400), nullable=True)
    pending_profile_backstory: Mapped[str | None] = mapped_column(String(1500), nullable=True)
    pending_profile_job_title: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pending_profile_avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    pending_profile_edit_notified_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """Same idempotency purpose as `pending_mode_switch_notified_at` --
    `/profile edit` in Discord posts its own staff embed synchronously
    and stamps this immediately (it already has a live interaction to
    post from), so this only matters for an edit the Activity's dashboard
    staged (`panem_api.dashboard_routes`, no bot token of its own):
    `CharacterCog._announce_pending_profile_edits`'s poll, or the instant
    listener on `CHARACTER_PROFILE_EDIT_PENDING_CHANNEL`, picks it up from
    here."""
    """Same idempotency purpose as `approval_notified_at` above, kept as its
    own column rather than shared: a mode-switch request and a fresh
    application are always mutually exclusive (switching modes requires
    already being `APPROVED`), but the two "has this been posted to staff
    yet" facts are conceptually different and gate different background
    tasks (`_announce_pending_characters` vs. `_announce_pending_mode_
    switches`)."""

    pending_profile_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_profile_age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pending_profile_gender: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pending_profile_appearance: Mapped[str | None] = mapped_column(String(400), nullable=True)
    pending_profile_backstory: Mapped[str | None] = mapped_column(String(1500), nullable=True)
    pending_profile_job_title: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pending_profile_avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    pending_profile_edit_notified_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    """A staged profile-edit request awaiting staff sign-off, same
    stage-then-apply-on-approval shape as `pending_rp_mode` above --
    migrations `65374869ff88`/`237fad67e7cd` added these columns, already
    applied in production, but the application code that stages/applies/
    discards them (whatever plays the role `rp_modes.stage_mode_switch` /
    `apply_staged_mode_switch` / `discard_staged_mode_switch` play for a
    mode switch, likely a `/character edit` command gated by approval)
    was never committed to this repo and still needs to be recovered from
    wherever it was written and added here."""

    in_transit_until_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    transit_destination_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    away_since_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Set when a character first leaves `district_id` (home); cleared on
    return. `panem_sim.systems.jobs` excuses missed shifts for
    `AWAY_GRACE_DAYS` from this tick before they count against
    `consecutive_missed` again (FR-LOC-9)."""

    user: Mapped[User] = relationship(back_populates="characters")

    __table_args__ = (
        UniqueConstraint("user_id", "proxy_tag", name="uq_character_user_proxy_tag"),
        # Case-insensitive, since every by-name lookup in the bot (proxying,
        # `/character edit`, `/staff kill`, ...) assumes at most one match.
        # Rejected applications never became real characters, so excluded --
        # their names are free to reuse.
        Index(
            "uq_characters_name_ci",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("status <> 'rejected'"),
        ),
    )


class Npc(TimestampMixin, Base):
    __tablename__ = "npcs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    age: Mapped[int] = mapped_column(Integer, nullable=False)
    gender: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`Gender` -- every NPC `panem_sim.world.seed_npcs` creates gets one
    assigned (from `NpcContent.gender` if authored, otherwise randomly);
    nullable only so a pre-existing row or a manually-inserted one doesn't
    need a backfill. `None` falls back to "they/their" the same as an
    unset `Character.gender` does."""
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    traits: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    speech_style: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    faction_leanings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    x: Mapped[float | None] = mapped_column(Float, nullable=True)
    y: Mapped[float | None] = mapped_column(Float, nullable=True)
    home_location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    money: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    float_target: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    """`npcs.float` in the spec; renamed to avoid the Python builtin (FR-ECO-9)."""
    shop_goods: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False, default=list)

    hunger: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    health: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    fear: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    loyalty: Mapped[float] = mapped_column(Float, nullable=False, default=50.0)
    morale: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)

    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    importance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    provider_override: Mapped[str | None] = mapped_column(String(16), nullable=True)
    engagement_id: Mapped[int | None] = mapped_column(ForeignKey("scenes.id"), nullable=True)
    """The `ENGAGEMENT`-kind `Scene` this NPC has been pulled into, if any --
    set when they join (`panem_bot.services.engagements`), cleared when the
    engagement ends. `panem_sim.systems.schedule` skips an NPC entirely
    while this is set, which is what keeps them at the engagement's
    location instead of wandering off on their normal weighted schedule."""

    backstory_override: Mapped[str | None] = mapped_column(String(1500), nullable=True)
    appearance_override: Mapped[str | None] = mapped_column(String(400), nullable=True)
    """`NpcContent.backstory`/`.appearance` (`data/npcs/*.yaml`) are
    display-only flavor text with no DB column of their own -- fine for an
    authored resident, but staff have no way to retroactively correct or
    flesh one out, and a staff-created NPC (`/staff npc add`, not backed by
    any authored content at all) needs somewhere to hold it in the first
    place. `panem_bot.cogs.staff`'s NPC-editing commands set these; every
    read site (`/resident profile`, dialogue's `npc_background`) prefers
    the override when set and falls back to the authored content
    otherwise, mirroring `provider_override`'s own override-a-default
    shape."""


class NpcSchedule(Base):
    __tablename__ = "npc_schedule"

    npc_id: Mapped[str] = mapped_column(ForeignKey("npcs.id"), primary_key=True)
    phase: Mapped[str] = mapped_column(String(16), primary_key=True)
    location_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False)


class RelationshipRow(TimestampMixin, Base):
    """`relationships` (named to avoid clashing with `sqlalchemy.orm.relationship`)."""

    __tablename__ = "relationships"

    subject_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    object_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    object_id: Mapped[str] = mapped_column(String(64), primary_key=True)

    affinity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    trust: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    last_interaction_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    interaction_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """Total interactions ever, not just recent ones -- gates the extreme
    stances (`STANCE_MIN_INTERACTIONS_EXTREME`): a handful of run-ins
    can dislike someone, but hating/loving them takes a real history."""

    stance: Mapped[str] = mapped_column(String(16), nullable=False, default=Stance.NEUTRAL.value)
    stance_updated_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)

    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    """A compacted, running recap of every engagement `subject` and `object`
    have had together -- `dialogue.summarize_engagement` folds each closed
    engagement's transcript into an updated version of this on top of
    whatever it already said, so it stays roughly `RELATIONSHIP_SUMMARY_
    MAX_WORDS` long rather than growing without bound. Read back into the
    `[SPEAKER] ... known` field of the next dialogue request between this
    same pair, so the NPC keeps a real memory of them across days, bot
    restarts, and any number of separate conversations -- not just the
    fact-bullet `Memory` rows the sim itself forms from notable events."""


class Memory(Base):
    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    importance: Mapped[int] = mapped_column(Integer, nullable=False)
    subject_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False, default=list)
    expires_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Inventory(Base):
    __tablename__ = "inventories"

    owner_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    good_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MarketPrice(Base):
    __tablename__ = "market_prices"

    district_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    good_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    supply: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    demand: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)


class MarketOrder(Base):
    __tablename__ = "market_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    good_id: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)


class DistrictState(Base):
    __tablename__ = "district_state"

    district_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tick: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    quota_progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    quota_target: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    morale: Mapped[float] = mapped_column(Float, nullable=False, default=60.0)
    unrest: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    peacekeeper_pressure: Mapped[float] = mapped_column(Float, nullable=False, default=0.3)
    crackdown_until_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """A moderator-triggered peacekeeper crackdown (`/staff district
    crackdown`) -- while set and in the future, every illicit-activity
    probability roll in the district (market/black-market detection,
    illicit-work arrest evasion, stealing, lock-picking) is scaled harder,
    and `dialogue.py` surfaces it as NPC nervousness. Not a new decay
    mechanism of its own: `/staff district crackdown` also spikes
    `peacekeeper_pressure` directly, which `crisis.py` already relaxes
    back toward baseline once the crackdown window passes."""
    crisis_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    crisis_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    capitol_favor: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    victor_bonus_until: Mapped[int | None] = mapped_column(Integer, nullable=True)
    treasury: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class WorldClock(Base):
    """Single-row global tick counter (Plan §4, FR-TCK). Not in the
    original Plan §2 schema list -- `district_state.tick`/`world_events.tick`
    both assume a shared tick numbering scheme, but nothing actually
    persisted *the* current tick until now; this is that source of truth,
    read and incremented once per tick by `panem_sim.systems.time`."""

    __tablename__ = "world_clock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    tick: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: dt.datetime.now(dt.UTC)
    )
    """Wall-clock time this row's `tick` was committed; lets a display
    (e.g. `/time`) compute real seconds remaining until the next tick from
    `tick_interval_seconds`, without the bot needing to talk to the sim
    process directly."""


class EngagementSettings(Base):
    """Single-row staff-tunable settings for NPC engagements, mirroring
    `WorldClock`'s singleton shape. A code constant would need a redeploy
    to change; `/staff engagement set-timeout` edits this row directly, and
    `EngagementCog`'s idle-close background task reads it fresh every
    pass, so a change takes effect on the very next check."""

    __tablename__ = "engagement_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    idle_timeout_minutes: Mapped[int] = mapped_column(Integer, nullable=False)


class ExhaustionSettings(Base):
    """Single-row staff-tunable settings for passing out from exhaustion,
    mirroring `EngagementSettings`'s singleton shape exactly. `/staff
    exhaustion set-duration` edits this row directly, and `panem_sim.
    systems.needs`'s nightly needs check (loaded once per tick into
    `WorldState.exhaustion_settings`) reads it fresh every tick, so a
    change takes effect on the very next character that passes out."""

    __tablename__ = "exhaustion_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    passed_out_ticks: Mapped[int] = mapped_column(Integer, nullable=False)


class DialogueSettings(Base):
    """Single-row staff kill switch for NPC dialogue entirely (`/staff
    dialogue disable`/`enable`), mirroring `EngagementSettings`'/
    `WorldClock`'s singleton shape. When `enabled` is false,
    `panem_bot.services.dialogue.generate_reply`/`generate_npc_to_npc_
    reply` return `None` -- not even a canned template line -- so `/talk`
    and ambient NPC chatter produce no reply at all, overriding both
    `Settings.dialogue_provider` and any individual `Npc.provider_
    override`, without an env edit or restart of any process. Engagement
    summaries (`summarize_engagement`) aren't a "reply" -- they still
    just skip the LLM and leave the existing summary unchanged, same as
    the ordinary `dialogue_provider="template"` path."""

    __tablename__ = "dialogue_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class PanemHistoryEntry(TimestampMixin, Base):
    """One staff-authored fact of Panem-wide history/canon, tagged with
    comma-separated keywords a staff member typed in (`/staff lore
    history-add`) -- mirrors `Memory.tags`' `ARRAY(String)` shape, not a
    single delimited string, so matching (`panem_shared.lore.
    match_history_entries`) is a plain membership check per keyword.
    Multi-row, growing over time via add/remove, the same shape
    `WorldEvent` already uses for a table of discrete global facts --
    unlike that table this one is staff-written, not sim-written (closer
    in spirit to `StaffAction`'s staff-authored-content role).

    Read fresh on every dialogue request (`panem_bot.services.dialogue.
    build_request_context`/`build_npc_to_npc_context`), keyword-filtered
    against the line being replied to, so every NPC can draw on the same
    shared canon without needing a Lemonade collection rebuild -- unlike
    `lemonade/system_prompt.md`'s own hand-written `## Panem` section,
    which *is* baked into the registered collection and only changes on
    a redeploy."""

    __tablename__ = "panem_history_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    keywords: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False, default=list)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_staff_discord_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class WorldLoreSettings(Base):
    """Single-row staff-tunable "Alternate Universe" notes, mirroring
    `EngagementSettings`'/`WorldClock`'s singleton shape -- free-form prose
    every NPC in the nation should know and keep in mind (how this
    version of Panem's canon diverges from anyone's expectations, ongoing
    world-shaping facts, etc.), unlike `PanemHistoryEntry`'s keyword-gated
    rows this is always included in a dialogue request rather than
    matched against what's being said, since "anyone in the nation" means
    unconditional background, not a fact recalled on cue."""

    __tablename__ = "world_lore_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    alternate_universe_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Shift(Base):
    __tablename__ = "shifts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    job_id: Mapped[str] = mapped_column(String(80), nullable=False)
    """`Character.job_title` is free-typed up to `JOB_TITLE_MAX_LEN` (80) --
    this must be at least as wide, since `panem_sim.systems.jobs` copies
    it straight into every shift it opens."""
    tick_opened: Mapped[int] = mapped_column(Integer, nullable=False)
    tick_due: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    output: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    started_at_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Set when `/work` launches this shift's minigame (Plan §5's "paid if
    you started before the shift ended" rule) -- `panem_sim.systems.jobs`
    won't mark a shift missed while this is set and it's still within
    `WORK_GAME_GRACE_TICKS` of `tick_due`, giving the player time to
    actually finish the game after the shift's nominal deadline."""
    last_worked_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """The tick of this shift's most recent resolved `/work` action.
    `panem_shared.shifts.apply_shift_outcome` no longer closes a shift the
    instant it's worked -- a shift stays open (`result IS NULL`) for its
    whole `tick_opened`..`tick_due` window so a player can work it again on
    a later tick, capped at one resolution per tick by comparing the
    current tick against this column. It also marks whether the shift has
    ever been worked at all (`None` = never), which is what
    `apply_shift_outcome` checks to only credit `shifts_completed` once per
    shift no matter how many ticks it was worked, and what
    `panem_sim.systems.jobs._resolve_missed_shifts` checks to close a
    worked shift as COMPLETED rather than MISSED once `tick_due` passes."""


class JobHistory(Base):
    __tablename__ = "jobs_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    job_id: Mapped[str] = mapped_column(String(80), nullable=False)
    started_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    ended_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)


class Property(Base):
    """A purchasable/rentable house, apartment unit, or inn (housing
    system). `district_id` is a plain content-referencing column (no FK,
    same convention as `Character.district_id` -- districts live in
    content YAML, not a DB table).

    `tier` is a `JobLevel.value` gating who may *buy* the property --
    meaningful for a house (a character's job level must be at or above
    it, per `panem_bot.services.housing`), a fixed placeholder for an
    apartment or inn, neither of which is tier-gated.

    `complex_id` groups every `APARTMENT`-kind unit in the same building;
    owning every unit sharing one `complex_id` is what makes a character
    that building's landlord (computed on the fly from ownership, not a
    stored flag -- nothing here directly represents "is a landlord").

    `asking_price` is `None` until a seller (or staff) overrides
    `suggested_price` -- `panem_bot.services.housing.quoted_price` reads
    whichever is set. It doubles as more than a sale price depending on
    `kind`: an apartment unit's listed rent when vacant, or an inn's
    price per night -- documented here rather than adding a column per
    kind for what's ultimately one "current listed price" concept.

    `mortgage_principal`/`mortgage_payment`/`mortgage_next_due_tick`/
    `mortgage_missed_payments` track a financed purchase's remaining
    installments. For an inn, the same four fields double as its daily
    maintenance-due tracking (`mortgage_payment` = the daily maintenance
    cost, `mortgage_principal` unused) -- one collection/foreclosure loop
    in `panem_sim.systems.housing` handles both rather than two parallel
    mechanisms for "can't afford the payment".

    `location_id` (contraband system) is only ever set for a `HOUSE` --
    `panem_sim.world.seed_properties` assigns one of the district's
    `residential` (or, failing that, `public`) locations at seeding time.
    `/burgle`'s "nobody's home" check reads whether the owner's own
    `Character.location_id` currently matches it; `None` (every property
    seeded before this column existed, and every non-house kind) just
    skips that check rather than refusing every burglary."""

    __tablename__ = "properties"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    complex_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    owner_kind: Mapped[str] = mapped_column(String(16), nullable=False, default=OwnerKind.NPC.value)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("characters.id"), nullable=True)

    for_sale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    suggested_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    asking_price: Mapped[float | None] = mapped_column(Float, nullable=True)

    mortgage_principal: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mortgage_payment: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    mortgage_next_due_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mortgage_missed_payments: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at_tick: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    damage_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """0-100, accumulated by `panem_bot.cogs.weather`'s poll when an
    unlucky roll lands during an `ACTIVE` `WeatherEvent` in this property's
    district (`panem_shared.weather`) -- repaired via `/housing repair`
    at `constants.WEATHER_REPAIR_COST_PER_POINT` money/point. Purely
    cosmetic today (no gameplay penalty reads it yet beyond the repair
    bill itself) -- a natural follow-up once a dashboard interior view
    wants to render visible damage."""
    weather_prep: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False, default=dict)
    """`{WeatherKind.value: level}`, each 0-`constants.WEATHER_PREP_MAX_
    LEVEL` -- raised via `/housing prepare`, spending `lumber` + money
    (`panem_shared.weather.prepare_property`). A kind with no entry reads
    as level 0 (unprepared). Keyed by kind rather than one flat "how
    prepared is this house" number because Spec is explicit that what you
    prepare *with* depends on which weather is coming."""


class ApartmentLease(Base):
    """The one active tenancy on an `APARTMENT`-kind `Property` -- vacating
    (voluntary move-out or an eviction past `RENT_MISSES_TO_EVICT`)
    deletes this row rather than keeping lease history, so a unique
    `property_id` is enough to guarantee one active lease per unit."""

    __tablename__ = "apartment_leases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    property_id: Mapped[int] = mapped_column(
        ForeignKey("properties.id"), nullable=False, index=True
    )
    tenant_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    rent_price: Mapped[float] = mapped_column(Float, nullable=False)
    started_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    next_rent_due_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    missed_payments: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (UniqueConstraint("property_id", name="uq_apartment_lease_one_per_unit"),)


class PropertyAuction(Base):
    """A `Property` listed for bidding -- either voluntary (`seller_kind`
    is a real `OwnerKind`) or the automatic foreclosure fallback
    (`seller_kind="bank"`, no `seller_id`) `panem_sim.systems.housing`
    creates when a mortgage/rent/maintenance payment is missed too many
    times."""

    __tablename__ = "property_auctions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    property_id: Mapped[int] = mapped_column(
        ForeignKey("properties.id"), nullable=False, index=True
    )
    seller_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    seller_id: Mapped[int | None] = mapped_column(ForeignKey("characters.id"), nullable=True)
    minimum_bid: Mapped[float] = mapped_column(Float, nullable=False)
    current_bid: Mapped[float | None] = mapped_column(Float, nullable=True)
    current_bidder_id: Mapped[int | None] = mapped_column(
        ForeignKey("characters.id"), nullable=True
    )
    ends_at_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")


class WorldEvent(TimestampMixin, Base):
    __tablename__ = "world_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tick: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    district_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    announced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)


class DiscordChannel(TimestampMixin, Base):
    __tablename__ = "discord_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    webhook_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    webhook_token: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        UniqueConstraint("district_id", "kind", name="uq_discord_channels_district_kind"),
    )


class Scene(TimestampMixin, Base):
    __tablename__ = "scenes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    location_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    thread_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    forum_channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default=SceneKind.PLAYER.value)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    created_by_character_id: Mapped[int | None] = mapped_column(
        ForeignKey("characters.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SceneStatus.OPEN.value, index=True
    )
    pins_location: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_message_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    participants: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class SceneMessage(Base):
    __tablename__ = "scene_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scene_id: Mapped[int] = mapped_column(ForeignKey("scenes.id"), nullable=False, index=True)
    thread_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    discord_message_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    author_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    author_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    author_name: Mapped[str] = mapped_column(String(64), nullable=False)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    edited_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DialogueLog(TimestampMixin, Base):
    __tablename__ = "dialogue_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)
    npc_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    character_id: Mapped[int | None] = mapped_column(ForeignKey("characters.id"), nullable=True)
    scene_id: Mapped[int | None] = mapped_column(ForeignKey("scenes.id"), nullable=True)
    provider: Mapped[str] = mapped_column(String(24), nullable=False)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    output: Mapped[str] = mapped_column(Text, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class StaffAction(TimestampMixin, Base):
    __tablename__ = "staff_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    staff_discord_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class Shipment(Base):
    """A contraband shipment sitting at a district's Rail Station
    (`LocationKind.STATION`), spawned by `panem_sim.systems.shipments` and
    a one-shot opportunity: `panem_shared.shipments.apply_shipment_outcome`
    deletes the row the moment anyone attempts it, win or lose, the same
    way `expires_tick` (peacekeepers clearing it untouched) does. Mirrors
    `PropertyAuction`'s "exists in a district for a window of ticks, then
    the sim itself removes it" shape -- there's no `status` column the
    way that table has one, since there's no "closed but still on the
    books" state here to distinguish; gone is gone."""

    __tablename__ = "shipments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    location_id: Mapped[str] = mapped_column(String(64), nullable=False)
    good_id: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    spawned_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_tick: Mapped[int] = mapped_column(Integer, nullable=False)


class CrimeLog(TimestampMixin, Base):
    """One resolved `/steal`, `/burgle`, `/poach`, or `/shipment` attempt --
    written by `panem_shared.stealing.apply_steal_outcome`/`apply_burgle_
    outcome`, `panem_shared.poaching.apply_poach_outcome`, and `panem_shared.
    shipments.apply_shipment_outcome` (the one funnel every attempt passes
    through either way: the RNG-fallback roll or the Activity minigame's
    own result), so every path logs identically and no cog/endpoint has to
    remember to call this separately.

    `target_name`/`good_name` are plain snapshot strings, not foreign
    keys -- the same choice `StaffAction.target` already made -- so a log
    entry stays readable even after the NPC/character/good it names is
    gone or renamed."""

    __tablename__ = "crime_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    """Not a real FK (same choice `StaffAction.staff_discord_id` already
    made) -- `apply_steal_outcome`/`apply_burgle_outcome`/`apply_poach_
    outcome` are exercised by plenty of unit tests against a lightweight,
    never-persisted `Character` fixture (a real Postgres FK would reject
    every one of those writes), and a log entry outliving a deleted
    character is a feature here, not a bug."""
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    """`"steal"` | `"burgle"` | `"poach"`."""
    tick: Mapped[int] = mapped_column(Integer, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    """A clean, unnoticed win -- for `/poach` this means the shot landed
    *and* no peacekeeper noticed; `caught` is tracked separately since a
    caught attempt is always `success=False` but not every failure was a
    catch (a steal/burgle can also just miss, or get spotted and escape)."""
    caught: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    target_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """Who it was taken from -- the victim's name for `/steal`, the
    house's owner for `/burgle` (`None` for an NPC/unclaimed house, which
    the existing `/burgle owner:<name>` flow can't target anyway), always
    `None` for `/poach` (no victim)."""
    good_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    """Set only for a successful `/poach` -- `/steal`/`/burgle` take
    money, not goods."""
    amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    """Money taken (steal/burgle) or units of `good_name` taken (poach);
    `0` on anything but a clean success."""


class LayerCategory(TimestampMixin, Base):
    """One "part" of the Picrew-style character portrait (e.g. "Base",
    "Hair", "Eyes") -- a stack position (`z_index`, lower renders behind
    higher) plus a name, both staff-set. Starts out with zero rows and zero
    `LayerOption`s in it; the whole picker (`GET /activity/dashboard/
    layers`) and its admin tooling (`build_layers_router`'s staff routes)
    are built to render sensibly on an empty catalog, not just a populated
    one, since content is added after the fact through the dashboard
    rather than seeded."""

    __tablename__ = "layer_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    z_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    options: Mapped[list[LayerOption]] = relationship(
        back_populates="category", order_by="LayerOption.id", cascade="all, delete-orphan"
    )


class LayerOption(TimestampMixin, Base):
    """One selectable image within a `LayerCategory` -- an uploaded PNG
    (`image_path`, relative to `static/`, e.g. `uploads/layers/<uuid>.png`)
    plus a staff-given display name. `Character.appearance_layers` stores
    the selected option id per category; nothing here enforces that every
    category has a selection, or that an option a character has selected
    still exists after staff deletes it -- both are just "render nothing
    for that layer," not an error."""

    __tablename__ = "layer_options"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("layer_categories.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    image_path: Mapped[str] = mapped_column(String(255), nullable=False)

    category: Mapped[LayerCategory] = relationship(back_populates="options")


class AfflictionType(TimestampMixin, Base):
    """A staff-authored injury/affliction the self-inflict command
    (`/character afflict`, Life mode) or the nightly sim-needs system
    (`panem_sim.systems.needs`, Simulation mode auto-apply) can put on a
    character (`CharacterAffliction`). Mirrors `LayerCategory`'s "staff
    manages a small catalog through the dashboard, players/the sim consume
    it" shape -- starts out empty, not seeded.

    `cure_stat`/`cure_threshold`: cured once that stat *rises above* the
    threshold (`None`/`None` alongside `is_permanent=True` means
    incurable). `auto_apply_stat`/`auto_apply_threshold`: for Simulation
    characters only, applied once that stat *falls beneath* the threshold
    (`None`/`None` means "manual-only, the sim never applies this on its
    own"). Both pairs reference one of `AfflictionStat`'s five values."""

    __tablename__ = "affliction_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(String(400), nullable=False, default="")
    is_permanent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cure_stat: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cure_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    auto_apply_stat: Mapped[str | None] = mapped_column(String(16), nullable=True)
    auto_apply_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)


class CharacterAffliction(TimestampMixin, Base):
    """One applied instance of an `AfflictionType` on a character.
    `character_id` is a plain (non-FK) column, same choice `CrimeLog.
    character_id` already made and for the same reason -- see that model's
    docstring. `cured_at IS NULL` means still active; `cause` is the
    player-entered explanation for a manual (Life-mode, `/character
    afflict`) application and `None` for an automatic (Simulation-mode)
    one."""

    __tablename__ = "character_afflictions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    affliction_type_id: Mapped[int] = mapped_column(
        ForeignKey("affliction_types.id"), nullable=False, index=True
    )
    cause: Mapped[str | None] = mapped_column(String(400), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    applied_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    cured_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    affliction_type: Mapped[AfflictionType] = relationship()


class Trade(TimestampMixin, Base):
    """A two-party `/trade offer` (`panem_shared.trades`) -- one item-or-
    money offer per side, not a multi-item cart (see the feature's plan for
    why). `character_id` columns are plain (non-FK), same choice as
    `CrimeLog.character_id`. `give_*` is what `initiator_character_id`
    hands over on accept; `want_*` is what they receive from
    `recipient_character_id`. A `None` `give_good_id`/`want_good_id` with
    its `_qty` also `None` means that side offered money only (`give_money`/
    `want_money`, which default to 0 rather than being nullable so a
    money-only or item-only offer never needs a null-vs-zero distinction)."""

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    initiator_character_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    recipient_character_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    give_good_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    give_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    give_money: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    want_good_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    want_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    want_money: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TradeStatus.PENDING.value, index=True
    )
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DistrictLore(TimestampMixin, Base):
    """Staff-authored district context/history (the Activity's staff-only
    History tab) that NPC dialogue draws on -- see `panem_shared.
    district_lore` for the CRUD/validation layer and `dialogue.
    build_request_context`'s `district_lore` field for how it reaches the
    model. One row per district, created lazily on first edit (there's no
    seed data, same posture as `LayerCategory`/`AfflictionType`).

    Free-text fields are staff prose, not structured data -- `games_history`
    in particular is meant to be a natural-language summary of the
    district's tributes/Games performance over time rather than a
    game-by-game ledger, per the feature's own ask. Only a short, capped
    excerpt of any of this (`panem_shared.district_lore.prompt_summary`)
    ever reaches an NPC's prompt at once, by design -- this is reference
    material staff can richly maintain, not something every reply should
    lean on."""

    __tablename__ = "district_lore"

    district_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    classification: Mapped[str | None] = mapped_column(String(16), nullable=True)
    """`DistrictClassification.INNER`/`OUTLIER`, or `None` if unset."""
    adjectives: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    accent_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    urban_rural_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    academy_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    """A staff-chosen name for the district's career academy (Career
    districts train tributes through one; other districts can leave this
    blank)."""
    academy_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    games_history: Mapped[str] = mapped_column(Text, nullable=False, default="")
    regime_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    """Free-text notes on gamemakers/the current regime as this district
    experiences them. Identifying a *specific* character as a gamemaker,
    president, vice president, etc. is instead done with `Character.
    positions` (`Position.GAMEMAKER`/`PRESIDENT`/`VICE_PRESIDENT`) via
    `/staff give position` -- this field is scene-setting prose, not an
    identity registry."""
    opinions: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, default=dict)
    """Keyed by the *other* district's id as a string (e.g. `"4"`) --
    JSONB object keys are always strings, so this matches rather than
    fighting that."""
    misc_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    """The Discord id of whichever staff member last saved this row, for
    an audit trail -- same idea as `StaffAction.staff_discord_id`."""


class DistrictLorePerson(TimestampMixin, Base):
    """One victor or mentor entry for a district, part of the History tab's
    lore (`DistrictLore`). `character_id` links to an actual `Character`
    when one exists in the roster; `name` alone covers a historical
    victor/mentor staff want on record with no character behind them
    (retired, deceased, or simply never played)."""

    __tablename__ = "district_lore_people"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    """`"victor"` or `"mentor"`."""
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    character_id: Mapped[int | None] = mapped_column(ForeignKey("characters.id"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")

    character: Mapped[Character | None] = relationship()


class AmbientTrack(TimestampMixin, Base):
    """Staff-uploaded ambient music tracks for the Activity."""

    __tablename__ = "ambient_tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False, default="global", index=True)
    district_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    channel_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_staff_discord_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Pet(TimestampMixin, Base):
    """A pet a character bought from the Capitol Market's pet store
    (`panem_shared.content.schemas.PetSpecies`, `data/pets.yaml`) --
    purely a possession today (no feeding/needs loop, no 3D-map presence
    beyond the map3d routes optionally showing it beside its owner): the
    groundwork the feature asked for, not the full simulation `Character`'s
    own needs meters get. `species_id` is a plain content-referencing
    column (no FK), same convention as `Inventory.good_id` -- pets live in
    content YAML, not a DB table."""

    __tablename__ = "pets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    species_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    acquired_tick: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    owner: Mapped[Character] = relationship()


class PropertyInteriorItem(Base):
    """One placed piece of furniture inside a `Property`'s interior scene
    (`panem_shared.content.schemas.FurniturePiece`, `data/furniture.yaml`)
    -- the 3D map's "enter your house" view. A property with no rows here
    yet simply hasn't had its default layout generated/persisted --
    `panem_shared.housing3d.default_layout` builds one from `Property.kind`/
    `.tier` the first time `GET .../housing3d/{property_id}` is called for
    it, the same lazy-seed shape `panem_shared.layers`' "nothing uploaded
    yet" catalog uses rather than a purchase-time hook, so existing
    properties (seeded long before this feature existed) get a layout too
    without a backfill migration. `item_key` is a plain content-referencing
    column (no FK), same convention as `species_id` above."""

    __tablename__ = "property_interior_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    property_id: Mapped[int] = mapped_column(
        ForeignKey("properties.id"), nullable=False, index=True
    )
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    pos_x: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    pos_z: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    rotation_y: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    """Degrees around the vertical axis -- kept in degrees (not radians) so
    a stored value is human-readable in a DB browser; the frontend converts
    once on load/save."""

    property_: Mapped[Property] = relationship()


# ============================================================ Hobbies


class CharacterHobby(TimestampMixin, Base):
    """One of a character's up to `constants.MAX_HOBBIES_PER_CHARACTER`
    picked hobbies (`panem_shared.hobbies`). `sessions_played` only counts
    *successful* minigame attempts -- same "count of wins, not attempts"
    shape `Character.shifts_completed` uses for job mastery -- and drives
    the Apprentice->Expert ladder via `panem_shared.hobby_levels` (the
    same `JobLevel` enum the job system uses, reused rather than
    duplicated)."""

    __tablename__ = "character_hobbies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    hobby_id: Mapped[str] = mapped_column(String(32), nullable=False)
    sessions_played: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_played_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (UniqueConstraint("character_id", "hobby_id", name="uq_character_hobby_once"),)


class CollectibleInstance(TimestampMixin, Base):
    """One concrete found collectible (`data/collectibles.yaml`'s
    `Collectible.id` by `collectible_id`, a plain content-referencing
    column -- same convention as every other good/job/item id column in
    this schema). Still owned by `owner_character_id` until donated to
    the museum -- donating doesn't delete or reassign this row (Spec:
    "you cannot get it back", not "it's gone"), it just stamps
    `donated_at` and gets a `MuseumSlot` pointed at it; `panem_shared.
    museum.character_inventory` filters on `donated_at IS NULL` to show
    only what's still in a character's own hands."""

    __tablename__ = "collectible_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    collectible_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    """The `Hobby.id` (or `"event"` for a personal/global-event grant)
    that produced this instance -- display-only flavor ("caught while
    fishing")."""
    found_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    found_district_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    donated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MuseumSlot(TimestampMixin, Base):
    """A donated collectible's place in its owner's museum. `wing`/
    `position` are freely rewritable by `/museum organize` (one slot at a
    time) or `/museum preset` (`panem_shared.museum.apply_preset`, all of
    a character's slots at once) -- neither ever changes which
    `CollectibleInstance` a slot points at, only where it's displayed.
    One slot per instance, enforced the same way `ApartmentLease`
    enforces one lease per unit: a `UniqueConstraint`, not a 1:1
    relationship declared on the ORM side."""

    __tablename__ = "museum_slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    collectible_instance_id: Mapped[int] = mapped_column(
        ForeignKey("collectible_instances.id"), nullable=False
    )
    wing: Mapped[str] = mapped_column(String(32), nullable=False, default="General")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    donated_tick: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("collectible_instance_id", name="uq_museum_slot_one_per_instance"),
    )


# ===================================================== Personal events


class PersonalEventChain(TimestampMixin, Base):
    """A character-scoped event chain (Spec's "fishing up a toy ->
    who does this belong to? -> ..." example) -- `chain_kind` selects
    which handler in `panem_shared.personal_events` interprets `step`/
    `state`; today only `"lost_item"` exists, but the shape (a step
    counter plus a free-form JSON scratchpad) is deliberately generic so
    a second chain kind doesn't need its own table.

    Only one *active* chain per `(character_id, chain_kind)` is enforced
    in `panem_shared.personal_events.start_chain` (a query, not a DB
    constraint -- a completed/abandoned/expired chain for the same kind
    must stay queryable as history, so a partial-unique-on-status index
    would need the same "which statuses count" judgment call anyway)."""

    __tablename__ = "personal_event_chains"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    chain_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=EventChainStatus.ACTIVE.value
    )
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    started_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ======================================================= Global events


class GlobalEvent(TimestampMixin, Base):
    """A staff-triggered, hobby-themed competition anyone in its
    `district_id` (or world-wide, if `None`) can join while it's
    `ACTIVE` -- the Hypixel-Jacob's-Contest-style weekly beat, started
    manually via `/staff event create` today; Spec's eventual "happens on
    a regular basis automatically" is future work for `panem_bot.cogs.
    events`'s lifecycle loop, which already flips `SCHEDULED`->`ACTIVE`->
    `FINISHED` purely off the two tick columns and so needs no change to
    also pick its own `starts_tick` once that's wanted."""

    __tablename__ = "global_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hobby_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    district_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=GlobalEventStatus.SCHEDULED.value, index=True
    )
    starts_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    ends_tick: Mapped[int] = mapped_column(Integer, nullable=False)


class GlobalEventEntry(Base):
    """One character's standing in a `GlobalEvent` -- `score` accumulates
    across every hobby session they play while the event is `ACTIVE` and
    their current district matches it (or it's world-wide); a character
    already pursuing that hobby has "a natural upper hand" (Spec) simply
    because their existing `JobLevel` success-bonus applies to every one
    of those sessions same as always, no separate competition-specific
    skill check."""

    __tablename__ = "global_event_entries"

    event_id: Mapped[int] = mapped_column(ForeignKey("global_events.id"), primary_key=True)
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id"), primary_key=True)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rewarded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


# ============================================================ Weather


class WeatherForecast(Base):
    """One district's daily broadcast forecast -- always present (rain/
    snow/clear have no severity and nothing to prepare for), generated
    `constants.WEATHER_FORECAST_LEAD_DAYS` ahead by `panem_bot.cogs.
    weather`'s poll. `day_index` is `panem_shared.simtime.day_index(tick)`,
    an absolute day count, not day-within-month."""

    __tablename__ = "weather_forecasts"

    district_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    season: Mapped[str] = mapped_column(String(16), nullable=False)
    temp_high: Mapped[int] = mapped_column(Integer, nullable=False)
    temp_low: Mapped[int] = mapped_column(Integer, nullable=False)
    condition: Mapped[str] = mapped_column(String(16), nullable=False, default="clear")
    """`"clear"` | `"rain"` | `"snow"` -- the no-severity half of
    `WeatherKind`; an inclement day also gets a `WeatherEvent` row, this
    column stays whatever `WeatherKind.CLEAR`/`RAIN`/`SNOW` fits the
    season regardless."""
    announced_tick: Mapped[int] = mapped_column(Integer, nullable=False)


class WeatherEvent(TimestampMixin, Base):
    """A predicted-or-happening severity-rated (category 1-6) inclement
    event for one district/day -- `panem_bot.cogs.weather`'s poll enforces
    "no more than one per district per day" and "other than rain/snow,
    once an in-game week max" by querying this table's own history
    (`WEATHER_EVENT_MIN_GAP_DAYS`) rather than a DB constraint, since the
    gap rule only applies between *inclement* rows, never against
    `WeatherForecast`'s every-day rain/snow/clear row."""

    __tablename__ = "weather_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    day_index: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[int] = mapped_column(Integer, nullable=False)
    predicted_start_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    predicted_duration_ticks: Mapped[int] = mapped_column(Integer, nullable=False)
    actual_start_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_end_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=WeatherEventStatus.FORECAST.value, index=True
    )
    announced_tick: Mapped[int] = mapped_column(Integer, nullable=False)


# ===================================================== Reaction events


class ReactionEventLog(TimestampMixin, Base):
    """One resolved (or timed-out) `ReactionEvent` pop-up -- `scenario_id`
    keys into `panem_shared.reactions.SCENARIOS` (code-authored flavor
    text, not a DB/content-YAML catalog, since each one is just three
    short strings plus a prompt). `choice` is `None` when the character
    never answered within `constants.REACTION_EVENT_CHOICE_SECONDS`, which
    `panem_shared.reactions.apply_reaction_choice` treats as "no archetype
    effect" rather than an implicit neutral pick."""

    __tablename__ = "reaction_event_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    scenario_id: Mapped[str] = mapped_column(String(64), nullable=False)
    choice: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)
    archetype_score_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


# ============================================================== Rumors


class Rumor(TimestampMixin, Base):
    """A piece of overheard/found gossip -- may or may not be true.
    `reliability_pct` starts wherever `panem_shared.rumors.spawn_rumor`
    rolls it (`constants.RUMOR_BASE_RELIABILITY_RANGE`) and only ever
    moves via logged `RumorInvestigation` rows; nothing else in the
    system reads or writes it. `related_kind`/`related_id` optionally
    tie a rumor to the real thing it's about (a `WeatherEvent`, a
    `GlobalEvent`, ...) so a correct rumor can plausibly have warned
    someone ahead of the real announcement (Spec's "advance notice to
    prepare"/"practice ahead of a competition") -- `None`/`None` for a
    rumor that's pure flavor with nothing concrete behind it, which is
    allowed to be itself fabricated start to finish."""

    __tablename__ = "rumors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    district_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    text: Mapped[str] = mapped_column(String(300), nullable=False)
    reliability_pct: Mapped[int] = mapped_column(Integer, nullable=False)
    related_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    related_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    origin: Mapped[str] = mapped_column(String(64), nullable=False, default="overheard")
    """Display-only flavor for where it surfaced -- "overheard", "a
    scrap of paper on the ground", an NPC's name, ..."""
    spawned_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_tick: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    """`panem_bot.cogs.rumors`'s spawn loop sweeps (deletes) a rumor past
    this tick -- `panem_shared.rumors.spawn_rumor` defaults it to 1
    simulation month out, same as every other default-expiry window this
    codebase uses a plain tick column for (`PersonalEventChain.expires_
    tick`, ...). `None` means it never expires on its own (not currently
    used by anything, but left open rather than a backfilled sentinel)."""


class RumorInvestigation(TimestampMixin, Base):
    """One logged `/rumor investigate` attempt -- `reliability_delta` is
    the signed shift it actually applied to `Rumor.reliability_pct`
    (already clamped to 0-100), kept here so a rumor's investigation
    history can be displayed (`/rumor investigate` shows "3 people have
    looked into this") without re-deriving it from the rumor's own
    before/after state."""

    __tablename__ = "rumor_investigations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rumor_id: Mapped[int] = mapped_column(ForeignKey("rumors.id"), nullable=False, index=True)
    character_id: Mapped[int] = mapped_column(
        ForeignKey("characters.id"), nullable=False, index=True
    )
    finding: Mapped[str] = mapped_column(String(300), nullable=False)
    reliability_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    tick: Mapped[int] = mapped_column(Integer, nullable=False)


# ============================================================ Feature flags


class FeatureFlag(TimestampMixin, Base):
    """Admin-toggleable kill switch for a beta-stage tab/command/system --
    `panem_shared.feature_flags` is the only reader/writer; `/staff feature
    set` (`panem_bot.cogs.staff`) and the Staff tab's flags panel
    (`dashboard_routes.py`) are its two editors. One row per `key`
    (`panem_shared.feature_flags.NPC_INTERACTION`, `tab:<name>`,
    `command:<name>`, ...); an absent row reads as ENABLED
    (`panem_shared.feature_flags.get_state`'s default), so this table only
    ever needs a row for a flag that's actually been changed away from
    that default. `state` is a plain string rather than a DB enum column
    so a new `FlagState` value never needs a migration of its own."""

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="enabled")
    updated_by_discord_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


# ============================================================ Bulletin


class BulletinEntry(TimestampMixin, Base):
    """One pinned notice on the board -- `source_kind`/`source_id`
    optionally point back at whatever produced it (a `WeatherEvent`, a
    `GlobalEvent`, a `Rumor`, ...) so it can be kept in sync (or just so
    `/bulletin` can deep-link into the right command), but every display
    field below is its own snapshot copy rather than a join: a bulletin
    entry has to stay readable (and keep whatever location/time/tag text
    it was posted with) even after its source row is long gone, the same
    reasoning `CrimeLog.target_name` already documents."""

    __tablename__ = "bulletin_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tag: Mapped[str] = mapped_column(String(32), nullable=False)
    """"Admin hosted" | "Player hosted" | "NPC hosted" | a plain event-type
    label -- `panem_bot.cogs.bulletin` picks the right one per
    `source_kind`, staff/players can override it on player-posted entries."""
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(String(600), nullable=False, default="")
    district_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    location_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    posted_tick: Mapped[int] = mapped_column(Integer, nullable=False)
    event_tick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """When the thing being announced actually happens, if applicable --
    `None` for a pure announcement with no future moment attached."""
    requirements: Mapped[str | None] = mapped_column(String(200), nullable=True)
    danger_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    posted_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    """`None` for a system-generated entry (weather/global-event/rumor) --
    only set for `source_kind = "player_post"` (`/bulletin post`)."""
    retracted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    image_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    """An optional image a player attaches when posting (`/bulletin
    post`'s own image option) -- a plain URL, the same `String(512)`
    shape `Character.avatar_url`/`User.avatar_url`/`Npc.avatar_url`
    already use for an image reference rather than storing bytes
    in-process; there's no upload pipeline for this to go through."""


class BulletinUserState(Base):
    """One user's personal view of one `BulletinEntry` -- interest
    marking and manual drag-organize position are per-viewer (Spec: "you
    can organize it freely"), never shared, so this keys off `User.id`
    rather than anything board-wide. A user with no row for an entry
    simply uses the default sort (start time/date) and shows as not
    interested -- no backfill needed as new entries appear."""

    __tablename__ = "bulletin_user_state"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("bulletin_entries.id"), primary_key=True)
    interested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """User-written free-text grouping label (Spec: "write in categories
    if desired") -- `None` falls back to `BulletinEntry.tag`."""
    sort_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """`None` means this user hasn't manually dragged this entry -- the
    default start-time/date sort applies. Set by a manual move; a preset
    re-sort (`panem_bot.cogs.bulletin`'s "reset to default" button) just
    clears every row for that user back to `None` rather than computing
    new positions for a sort the query can already do unassisted."""
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    """Per-viewer "Delete"/"Hide" -- the one removal action available on
    *every* entry, not just a player's own posts (`retract` stays the
    separate, real, owner-only removal of the one shared row). `board_for`
    still returns a hidden entry (with this flag set) rather than
    filtering it out server-side, so the dashboard can show a "N hidden"
    disclosure a player can reopen, the same non-destructive spirit
    `interested` already has."""


class BulletinReminder(Base):
    """A pending "remind me" DM for one user/entry -- deleted once sent
    (or once the entry's `event_tick` passes with no reminder lead left
    to honor), the same "gone is gone, no status column" shape
    `Shipment` uses for its own one-shot window."""

    __tablename__ = "bulletin_reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("bulletin_entries.id"), nullable=False)
    remind_at_tick: Mapped[int] = mapped_column(Integer, nullable=False, index=True)

    __table_args__ = (
        UniqueConstraint("user_id", "entry_id", name="uq_bulletin_reminder_once_per_user"),
    )
