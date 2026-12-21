"""The web dashboard's REST surface: every player-facing slash command as a
tab in the same Activity the map page lives in (`static/tabs/*.js`), rather
than a command typed in Discord.

Identity here works differently from `/activity/work/*`/`/activity/crime/*`
above it in `app.py` -- those are one-shot, minted per action by `panem_bot`
for a single interaction. A dashboard tab is something a player sits on
across many actions, so instead each request carries the player's Discord
user id (`app.js` gets this for free from the embedded-app-sdk's
`authenticate()` result -- see that file's own comment) plus the
`character_id` they picked from `/activity/dashboard/identify`'s list, and
every route re-validates that pair (`_resolve_owned_character`) before
touching anything. This is not cryptographic auth -- nothing here verifies
the Discord access token itself, same documented gap as the rest of this
process (see `app.py`'s module docstring) -- it's just enough to stop one
player's dashboard session from acting as another player's character by
guessing an id, which the single-token model above doesn't even attempt.

Routers are built inside `create_app`'s closure (same DI style as the rest
of `app.py`: capture `content`/`session_factory`, no `Depends()` layer) and
included via `app.include_router(...)`. Each milestone's domain (jail,
crime, work, market, travel, residents, housing, characters) adds its own
`build_*_router` here; this module is expected to grow -- split into a
`dashboard_routes/` package by domain if it gets unwieldy, per the plan.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import random
import secrets
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import redis.asyncio as redis
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from panem_api import discord_staff
from panem_shared import affliction_types as affliction_types_svc
from panem_shared import ambient as ambient_svc
from panem_shared import avatars as avatars_svc
from panem_shared import blackmarket as blackmarket_svc
from panem_shared import character_admin as character_admin_svc
from panem_shared import bulletin as bulletin_svc
from panem_shared import characters as characters_svc
from panem_shared import constants, hobby_levels, job_levels, simtime
from panem_shared import crime_log as crime_log_svc
from panem_shared import district_lore as district_lore_svc
from panem_shared import exhaustion as exhaustion_svc
from panem_shared import feature_flags as feature_flags_svc
from panem_shared import global_events as global_events_svc
from panem_shared import hobbies as hobbies_svc
from panem_shared import housing as housing_svc
from panem_shared import jail as jail_svc
from panem_shared import jobs as jobs_svc
from panem_shared import layers as layers_svc
from panem_shared import lore as lore_svc
from panem_shared import market as market_svc
from panem_shared import museum as museum_svc
from panem_shared import pay as pay_svc
from panem_shared import personal_events as personal_events_svc
from panem_shared import poaching as poaching_svc
from panem_shared import profile_edits as profile_edits_svc
from panem_shared import reactions as reactions_svc
from panem_shared import rp_modes as rp_modes_svc
from panem_shared import rumors as rumors_svc
from panem_shared import shipments as shipments_svc
from panem_shared import stealing as stealing_svc
from panem_shared import sustenance as sustenance_svc
from panem_shared import theme as theme_svc
from panem_shared import trades as trades_svc
from panem_shared import travel as travel_svc
from panem_shared import weather as weather_svc
from panem_shared.content.loader import ContentBundle
from panem_shared.content.schemas import Good, Location
from panem_shared.content.traits import speech_tone
from panem_shared.db.models import (
    AfflictionType,
    ApartmentLease,
    BulletinEntry,
    Character,
    CharacterAffliction,
    CharacterHobby,
    CollectibleInstance,
    DiscordChannel,
    DistrictLore,
    DistrictLorePerson,
    DistrictState,
    EngagementSettings,
    ExhaustionSettings,
    GlobalEvent,
    Inventory,
    LayerCategory,
    Npc,
    PanemHistoryEntry,
    PersonalEventChain,
    Property,
    PropertyAuction,
    ReactionEventLog,
    RelationshipRow,
    Rumor,
    Scene,
    StaffAction,
    ThemeProfile,
    Trade,
    User,
    WeatherEvent,
    WeatherForecast,
    WorldClock,
)
from panem_shared.db.session import session_scope
from panem_shared.enums import (
    ChannelKind,
    CharacterStatus,
    DayPhase,
    Gender,
    GlobalEventStatus,
    JobLevel,
    LocationKind,
    OwnerKind,
    Position,
    PropertyKind,
    ReactionChoice,
    RpMode,
    SceneStatus,
    Stance,
    TradeStatus,
    WeatherEventStatus,
)
from panem_shared.error_messages import error_message
from panem_shared.errors import NotAllowed, NotFound, ServiceError
from panem_shared.logging import get_logger
from panem_shared.redis_keys import (
    CHARACTER_MODE_SWITCH_PENDING_CHANNEL,
    CHARACTER_PENDING_CHANNEL,
    CHARACTER_PROFILE_EDIT_PENDING_CHANNEL,
    CRIME_ATTEMPT_TTL_S,
    crime_attempt_key,
)
from panem_shared.relationships import relationship_key
from panem_shared.shifts import (
    already_worked_this_tick,
    can_work_from_current_location,
    get_or_open_shift_for_character,
    has_job,
    start_shift_game,
)

logger = get_logger(component="api")


class DashboardCharacterSummary(BaseModel):
    id: int
    name: str
    avatar_url: str | None = None
    appearance_layers: dict[str, int]
    district_id: int
    current_district_id: int
    district_name: str = ""
    current_district_name: str = ""
    money: int
    jailed_until_tick: int | None = None
    jailed: bool = False
    passed_out_until_tick: int | None = None
    passed_out: bool = False
    # Only ever non-null for a currently donor account (see `_theme_for_
    # user`'s old docstring, now `_resolve_theme`) -- lets the theme
    # picker's profile list show which characters a profile is assigned to
    # without a separate round trip per character.
    theme_profile_id: int | None = None


class IdentifyRequest(BaseModel):
    discord_id: int


class DashboardTheme(BaseModel):
    """The four CSS custom properties `static/style.css`'s `:root` defines
    (`--bg`, `--accent`, `--panel`, `--text`), resolved for a particular
    account (and, optionally, one of its characters) -- see `panem_shared.
    theme`'s module docstring for the donor gate and the named-profile
    system this sits behind. `profile_id` names which `ThemeProfile`
    produced these values (`None` for the plain default, e.g. a non-donor,
    a lapsed donor, or an account/character that's never had one
    assigned/activated) -- the frontend uses it to highlight the active
    profile in its list without a second lookup."""

    background_hex: str = theme_svc.DEFAULT_BACKGROUND_HEX
    accent_hex: str = theme_svc.DEFAULT_ACCENT_HEX
    panel_hex: str = theme_svc.DEFAULT_PANEL_HEX
    text_hex: str = theme_svc.DEFAULT_TEXT_HEX
    profile_id: int | None = None


class ThemeProfileSummary(BaseModel):
    id: int
    name: str
    background_hex: str
    accent_hex: str
    panel_hex: str
    text_hex: str


class IdentifyResponse(BaseModel):
    characters: list[DashboardCharacterSummary]
    is_staff: bool = False
    is_donor: bool = False
    # Always present, even for a non-donor -- `app.js` applies this
    # unconditionally on load so the dashboard renders a saved theme (a
    # currently-donor account's general profile) or the plain default
    # (everyone else's) the same way, with no special-casing at the call
    # site. This is the *account-level* theme (no character context) --
    # once a character is selected, the frontend re-resolves via `GET
    # .../theme/resolve?character_id=` for that character's own override.
    theme: DashboardTheme = Field(default_factory=DashboardTheme)
    # Empty for a non-donor/lapsed donor, same surfacing rule as `theme`.
    theme_profiles: list[ThemeProfileSummary] = Field(default_factory=list)
    # Bare tab names (`"map"`, not `"tab:map"`) this caller shouldn't see,
    # already resolved server-side against `feature_flags` + `is_staff`
    # above -- `app.js`'s `visibleTabs()` just filters these out, the same
    # "server decides, client never re-derives a privilege decision" shape
    # `is_staff`/`is_donor` already follow here. Covers any tab an admin
    # has flagged `staff_only`/`disabled` via `/staff feature set`, not
    # just the Map tab that motivated adding this.
    hidden_tabs: list[str] = Field(default_factory=list)


def _require_session_factory(
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> async_sessionmaker[AsyncSession]:
    if session_factory is None:
        raise HTTPException(status_code=503, detail="The dashboard isn't configured")
    return session_factory


async def _resolve_owned_character(
    session: AsyncSession, *, discord_id: int, character_id: int
) -> Character:
    """Every dashboard action/read route calls this first -- the shared
    ownership check described in this module's docstring. Raises 404
    rather than 403 for a mismatched owner, same as an unknown id: this
    process has no session/login of its own to distinguish "wrong owner"
    from "doesn't exist" in a way that's worth telling a client apart."""
    character = await session.get(Character, character_id)
    if character is None:
        raise HTTPException(status_code=404, detail="No such character")
    user = await session.get(User, character.user_id)
    if user is None or user.discord_id != discord_id:
        raise HTTPException(status_code=404, detail="No such character")
    return character


async def _current_tick(session: AsyncSession) -> int:
    clock = await session.get(WorldClock, 1)
    return clock.tick if clock is not None else 0


def _http_from_service_error(exc: ServiceError) -> HTTPException:
    """Every dashboard write route below wraps its service call in `except
    ServiceError as exc: raise _http_from_service_error(exc) from exc` --
    the service layer's `NotAllowed`/`ValidationFailed`/`LimitReached`/
    `NotFound` refusals (`panem_shared.errors`) already carry a
    `reason_key` that means the same thing `strings.py` looks it up for in
    Discord, so this reuses it as the HTTP detail rather than inventing a
    second set of messages."""
    status = 404 if isinstance(exc, NotFound) else 400
    return HTTPException(status_code=status, detail=error_message(exc.reason_key, **exc.fmt))


def _theme_profile_summary(profile: ThemeProfile) -> ThemeProfileSummary:
    return ThemeProfileSummary(
        id=profile.id,
        name=profile.name,
        background_hex=profile.background_hex,
        accent_hex=profile.accent_hex,
        panel_hex=profile.panel_hex,
        text_hex=profile.text_hex,
    )


def _theme_for_profile(profile: ThemeProfile | None) -> DashboardTheme:
    if profile is None:
        return DashboardTheme()
    return DashboardTheme(
        background_hex=profile.background_hex,
        accent_hex=profile.accent_hex,
        panel_hex=profile.panel_hex,
        text_hex=profile.text_hex,
        profile_id=profile.id,
    )


async def _resolve_theme(
    session: AsyncSession, *, user: User, character: Character | None
) -> DashboardTheme:
    """The effective theme for `user`, optionally narrowed to one of their
    characters -- assumes the donor gate has *already* been checked by the
    caller (every call site below either just verified `is_donor` or
    returns the plain default itself first when it hasn't). Resolution
    order: `character`'s own assigned profile (if a character was given
    and it has one), else the account's general active profile, else the
    plain default -- the same "character overrides general" shape
    `Character.theme_profile_id`'s docstring describes."""
    profile_id = None
    if character is not None and character.theme_profile_id is not None:
        profile_id = character.theme_profile_id
    elif user.active_theme_profile_id is not None:
        profile_id = user.active_theme_profile_id
    if profile_id is None:
        return DashboardTheme()
    profile = await session.get(ThemeProfile, profile_id)
    return _theme_for_profile(profile)


async def _hidden_tabs(session: AsyncSession, *, is_staff: bool) -> list[str]:
    """Every `panem_shared.feature_flags.ACTIVITY_TABS` entry this caller
    shouldn't see -- `tab:<name>` flagged `disabled` (hidden from
    everyone, staff included) or `staff_only` (hidden from everyone but
    staff). A tab with no row at all (the common case) stays visible, same
    `get_state`'s "absent == ENABLED" default."""
    overrides = await feature_flags_svc.list_states(session)
    hidden: list[str] = []
    for tab_name in feature_flags_svc.ACTIVITY_TABS:
        state = overrides.get(
            feature_flags_svc.tab_key(tab_name), feature_flags_svc.FlagState.ENABLED
        )
        if not feature_flags_svc.is_allowed(state, is_staff=is_staff):
            hidden.append(tab_name)
    return hidden


async def _require_tab_access(
    session: AsyncSession,
    *,
    discord_id: int,
    tab_name: str,
    discord_token: str,
    discord_guild_id: int,
    staff_role_ids: frozenset[int],
    staff_user_ids: frozenset[int],
) -> None:
    """Server-side enforcement mirroring `/identify`'s `hidden_tabs`: a
    mutating action behind a `staff_only`/`disabled` tab (`/staff feature
    set tab:<tab_name> ...`) is refused here too, not just hidden from
    the UI -- the same "never trust the client with a privilege decision"
    posture `_resolve_owned_character` already applies to ownership.
    Read-only status/board/listing routes deliberately don't call this
    (matching what `hidden_tabs` already hides from them is enough
    there); only a route that *changes* something behind a flagged tab
    does, so a disabled tab's effects can't be reached by calling the API
    directly once its button is gone from the UI."""
    is_staff = await discord_staff.fetch_is_staff(
        discord_id,
        bot_token=discord_token,
        guild_id=discord_guild_id,
        staff_role_ids=staff_role_ids,
        staff_user_ids=staff_user_ids,
    )
    state = await feature_flags_svc.get_state(session, feature_flags_svc.tab_key(tab_name))
    if not feature_flags_svc.is_allowed(state, is_staff=is_staff):
        raise HTTPException(status_code=403, detail=error_message("tab_disabled"))


def build_identify_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    content: ContentBundle | None = None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
    donor_role_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    router = APIRouter(prefix="/activity/dashboard", tags=["dashboard"])

    @router.post("/identify", response_model=IdentifyResponse)
    async def identify(body: IdentifyRequest) -> IdentifyResponse:
        """The dashboard's entry point: resolves the Discord user id `app.js`
        got from the embedded-app-sdk handshake (or the manual preview-mode
        fallback) into that player's approved characters, so the shell can
        offer a character picker the same way each slash command's
        `character:` autocomplete does today. An unknown discord_id (no
        `User` row yet -- this player has never run a command that created
        one) isn't an error: it just means no characters yet (and no saved
        theme -- there's no row to have one).

        `is_staff`/`is_donor` are only used to decide whether `app.js` shows
        the Staff tab's nav button / the color-wheel theme button --
        cosmetic, not a security boundary. The actual enforcement is
        `build_staff_router`/`build_theme_router` re-checking `discord_
        staff.fetch_is_staff`/`fetch_has_any_role` themselves on every
        write, the same "never trust the client with a privilege decision"
        posture `_resolve_owned_character` already applies to character
        ownership."""
        is_staff = await discord_staff.fetch_is_staff(
            body.discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            staff_role_ids=staff_role_ids,
            staff_user_ids=staff_user_ids,
        )
        is_donor = await discord_staff.fetch_has_any_role(
            body.discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            role_ids=donor_role_ids,
        )
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            hidden_tabs = await _hidden_tabs(session, is_staff=is_staff)
            user_row = await session.execute(select(User).where(User.discord_id == body.discord_id))
            user = user_row.scalar_one_or_none()
            if user is None:
                return IdentifyResponse(
                    characters=[], is_staff=is_staff, is_donor=is_donor, hidden_tabs=hidden_tabs
                )
            rows = await session.execute(
                select(Character)
                .where(
                    Character.user_id == user.id, Character.status == CharacterStatus.APPROVED.value
                )
                .order_by(Character.id)
            )
            characters = rows.scalars().all()
            current_tick = await _current_tick(session)
            theme_profiles: list[ThemeProfileSummary] = []
            if is_donor:
                profile_rows = await session.execute(
                    select(ThemeProfile)
                    .where(ThemeProfile.user_id == user.id)
                    .order_by(ThemeProfile.id)
                )
                theme_profiles = [_theme_profile_summary(p) for p in profile_rows.scalars().all()]
            return IdentifyResponse(
                characters=[
                    DashboardCharacterSummary(
                        id=c.id,
                        name=c.name,
                        avatar_url=c.avatar_url,
                        appearance_layers=layers_svc.sanitize_stored_selection(c.appearance_layers),
                        district_id=c.district_id,
                        current_district_id=c.current_district_id,
                        district_name=(
                            content.districts[c.district_id].name
                            if content is not None and c.district_id in content.districts
                            else f"District {c.district_id}"
                        ),
                        current_district_name=(
                            content.districts[c.current_district_id].name
                            if content is not None and c.current_district_id in content.districts
                            else f"District {c.current_district_id}"
                        ),
                        money=c.money,
                        jailed_until_tick=c.jailed_until_tick,
                        jailed=c.jailed_until_tick is not None
                        and c.jailed_until_tick > current_tick,
                        passed_out_until_tick=c.passed_out_until_tick,
                        passed_out=c.passed_out_until_tick is not None
                        and c.passed_out_until_tick > current_tick,
                        theme_profile_id=c.theme_profile_id if is_donor else None,
                    )
                    for c in characters
                ],
                is_staff=is_staff,
                is_donor=is_donor,
                theme=(
                    await _resolve_theme(session, user=user, character=None)
                    if is_donor
                    else DashboardTheme()
                ),
                theme_profiles=theme_profiles,
                hidden_tabs=hidden_tabs,
            )

    return router


MAX_THEME_PROFILES_PER_USER = 20


class ThemeProfileCreateRequest(BaseModel):
    discord_id: int
    name: str
    background_hex: str
    accent_hex: str
    panel_hex: str
    text_hex: str


class ThemeProfileUpdateRequest(BaseModel):
    discord_id: int
    name: str | None = None
    background_hex: str | None = None
    accent_hex: str | None = None
    panel_hex: str | None = None
    text_hex: str | None = None


class ThemeProfileActionRequest(BaseModel):
    discord_id: int


class ThemeProfileAssignRequest(BaseModel):
    discord_id: int
    character_id: int


class ThemeUnassignRequest(BaseModel):
    discord_id: int
    character_id: int


class ThemeResolveRequest(BaseModel):
    discord_id: int
    character_id: int | None = None


class ThemeProfileListResponse(BaseModel):
    profiles: list[ThemeProfileSummary]
    active_profile_id: int | None = None


class ResetThemeRequest(BaseModel):
    discord_id: int
    # When given, resets that character's own assignment (falls back to
    # the account's general profile); omitted resets the account's general
    # profile itself (falls back to the plain default). Either way this
    # never deletes a saved profile -- just clears one FK.
    character_id: int | None = None


def build_theme_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    donor_role_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The color-wheel popup's REST surface -- donor-only for every write
    (`panem_shared.theme`'s module docstring). Every write route here
    re-checks `discord_staff.fetch_has_any_role` itself rather than
    trusting a client-supplied flag (`/identify`'s `is_donor` is cosmetic,
    only used to decide whether `app.js` shows the button at all) -- the
    same posture `build_staff_router`'s `_require_staff` already uses for
    the Staff tab. The one read route (`GET .../resolve`) never 403s --
    like the old single-color `_theme_for_user`, a non-donor/lapsed-donor
    request just gets the plain default back."""
    router = APIRouter(prefix="/activity/dashboard/theme", tags=["dashboard"])

    async def _is_donor(discord_id: int) -> bool:
        return await discord_staff.fetch_has_any_role(
            discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            role_ids=donor_role_ids,
        )

    async def _require_donor(discord_id: int) -> None:
        if not await _is_donor(discord_id):
            raise HTTPException(status_code=403, detail=error_message("donor_only"))

    async def _resolve_owned_profile(
        session: AsyncSession, *, discord_id: int, profile_id: int
    ) -> tuple[User, ThemeProfile]:
        """Mirrors `_resolve_owned_character`'s trust model: 404 (not 403)
        for a profile that exists but belongs to someone else, same as an
        unknown id -- there's no session/login here to make that
        distinction worth exposing to the caller."""
        user_row = await session.execute(select(User).where(User.discord_id == discord_id))
        user = user_row.scalar_one_or_none()
        profile = await session.get(ThemeProfile, profile_id) if user is not None else None
        if user is None or profile is None or profile.user_id != user.id:
            raise HTTPException(status_code=404, detail="No such theme profile")
        return user, profile

    async def _profiles_list_response(
        session: AsyncSession, user: User
    ) -> ThemeProfileListResponse:
        rows = await session.execute(
            select(ThemeProfile).where(ThemeProfile.user_id == user.id).order_by(ThemeProfile.id)
        )
        return ThemeProfileListResponse(
            profiles=[_theme_profile_summary(p) for p in rows.scalars().all()],
            active_profile_id=user.active_theme_profile_id,
        )

    # POST (not GET), and `/resolve` below too, deliberately: both need a
    # `discord_id` and both go through `_require_donor` -> `discord_staff.
    # fetch_has_any_role`, which does its own outbound `httpx.AsyncClient.
    # get(...)` to Discord's REST API -- a GET route here, calling out to
    # another GET under the hood, is awkward to unit-test with the
    # `patch.object(httpx.AsyncClient, "get", ...)` convention this test
    # suite already uses for that Discord call, since it patches the
    # method for every `AsyncClient` instance including the test's own.
    # `POST /activity/dashboard/identify` (a read) already sets this same
    # precedent for the same reason.
    @router.post("/profiles/list", response_model=ThemeProfileListResponse)
    async def list_profiles(body: ThemeProfileActionRequest) -> ThemeProfileListResponse:
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user_row = await session.execute(select(User).where(User.discord_id == body.discord_id))
            user = user_row.scalar_one_or_none()
            if user is None:
                return ThemeProfileListResponse(profiles=[], active_profile_id=None)
            return await _profiles_list_response(session, user)

    @router.post("/profiles", response_model=ThemeProfileSummary)
    async def create_profile(body: ThemeProfileCreateRequest) -> ThemeProfileSummary:
        await _require_donor(body.discord_id)
        try:
            name = theme_svc.validate_profile_name(body.name)
            background_hex = theme_svc.validate_hex_color(body.background_hex)
            accent_hex = theme_svc.validate_hex_color(body.accent_hex)
            panel_hex = theme_svc.validate_hex_color(body.panel_hex)
            text_hex = theme_svc.validate_hex_color(body.text_hex)
        except ServiceError as exc:
            raise _http_from_service_error(exc) from exc
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            count_row = await session.execute(
                select(func.count())
                .select_from(ThemeProfile)
                .where(ThemeProfile.user_id == user.id)
            )
            if count_row.scalar_one() >= MAX_THEME_PROFILES_PER_USER:
                raise HTTPException(
                    status_code=400, detail=error_message("theme_profile_limit_reached")
                )
            profile = ThemeProfile(
                user_id=user.id,
                name=name,
                background_hex=background_hex,
                accent_hex=accent_hex,
                panel_hex=panel_hex,
                text_hex=text_hex,
            )
            session.add(profile)
            await session.flush()
            return _theme_profile_summary(profile)

    @router.patch("/profiles/{profile_id}", response_model=ThemeProfileSummary)
    async def update_profile(
        profile_id: int, body: ThemeProfileUpdateRequest
    ) -> ThemeProfileSummary:
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            _, profile = await _resolve_owned_profile(
                session, discord_id=body.discord_id, profile_id=profile_id
            )
            try:
                if body.name is not None:
                    profile.name = theme_svc.validate_profile_name(body.name)
                if body.background_hex is not None:
                    profile.background_hex = theme_svc.validate_hex_color(body.background_hex)
                if body.accent_hex is not None:
                    profile.accent_hex = theme_svc.validate_hex_color(body.accent_hex)
                if body.panel_hex is not None:
                    profile.panel_hex = theme_svc.validate_hex_color(body.panel_hex)
                if body.text_hex is not None:
                    profile.text_hex = theme_svc.validate_hex_color(body.text_hex)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return _theme_profile_summary(profile)

    @router.post("/profiles/{profile_id}/delete", response_model=ThemeProfileListResponse)
    async def delete_profile(
        profile_id: int, body: ThemeProfileActionRequest
    ) -> ThemeProfileListResponse:
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user, profile = await _resolve_owned_profile(
                session, discord_id=body.discord_id, profile_id=profile_id
            )
            # `ondelete="SET NULL"` on both `User.active_theme_profile_id`
            # and `Character.theme_profile_id` clears any reference to this
            # row at the database level -- nothing to clear by hand here.
            await session.delete(profile)
            await session.flush()
            await session.refresh(user)
            return await _profiles_list_response(session, user)

    @router.post("/profiles/{profile_id}/activate", response_model=DashboardTheme)
    async def activate_profile(profile_id: int, body: ThemeProfileActionRequest) -> DashboardTheme:
        """Sets this profile as the account's general default -- the "save
        in general to go back to" half of the feature request."""
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user, profile = await _resolve_owned_profile(
                session, discord_id=body.discord_id, profile_id=profile_id
            )
            user.active_theme_profile_id = profile.id
            return _theme_for_profile(profile)

    @router.post("/profiles/{profile_id}/assign", response_model=DashboardTheme)
    async def assign_profile(profile_id: int, body: ThemeProfileAssignRequest) -> DashboardTheme:
        """Assigns this profile to one specific character, overriding the
        account's general default while that character is selected."""
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            _, profile = await _resolve_owned_profile(
                session, discord_id=body.discord_id, profile_id=profile_id
            )
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=body.character_id
            )
            character.theme_profile_id = profile.id
            return _theme_for_profile(profile)

    @router.post("/unassign", response_model=DashboardTheme)
    async def unassign_profile(body: ThemeUnassignRequest) -> DashboardTheme:
        """Clears a character's own profile assignment -- it goes back to
        following whatever the account's general profile resolves to."""
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=body.character_id
            )
            character.theme_profile_id = None
            user_row = await session.execute(select(User).where(User.discord_id == body.discord_id))
            user = user_row.scalar_one_or_none()
            if user is None:
                return DashboardTheme()
            return await _resolve_theme(session, user=user, character=character)

    @router.post("/reset", response_model=DashboardTheme)
    async def reset_theme(body: ResetThemeRequest) -> DashboardTheme:
        """The picker's "Reset to default" button: clears whichever context
        is currently open -- never deletes a saved profile, just the one FK
        pointing at it. With a `character_id`, that means clearing *that
        character's own* assignment, which falls back to the account's
        general profile if one is active (not necessarily the plain
        default -- same "character overrides general" order `_resolve_
        theme` always uses). Without one, it clears the account's general
        profile itself, which has no further fallback."""
        await _require_donor(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            if body.character_id is not None:
                character = await _resolve_owned_character(
                    session, discord_id=body.discord_id, character_id=body.character_id
                )
                character.theme_profile_id = None
                return await _resolve_theme(session, user=user, character=character)
            user.active_theme_profile_id = None
            return DashboardTheme()

    @router.post("/resolve", response_model=DashboardTheme)
    async def resolve_theme(body: ThemeResolveRequest) -> DashboardTheme:
        """Called by `app.js` whenever the selected character changes (and
        on initial load with no character yet) to get the effective theme
        for that context. Never 403s -- a non-donor/lapsed donor just gets
        the plain default, the same non-throwing shape `/identify`'s
        `theme` field already has."""
        if not await _is_donor(body.discord_id):
            return DashboardTheme()
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user_row = await session.execute(select(User).where(User.discord_id == body.discord_id))
            user = user_row.scalar_one_or_none()
            if user is None:
                return DashboardTheme()
            character = None
            if body.character_id is not None:
                character = await _resolve_owned_character(
                    session, discord_id=body.discord_id, character_id=body.character_id
                )
            return await _resolve_theme(session, user=user, character=character)

    return router


class CharacterDetail(BaseModel):
    id: int
    name: str
    status: str
    age: int
    gender: str | None = None
    appearance: str
    appearance_layers: dict[str, int]
    backstory: str
    avatar_url: str | None = None
    proxy_tag: str | None = None
    district_id: int
    district_name: str
    current_district_id: int
    current_district_name: str
    job_title: str | None = None
    shift_phase: str | None = None
    job_is_illicit: bool
    money: int
    jailed_until_tick: int | None = None
    jailed: bool = False
    passed_out_until_tick: int | None = None
    passed_out: bool = False
    rp_mode: str = RpMode.SIMULATION.value
    death_cause: str | None = None


def _character_detail(
    character: Character, *, content: ContentBundle, current_tick: int
) -> CharacterDetail:
    return CharacterDetail(
        id=character.id,
        name=character.name,
        status=character.status,
        age=character.age,
        gender=character.gender,
        appearance=character.appearance,
        appearance_layers=layers_svc.sanitize_stored_selection(character.appearance_layers),
        backstory=character.backstory,
        avatar_url=character.avatar_url,
        proxy_tag=character.proxy_tag,
        district_id=character.district_id,
        district_name=content.districts[character.district_id].name,
        current_district_id=character.current_district_id,
        current_district_name=content.districts[character.current_district_id].name,
        job_title=character.job_title,
        shift_phase=character.shift_phase,
        job_is_illicit=character.job_is_illicit,
        money=character.money,
        jailed_until_tick=character.jailed_until_tick,
        jailed=(
            character.jailed_until_tick is not None and character.jailed_until_tick > current_tick
        ),
        passed_out_until_tick=character.passed_out_until_tick,
        passed_out=(
            character.passed_out_until_tick is not None
            and character.passed_out_until_tick > current_tick
        ),
        rp_mode=character.rp_mode,
        death_cause=character.death_cause,
    )


class MyCharactersResponse(BaseModel):
    characters: list[CharacterDetail]


class CreateCharacterRequest(BaseModel):
    discord_id: int
    district_id: int
    name: str
    age: int
    gender: str | None = None
    appearance: str = ""
    backstory: str = ""
    avatar_url: str | None = None
    appearance_layers: dict[str, int] | None = None
    job_title: str | None = None
    shift_phase: str | None = None
    job_is_illicit: bool = False
    rp_mode: str = RpMode.SIMULATION.value


class RetireCharacterRequest(BaseModel):
    discord_id: int


class UpdateCharacterRequest(BaseModel):
    discord_id: int
    avatar_url: str | None = None
    proxy_tag: str | None = None
    appearance_layers: dict[str, int] | None = None
    gender: str | None = None


class ProfileEditRequest(BaseModel):
    """The Activity's own profile-edit form -- the full submission content
    (as opposed to `UpdateCharacterRequest`'s instant, unreviewed single
    fields), mirroring `/profile edit`'s own wizard. `avatar_url` is
    always a concrete URL, never `None` -- the form sends the character's
    current one back unchanged if the player didn't pick a new faceclaim,
    same as `/profile edit` resolves it before ever staging anything."""

    discord_id: int
    name: str
    age: int
    gender: str | None = None
    appearance: str = ""
    backstory: str = ""
    job_title: str | None = None
    avatar_url: str


def build_characters_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    max_characters_per_user: int,
    redis_client: redis.Redis,
    static_dir: Path,
    activity_public_url: str,
) -> APIRouter:
    """The Character tab's REST surface: list/create/edit/retire, mirroring
    `/character list|create|avatar|tag|retire`. Unlike Discord's `/character
    create` (a multi-step modal wizard ending in a bot-posted staff-approval
    embed), this endpoint can only write the DB row -- `panem_api` has no
    bot token to post that embed itself, so it publishes the new character's
    id on `CHARACTER_PENDING_CHANNEL` right after creating it, which
    `CharacterCog` (in `panem_bot`) subscribes to and announces from
    immediately. `CharacterCog._announce_pending_characters` (a background
    poll) stays as a fallback for the case that publish never reaches a
    listening bot (e.g. it was down at that moment -- pub/sub has no
    replay). District is a
    plain field here rather than inferred from a Discord guild role (how
    `/character create` picks it) -- the dashboard has no equivalent
    without a wider OAuth scope than this feature asks for; see the
    README's note on this simplification."""
    router = APIRouter(prefix="/activity/dashboard/characters", tags=["dashboard"])

    @router.get("", response_model=MyCharactersResponse)
    async def list_my_characters(discord_id: int) -> MyCharactersResponse:
        """A rejected character is a dead end -- there's nothing left for the
        player to do with it here (no appeal flow, no resubmission), so
        unlike the Discord-side moderation queue it's never worth surfacing
        in this list. Pending/approved/retired characters are all still
        something the player manages."""
        factory = _require_session_factory(session_factory)
        visible_statuses = {
            CharacterStatus.PENDING.value,
            CharacterStatus.APPROVED.value,
            CharacterStatus.RETIRED.value,
        }
        async with session_scope(factory) as session:
            user_row = await session.execute(select(User).where(User.discord_id == discord_id))
            user = user_row.scalar_one_or_none()
            if user is None:
                return MyCharactersResponse(characters=[])
            status_rank = case(
                (Character.status == CharacterStatus.APPROVED.value, 0),
                (Character.status == CharacterStatus.RETIRED.value, 1),
                (Character.status == CharacterStatus.PENDING.value, 2),
                else_=3,
            )
            rows = await session.execute(
                select(Character)
                .where(Character.user_id == user.id, Character.status.in_(visible_statuses))
                .order_by(status_rank, Character.id)
            )
            current_tick = await _current_tick(session)
            return MyCharactersResponse(
                characters=[
                    _character_detail(c, content=content, current_tick=current_tick)
                    for c in rows.scalars().all()
                ]
            )

    @router.post("", response_model=CharacterDetail)
    async def create_my_character(body: CreateCharacterRequest) -> CharacterDetail:
        factory = _require_session_factory(session_factory)
        if body.district_id not in content.districts:
            raise HTTPException(status_code=400, detail="No such district")
        if body.rp_mode not in {mode.value for mode in RpMode}:
            raise HTTPException(status_code=400, detail="Invalid RP mode")
        if body.gender is not None and body.gender not in {g.value for g in Gender}:
            raise HTTPException(status_code=400, detail="Invalid gender")
        is_story = body.rp_mode == RpMode.STORY.value
        if not is_story and body.shift_phase not in {phase.value for phase in DayPhase}:
            raise HTTPException(status_code=400, detail="Invalid shift phase")
        # FR-CHR-2: a faceclaim is mandatory. A missing/blank avatar_url is
        # left for `create_character` itself to refuse (`avatar_required`,
        # checked below) -- but *this* is the only place that can check an
        # external URL actually loads, since the service layer has no
        # network access. Skipped for a URL our own `/avatar-upload`
        # endpoint just produced (`self_hosted`) -- we already validated
        # its content type when writing that file, and fetching our own
        # just-saved URL back over the network would be pure overhead (and
        # fragile if this container can't reach its own public hostname).
        self_hosted = (
            bool(activity_public_url)
            and body.avatar_url is not None
            and body.avatar_url.startswith(activity_public_url)
        )
        if (
            body.avatar_url
            and not self_hosted
            and not await characters_svc.verify_avatar_url_reachable(body.avatar_url)
        ):
            raise HTTPException(status_code=400, detail=error_message("avatar_url_unreachable"))
        async with session_scope(factory) as session:
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            if (
                body.district_id == constants.CAPITOL_DISTRICT_ID
                and not characters_svc.is_capitol_authorized(user)
            ):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Creating a Capitol character needs staff sign-off first -- ask a "
                        "staff member to authorize you, then try again."
                    ),
                )
            # Same fallback `effective_max_characters` applies, inlined: that
            # helper takes a full `Settings` object just for this one field,
            # which isn't worth constructing here for the sake of reuse.
            max_characters = (
                user.max_characters_override
                if user.max_characters_override is not None
                else max_characters_per_user
            )
            try:
                character = await characters_svc.create_character(
                    session,
                    user=user,
                    district_id=body.district_id,
                    name=body.name,
                    age=body.age,
                    gender=body.gender,
                    appearance=body.appearance,
                    backstory=body.backstory,
                    avatar_url=body.avatar_url,
                    appearance_layers=body.appearance_layers,
                    job_title=body.job_title,
                    shift_phase=body.shift_phase,
                    job_is_illicit=body.job_is_illicit,
                    max_characters=max_characters,
                    rp_mode=body.rp_mode,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            current_tick = await _current_tick(session)
            detail = _character_detail(character, content=content, current_tick=current_tick)
        await redis_client.publish(CHARACTER_PENDING_CHANNEL, str(character.id))
        return detail

    @router.patch("/{character_id}", response_model=CharacterDetail)
    async def update_my_character(
        character_id: int, body: UpdateCharacterRequest
    ) -> CharacterDetail:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                if body.avatar_url is not None:
                    characters_svc.validate_avatar_url(body.avatar_url)
                    character.avatar_url = body.avatar_url or None
                if body.proxy_tag is not None:
                    characters_svc.validate_proxy_tag(body.proxy_tag)
                    character.proxy_tag = body.proxy_tag
                if body.appearance_layers is not None:
                    character.appearance_layers = await layers_svc.validate_layer_selection(
                        session, body.appearance_layers
                    )
                if body.gender is not None:
                    if body.gender not in {g.value for g in Gender}:
                        raise HTTPException(status_code=400, detail="Invalid gender")
                    character.gender = body.gender
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            current_tick = await _current_tick(session)
            return _character_detail(character, content=content, current_tick=current_tick)

    @router.post("/{character_id}/request-edit", response_model=CharacterDetail)
    async def request_profile_edit(character_id: int, body: ProfileEditRequest) -> CharacterDetail:
        """The Activity's profile-edit form -- stages the full submission
        for staff approval exactly like `/profile edit` does in Discord
        (`panem_shared.profile_edits.stage_profile_edit`), never applying
        anything live. `panem_api` has no bot token to post the approval
        embed itself, so it publishes on `CHARACTER_PROFILE_EDIT_PENDING_
        CHANNEL` the same way character creation does on `CHARACTER_
        PENDING_CHANNEL` -- `CharacterCog`'s own poll is the fallback if
        that publish is ever lost."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            if character.status != CharacterStatus.APPROVED.value:
                raise HTTPException(status_code=400, detail=error_message("character_not_approved"))
            # Skipped entirely for an unchanged faceclaim (already known-
            # good) or one our own `/avatar-upload` just saved -- see
            # `create_my_character`'s identical `self_hosted` reasoning.
            self_hosted = bool(activity_public_url) and body.avatar_url.startswith(
                activity_public_url
            )
            if (
                body.avatar_url != character.avatar_url
                and not self_hosted
                and not await characters_svc.verify_avatar_url_reachable(body.avatar_url)
            ):
                raise HTTPException(status_code=400, detail=error_message("avatar_url_unreachable"))
            try:
                profile_edits_svc.check_can_stage_profile_edit(character)
                await profile_edits_svc.stage_profile_edit(
                    session,
                    character,
                    name=body.name,
                    age=body.age,
                    gender=body.gender,
                    appearance=body.appearance,
                    backstory=body.backstory,
                    job_title=body.job_title,
                    avatar_url=body.avatar_url,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            current_tick = await _current_tick(session)
            detail = _character_detail(character, content=content, current_tick=current_tick)
        await redis_client.publish(CHARACTER_PROFILE_EDIT_PENDING_CHANNEL, str(character_id))
        return detail

    @router.post("/avatar-upload")
    async def upload_character_avatar(
        discord_id: int = Form(...),
        file: UploadFile = File(...),  # noqa: B008
    ) -> dict[str, str]:
        """Uploads an avatar image before a character exists (e.g. during character creation)."""
        if not activity_public_url:
            raise HTTPException(
                status_code=400,
                detail="Avatar uploads aren't configured on this server (no public URL set).",
            )
        data = await file.read()
        try:
            relative_path = avatars_svc.save_avatar_image(
                content_type=file.content_type or "", data=data, static_dir=static_dir
            )
        except ServiceError as exc:
            raise _http_from_service_error(exc) from exc
        return {"avatar_url": f"{activity_public_url.rstrip('/')}/{relative_path}"}

    @router.post("/{character_id}/avatar-upload", response_model=CharacterDetail)
    async def upload_my_character_avatar(
        character_id: int,
        discord_id: int = Form(...),
        file: UploadFile = File(...),  # noqa: B008 -- FastAPI's own sentinel-default idiom
    ) -> CharacterDetail:
        """The file-upload alternative to `PATCH .../avatar_url`'s plain
        text field -- typing/finding a hosted image URL is the whole
        friction this exists to remove. Persists the bytes under
        `static_dir` (`avatars_svc.save_avatar_image`, same validation and
        on-disk layout `panem_shared.layers` uses for staff-uploaded
        artwork) rather than only storing a URL, so it survives independent
        of wherever the image originally came from -- unlike `/character
        avatar`'s Discord-attachment option, which just took the CDN's own
        ~24h-expiring URL."""
        if not activity_public_url:
            raise HTTPException(
                status_code=400,
                detail="Avatar uploads aren't configured on this server (no public URL set).",
            )
        data = await file.read()
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            try:
                relative_path = avatars_svc.save_avatar_image(
                    content_type=file.content_type or "", data=data, static_dir=static_dir
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            character.avatar_url = f"{activity_public_url.rstrip('/')}/{relative_path}"
            current_tick = await _current_tick(session)
            return _character_detail(character, content=content, current_tick=current_tick)

    @router.post("/{character_id}/retire", response_model=CharacterDetail)
    async def retire_my_character(
        character_id: int, body: RetireCharacterRequest
    ) -> CharacterDetail:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                character = await characters_svc.retire_character(session, character)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            current_tick = await _current_tick(session)
            return _character_detail(character, content=content, current_tick=current_tick)

    return router


class LayerOptionResponse(BaseModel):
    id: int
    name: str
    image_url: str


class LayerCategoryResponse(BaseModel):
    id: int
    name: str
    z_index: int
    options: list[LayerOptionResponse]


class LayerCatalogResponse(BaseModel):
    categories: list[LayerCategoryResponse]


def _layer_category_response(category: LayerCategory) -> LayerCategoryResponse:
    return LayerCategoryResponse(
        id=category.id,
        name=category.name,
        z_index=category.z_index,
        options=[
            LayerOptionResponse(id=o.id, name=o.name, image_url=f"/{o.image_path}")
            for o in category.options
        ],
    )


def build_layers_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    """The Picrew-style customizer's read side: every category (in render
    order) and its options. No `discord_id` needed -- like the old
    `appearance-options` endpoint this replaces, it's static, non-sensitive
    catalog data, same trust level as `/districts`. Starts out returning
    `{"categories": []}` until staff upload something through `build_staff_
    router`'s layer-management endpoints below; the frontend picker is
    built to render that (nothing to customize yet) rather than treating
    it as an error."""
    router = APIRouter(prefix="/activity/dashboard/layers", tags=["dashboard"])

    @router.get("", response_model=LayerCatalogResponse)
    async def layer_catalog() -> LayerCatalogResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            categories = await layers_svc.list_categories(session)
            return LayerCatalogResponse(
                categories=[_layer_category_response(c) for c in categories]
            )

    return router


class AfflictionTypeResponse(BaseModel):
    id: int
    name: str
    description: str
    is_permanent: bool
    cure_stat: str | None = None
    cure_threshold: float | None = None
    auto_apply_stat: str | None = None
    auto_apply_threshold: float | None = None


class AfflictionTypeCatalogResponse(BaseModel):
    types: list[AfflictionTypeResponse]


def _affliction_type_response(row: AfflictionType) -> AfflictionTypeResponse:
    return AfflictionTypeResponse(
        id=row.id,
        name=row.name,
        description=row.description,
        is_permanent=row.is_permanent,
        cure_stat=row.cure_stat,
        cure_threshold=row.cure_threshold,
        auto_apply_stat=row.auto_apply_stat,
        auto_apply_threshold=row.auto_apply_threshold,
    )


def build_affliction_types_router(
    *, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The catalog players need when self-inflicting (`/character
    afflict`, a later milestone) -- same public, unauthenticated posture
    as `build_layers_router`'s read side: non-sensitive staff-authored
    catalog data, starts out empty until staff add something through
    `build_staff_router`'s affliction-type endpoints below."""
    router = APIRouter(prefix="/activity/dashboard/affliction-types", tags=["dashboard"])

    @router.get("", response_model=AfflictionTypeCatalogResponse)
    async def affliction_type_catalog() -> AfflictionTypeCatalogResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            types = await affliction_types_svc.list_types(session)
            return AfflictionTypeCatalogResponse(
                types=[_affliction_type_response(t) for t in types]
            )

    return router


class JailStatusResponse(BaseModel):
    character_name: str
    avatar_url: str | None = None
    jailed: bool
    jailed_until_tick: int | None = None
    jail_sentence_ticks: int | None = None
    jail_count: int
    tries_used: int
    tries_left: int
    bail_cost: int | None = None


class BailRequest(BaseModel):
    discord_id: int


class BailResponse(BaseModel):
    character_name: str
    cost: int


class LockpickStartRequest(BaseModel):
    discord_id: int


class LockpickStartResponse(BaseModel):
    attempt_id: str
    difficulty: float


def build_jail_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    redis_client: redis.Redis,
) -> APIRouter:
    """The Jail tab's REST surface: mirrors `/bail` and `/lockpick`. The
    lockpick-start endpoint mints a crime attempt exactly like `cogs/jail.
    py`'s `/lockpick` does today (same Redis key/payload shape
    `/activity/crime/{attempt_id}` already reads) -- the dashboard tab
    embeds `crime.html?attempt_id=...&kind=lockpick` in an iframe to play
    it, reusing that page and its minigame unmodified."""
    router = APIRouter(prefix="/activity/dashboard/jail", tags=["dashboard"])

    @router.get("/{character_id}", response_model=JailStatusResponse)
    async def jail_status(character_id: int, discord_id: int) -> JailStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            jailed = (
                character.jailed_until_tick is not None
                and character.jailed_until_tick > current_tick
            )
            tries_used = character.jail_lockpick_tries_used or 0
            cost = jail_svc.bail_cost(character, current_tick) if jailed else None
            return JailStatusResponse(
                character_name=character.name,
                avatar_url=character.avatar_url,
                jailed=jailed,
                jailed_until_tick=character.jailed_until_tick,
                jail_sentence_ticks=character.jail_sentence_ticks,
                jail_count=character.jail_count,
                tries_used=tries_used,
                tries_left=max(0, constants.LOCKPICK_MAX_TRIES - tries_used),
                bail_cost=cost,
            )

    @router.post("/{character_id}/bail", response_model=BailResponse)
    async def pay_bail(character_id: int, body: BailRequest) -> BailResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            try:
                cost = jail_svc.pay_bail(character, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return BailResponse(character_name=character.name, cost=cost)

    @router.post("/{character_id}/lockpick/start", response_model=LockpickStartResponse)
    async def start_lockpick(
        character_id: int, body: LockpickStartRequest
    ) -> LockpickStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            try:
                jail_svc.check_can_attempt_lockpick(character, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            difficulty = jail_svc.lockpick_difficulty(character)

        attempt_id = secrets.token_urlsafe(16)
        await redis_client.set(
            crime_attempt_key(attempt_id),
            json.dumps({"kind": "lockpick", "character_id": character_id}),
            ex=CRIME_ATTEMPT_TTL_S,
        )
        return LockpickStartResponse(attempt_id=attempt_id, difficulty=difficulty)

    return router


class CrimeTargetOption(BaseModel):
    name: str
    kind: str  # "player" | "npc"


class StealTargetsResponse(BaseModel):
    targets: list[CrimeTargetOption]


class BurgleTargetsResponse(BaseModel):
    owners: list[str]


class StealStartRequest(BaseModel):
    discord_id: int
    target: str


class BurgleStartRequest(BaseModel):
    discord_id: int
    owner: str


class CrimeStartResponse(BaseModel):
    attempt_id: str
    difficulty: float
    # `None` for `/poach`, which has no single target the way steal/burgle do.
    target_name: str | None = None


class PoachStartRequest(BaseModel):
    discord_id: int


class ShipmentStatusResponse(BaseModel):
    present: bool
    good_name: str | None = None
    qty: int | None = None
    expires_tick: int | None = None


class ShipmentStartRequest(BaseModel):
    discord_id: int


class CrimeLogEntry(BaseModel):
    kind: str
    tick: int
    success: bool
    caught: bool
    target_name: str | None = None
    good_name: str | None = None
    amount: int
    created_at: str


class CrimeLogResponse(BaseModel):
    entries: list[CrimeLogEntry]


def build_crime_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    redis_client: redis.Redis,
) -> APIRouter:
    """The Crime tab's REST surface: mirrors `/steal`, `/burgle`, `/poach`,
    `/shipment`. Every `*-start` route mints a crime attempt exactly like
    its Discord command does (same Redis shape `/activity/crime/{id}`
    reads) for the dashboard to embed in an iframe."""
    router = APIRouter(prefix="/activity/dashboard/crime", tags=["dashboard"])

    @router.get("/{character_id}/steal-targets", response_model=StealTargetsResponse)
    async def steal_targets(character_id: int, discord_id: int) -> StealTargetsResponse:
        """Players and NPCs sharing both district and exact location with
        `character_id` -- mirrors `/steal`'s own target autocomplete."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            char_names = (
                (
                    await session.execute(
                        select(Character.name).where(
                            Character.status == CharacterStatus.APPROVED.value,
                            Character.current_district_id == character.current_district_id,
                            Character.location_id == character.location_id,
                            Character.id != character.id,
                            Character.rp_mode != RpMode.STORY.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            npc_names = (
                (
                    await session.execute(
                        select(Npc.name).where(
                            Npc.district_id == character.current_district_id,
                            Npc.location_id == character.location_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
        targets = [CrimeTargetOption(name=n, kind="player") for n in char_names] + [
            CrimeTargetOption(name=n, kind="npc") for n in npc_names
        ]
        return StealTargetsResponse(targets=sorted(targets, key=lambda t: t.name))

    @router.get("/{character_id}/burgle-targets", response_model=BurgleTargetsResponse)
    async def burgle_targets(character_id: int, discord_id: int) -> BurgleTargetsResponse:
        """Owners of a house in `character_id`'s current district (not
        their own) -- an improvement over `/burgle`'s bare-string `owner`
        param, which has no autocomplete on the bot side at all. Life mode
        has no housing access at all, so the option shouldn't even show
        up to them -- an empty list, same shape as a district with no
        houses, rather than a distinct error."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            if character.rp_mode == RpMode.LIFE.value:
                return BurgleTargetsResponse(owners=[])
            owners = (
                (
                    await session.execute(
                        select(Character.name)
                        .join(Property, Property.owner_id == Character.id)
                        .where(
                            Property.kind == PropertyKind.HOUSE.value,
                            Property.owner_kind == OwnerKind.CHARACTER.value,
                            Property.district_id == character.current_district_id,
                            Character.id != character.id,
                            Character.rp_mode != RpMode.STORY.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
        return BurgleTargetsResponse(owners=sorted(set(owners)))

    async def _resolve_steal_victim(
        session: AsyncSession, character: Character, target_name: str
    ) -> Character | Npc | None:
        target_char = (
            await session.execute(
                select(Character).where(
                    Character.name == target_name,
                    Character.status == CharacterStatus.APPROVED.value,
                    Character.current_district_id == character.current_district_id,
                    Character.location_id == character.location_id,
                    Character.id != character.id,
                )
            )
        ).scalar_one_or_none()
        if target_char is not None:
            return target_char
        return (
            await session.execute(
                select(Npc).where(
                    Npc.name == target_name,
                    Npc.district_id == character.current_district_id,
                    Npc.location_id == character.location_id,
                )
            )
        ).scalar_one_or_none()

    @router.post("/{character_id}/steal/start", response_model=CrimeStartResponse)
    async def start_steal(character_id: int, body: StealStartRequest) -> CrimeStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            victim = await _resolve_steal_victim(session, character, body.target)
            if victim is None:
                raise HTTPException(status_code=404, detail=error_message("steal_target_not_found"))
            current_tick = await _current_tick(session)
            try:
                stealing_svc.check_can_steal(character, victim, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            character.last_steal_tick = current_tick
            district_id = character.current_district_id
            victim_kind = "npc" if isinstance(victim, Npc) else "character"
            victim_id, victim_name = str(victim.id), victim.name
            difficulty = stealing_svc.steal_difficulty(is_npc=victim_kind == "npc")

        attempt_id = secrets.token_urlsafe(16)
        await redis_client.set(
            crime_attempt_key(attempt_id),
            json.dumps(
                {
                    "kind": "steal",
                    "character_id": character_id,
                    "district_id": district_id,
                    "current_tick": current_tick,
                    "victim_kind": victim_kind,
                    "victim_id": victim_id,
                }
            ),
            ex=CRIME_ATTEMPT_TTL_S,
        )
        return CrimeStartResponse(
            attempt_id=attempt_id, difficulty=difficulty, target_name=victim_name
        )

    @router.post("/{character_id}/burgle/start", response_model=CrimeStartResponse)
    async def start_burgle(character_id: int, body: BurgleStartRequest) -> CrimeStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            owner_char = (
                await session.execute(
                    select(Character).where(
                        Character.name == body.owner,
                        Character.current_district_id == character.current_district_id,
                    )
                )
            ).scalar_one_or_none()
            house = None
            if owner_char is not None:
                # `.scalars().first()`, not `.scalar_one_or_none()` -- nothing in the
                # housing system stops one character from owning more than one house
                # in the same district, so this can legitimately match more than one
                # row; `scalar_one_or_none()` raised `MultipleResultsFound` (an
                # unhandled 500) the moment a real player actually did. `order_by`
                # id keeps which house gets targeted stable across repeated attempts
                # rather than depending on the database's unspecified row order.
                house = (
                    (
                        await session.execute(
                            select(Property)
                            .where(
                                Property.kind == PropertyKind.HOUSE.value,
                                Property.owner_kind == OwnerKind.CHARACTER.value,
                                Property.owner_id == owner_char.id,
                                Property.district_id == character.current_district_id,
                            )
                            .order_by(Property.id)
                        )
                    )
                    .scalars()
                    .first()
                )
            if house is None:
                raise HTTPException(status_code=404, detail=error_message("burgle_owner_not_found"))

            current_tick = await _current_tick(session)
            try:
                stealing_svc.check_can_burgle(character, house, current_tick, owner=owner_char)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            character.last_steal_tick = current_tick
            house_id, district_id = house.id, house.district_id
            difficulty = stealing_svc.burgle_difficulty()

        attempt_id = secrets.token_urlsafe(16)
        await redis_client.set(
            crime_attempt_key(attempt_id),
            json.dumps(
                {
                    "kind": "burgle",
                    "character_id": character_id,
                    "property_id": house_id,
                    "district_id": district_id,
                    "current_tick": current_tick,
                }
            ),
            ex=CRIME_ATTEMPT_TTL_S,
        )
        return CrimeStartResponse(
            attempt_id=attempt_id, difficulty=difficulty, target_name=body.owner
        )

    @router.post("/{character_id}/poach/start", response_model=CrimeStartResponse)
    async def start_poach(character_id: int, body: PoachStartRequest) -> CrimeStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            current_tick = await _current_tick(session)
            try:
                good = poaching_svc.check_can_poach(
                    character, district, content.goods, current_tick
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            character.last_poach_tick = current_tick
            district_id, good_id = district.id, good.id
            difficulty = poaching_svc.poach_difficulty()

        attempt_id = secrets.token_urlsafe(16)
        await redis_client.set(
            crime_attempt_key(attempt_id),
            json.dumps(
                {
                    "kind": "poach",
                    "character_id": character_id,
                    "district_id": district_id,
                    "good_id": good_id,
                    "current_tick": current_tick,
                }
            ),
            ex=CRIME_ATTEMPT_TTL_S,
        )
        return CrimeStartResponse(attempt_id=attempt_id, difficulty=difficulty)

    @router.get("/{character_id}/shipment", response_model=ShipmentStatusResponse)
    async def shipment_status(character_id: int, discord_id: int) -> ShipmentStatusResponse:
        """Whether a shipment is currently sitting at `character_id`'s
        exact district+location -- what the Crime tab's Shipment panel
        polls before offering the attempt button."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            found = await shipments_svc.find_shipment_here(session, character, current_tick)
            if found is None:
                return ShipmentStatusResponse(present=False)
            good = content.goods.get(found.good_id)
            return ShipmentStatusResponse(
                present=True,
                good_name=good.name if good is not None else found.good_id,
                qty=found.qty,
                expires_tick=found.expires_tick,
            )

    @router.post("/{character_id}/shipment/start", response_model=CrimeStartResponse)
    async def start_shipment(character_id: int, body: ShipmentStartRequest) -> CrimeStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            found = await shipments_svc.find_shipment_here(session, character, current_tick)
            if found is None:
                raise HTTPException(status_code=404, detail=error_message("shipment_none_here"))
            try:
                shipments_svc.check_can_steal_shipment(character, found, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            character.last_steal_tick = current_tick
            shipment_id, district_id = found.id, found.district_id
            difficulty = shipments_svc.shipment_difficulty()

        attempt_id = secrets.token_urlsafe(16)
        await redis_client.set(
            crime_attempt_key(attempt_id),
            json.dumps(
                {
                    "kind": "shipment",
                    "character_id": character_id,
                    "shipment_id": shipment_id,
                    "district_id": district_id,
                    "current_tick": current_tick,
                }
            ),
            ex=CRIME_ATTEMPT_TTL_S,
        )
        return CrimeStartResponse(attempt_id=attempt_id, difficulty=difficulty)

    @router.get("/{character_id}/log", response_model=CrimeLogResponse)
    async def crime_log(character_id: int, discord_id: int) -> CrimeLogResponse:
        """The character's own recent `/steal`/`/burgle`/`/poach` history,
        most recent first -- `CrimeLog` rows `apply_steal_outcome`/`apply_
        burgle_outcome`/`apply_poach_outcome` already write on every
        resolved attempt, RNG-fallback or Activity minigame alike."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            rows = await crime_log_svc.list_crime_log(session, character_id)
        return CrimeLogResponse(
            entries=[
                CrimeLogEntry(
                    kind=row.kind,
                    tick=row.tick,
                    success=row.success,
                    caught=row.caught,
                    target_name=row.target_name,
                    good_name=row.good_name,
                    amount=row.amount,
                    created_at=row.created_at.isoformat(),
                )
                for row in rows
            ]
        )

    return router


class WorkStatusResponse(BaseModel):
    has_job: bool
    job_title: str | None = None
    shift_phase: str | None = None
    level: str


class WorkStartRequest(BaseModel):
    discord_id: int


class WorkStartResponse(BaseModel):
    shift_id: int
    job_title: str
    level: str
    already_worked_this_tick: bool


def build_work_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    """The Work tab's REST surface: mirrors `/work`'s shift-finding logic
    only (`GET`/`POST .../start`) -- actually playing or skipping the
    shift reuses the existing `/activity/work/{shift_id}` (status) and
    `/activity/work/{shift_id}/result` (POST, `{won: false, neutral:
    true}` for Skip) endpoints unchanged, the same way the dashboard's
    Jail/Crime tabs reuse `/activity/crime/*` rather than duplicating it.
    `open_adhoc_shift_override`'s staff privilege doesn't apply here --
    the dashboard has no notion of a Discord staff role, only the
    `Position.GAMEMAKER` half of that check (a real in-fiction position on
    the character itself, not tied to Discord)."""
    router = APIRouter(prefix="/activity/dashboard/work", tags=["dashboard"])

    @router.get("/{character_id}", response_model=WorkStatusResponse)
    async def work_status(character_id: int, discord_id: int) -> WorkStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            level = job_levels.job_level_for_shifts(character.shifts_completed)
            return WorkStatusResponse(
                has_job=has_job(character),
                job_title=character.job_title,
                shift_phase=character.shift_phase,
                level=level.value,
            )

    @router.post("/{character_id}/start", response_model=WorkStartResponse)
    async def start_work(character_id: int, body: WorkStartRequest) -> WorkStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            if not has_job(character):
                raise HTTPException(status_code=400, detail=error_message("job_none_set"))
            current_tick = await _current_tick(session)
            try:
                jail_svc.check_not_jailed(character, current_tick, "work_jailed")
                exhaustion_svc.check_not_passed_out(character, current_tick, "work_passed_out")
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            is_gamemaker = Position.GAMEMAKER.value in character.positions
            current_tick = await _current_tick(session)
            open_shift = await get_or_open_shift_for_character(
                session, character, current_tick, is_staff=is_gamemaker
            )
            if open_shift is None:
                raise HTTPException(status_code=400, detail=error_message("job_no_open_shift"))
            if not is_gamemaker and not can_work_from_current_location(character, current_tick):
                raise HTTPException(
                    status_code=400,
                    detail="This character isn't in their home district right now and can't "
                    "work this shift -- come back once they've returned home.",
                )
            already_worked = already_worked_this_tick(open_shift, current_tick)
            if not already_worked:
                start_shift_game(open_shift, current_tick)
            level = job_levels.job_level_for_shifts(character.shifts_completed)
            assert character.job_title is not None
            return WorkStartResponse(
                shift_id=open_shift.id,
                job_title=character.job_title,
                level=level.value,
                already_worked_this_tick=already_worked,
            )

    return router


class GoodPrice(BaseModel):
    good_id: str
    name: str
    price: float
    # Vitals tab feature -- "replenishment values listed... in the
    # market" -- populated straight from content, zero/None for goods
    # that aren't directly consumable (see `content.schemas.Good`).
    hunger_value: float = 0.0
    thirst_value: float = 0.0
    heal_value: float = 0.0
    cook_method: str | None = None
    stock: float | None = None
    """Today's remaining purchasable stock (`MarketPrice.supply`) --
    `None` when it hasn't been priced yet this run (not the same as `0`,
    genuinely sold out). See `market_svc.get_supply`."""


class InventoryItem(BaseModel):
    good_id: str
    name: str
    qty: int


async def _inventory_items(
    session: AsyncSession, content: ContentBundle, character_id: int
) -> list[InventoryItem]:
    rows = await market_svc.list_inventory(session, character_id)
    return [
        InventoryItem(good_id=row.good_id, name=content.goods[row.good_id].name, qty=row.qty)
        for row in rows
        if row.good_id in content.goods
    ]


class MarketStatusResponse(BaseModel):
    prices: list[GoodPrice]
    inventory: list[InventoryItem]


class TradeRequest(BaseModel):
    discord_id: int
    good_id: str
    qty: int


class TradeResponse(BaseModel):
    good_id: str
    good_name: str
    qty: int
    total: float
    caught: bool


def build_market_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The legal half of the Market tab's REST surface: mirrors `/market
    prices|buy|sell` and `/inventory`."""
    router = APIRouter(prefix="/activity/dashboard/market", tags=["dashboard"])

    @router.get("/{character_id}", response_model=MarketStatusResponse)
    async def market_status(character_id: int, discord_id: int) -> MarketStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            good_ids = sorted(set(district.produces) | set(district.imports))
            prices = []
            for good_id in good_ids:
                good = content.goods.get(good_id)
                if good is None:
                    continue
                price = await market_svc.get_price(session, district.id, good)
                stock = await market_svc.get_supply(session, district.id, good_id)
                prices.append(
                    GoodPrice(
                        good_id=good_id,
                        name=good.name,
                        price=price,
                        hunger_value=good.hunger_value,
                        thirst_value=good.thirst_value,
                        heal_value=good.heal_value,
                        cook_method=good.cook_method,
                        stock=stock,
                    )
                )
            inventory = await _inventory_items(session, content, character_id)
        return MarketStatusResponse(prices=prices, inventory=inventory)

    @router.post("/{character_id}/buy", response_model=TradeResponse)
    async def market_buy(character_id: int, body: TradeRequest) -> TradeResponse:
        return await _trade(character_id, body, side="buy")

    @router.post("/{character_id}/sell", response_model=TradeResponse)
    async def market_sell(character_id: int, body: TradeRequest) -> TradeResponse:
        return await _trade(character_id, body, side="sell")

    async def _trade(character_id: int, body: TradeRequest, *, side: str) -> TradeResponse:
        factory = _require_session_factory(session_factory)
        if body.qty <= 0:
            raise HTTPException(status_code=400, detail=error_message("market_invalid_qty"))
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            trade = market_svc.buy if side == "buy" else market_svc.sell
            tick = await _current_tick(session)
            try:
                result = await trade(
                    session,
                    character=character,
                    district=district,
                    goods=content.goods,
                    good_id=body.good_id,
                    qty=body.qty,
                    tick=tick,
                    rng=random.Random(),
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            good_name = content.goods[body.good_id].name
        return TradeResponse(
            good_id=body.good_id,
            good_name=good_name,
            qty=result.qty,
            total=result.total,
            caught=result.caught,
        )

    return router


class BlackMarketStatusResponse(BaseModel):
    trusted: bool
    prices: list[GoodPrice]
    inventory: list[InventoryItem]


def build_blackmarket_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The illicit half of the Market tab's REST surface: mirrors
    `/blackmarket prices|buy|sell`. `prices` never checks trust (neither
    does the bot's own command) -- only `buy`/`sell` do, via
    `blackmarket_svc.check_can_trade`."""
    router = APIRouter(prefix="/activity/dashboard/blackmarket", tags=["dashboard"])

    @router.get("/{character_id}", response_model=BlackMarketStatusResponse)
    async def blackmarket_status(character_id: int, discord_id: int) -> BlackMarketStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            prices = []
            for good_id in district.illicit_produces:
                good = content.goods.get(good_id)
                if good is None:
                    continue
                price = await blackmarket_svc.get_price(session, district.id, good)
                stock = await blackmarket_svc.get_supply(session, district.id, good_id)
                prices.append(GoodPrice(good_id=good_id, name=good.name, price=price, stock=stock))
            trusted = False
            try:
                fence = blackmarket_svc.resolve_fence(district.id, content.npcs)
                current_tick = await _current_tick(session)
                await blackmarket_svc.check_can_trade(session, character, fence, current_tick)
                trusted = True
            except ServiceError:
                trusted = False
            inventory = await _inventory_items(session, content, character_id)
        return BlackMarketStatusResponse(trusted=trusted, prices=prices, inventory=inventory)

    @router.post("/{character_id}/buy", response_model=TradeResponse)
    async def blackmarket_buy(character_id: int, body: TradeRequest) -> TradeResponse:
        return await _trade(character_id, body, side="buy")

    @router.post("/{character_id}/sell", response_model=TradeResponse)
    async def blackmarket_sell(character_id: int, body: TradeRequest) -> TradeResponse:
        return await _trade(character_id, body, side="sell")

    async def _trade(character_id: int, body: TradeRequest, *, side: str) -> TradeResponse:
        factory = _require_session_factory(session_factory)
        if body.qty <= 0:
            raise HTTPException(status_code=400, detail=error_message("market_invalid_qty"))
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            trade = blackmarket_svc.buy if side == "buy" else blackmarket_svc.sell
            tick = await _current_tick(session)
            try:
                result = await trade(
                    session,
                    character=character,
                    district=district,
                    goods=content.goods,
                    npcs=content.npcs,
                    good_id=body.good_id,
                    qty=body.qty,
                    tick=tick,
                    rng=random.Random(),
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            good_name = content.goods[body.good_id].name
        return TradeResponse(
            good_id=body.good_id,
            good_name=good_name,
            qty=result.qty,
            total=result.total,
            caught=result.caught,
        )

    return router


class TravelLocationOption(BaseModel):
    id: str
    name: str


class TravelDistrictOption(BaseModel):
    id: int
    name: str


class TravelStatusResponse(BaseModel):
    character_name: str
    current_district_id: int
    current_district_name: str
    location_id: str | None = None
    location_name: str | None = None
    locations: list[TravelLocationOption]
    districts: list[TravelDistrictOption]
    in_transit: bool
    transit_destination_id: int | None = None


class TravelToLocationRequest(BaseModel):
    discord_id: int
    location_id: str


class TravelToLocationResponse(BaseModel):
    character_name: str
    location_name: str


class TravelToDistrictRequest(BaseModel):
    discord_id: int
    destination_id: int


class TravelToDistrictResponse(BaseModel):
    character_name: str
    destination_district_name: str
    transit_ticks: int


def build_travel_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The Travel tab's REST surface: mirrors `/travel` (both its
    location and cross-district sub-flows, split into two endpoints the
    same way the command itself is split into `_travel_location`/
    `_travel_district`) and `/where` (folded into the status read below
    rather than a separate endpoint -- the dashboard already has
    `location_id`/`location_name` on every status response)."""
    router = APIRouter(prefix="/activity/dashboard/travel", tags=["dashboard"])

    @router.get("/{character_id}", response_model=TravelStatusResponse)
    async def travel_status(character_id: int, discord_id: int) -> TravelStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            location = None
            if character.location_id is not None:
                location = travel_svc.resolve_location(district, character.location_id)
            current_tick = await _current_tick(session)
            in_transit = (
                character.in_transit_until_tick is not None
                and character.in_transit_until_tick > current_tick
            )
            return TravelStatusResponse(
                character_name=character.name,
                current_district_id=district.id,
                current_district_name=district.name,
                location_id=location.id if location is not None else None,
                location_name=location.name if location is not None else None,
                locations=[
                    TravelLocationOption(id=loc.id, name=loc.name) for loc in district.locations
                ],
                districts=[
                    TravelDistrictOption(id=d.id, name=d.name)
                    for d in sorted(content.districts.values(), key=lambda d: d.id)
                    if d.id != district.id
                ],
                in_transit=in_transit,
                transit_destination_id=character.transit_destination_id,
            )

    @router.post("/{character_id}/location", response_model=TravelToLocationResponse)
    async def travel_to_location(
        character_id: int, body: TravelToLocationRequest
    ) -> TravelToLocationResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            current_tick = await _current_tick(session)
            try:
                location = travel_svc.resolve_location(district, body.location_id)
                travel_svc.check_can_travel(
                    character=character, location=location, current_tick=current_tick
                )
            except (NotFound, NotAllowed) as exc:
                raise _http_from_service_error(exc) from exc
            character.location_id = location.id
            placed = travel_svc.place(district, location)
            if placed is not None:
                character.x, character.y = placed
            return TravelToLocationResponse(
                character_name=character.name, location_name=location.name
            )

    @router.post("/{character_id}/district", response_model=TravelToDistrictResponse)
    async def travel_to_district(
        character_id: int, body: TravelToDistrictRequest
    ) -> TravelToDistrictResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            origin_district = content.district(character.current_district_id)
            try:
                travel_svc.check_can_travel_district(
                    character=character,
                    district=origin_district,
                    destination_id=body.destination_id,
                    current_tick=current_tick,
                )
                if travel_svc.should_charge_transport(
                    character, origin_district.id, body.destination_id
                ):
                    await travel_svc.spend_transport(session, character)
            except (NotFound, NotAllowed) as exc:
                raise _http_from_service_error(exc) from exc
            destination_district = content.district(body.destination_id)
            transit_ticks = travel_svc.transit_ticks_for(character)
            if transit_ticks == 0:
                travel_svc.apply_instant_arrival(character, destination_district)
            else:
                character.in_transit_until_tick = current_tick + transit_ticks
                character.transit_destination_id = body.destination_id
                if character.current_district_id == character.district_id:
                    character.away_since_tick = current_tick
            return TravelToDistrictResponse(
                character_name=character.name,
                destination_district_name=destination_district.name,
                transit_ticks=transit_ticks,
            )

    return router


class ResidentSummary(BaseModel):
    name: str
    job_title: str
    location_id: str | None = None
    location_name: str | None = None
    kind: str = "npc"
    """`"npc"` or `"user"` -- the Residents directory's own citizens versus
    other players' characters currently in this district. The frontend's
    `determineStatus()` already prefers an explicit `status` over its own
    location-name heuristic, so `status` below is populated for `"user"`
    rows (computed from real state) and left `None` for `"npc"` rows
    (unchanged: still inferred client-side from location/job)."""
    status: str | None = None
    """`"sleeping"`/`"engaged"`/`"idle"` for a `"user"` row -- see
    `resident_list`'s `_character_status` for how each is decided."""
    opinion_label: str | None = None
    """The viewing character's `RelationshipRow.stance` toward this NPC --
    `"stranger"` (never `None`) when no row exists yet, same default
    `resident_profile`'s own "Opinion of You" already uses. `None` (not
    "stranger") for a `"user"` row -- character-to-character relationships
    aren't tracked the same way, so there's nothing real to show."""
    opinion_score: int | None = None
    """The same relationship's raw `affinity`, for sorting the Social tab's
    table numerically -- `stance` alone is a bucketed label (`hates` ..
    `loves`), not itself an orderable scale a client should try to sort
    alphabetically. `0` (not `None`) alongside a `"stranger"` label when no
    row exists, `None` for a `"user"` row same as `opinion_label`."""
    is_black_market_contact: bool = False
    """Whether this NPC is flagged `black_market_contact: true` in content
    AND the viewer is currently allowed to know it -- staff always, or a
    player whose `opinion_label` with this specific NPC has reached
    `blackmarket.TRUSTED_STANCES` (Likes/Loves), the exact same threshold
    `/blackmarket` itself requires before trading. `False` (never omitted
    or left ambiguous) rather than simply not flagging the row, since the
    fence's identity is otherwise undiscoverable in the game at all --
    nothing else in the dashboard or bot ever surfaces it. Always `False`
    for a `"user"` row."""


class ResidentsResponse(BaseModel):
    district_name: str
    residents: list[ResidentSummary]


class ResidentProfileResponse(BaseModel):
    name: str
    job_title: str
    location_name: str | None = None
    traits: list[str]
    tone: str
    stance: str
    appearance: str
    backstory: str
    is_black_market_contact: bool = False
    """Same reveal rule as `ResidentSummary.is_black_market_contact` --
    staff always, or a friendship stance (Likes/Loves) with this NPC
    specifically."""


class CharacterProfileResponse(BaseModel):
    """Another player's character, as submitted at creation
    (`CreateCharacterRequest`) -- everything here is the same kind of
    public, in-fiction flavor text an NPC's own dossier
    (`ResidentProfileResponse`) already shows anyone who clicks it, just
    for a player's character instead of a district's."""

    name: str
    age: int
    gender: str | None = None
    appearance: str
    backstory: str
    avatar_url: str | None = None
    appearance_layers: dict[str, int] = Field(default_factory=dict)
    job_title: str | None = None
    shift_phase: str | None = None
    district_name: str
    location_name: str | None = None


def build_residents_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Residents tab's REST surface: mirrors `/resident list|where|
    profile`. Unlike the split Discord commands, `list` here already
    includes each resident's current location (an improvement in the same
    spirit as the Crime tab's burgle-targets -- avoiding a second
    request per NPC the dashboard would otherwise need to make).

    `discord_token`/`discord_guild_id`/`staff_role_ids`/`staff_user_ids` back a real (not
    cosmetic) `discord_staff.fetch_is_staff` check in both routes below,
    to decide `is_black_market_contact` -- unlike `/identify`'s own
    `is_staff` (UI-only, re-checked at the actual point of write), this
    one gates real information disclosure: a district's fence NPC is
    otherwise undiscoverable anywhere in the game, so the client can't be
    trusted to decide for itself who staff is."""
    router = APIRouter(prefix="/activity/dashboard/residents", tags=["dashboard"])

    async def _is_staff(discord_id: int) -> bool:
        return await discord_staff.fetch_is_staff(
            discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            staff_role_ids=staff_role_ids,
            staff_user_ids=staff_user_ids,
        )

    async def _resolve_npc(session: AsyncSession, character: Character, name: str) -> Npc:
        npc = (
            await session.execute(
                select(Npc).where(
                    Npc.district_id == character.current_district_id, Npc.name == name
                )
            )
        ).scalar_one_or_none()
        if npc is None:
            raise HTTPException(status_code=404, detail=error_message("resident_not_found"))
        return npc

    async def _resolve_other_character(session: AsyncSession, name: str) -> Character:
        """Character names are globally unique (a case-insensitive unique
        index -- see the migration adding it), so this needs no district
        scoping the way `_resolve_npc` does to disambiguate; the Residents
        list only ever offers a name that's both approved and currently in
        the viewer's own district, but this route re-checks approval itself
        rather than trusting that a stale client-side row still holds."""
        other = (
            await session.execute(
                select(Character).where(
                    Character.name == name,
                    Character.status == CharacterStatus.APPROVED.value,
                )
            )
        ).scalar_one_or_none()
        if other is None:
            raise HTTPException(status_code=404, detail=error_message("resident_not_found"))
        return other

    def _character_status(
        char: Character, *, engaged_character_ids: set[int], locations_by_id: dict[str, Location]
    ) -> str:
        """`"engaged"` wins over location -- a character mid-conversation in
        their own home still reads as talking, not sleeping. Otherwise,
        `"sleeping"` is inferred from standing in a `RESIDENTIAL` location
        (home, an inn) rather than a real "currently asleep" flag: fatigue
        restoration is automatic at the midnight rollover with no lasting
        "asleep" state of its own (see `panem_shared.housing`), so this is
        the closest real signal to "probably resting" the data actually
        offers. Anyone else is `"idle"` -- present in the district, not
        doing anything trackable."""
        if char.id in engaged_character_ids:
            return "engaged"
        location = locations_by_id.get(char.location_id) if char.location_id else None
        if location is not None and location.kind == LocationKind.RESIDENTIAL:
            return "sleeping"
        return "idle"

    @router.get("/{character_id}", response_model=ResidentsResponse)
    async def resident_list(character_id: int, discord_id: int) -> ResidentsResponse:
        is_staff = await _is_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district = content.district(character.current_district_id)
            npcs = (
                (
                    await session.execute(
                        select(Npc)
                        .where(Npc.district_id == character.current_district_id)
                        .order_by(Npc.name)
                    )
                )
                .scalars()
                .all()
            )
            other_characters = (
                (
                    await session.execute(
                        select(Character)
                        .where(
                            Character.current_district_id == character.current_district_id,
                            Character.status == CharacterStatus.APPROVED.value,
                            Character.id != character.id,
                        )
                        .order_by(Character.name)
                    )
                )
                .scalars()
                .all()
            )
            open_scenes = (
                (await session.execute(select(Scene).where(Scene.status == SceneStatus.OPEN.value)))
                .scalars()
                .all()
            )
            engaged_character_ids = {
                cid for scene in open_scenes for cid in scene.participants.get("characters", [])
            }
            all_jobs = await jobs_svc.get_all_jobs(session, content)
            locations_by_id = {loc.id: loc for loc in district.locations}
            # One query for every NPC's relationship with `character`, not
            # one per row -- `relationship_key` always puts the character
            # side first here (`"character" < "npc"` lexicographically, for
            # any ids), so this direct filter is equivalent to looking each
            # one up individually via that key.
            relationship_by_npc_id = {
                row.object_id: row
                for row in (
                    await session.execute(
                        select(RelationshipRow).where(
                            RelationshipRow.subject_kind == OwnerKind.CHARACTER.value,
                            RelationshipRow.subject_id == str(character.id),
                            RelationshipRow.object_kind == OwnerKind.NPC.value,
                        )
                    )
                )
                .scalars()
                .all()
            }
            residents = []
            for npc in npcs:
                job = all_jobs.get(npc.job_id) if npc.job_id else None
                location = locations_by_id.get(npc.location_id) if npc.location_id else None
                relationship = relationship_by_npc_id.get(npc.id)
                stance = relationship.stance if relationship else Stance.STRANGER.value
                authored = content.npcs.get(npc.id)
                is_contact = bool(authored is not None and authored.black_market_contact)
                residents.append(
                    ResidentSummary(
                        name=npc.name,
                        job_title=job.title if job else "Unemployed",
                        location_id=npc.location_id,
                        location_name=location.name if location is not None else None,
                        kind="npc",
                        opinion_label=stance,
                        opinion_score=relationship.affinity if relationship else 0,
                        is_black_market_contact=is_contact
                        and (is_staff or stance in blackmarket_svc.TRUSTED_STANCES),
                    )
                )
            for other in other_characters:
                location = locations_by_id.get(other.location_id) if other.location_id else None
                residents.append(
                    ResidentSummary(
                        name=other.name,
                        job_title=other.job_title or "Unemployed",
                        location_id=other.location_id,
                        location_name=location.name if location is not None else None,
                        kind="user",
                        status=_character_status(
                            other,
                            engaged_character_ids=engaged_character_ids,
                            locations_by_id=locations_by_id,
                        ),
                    )
                )
        return ResidentsResponse(district_name=district.name, residents=residents)

    @router.get("/{character_id}/{resident_name}", response_model=ResidentProfileResponse)
    async def resident_profile(
        character_id: int, resident_name: str, discord_id: int
    ) -> ResidentProfileResponse:
        is_staff = await _is_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            npc = await _resolve_npc(session, character, resident_name)
            job = await jobs_svc.get_job(session, content, npc.job_id) if npc.job_id else None
            job_name = job.title if job else "Unemployed"

            key = relationship_key(
                (OwnerKind.CHARACTER.value, str(character.id)), (OwnerKind.NPC.value, npc.id)
            )
            relationship = await session.get(RelationshipRow, key)
            stance = relationship.stance if relationship is not None else "stranger"

            district = content.district(character.current_district_id)
            location = next((loc for loc in district.locations if loc.id == npc.location_id), None)
            tone = npc.speech_style.get("tone", "unknown") if npc.speech_style else "unknown"
            authored = content.npcs.get(npc.id)
            appearance = npc.appearance_override or (authored.appearance if authored else "")
            backstory = npc.backstory_override or (authored.backstory if authored else "")
            is_contact = bool(authored is not None and authored.black_market_contact)
        return ResidentProfileResponse(
            name=npc.name,
            job_title=job_name,
            location_name=location.name if location is not None else None,
            traits=list(npc.traits),
            tone=tone,
            stance=stance,
            appearance=appearance,
            backstory=backstory,
            is_black_market_contact=is_contact
            and (is_staff or stance in blackmarket_svc.TRUSTED_STANCES),
        )

    @router.get("/{character_id}/character/{other_name}", response_model=CharacterProfileResponse)
    async def character_profile(
        character_id: int, other_name: str, discord_id: int
    ) -> CharacterProfileResponse:
        """The player-character counterpart to `resident_profile` above --
        everything a player submitted about their character at creation,
        for the Social tab's dossier modal to show when a "user" row (not
        an NPC) is clicked."""
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            other = await _resolve_other_character(session, other_name)
            other_district = content.district(other.current_district_id)
            location = next(
                (loc for loc in other_district.locations if loc.id == other.location_id), None
            )
        return CharacterProfileResponse(
            name=other.name,
            age=other.age,
            gender=other.gender,
            appearance=other.appearance,
            backstory=other.backstory,
            avatar_url=other.avatar_url,
            appearance_layers=layers_svc.sanitize_stored_selection(other.appearance_layers),
            job_title=other.job_title,
            shift_phase=other.shift_phase,
            district_name=other_district.name,
            location_name=location.name if location is not None else None,
        )

    return router


class SocialStatusResponse(BaseModel):
    in_scene: bool
    scene_kind: str | None = None
    scene_title: str | None = None
    location_name: str | None = None
    participant_character_names: list[str] = []
    participant_npc_names: list[str] = []
    discord_thread_url: str | None = None


def build_social_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_guild_id: int,
) -> APIRouter:
    """The Social tab's REST surface -- read-only + deep link, per the
    user's own choice on `/talk`/`/engage`/`/scene`: building full
    interactivity for these would need a dashboard -> Redis ->
    `panem_bot` relay (only the bot process holds a token and can
    post/create Discord threads), which is out of scope here. This just
    shows a character's current open scene (an `/engage`/`/talk`
    engagement or a `/scene`) and a "Continue in Discord" link back to
    the real thread -- no write actions."""
    router = APIRouter(prefix="/activity/dashboard/social", tags=["dashboard"])

    @router.get("/{character_id}", response_model=SocialStatusResponse)
    async def social_status(character_id: int, discord_id: int) -> SocialStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            open_scenes = (
                (await session.execute(select(Scene).where(Scene.status == SceneStatus.OPEN.value)))
                .scalars()
                .all()
            )
            scene = next(
                (s for s in open_scenes if character.id in s.participants.get("characters", [])),
                None,
            )
            if scene is None:
                return SocialStatusResponse(in_scene=False)

            char_rows = (
                await session.execute(
                    select(Character.name).where(
                        Character.id.in_(scene.participants.get("characters", []))
                    )
                )
            ).scalars()
            npc_rows = (
                await session.execute(
                    select(Npc.name).where(Npc.id.in_(scene.participants.get("npcs", [])))
                )
            ).scalars()
            district = content.district(scene.district_id)
            location = next(
                (loc for loc in district.locations if loc.id == scene.location_id), None
            )
            thread_url = (
                f"https://discord.com/channels/{discord_guild_id}/{scene.thread_id}"
                if discord_guild_id
                else None
            )
            return SocialStatusResponse(
                in_scene=True,
                scene_kind=scene.kind,
                scene_title=scene.title,
                location_name=location.name if location is not None else None,
                participant_character_names=sorted(char_rows),
                participant_npc_names=sorted(npc_rows),
                discord_thread_url=thread_url,
            )

    return router


class PayRequest(BaseModel):
    discord_id: int
    target: str
    amount: int


class PayResponse(BaseModel):
    sender_money: int
    recipient_name: str


def build_pay_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    """`/pay`'s dashboard equivalent -- instant, no confirmation, same
    trust level as the bot command."""
    router = APIRouter(prefix="/activity/dashboard/pay", tags=["dashboard"])

    @router.post("/{character_id}", response_model=PayResponse)
    async def pay(character_id: int, body: PayRequest) -> PayResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            sender = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            recipient = (
                await session.execute(select(Character).where(Character.name == body.target))
            ).scalar_one_or_none()
            if recipient is None:
                raise HTTPException(status_code=404, detail=error_message("character_not_found"))
            try:
                pay_svc.pay(sender, recipient, body.amount)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return PayResponse(sender_money=sender.money, recipient_name=recipient.name)

    return router


class TradeSummary(BaseModel):
    id: int
    initiator_character_id: int
    initiator_name: str
    recipient_character_id: int
    recipient_name: str
    give_good_id: str | None = None
    give_qty: int | None = None
    give_money: int
    want_good_id: str | None = None
    want_qty: int | None = None
    want_money: int
    status: str
    # "incoming" for the requesting character's own pending offers to
    # respond to, "outgoing" for ones they sent themselves -- the
    # dashboard's Trade panel splits the pending list on this.
    direction: str


class TradeListResponse(BaseModel):
    trades: list[TradeSummary]


class TradeOfferRequest(BaseModel):
    discord_id: int
    target: str
    give_good_id: str | None = None
    give_qty: int | None = None
    give_money: int = 0
    want_good_id: str | None = None
    want_qty: int | None = None
    want_money: int = 0


class TradeActionRequest(BaseModel):
    discord_id: int


def _trade_summary(
    trade: Trade, *, initiator_name: str, recipient_name: str, viewer_id: int
) -> TradeSummary:
    return TradeSummary(
        id=trade.id,
        initiator_character_id=trade.initiator_character_id,
        initiator_name=initiator_name,
        recipient_character_id=trade.recipient_character_id,
        recipient_name=recipient_name,
        give_good_id=trade.give_good_id,
        give_qty=trade.give_qty,
        give_money=trade.give_money,
        want_good_id=trade.want_good_id,
        want_qty=trade.want_qty,
        want_money=trade.want_money,
        status=trade.status,
        direction="outgoing" if trade.initiator_character_id == viewer_id else "incoming",
    )


def build_trade_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    """`/trade`'s dashboard equivalent -- mirrors the bot's offer/accept/
    decline/cancel flow 1:1. Unlike the bot (which DMs the recipient an
    Accept/Decline view), the dashboard has no push channel of its own,
    so the recipient discovers a pending offer by checking `.../list`
    themselves -- the same "poll, don't push" posture `build_social_
    router`'s read-only Engagement panel already has."""
    router = APIRouter(prefix="/activity/dashboard/trade", tags=["dashboard"])

    @router.get("/{character_id}/list", response_model=TradeListResponse)
    async def list_trades(character_id: int, discord_id: int) -> TradeListResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            rows = (
                await session.execute(
                    select(Trade).where(
                        Trade.status == TradeStatus.PENDING.value,
                        (Trade.initiator_character_id == character.id)
                        | (Trade.recipient_character_id == character.id),
                    )
                )
            ).scalars()
            summaries = []
            for trade in rows:
                initiator = await session.get(Character, trade.initiator_character_id)
                recipient = await session.get(Character, trade.recipient_character_id)
                summaries.append(
                    _trade_summary(
                        trade,
                        initiator_name=initiator.name if initiator else "?",
                        recipient_name=recipient.name if recipient else "?",
                        viewer_id=character.id,
                    )
                )
            return TradeListResponse(trades=summaries)

    @router.post("/{character_id}/offer", response_model=TradeSummary)
    async def offer_trade(character_id: int, body: TradeOfferRequest) -> TradeSummary:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            initiator = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            recipient = (
                await session.execute(select(Character).where(Character.name == body.target))
            ).scalar_one_or_none()
            if recipient is None:
                raise HTTPException(status_code=404, detail=error_message("character_not_found"))
            try:
                trades_svc.check_can_trade(initiator, recipient)
                trades_svc.validate_offer(
                    initiator=initiator,
                    give_good_id=body.give_good_id,
                    give_qty=body.give_qty,
                    give_money=body.give_money,
                    want_good_id=body.want_good_id,
                    want_qty=body.want_qty,
                    want_money=body.want_money,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            trade = Trade(
                initiator_character_id=initiator.id,
                recipient_character_id=recipient.id,
                give_good_id=body.give_good_id,
                give_qty=body.give_qty,
                give_money=body.give_money,
                want_good_id=body.want_good_id,
                want_qty=body.want_qty,
                want_money=body.want_money,
                status=TradeStatus.PENDING.value,
            )
            session.add(trade)
            await session.flush()
            return _trade_summary(
                trade,
                initiator_name=initiator.name,
                recipient_name=recipient.name,
                viewer_id=initiator.id,
            )

    async def _resolve_trade_and_character(
        session: AsyncSession, *, discord_id: int, character_id: int, trade_id: int
    ) -> tuple[Trade, Character]:
        character = await _resolve_owned_character(
            session, discord_id=discord_id, character_id=character_id
        )
        trade = await session.get(Trade, trade_id)
        if trade is None:
            raise HTTPException(status_code=404, detail=error_message("trade_not_found"))
        return trade, character

    @router.post("/{character_id}/{trade_id}/accept", response_model=TradeSummary)
    async def accept_trade_route(
        character_id: int, trade_id: int, body: TradeActionRequest
    ) -> TradeSummary:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            trade, character = await _resolve_trade_and_character(
                session, discord_id=body.discord_id, character_id=character_id, trade_id=trade_id
            )
            if trade.recipient_character_id != character.id:
                raise HTTPException(status_code=404, detail=error_message("trade_not_found"))
            initiator = await session.get(Character, trade.initiator_character_id)
            if initiator is None:
                raise HTTPException(status_code=404, detail=error_message("character_not_found"))
            try:
                await trades_svc.accept_trade(
                    session,
                    trade=trade,
                    initiator=initiator,
                    recipient=character,
                    now=dt.datetime.now(dt.UTC),
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return _trade_summary(
                trade,
                initiator_name=initiator.name,
                recipient_name=character.name,
                viewer_id=character.id,
            )

    @router.post("/{character_id}/{trade_id}/decline", response_model=TradeSummary)
    async def decline_trade_route(
        character_id: int, trade_id: int, body: TradeActionRequest
    ) -> TradeSummary:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            trade, character = await _resolve_trade_and_character(
                session, discord_id=body.discord_id, character_id=character_id, trade_id=trade_id
            )
            if trade.recipient_character_id != character.id:
                raise HTTPException(status_code=404, detail=error_message("trade_not_found"))
            try:
                trades_svc.decline_trade(trade, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            initiator = await session.get(Character, trade.initiator_character_id)
            return _trade_summary(
                trade,
                initiator_name=initiator.name if initiator else "?",
                recipient_name=character.name,
                viewer_id=character.id,
            )

    @router.post("/{character_id}/{trade_id}/cancel", response_model=TradeSummary)
    async def cancel_trade_route(
        character_id: int, trade_id: int, body: TradeActionRequest
    ) -> TradeSummary:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            trade, character = await _resolve_trade_and_character(
                session, discord_id=body.discord_id, character_id=character_id, trade_id=trade_id
            )
            if trade.initiator_character_id != character.id:
                raise HTTPException(status_code=404, detail=error_message("trade_not_found"))
            try:
                trades_svc.cancel_trade(trade, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            recipient = await session.get(Character, trade.recipient_character_id)
            return _trade_summary(
                trade,
                initiator_name=character.name,
                recipient_name=recipient.name if recipient else "?",
                viewer_id=character.id,
            )

    return router


class HousingListing(BaseModel):
    id: int
    kind: str
    tier: str
    complex_id: str | None = None
    price: float
    price_label: str  # "sale" | "night" | "day_rent"


class HousingOwnedProperty(BaseModel):
    id: int
    kind: str
    tier: str
    district_id: int
    district_name: str
    for_sale: bool
    asking_price: float | None = None
    mortgage_principal: float
    mortgage_payment: float
    mortgage_missed_payments: int
    has_open_auction: bool


class HousingMortgageTerms(BaseModel):
    """The constants behind `panem_shared.housing.financed_purchase_terms`/
    `apply_refinance`, sent down so the Housing tab can explain the real
    numbers instead of the client hardcoding a copy that could drift."""

    down_payment_pct: float
    interest_rate: float
    term_days: int
    max_ltv: float
    misses_to_foreclose: int


class HousingStatusResponse(BaseModel):
    character_name: str
    fatigue: float
    home_property_id: int | None = None
    home_kind: str | None = None
    home_district_id: int | None = None
    home_district_name: str | None = None
    owned: list[HousingOwnedProperty]
    listings: list[HousingListing]
    mortgage_terms: HousingMortgageTerms


class HousingBuyRequest(BaseModel):
    discord_id: int
    financed: bool = False


class HousingBuyResponse(BaseModel):
    property_id: int
    kind: str
    price: int
    financed: bool
    down_payment: int | None = None
    payment: int | None = None


class HousingBuyComplexRequest(BaseModel):
    discord_id: int
    complex_id: str


class HousingBuyComplexResponse(BaseModel):
    complex_id: str
    units: int
    price: int


class HousingRefinanceRequest(BaseModel):
    discord_id: int
    amount: float


class HousingRefinanceResponse(BaseModel):
    property_id: int
    amount: int
    payment: int


class HousingSellRequest(BaseModel):
    discord_id: int
    price: float | None = None


class HousingSellResponse(BaseModel):
    property_id: int
    for_sale: bool
    price: int | None = None


class HousingRentOutRequest(BaseModel):
    discord_id: int
    price: float


class HousingRentOutResponse(BaseModel):
    property_id: int
    price: int


class HousingAuctionStartRequest(BaseModel):
    discord_id: int
    minimum_bid: float


class HousingAuctionStartResponse(BaseModel):
    property_id: int
    minimum_bid: int


class HousingAuctionBidRequest(BaseModel):
    discord_id: int
    amount: float


class HousingAuctionBidResponse(BaseModel):
    property_id: int
    amount: int


class HousingRentRequest(BaseModel):
    discord_id: int


class HousingRentResponse(BaseModel):
    property_id: int
    price: int


class HousingMoveOutRequest(BaseModel):
    discord_id: int


class HousingMoveOutResponse(BaseModel):
    character_name: str


class HousingInnStayRequest(BaseModel):
    discord_id: int


class HousingInnStayResponse(BaseModel):
    property_id: int
    price: int


def build_housing_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The Housing tab's REST surface: mirrors every `/housing`
    subcommand. There's no `/sleep` route anymore -- fatigue restores
    automatically at the midnight sim-day rollover based on housing
    status (`panem_shared.housing.apply_nightly_fatigue_restoration`);
    `inn-stay` here just pays for the night and stamps `Character.
    last_inn_stay_tick` so that night's restoration counts it. Unlike
    the split Discord commands (each its own `character`/`property_id`
    pair typed by hand), every write here targets `{property_id}` in the
    URL path the same way the Jail/Crime/Market routers already do --
    `property_id` is exactly the id `/activity/dashboard/housing/
    {character_id}`'s own listing already returns, so the dashboard
    never needs a separate autocomplete step."""
    router = APIRouter(prefix="/activity/dashboard/housing", tags=["dashboard"])

    def _listing(property_: Property, buyer: Character) -> HousingListing:
        price = round(housing_svc.quoted_price(property_, buyer), 2)
        label = "sale"
        if property_.kind == PropertyKind.INN.value:
            label = "night"
        elif property_.kind == PropertyKind.APARTMENT.value:
            label = "day_rent"
        return HousingListing(
            id=property_.id,
            kind=property_.kind,
            tier=property_.tier,
            complex_id=property_.complex_id,
            price=price,
            price_label=label,
        )

    async def _owned_property(
        session: AsyncSession, property_id: int, *, discord_id: int, character_id: int
    ) -> tuple[Character, Property]:
        character = await _resolve_owned_character(
            session, discord_id=discord_id, character_id=character_id
        )
        property_ = await session.get(Property, property_id)
        if property_ is None:
            raise HTTPException(status_code=404, detail=error_message("housing_not_found"))
        return character, property_

    @router.get("/{character_id}", response_model=HousingStatusResponse)
    async def housing_status(character_id: int, discord_id: int) -> HousingStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            home_property = None
            if character.housing_property_id is not None:
                home_property = await session.get(Property, character.housing_property_id)

            owned_rows = (
                (
                    await session.execute(
                        select(Property).where(
                            Property.owner_kind == OwnerKind.CHARACTER.value,
                            Property.owner_id == character.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            open_auction_property_ids = set(
                (
                    await session.execute(
                        select(PropertyAuction.property_id).where(PropertyAuction.status == "open")
                    )
                )
                .scalars()
                .all()
            )
            owned = [
                HousingOwnedProperty(
                    id=p.id,
                    kind=p.kind,
                    tier=p.tier,
                    district_id=p.district_id,
                    district_name=content.districts[p.district_id].name,
                    for_sale=p.for_sale,
                    asking_price=p.asking_price,
                    mortgage_principal=round(p.mortgage_principal, 2),
                    mortgage_payment=round(p.mortgage_payment, 2),
                    mortgage_missed_payments=p.mortgage_missed_payments,
                    has_open_auction=p.id in open_auction_property_ids,
                )
                for p in sorted(owned_rows, key=lambda p: p.id)
            ]

            leased_unit_ids = select(ApartmentLease.property_id)
            rows = (
                (
                    await session.execute(
                        select(Property).where(
                            Property.district_id == character.current_district_id,
                            (
                                (Property.kind != PropertyKind.APARTMENT.value)
                                & Property.for_sale.is_(True)
                            )
                            | (
                                (Property.kind == PropertyKind.APARTMENT.value)
                                & Property.id.not_in(leased_unit_ids)
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
            listings = [
                _listing(p, character) for p in sorted(rows, key=lambda p: (p.kind, p.tier, p.id))
            ]
            return HousingStatusResponse(
                character_name=character.name,
                fatigue=round(character.fatigue, 1),
                home_property_id=home_property.id if home_property is not None else None,
                home_kind=home_property.kind if home_property is not None else None,
                home_district_id=(home_property.district_id if home_property is not None else None),
                home_district_name=(
                    content.districts[home_property.district_id].name
                    if home_property is not None
                    else None
                ),
                owned=owned,
                listings=listings,
                mortgage_terms=HousingMortgageTerms(
                    down_payment_pct=constants.MORTGAGE_DOWN_PAYMENT_PCT,
                    interest_rate=constants.MORTGAGE_INTEREST_RATE,
                    term_days=constants.MORTGAGE_TERM_TICKS_DEFAULT // constants.TICKS_PER_DAY,
                    max_ltv=constants.MORTGAGE_MAX_LTV,
                    misses_to_foreclose=constants.MORTGAGE_MISSES_TO_FORECLOSE,
                ),
            )

    @router.post("/{character_id}/{property_id}/buy", response_model=HousingBuyResponse)
    async def buy(
        character_id: int, property_id: int, body: HousingBuyRequest
    ) -> HousingBuyResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            try:
                housing_svc.check_can_buy_property(character=character, property_=property_)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            price = round(housing_svc.quoted_price(property_, character))
            current_tick = await _current_tick(session)
            is_financed = body.financed and property_.kind == PropertyKind.HOUSE.value

            down_payment = None
            payment = None
            if is_financed:
                terms = housing_svc.financed_purchase_terms(price)
                down_payment = round(terms.down_payment)
                if character.money < down_payment:
                    raise HTTPException(
                        status_code=400, detail=error_message("housing_down_payment_too_much")
                    )
                character.money -= down_payment
                property_.mortgage_principal = terms.principal
                property_.mortgage_payment = terms.payment
                property_.mortgage_next_due_tick = (
                    current_tick + constants.MORTGAGE_PAYMENT_INTERVAL_TICKS
                )
                property_.mortgage_missed_payments = 0
                payment = round(property_.mortgage_payment)
            else:
                if character.money < price:
                    raise HTTPException(
                        status_code=400, detail=error_message("housing_insufficient_funds")
                    )
                character.money -= price

            property_.owner_kind = OwnerKind.CHARACTER.value
            property_.owner_id = character.id
            property_.for_sale = False
            property_.asking_price = None
            if property_.kind == PropertyKind.HOUSE.value:
                character.housing_property_id = property_.id
            elif property_.kind == PropertyKind.INN.value:
                property_.mortgage_payment = constants.INN_DAILY_MAINTENANCE_COST
                property_.mortgage_next_due_tick = (
                    current_tick + constants.MORTGAGE_PAYMENT_INTERVAL_TICKS
                )
                property_.mortgage_missed_payments = 0

            return HousingBuyResponse(
                property_id=property_.id,
                kind=property_.kind,
                price=price,
                financed=is_financed,
                down_payment=down_payment,
                payment=payment,
            )

    @router.post(
        "/{character_id}/complex/{complex_id}/buy", response_model=HousingBuyComplexResponse
    )
    async def buy_complex(
        character_id: int, complex_id: str, body: HousingBuyComplexRequest
    ) -> HousingBuyComplexResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            units = (
                (await session.execute(select(Property).where(Property.complex_id == complex_id)))
                .scalars()
                .all()
            )
            try:
                housing_svc.check_can_buy_complex(character=character, units=list(units))
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            price = round(housing_svc.complex_purchase_price(list(units)))
            if character.money < price:
                raise HTTPException(
                    status_code=400, detail=error_message("housing_insufficient_funds")
                )
            character.money -= price
            for unit in units:
                unit.owner_kind = OwnerKind.CHARACTER.value
                unit.owner_id = character.id
            return HousingBuyComplexResponse(complex_id=complex_id, units=len(units), price=price)

    @router.post("/{character_id}/{property_id}/refinance", response_model=HousingRefinanceResponse)
    async def refinance(
        character_id: int, property_id: int, body: HousingRefinanceRequest
    ) -> HousingRefinanceResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            try:
                housing_svc.check_can_refinance(
                    character=character, property_=property_, amount=body.amount
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            current_tick = await _current_tick(session)
            payment = round(housing_svc.apply_refinance(property_, body.amount, tick=current_tick))
            character.money += round(body.amount)
            return HousingRefinanceResponse(
                property_id=property_.id, amount=round(body.amount), payment=payment
            )

    @router.post("/{character_id}/{property_id}/sell", response_model=HousingSellResponse)
    async def sell(
        character_id: int, property_id: int, body: HousingSellRequest
    ) -> HousingSellResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            try:
                housing_svc.check_owns_property(character=character, property_=property_)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            if body.price is None:
                property_.for_sale = False
                property_.asking_price = None
            else:
                property_.for_sale = True
                property_.asking_price = body.price
            return HousingSellResponse(
                property_id=property_.id,
                for_sale=property_.for_sale,
                price=round(body.price) if body.price is not None else None,
            )

    @router.post("/{character_id}/{property_id}/rent-out", response_model=HousingRentOutResponse)
    async def rent_out(
        character_id: int, property_id: int, body: HousingRentOutRequest
    ) -> HousingRentOutResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            if property_.kind != PropertyKind.APARTMENT.value:
                raise HTTPException(
                    status_code=400, detail=error_message("housing_not_an_apartment")
                )
            try:
                housing_svc.check_owns_property(character=character, property_=property_)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            existing_lease = (
                await session.execute(
                    select(ApartmentLease).where(ApartmentLease.property_id == property_id)
                )
            ).scalar_one_or_none()
            if existing_lease is not None:
                raise HTTPException(
                    status_code=400, detail=error_message("housing_unit_already_leased")
                )

            property_.asking_price = body.price
            return HousingRentOutResponse(property_id=property_.id, price=round(body.price))

    @router.post(
        "/{character_id}/{property_id}/auction-start",
        response_model=HousingAuctionStartResponse,
    )
    async def auction_start(
        character_id: int, property_id: int, body: HousingAuctionStartRequest
    ) -> HousingAuctionStartResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            existing_auction = (
                await session.execute(
                    select(PropertyAuction).where(
                        PropertyAuction.property_id == property_id,
                        PropertyAuction.status == "open",
                    )
                )
            ).scalar_one_or_none()
            try:
                housing_svc.check_can_start_auction(
                    character=character, property_=property_, existing_auction=existing_auction
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            current_tick = await _current_tick(session)
            session.add(
                PropertyAuction(
                    property_id=property_.id,
                    seller_kind=OwnerKind.CHARACTER.value,
                    seller_id=character.id,
                    minimum_bid=body.minimum_bid,
                    ends_at_tick=current_tick + constants.AUCTION_DURATION_TICKS_DEFAULT,
                    status="open",
                )
            )
            property_.for_sale = False
            return HousingAuctionStartResponse(
                property_id=property_.id, minimum_bid=round(body.minimum_bid)
            )

    @router.post(
        "/{character_id}/{property_id}/auction-bid", response_model=HousingAuctionBidResponse
    )
    async def auction_bid(
        character_id: int, property_id: int, body: HousingAuctionBidRequest
    ) -> HousingAuctionBidResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            auction = (
                await session.execute(
                    select(PropertyAuction).where(
                        PropertyAuction.property_id == property_id,
                        PropertyAuction.status == "open",
                    )
                )
            ).scalar_one_or_none()
            if auction is None:
                raise HTTPException(
                    status_code=404, detail=error_message("housing_auction_not_found")
                )
            try:
                housing_svc.check_can_bid(character=character, auction=auction, amount=body.amount)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            auction.current_bid = body.amount
            auction.current_bidder_id = character.id
            return HousingAuctionBidResponse(property_id=property_id, amount=round(body.amount))

    @router.post("/{character_id}/{property_id}/rent", response_model=HousingRentResponse)
    async def rent(
        character_id: int, property_id: int, body: HousingRentRequest
    ) -> HousingRentResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, property_ = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            existing_lease = (
                await session.execute(
                    select(ApartmentLease).where(ApartmentLease.property_id == property_id)
                )
            ).scalar_one_or_none()
            try:
                housing_svc.check_can_rent(
                    character=character, property_=property_, existing_lease=existing_lease
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            landlord = (
                await session.get(Character, property_.owner_id)
                if property_.owner_kind == OwnerKind.CHARACTER.value
                else None
            )
            rent_price = round(housing_svc.quoted_price(property_, character, seller=landlord))
            current_tick = await _current_tick(session)
            session.add(
                ApartmentLease(
                    property_id=property_.id,
                    tenant_character_id=character.id,
                    rent_price=rent_price,
                    started_tick=current_tick,
                    next_rent_due_tick=current_tick + constants.TICKS_PER_DAY,
                )
            )
            character.housing_property_id = property_.id
            return HousingRentResponse(property_id=property_.id, price=rent_price)

    @router.post("/{character_id}/move-out", response_model=HousingMoveOutResponse)
    async def move_out(character_id: int, body: HousingMoveOutRequest) -> HousingMoveOutResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            if character.housing_property_id is None:
                raise HTTPException(status_code=400, detail=error_message("housing_no_home"))
            lease = (
                await session.execute(
                    select(ApartmentLease).where(ApartmentLease.tenant_character_id == character.id)
                )
            ).scalar_one_or_none()
            if lease is None:
                raise HTTPException(status_code=400, detail=error_message("housing_not_a_tenant"))
            await session.delete(lease)
            character.housing_property_id = None
            return HousingMoveOutResponse(character_name=character.name)

    @router.post("/{character_id}/{property_id}/inn-stay", response_model=HousingInnStayResponse)
    async def inn_stay(
        character_id: int, property_id: int, body: HousingInnStayRequest
    ) -> HousingInnStayResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character, inn = await _owned_property(
                session, property_id, discord_id=body.discord_id, character_id=character_id
            )
            if inn.kind != PropertyKind.INN.value:
                raise HTTPException(status_code=400, detail=error_message("housing_not_an_inn"))

            owner = (
                await session.get(Character, inn.owner_id)
                if inn.owner_kind == OwnerKind.CHARACTER.value
                else None
            )
            price = round(housing_svc.quoted_price(inn, character, seller=owner))
            if character.money < price:
                raise HTTPException(
                    status_code=400, detail=error_message("housing_insufficient_funds")
                )

            character.money -= price
            if owner is not None:
                owner.money += price
            character.last_inn_stay_tick = await _current_tick(session)
            character.hunger = max(
                constants.HUNGER_MIN, character.hunger - constants.HUNGER_DECREASE_MET
            )
            return HousingInnStayResponse(property_id=inn.id, price=price)

    return router


ENTERTAINMENT_LABELS: dict[str, str] = {
    "minesweeper": "Minesweeper",
    "snake": "Snake",
    "connect4": "Connect Four",
    "coinflip": "Coin Flip",
    "poison": "Pick Your Poison",
    "solitaire": "Solitaire",
}


class VitalsConsumable(BaseModel):
    good_id: str
    name: str
    qty: int
    hunger_value: float = 0.0
    thirst_value: float = 0.0
    heal_value: float = 0.0
    fatigue_value: float = 0.0
    cook_method: str | None = None


class VitalsEntertainmentOption(BaseModel):
    game_id: str
    label: str
    sanity_value: float


class VitalsStatusResponse(BaseModel):
    hunger: float
    thirst: float
    sanity: float
    fatigue: float
    health: float
    edible: list[VitalsConsumable]
    drinkable: list[VitalsConsumable]
    healable: list[VitalsConsumable]
    fatigueable: list[VitalsConsumable]
    entertainment: list[VitalsEntertainmentOption]


class VitalsEatRequest(BaseModel):
    discord_id: int
    good_id: str
    bonus: bool = False


class VitalsEatResponse(BaseModel):
    good_id: str
    good_name: str
    hunger: float


class VitalsDrinkRequest(BaseModel):
    discord_id: int
    good_id: str


class VitalsDrinkResponse(BaseModel):
    good_id: str
    good_name: str
    thirst: float


class VitalsHealRequest(BaseModel):
    discord_id: int
    good_id: str


class VitalsHealResponse(BaseModel):
    good_id: str
    good_name: str
    health: float


class VitalsEnergizeRequest(BaseModel):
    discord_id: int
    good_id: str


class VitalsEnergizeResponse(BaseModel):
    good_id: str
    good_name: str
    fatigue: float


class VitalsEntertainRequest(BaseModel):
    discord_id: int
    game_id: str


class VitalsEntertainResponse(BaseModel):
    game_id: str
    sanity: float


def build_vitals_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The Vitals tab's REST surface: eat/drink/heal/energize/entertain,
    inventory-gated per `panem_shared.sustenance`'s rewrite (see that
    module's docstring). There's no sleep route anymore -- fatigue
    restores automatically at the midnight sim-day rollover based on
    housing status (`panem_shared.housing.
    apply_nightly_fatigue_restoration`); `energize` (a stimulant good
    like coffee or tea) is the only proactive way to push it higher than
    that, on top of it."""
    router = APIRouter(prefix="/activity/dashboard/vitals", tags=["dashboard"])

    def _consumable(row: Inventory, good: Good) -> VitalsConsumable:
        return VitalsConsumable(
            good_id=good.id,
            name=good.name,
            qty=row.qty,
            hunger_value=good.hunger_value,
            thirst_value=good.thirst_value,
            heal_value=good.heal_value,
            fatigue_value=good.fatigue_value,
            cook_method=good.cook_method,
        )

    @router.get("/{character_id}/status", response_model=VitalsStatusResponse)
    async def vitals_status(character_id: int, discord_id: int) -> VitalsStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            pairs = await sustenance_svc.owned_consumables(session, character, content.goods)
            edible = [_consumable(row, good) for row, good in pairs if good.hunger_value > 0]
            drinkable = [_consumable(row, good) for row, good in pairs if good.thirst_value > 0]
            healable = [_consumable(row, good) for row, good in pairs if good.heal_value > 0]
            fatigueable = [_consumable(row, good) for row, good in pairs if good.fatigue_value > 0]
            entertainment = [
                VitalsEntertainmentOption(
                    game_id=game_id,
                    label=ENTERTAINMENT_LABELS.get(game_id, game_id.title()),
                    sanity_value=sanity_value,
                )
                for game_id, sanity_value in constants.ENTERTAINMENT_SANITY_VALUES.items()
            ]
        return VitalsStatusResponse(
            hunger=round(character.hunger, 1),
            thirst=round(character.thirst, 1),
            sanity=round(character.sanity, 1),
            fatigue=round(character.fatigue, 1),
            health=round(character.health, 1),
            edible=edible,
            drinkable=drinkable,
            healable=healable,
            fatigueable=fatigueable,
            entertainment=entertainment,
        )

    @router.post("/{character_id}/eat", response_model=VitalsEatResponse)
    async def vitals_eat(character_id: int, body: VitalsEatRequest) -> VitalsEatResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            good = content.goods.get(body.good_id)
            if good is None:
                raise HTTPException(status_code=404, detail=error_message("good_not_edible"))
            current_tick = await _current_tick(session)
            try:
                hunger = await sustenance_svc.eat(
                    session, character, good, current_tick, bonus=body.bonus
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return VitalsEatResponse(good_id=good.id, good_name=good.name, hunger=round(hunger, 1))

    @router.post("/{character_id}/drink", response_model=VitalsDrinkResponse)
    async def vitals_drink(character_id: int, body: VitalsDrinkRequest) -> VitalsDrinkResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            good = content.goods.get(body.good_id)
            if good is None:
                raise HTTPException(status_code=404, detail=error_message("good_not_drinkable"))
            current_tick = await _current_tick(session)
            try:
                thirst = await sustenance_svc.drink(session, character, good, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return VitalsDrinkResponse(good_id=good.id, good_name=good.name, thirst=round(thirst, 1))

    @router.post("/{character_id}/heal", response_model=VitalsHealResponse)
    async def vitals_heal(character_id: int, body: VitalsHealRequest) -> VitalsHealResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            good = content.goods.get(body.good_id)
            if good is None:
                raise HTTPException(status_code=404, detail=error_message("good_not_healing"))
            current_tick = await _current_tick(session)
            try:
                health = await sustenance_svc.heal(session, character, good, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return VitalsHealResponse(good_id=good.id, good_name=good.name, health=round(health, 1))

    @router.post("/{character_id}/energize", response_model=VitalsEnergizeResponse)
    async def vitals_energize(
        character_id: int, body: VitalsEnergizeRequest
    ) -> VitalsEnergizeResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            good = content.goods.get(body.good_id)
            if good is None:
                raise HTTPException(status_code=404, detail=error_message("good_not_energizing"))
            current_tick = await _current_tick(session)
            try:
                fatigue = await sustenance_svc.restore_fatigue(
                    session, character, good, current_tick
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return VitalsEnergizeResponse(
            good_id=good.id, good_name=good.name, fatigue=round(fatigue, 1)
        )

    @router.post("/{character_id}/entertain", response_model=VitalsEntertainResponse)
    async def vitals_entertain(
        character_id: int, body: VitalsEntertainRequest
    ) -> VitalsEntertainResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            try:
                sanity = sustenance_svc.entertain(character, body.game_id, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return VitalsEntertainResponse(game_id=body.game_id, sanity=round(sanity, 1))

    return router


class StaffJailRequest(BaseModel):
    discord_id: int
    character_name: str
    ticks: int
    reason: str | None = None


class StaffJailResponse(BaseModel):
    character_name: str
    base_ticks: int
    prior_bonus_ticks: int
    applied_ticks: int
    jailed_until_tick: int


class FeatureFlagSummary(BaseModel):
    key: str
    description: str | None = None
    state: str


class FeatureFlagsResponse(BaseModel):
    flags: list[FeatureFlagSummary]


class FeatureFlagSetRequest(BaseModel):
    discord_id: int
    key: str
    state: str


class StaffAddStockRequest(BaseModel):
    discord_id: int
    district_id: int
    good_id: str
    qty: float


class StaffAddStockResponse(BaseModel):
    district_id: int
    good_id: str
    good_name: str
    qty_added: float
    new_supply: float


class StaffChannelAccessEntry(BaseModel):
    channel_id: int
    district_id: int
    label: str
    kind: str
    # `None` means the Discord lookup failed (see `discord_staff.fetch_
    # role_can_view_channel`) -- the frontend shows "unknown" rather than
    # rendering a toggle it can't trust the state of.
    locked: bool | None


class StaffChannelAccessListResponse(BaseModel):
    roleplay_role_id: int
    channels: list[StaffChannelAccessEntry]


class StaffChannelAccessRequest(BaseModel):
    discord_id: int
    locked: bool


class CreateLayerCategoryRequest(BaseModel):
    discord_id: int
    name: str
    z_index: int = 0


class UpdateLayerCategoryRequest(BaseModel):
    discord_id: int
    name: str | None = None
    z_index: int | None = None


class DeleteLayerCategoryRequest(BaseModel):
    discord_id: int


class DeleteLayerOptionRequest(BaseModel):
    discord_id: int


class UpdateDistrictMottoRequest(BaseModel):
    discord_id: int
    district_id: int
    motto: str


class DistrictMottoResponse(BaseModel):
    district_id: int
    motto: str


class CreateAfflictionTypeRequest(BaseModel):
    discord_id: int
    name: str
    description: str = ""
    is_permanent: bool = False
    cure_stat: str | None = None
    cure_threshold: float | None = None
    auto_apply_stat: str | None = None
    auto_apply_threshold: float | None = None


class UpdateAfflictionTypeRequest(BaseModel):
    discord_id: int
    name: str | None = None
    description: str | None = None
    is_permanent: bool = False
    cure_stat: str | None = None
    cure_threshold: float | None = None
    auto_apply_stat: str | None = None
    auto_apply_threshold: float | None = None


class DeleteAfflictionTypeRequest(BaseModel):
    discord_id: int


# ---- The rest of `/staff ...`'s subcommands, consolidated into this same
# tab -- every one of these mirrors a `panem_bot.cogs.staff.StaffCog`
# subcommand exactly (same service calls, same validation, same
# `StaffAction` logging where the original logged one), so staff no longer
# need to leave the Activity for anything that isn't tied to a specific
# Discord channel/thread (`/staff scene ...`) or a raw message link
# (`/staff whois`) -- those two stay Discord-only since there's no
# meaningful web equivalent of "this channel" or "that message" here.


class StaffGiveMoneyRequest(BaseModel):
    discord_id: int
    character_name: str
    amount: int


class StaffGiveMoneyResponse(BaseModel):
    character_name: str
    new_balance: int


class StaffGiveItemRequest(BaseModel):
    discord_id: int
    character_name: str
    good_id: str
    qty: int


class StaffGiveItemResponse(BaseModel):
    character_name: str
    good_id: str
    good_name: str
    new_qty: int


class StaffGoodOption(BaseModel):
    id: str
    name: str


class StaffGivePositionRequest(BaseModel):
    discord_id: int
    character_name: str
    position: Position
    grant: bool = True


class StaffGivePositionResponse(BaseModel):
    character_name: str
    positions: list[str]


class StaffGiveJobRequest(BaseModel):
    discord_id: int
    character_name: str
    job_title: str
    shift_phase: DayPhase
    illicit: bool | None = None


class StaffGiveJobResponse(BaseModel):
    character_name: str
    job_title: str
    shift_phase: str


class StaffCharacterAdminView(BaseModel):
    """Everything the Staff tab's Users panel shows and lets staff edit for
    one character (the editable subset is `character_admin.EDITABLE_FIELDS`;
    the rest is read-only context)."""

    id: int
    name: str
    age: int
    gender: str | None
    district_id: int
    current_district_id: int
    appearance: str
    backstory: str
    status: str
    rp_mode: str
    job_title: str | None
    shift_phase: str | None
    proxy_tag: str | None
    money: int
    reputation: float
    location_id: str | None


class StaffUserResult(BaseModel):
    # A string, not an int: Discord snowflakes exceed JavaScript's 2**53
    # safe-integer range, so a JSON number would arrive silently corrupted.
    discord_id: str
    username: str | None
    display_name: str | None
    banned: bool
    max_characters_override: int | None
    characters: list[StaffCharacterAdminView]


class StaffUserSearchResponse(BaseModel):
    query: str
    results: list[StaffUserResult]
    # False when Discord's member search couldn't be reached/answered --
    # results then only reflect database matches (a character name or a
    # pasted Discord id), and the UI says so rather than implying nobody
    # by that username exists.
    discord_lookup: bool


class StaffEditCharacterRequest(BaseModel):
    """Only the fields actually present in the request body are changed
    (`model_fields_set`), so omitting a field leaves it alone while an
    explicit `null` clears the nullable ones (`gender`, `job_title`,
    `shift_phase`, `proxy_tag`)."""

    discord_id: int
    name: str | None = None
    age: int | None = None
    gender: str | None = None
    appearance: str | None = None
    backstory: str | None = None
    district_id: int | None = None
    job_title: str | None = None
    shift_phase: str | None = None
    proxy_tag: str | None = None
    # Also move the player's Discord district role (best effort, through
    # Discord's REST API) when the home district changes -- the role is what
    # gates the district's forum, so without it the character would be in a
    # district whose channels their account can't see.
    sync_roles: bool = True


class StaffRoleSyncResult(BaseModel):
    removed: bool | None = None
    added: bool | None = None
    note: str | None = None


class StaffEditCharacterResponse(BaseModel):
    character: StaffCharacterAdminView
    changed: list[str]
    warnings: list[str]
    roles: StaffRoleSyncResult | None = None


class StaffGiveMasteryRequest(BaseModel):
    discord_id: int
    character_name: str
    shifts_completed: int | None = None
    level: JobLevel | None = None


class StaffGiveMasteryResponse(BaseModel):
    character_name: str
    shifts_completed: int
    level: str


class StaffKillRequest(BaseModel):
    discord_id: int
    character_name: str
    reason: str | None = None


class StaffKillResponse(BaseModel):
    character_name: str


class StaffNoteRequest(BaseModel):
    discord_id: int
    character_name: str
    text: str


class StaffDeletePendingRequest(BaseModel):
    discord_id: int
    character_name: str
    reason: str | None = None


class StaffDeletePendingResponse(BaseModel):
    character_name: str


class StaffCharacterLimitRequest(BaseModel):
    discord_id: int
    target_discord_id: int
    limit: int | None = None


class StaffCharacterLimitResponse(BaseModel):
    target_discord_id: int
    limit: int | None


class StaffCapitolAuthorizeRequest(BaseModel):
    discord_id: int
    target_discord_id: int
    authorized: bool


class StaffCapitolAuthorizeResponse(BaseModel):
    target_discord_id: int
    authorized: bool


class StaffBanRequest(BaseModel):
    discord_id: int
    target_discord_id: int


class StaffHousingSetPriceRequest(BaseModel):
    discord_id: int
    property_id: int
    price: float | None = None


class StaffHousingSetPriceResponse(BaseModel):
    property_id: int
    price: float | None


class StaffEngagementTimeoutRequest(BaseModel):
    discord_id: int
    minutes: int


class StaffEngagementTimeoutResponse(BaseModel):
    minutes: int


class StaffExhaustionDurationRequest(BaseModel):
    discord_id: int
    ticks: int


class StaffExhaustionDurationResponse(BaseModel):
    ticks: int


class StaffCrackdownRequest(BaseModel):
    discord_id: int
    district_id: int
    duration_ticks: int | None = None


class StaffCrackdownResponse(BaseModel):
    district_id: int
    duration_ticks: int
    until_tick: int


class StaffDistrictStateResponse(BaseModel):
    district_id: int
    district_name: str
    crisis_level: int
    crisis_kind: str | None
    unrest: float
    peacekeeper_pressure: float
    morale: float
    capitol_favor: float
    quota_progress: float
    quota_target: float
    treasury: float
    crackdown_until_tick: int | None


class StaffNpcOption(BaseModel):
    id: str
    name: str


class StaffLocationOption(BaseModel):
    id: str
    name: str


class StaffJobOption(BaseModel):
    id: str
    title: str


class StaffNpcRenameRequest(BaseModel):
    discord_id: int
    npc_id: str
    new_name: str


class StaffNpcBackgroundRequest(BaseModel):
    discord_id: int
    npc_id: str
    backstory: str


class StaffNpcAppearanceRequest(BaseModel):
    discord_id: int
    npc_id: str
    appearance: str


class StaffNpcTraitsRequest(BaseModel):
    discord_id: int
    npc_id: str
    traits: str


class StaffNpcSpeechRequest(BaseModel):
    discord_id: int
    npc_id: str
    tone: str


class StaffNpcSummary(BaseModel):
    id: str
    name: str


class StaffNpcAddRequest(BaseModel):
    discord_id: int
    name: str
    district_id: int
    age: int
    home_location_id: str
    traits: str
    gender: str | None = None
    job_id: str | None = None
    backstory: str | None = None
    appearance: str | None = None


class ActiveAfflictionSummary(BaseModel):
    id: int
    name: str
    description: str
    is_permanent: bool
    cause: str | None = None
    applied_at: str


class RpModeStatusResponse(BaseModel):
    """The Milestone 11 home page's data source -- everything about a
    character's current RP mode in one call (mode, meters, crime toggle,
    both cooldowns, active afflictions, death). Meters/afflictions are
    always included regardless of mode -- Life/Story characters just never
    have anything write to them, so they come back at their column
    defaults, and the frontend decides whether to show the bars per mode
    (see `RP_MODE_DESCRIPTIONS`'s shape)."""

    mode: str
    dead: bool
    death_cause: str | None = None
    crime_enabled: bool
    next_mode_switch_eligible_at: str | None = None
    next_crime_toggle_eligible_at: str | None = None
    health: float
    hunger: float
    thirst: float
    fatigue: float
    sanity: float
    afflictions: list[ActiveAfflictionSummary]
    has_job_info: bool = False
    """Whether `job_title` is already on file -- i.e. this character was
    Life/Simulation at some point in the past, however long ago. The
    frontend uses this to decide whether picking a non-Story `new_mode`
    needs the job-title/shift-phase/illicit fields shown before `/switch`
    can be called (`rp_modes.mode_switch_needs_job_info`); switching to
    Story never needs them regardless."""
    pending_mode: str | None = None
    """Set while a switch that needed fresh job info is awaiting staff
    approval (`Character.pending_rp_mode`) -- the frontend shows this
    instead of the switch panel until it's resolved."""


class RpModeSwitchRequest(BaseModel):
    discord_id: int
    new_mode: RpMode
    job_title: str | None = None
    shift_phase: str | None = None
    job_is_illicit: bool = False
    """Only used when `rp_modes.mode_switch_needs_job_info` says this
    switch needs fresh job info -- mirrors the bot's `/character mode`
    job-title/shift-phase/illicit prompts, collected by the frontend
    instead of a chained modal/select. Ignored (the switch applies
    immediately, same as before this field existed) when job info isn't
    needed."""


class RpModeCrimeToggleRequest(BaseModel):
    discord_id: int
    enabled: bool


def build_rp_mode_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    redis_client: redis.Redis,
) -> APIRouter:
    """The home page's mode-switch panel (Milestone 11) -- `/character
    mode`/`/character crime`'s dashboard equivalent, mirroring the bot
    cog's confirm-then-commit shape (the frontend shows its own
    confirmation panel first, per the feature's "abundantly clear what the
    repercussions of switching are" requirement, then calls straight
    through to `/switch`/`/crime-toggle` once the player confirms)."""
    router = APIRouter(prefix="/activity/dashboard/mode", tags=["dashboard"])

    async def _status_response(session: AsyncSession, character: Character) -> RpModeStatusResponse:
        rows = await session.execute(
            select(CharacterAffliction, AfflictionType)
            .join(AfflictionType, CharacterAffliction.affliction_type_id == AfflictionType.id)
            .where(
                CharacterAffliction.character_id == character.id,
                CharacterAffliction.cured_at.is_(None),
            )
            .order_by(CharacterAffliction.applied_at)
        )
        afflictions = [
            ActiveAfflictionSummary(
                id=affliction.id,
                name=affliction_type.name,
                description=affliction_type.description,
                is_permanent=affliction_type.is_permanent,
                cause=affliction.cause,
                applied_at=affliction.applied_at.isoformat(),
            )
            for affliction, affliction_type in rows.all()
        ]
        next_switch = rp_modes_svc.next_eligible_switch_at(character)
        next_toggle = rp_modes_svc.next_eligible_crime_toggle_at(character)
        return RpModeStatusResponse(
            mode=character.rp_mode,
            dead=character.status == CharacterStatus.DEAD.value,
            death_cause=character.death_cause,
            crime_enabled=character.crime_enabled is not False,
            next_mode_switch_eligible_at=next_switch.isoformat() if next_switch else None,
            next_crime_toggle_eligible_at=next_toggle.isoformat() if next_toggle else None,
            health=character.health,
            hunger=character.hunger,
            thirst=character.thirst,
            fatigue=character.fatigue,
            sanity=character.sanity,
            afflictions=afflictions,
            has_job_info=character.job_title is not None,
            pending_mode=character.pending_rp_mode,
        )

    @router.get("/{character_id}/status", response_model=RpModeStatusResponse)
    async def status(character_id: int, discord_id: int) -> RpModeStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            return await _status_response(session, character)

    @router.post("/{character_id}/switch", response_model=RpModeStatusResponse)
    async def switch(character_id: int, body: RpModeSwitchRequest) -> RpModeStatusResponse:
        """Switching straight to Story, or into Life/Simulation when
        `job_title` is already on file, applies immediately -- unchanged
        from before this field existed. Switching into Life/Simulation for
        the *first* time (`rp_modes.mode_switch_needs_job_info`) instead
        needs `body.job_title`/`shift_phase` (mirroring `/character mode`'s
        job-title/shift-phase/illicit prompts) and stages the switch for
        staff approval rather than applying it -- `panem_api` has no bot
        token to post that approval embed itself, so it publishes on
        `CHARACTER_MODE_SWITCH_PENDING_CHANNEL` the same way character
        creation does on `CHARACTER_PENDING_CHANNEL`."""
        factory = _require_session_factory(session_factory)
        needs_announce = False
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                rp_modes_svc.check_can_switch_mode(
                    character, body.new_mode, dt.datetime.now(dt.UTC)
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            if rp_modes_svc.mode_switch_needs_job_info(character, body.new_mode):
                if not body.job_title or not body.shift_phase:
                    raise HTTPException(
                        status_code=400, detail=error_message("job_fields_required")
                    )
                if body.shift_phase not in {phase.value for phase in DayPhase}:
                    raise HTTPException(status_code=400, detail="Invalid shift phase")
                try:
                    characters_svc.validate_job_title(body.job_title)
                except ServiceError as exc:
                    raise _http_from_service_error(exc) from exc
                rp_modes_svc.stage_mode_switch(
                    character,
                    body.new_mode,
                    job_title=body.job_title,
                    shift_phase=body.shift_phase,
                    job_is_illicit=body.job_is_illicit,
                )
                needs_announce = True
            else:
                rp_modes_svc.switch_mode(character, body.new_mode, dt.datetime.now(dt.UTC))
            response = await _status_response(session, character)
        if needs_announce:
            await redis_client.publish(CHARACTER_MODE_SWITCH_PENDING_CHANNEL, str(character_id))
        return response

    @router.post("/{character_id}/crime-toggle", response_model=RpModeStatusResponse)
    async def crime_toggle(
        character_id: int, body: RpModeCrimeToggleRequest
    ) -> RpModeStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                rp_modes_svc.toggle_crime(character, body.enabled, dt.datetime.now(dt.UTC))
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return await _status_response(session, character)

    return router


class AmbientTrackResponse(BaseModel):
    id: int
    title: str
    file_url: str
    scope: str
    district_id: int | None = None
    location_id: str | None = None
    channel_id: str | None = None


class DeleteAmbientTrackRequest(BaseModel):
    discord_id: int


def _staff_character_view(character: Character) -> StaffCharacterAdminView:
    return StaffCharacterAdminView(
        id=character.id,
        name=character.name,
        age=character.age,
        gender=character.gender,
        district_id=character.district_id,
        current_district_id=character.current_district_id,
        appearance=character.appearance,
        backstory=character.backstory,
        status=character.status,
        rp_mode=character.rp_mode,
        job_title=character.job_title,
        shift_phase=character.shift_phase,
        proxy_tag=character.proxy_tag,
        money=character.money,
        reputation=character.reputation,
        location_id=character.location_id,
    )


def build_staff_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    static_dir: Path,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
    log_channel_id: int = 0,
    district_role_overrides: Mapping[int, int] | None = None,
    roleplay_role_id: int = 0,
) -> APIRouter:
    """The Staff tab's REST surface -- the dashboard equivalent of `/staff
    jail`. Staff-only: every route here re-checks `discord_staff.fetch_is_
    staff` itself rather than trusting a client-supplied flag (`/identify`'s
    `is_staff` is cosmetic, only used to decide whether `app.js` shows the
    tab at all) -- a client could lie about being staff the same way it
    could lie about owning a character, so this is checked server-side on
    every write, not read off whatever `/identify` last returned. Acts on
    any character by name (staff jail someone else's character, not their
    own), so unlike every other router in this module there's no `_resolve_
    owned_character` ownership check to reuse here."""
    router = APIRouter(prefix="/activity/dashboard/staff", tags=["dashboard"])

    async def _require_staff(discord_id: int) -> None:
        ok = await discord_staff.fetch_is_staff(
            discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            staff_role_ids=staff_role_ids,
            staff_user_ids=staff_user_ids,
        )
        if not ok:
            raise HTTPException(status_code=403, detail=error_message("staff_only"))

    @router.post("/jail", response_model=StaffJailResponse)
    async def jail_character(body: StaffJailRequest) -> StaffJailResponse:
        await _require_staff(body.discord_id)
        if body.ticks < 1:
            raise HTTPException(status_code=400, detail=error_message("invalid_ticks"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = (
                await session.execute(
                    select(Character).where(Character.name == body.character_name)
                )
            ).scalar_one_or_none()
            if character is None:
                raise HTTPException(status_code=404, detail=error_message("character_not_found"))
            current_tick = await _current_tick(session)
            prior_bonus = (character.jail_count or 0) * constants.JAIL_PRIOR_TICKS_PER_COUNT
            applied = jail_svc.commit_to_jail(character, body.ticks, current_tick)
            assert character.jailed_until_tick is not None  # always set by commit_to_jail
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="jail",
                    target=str(character.id),
                    payload={"ticks": body.ticks, "applied_ticks": applied, "reason": body.reason},
                )
            )
            response = StaffJailResponse(
                character_name=character.name,
                base_ticks=body.ticks,
                prior_bonus_ticks=prior_bonus,
                applied_ticks=applied,
                jailed_until_tick=character.jailed_until_tick,
            )
        await discord_staff.post_staff_log(
            channel_id=log_channel_id,
            bot_token=discord_token,
            action="jail",
            staff_discord_id=body.discord_id,
            target=str(character.id),
            target_label=f"**{response.character_name}**",
            payload={
                "ticks": body.ticks,
                "applied_ticks": applied,
                "jailed_until_tick": response.jailed_until_tick,
                "reason": body.reason,
            },
        )
        return response

    @router.post("/market/add-stock", response_model=StaffAddStockResponse)
    async def add_market_stock(body: StaffAddStockRequest) -> StaffAddStockResponse:
        """Directly tops up a district's market stock (`MarketPrice.
        supply`) -- for correcting a shortage without waiting on `panem_sim.
        systems.economy`'s own daily update. Works for any good staff name,
        legal or illicit alike (whether it's actually tradeable there is
        `market_svc.resolve_good`/`blackmarket_svc.resolve_good`'s concern
        at buy/sell time, not this one's)."""
        await _require_staff(body.discord_id)
        good = content.goods.get(body.good_id)
        if good is None:
            raise HTTPException(status_code=404, detail=error_message("staff_good_not_found"))
        if body.district_id not in content.districts:
            raise HTTPException(status_code=404, detail=error_message("invalid_district"))
        district = content.district(body.district_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            current_tick = await _current_tick(session)
            try:
                row = await market_svc.add_stock(
                    session,
                    district_id=district.id,
                    good=good,
                    qty=body.qty,
                    current_tick=current_tick,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="add_stock",
                    target=f"{district.id}:{good.id}",
                    payload={"qty": body.qty, "new_supply": row.supply},
                )
            )
            response = StaffAddStockResponse(
                district_id=district.id,
                good_id=good.id,
                good_name=good.name,
                qty_added=body.qty,
                new_supply=row.supply,
            )
        await discord_staff.post_staff_log(
            channel_id=log_channel_id,
            bot_token=discord_token,
            action="add_stock",
            staff_discord_id=body.discord_id,
            target=f"{district.id}:{good.id}",
            target_label=f"{district.name} -- {good.name}",
            payload={"qty_added": body.qty, "new_supply": response.new_supply},
        )
        return response

    # ---- Channel lock/unlock (dashboard counterpart to `/staff channel
    # lock`/`unlock`) ------------------------------------------------------
    # Operates on exactly the channels `scripts/setup_guild.py` locked down
    # to staff-only at creation: each district's forum and the guild-wide
    # `#ooc` (`DiscordChannel` rows of kind FORUM/OOC) -- not the approval/
    # log channels, which stay staff-only permanently, and not individual
    # ambient/board threads, since a Discord thread always inherits its
    # parent channel's view permissions. Unlike `/staff channel lock`/
    # `unlock` in Discord (which takes any role), this always targets the
    # one role configured as `ROLEPLAY_ROLE_ID` -- a toggle needs a single,
    # known target, and that's the point of the setting.

    def _channel_label(district_id: int, kind: str) -> str:
        if kind == ChannelKind.OOC.value:
            return "#ooc (guild-wide)"
        district_name = (
            content.district(district_id).name
            if district_id in content.districts
            else f"district {district_id}"
        )
        return f"{district_name} forum"

    @router.get("/channels", response_model=StaffChannelAccessListResponse)
    async def list_channel_access(discord_id: int) -> StaffChannelAccessListResponse:
        await _require_staff(discord_id)
        if not roleplay_role_id:
            raise HTTPException(
                status_code=409, detail=error_message("roleplay_role_not_configured")
            )
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            rows = (
                (
                    await session.execute(
                        select(DiscordChannel).where(
                            DiscordChannel.kind.in_(
                                [ChannelKind.FORUM.value, ChannelKind.OOC.value]
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            row_data = [(row.channel_id, row.district_id, row.kind) for row in rows]
        locked_states = await asyncio.gather(
            *(
                discord_staff.fetch_role_can_view_channel(
                    channel_id, roleplay_role_id, bot_token=discord_token
                )
                for channel_id, _district_id, _kind in row_data
            )
        )
        channels = [
            StaffChannelAccessEntry(
                channel_id=channel_id,
                district_id=district_id,
                label=_channel_label(district_id, kind),
                kind=kind,
                locked=None if can_view is None else not can_view,
            )
            for (channel_id, district_id, kind), can_view in zip(
                row_data, locked_states, strict=True
            )
        ]
        channels.sort(key=lambda c: (c.kind != ChannelKind.OOC.value, c.district_id))
        return StaffChannelAccessListResponse(roleplay_role_id=roleplay_role_id, channels=channels)

    @router.post("/channels/{channel_id}/access", response_model=StaffChannelAccessEntry)
    async def set_channel_access(
        channel_id: int, body: StaffChannelAccessRequest
    ) -> StaffChannelAccessEntry:
        await _require_staff(body.discord_id)
        if not roleplay_role_id:
            raise HTTPException(
                status_code=409, detail=error_message("roleplay_role_not_configured")
            )
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            row = (
                await session.execute(
                    select(DiscordChannel).where(
                        DiscordChannel.channel_id == channel_id,
                        DiscordChannel.kind.in_([ChannelKind.FORUM.value, ChannelKind.OOC.value]),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(status_code=404, detail=error_message("channel_not_found"))
            district_id, kind = row.district_id, row.kind
        ok = await discord_staff.set_role_channel_locked(
            channel_id,
            roleplay_role_id,
            bot_token=discord_token,
            locked=body.locked,
        )
        if not ok:
            raise HTTPException(
                status_code=502, detail=error_message("discord_permission_edit_failed")
            )
        async with session_scope(factory) as session:
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="channel_lock" if body.locked else "channel_unlock",
                    target=str(channel_id),
                    payload={"role_id": roleplay_role_id},
                )
            )
        await discord_staff.post_staff_log(
            channel_id=log_channel_id,
            bot_token=discord_token,
            action="channel_lock" if body.locked else "channel_unlock",
            staff_discord_id=body.discord_id,
            target=str(channel_id),
            target_label=f"<#{channel_id}> ({_channel_label(district_id, kind)})",
            payload={"role": f"<@&{roleplay_role_id}>"},
        )
        return StaffChannelAccessEntry(
            channel_id=channel_id,
            district_id=district_id,
            label=_channel_label(district_id, kind),
            kind=kind,
            locked=body.locked,
        )

    # ---- Layer management (Picrew-style customizer admin) --------------
    # The upload flow this feature was actually asked for: staff add a
    # category once (a stack position + a name), then upload images into
    # it one at a time, each with its own display name. There is no seed
    # data -- these are the only way any category/option ever comes to
    # exist, matching the "start off with no options" requirement.

    @router.post("/layers/categories", response_model=LayerCategoryResponse)
    async def create_layer_category(body: CreateLayerCategoryRequest) -> LayerCategoryResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                category = await layers_svc.create_category(
                    session, name=body.name, z_index=body.z_index
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            # A freshly flushed row's `options` relationship isn't
            # automatically "loaded empty" -- reading it unrefreshed raises
            # (async sessions can't transparently lazy-load), same as
            # update_category below.
            await session.refresh(category, attribute_names=["options"])
            return _layer_category_response(category)

    @router.patch("/layers/categories/{category_id}", response_model=LayerCategoryResponse)
    async def update_layer_category(
        category_id: int, body: UpdateLayerCategoryRequest
    ) -> LayerCategoryResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                category = await layers_svc.update_category(
                    session, category_id, name=body.name, z_index=body.z_index
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            # update_category doesn't touch/load `options` (it only mutates
            # name/z_index on an already-fetched row), and accessing an
            # unloaded relationship on an async session raises rather than
            # lazy-loading -- refresh it explicitly before building the
            # response, which reads `.options`.
            await session.refresh(category, attribute_names=["options"])
            return _layer_category_response(category)

    @router.post("/layers/categories/{category_id}/delete")
    async def delete_layer_category(
        category_id: int, body: DeleteLayerCategoryRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await layers_svc.delete_category(session, category_id, static_dir=static_dir)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    @router.post("/layers/categories/{category_id}/options", response_model=LayerOptionResponse)
    async def create_layer_option(
        category_id: int,
        discord_id: int = Form(...),
        name: str = Form(...),
        file: UploadFile = File(...),  # noqa: B008 -- FastAPI's own sentinel-default idiom
    ) -> LayerOptionResponse:
        await _require_staff(discord_id)
        data = await file.read()
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                option = await layers_svc.create_option(
                    session,
                    category_id=category_id,
                    name=name,
                    content_type=file.content_type or "",
                    data=data,
                    static_dir=static_dir,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return LayerOptionResponse(
                id=option.id, name=option.name, image_url=f"/{option.image_path}"
            )

    @router.post("/layers/options/{option_id}/delete")
    async def delete_layer_option(
        option_id: int, body: DeleteLayerOptionRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await layers_svc.delete_option(session, option_id, static_dir=static_dir)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    @router.get("/districts/mottos")
    async def get_district_mottos() -> dict[str, str]:
        mottos_file = static_dir / "district_mottos.json"
        if mottos_file.is_file():
            try:
                return json.loads(mottos_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    @router.post("/districts/motto", response_model=DistrictMottoResponse)
    async def update_district_motto(body: UpdateDistrictMottoRequest) -> DistrictMottoResponse:
        await _require_staff(body.discord_id)
        if body.district_id < 0 or body.district_id > 12:
            raise HTTPException(status_code=400, detail=error_message("invalid_district_id"))
        motto = body.motto.strip()
        if not motto or len(motto) > 120:
            raise HTTPException(status_code=400, detail=error_message("invalid_motto_length"))

        mottos_file = static_dir / "district_mottos.json"
        data: dict[str, str] = {}
        if mottos_file.is_file():
            try:
                data = json.loads(mottos_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data[str(body.district_id)] = motto
        mottos_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        district = content.districts.get(body.district_id)
        await discord_staff.post_staff_log(
            channel_id=log_channel_id,
            bot_token=discord_token,
            action="district_motto",
            staff_discord_id=body.discord_id,
            target=str(body.district_id),
            target_label=district.name if district is not None else f"District {body.district_id}",
            payload={"motto": motto},
        )
        return DistrictMottoResponse(district_id=body.district_id, motto=motto)

    # ---- Affliction-type catalog admin (RP modes feature) --------------
    # Mirrors the layer-category CRUD immediately above exactly -- a flat
    # staff-authored catalog, no upload/sub-catalog needed. No staff-log
    # posting here, same as layer categories/options: this is catalog
    # management, not a punitive action worth a moderation-log entry the
    # way `/staff jail` is.

    @router.post("/affliction-types", response_model=AfflictionTypeResponse)
    async def create_affliction_type(
        body: CreateAfflictionTypeRequest,
    ) -> AfflictionTypeResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                row = await affliction_types_svc.create_type(
                    session,
                    name=body.name,
                    description=body.description,
                    is_permanent=body.is_permanent,
                    cure_stat=body.cure_stat,
                    cure_threshold=body.cure_threshold,
                    auto_apply_stat=body.auto_apply_stat,
                    auto_apply_threshold=body.auto_apply_threshold,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return _affliction_type_response(row)

    @router.patch("/affliction-types/{affliction_type_id}", response_model=AfflictionTypeResponse)
    async def update_affliction_type(
        affliction_type_id: int, body: UpdateAfflictionTypeRequest
    ) -> AfflictionTypeResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                row = await affliction_types_svc.update_type(
                    session,
                    affliction_type_id,
                    name=body.name,
                    description=body.description,
                    is_permanent=body.is_permanent,
                    cure_stat=body.cure_stat,
                    cure_threshold=body.cure_threshold,
                    auto_apply_stat=body.auto_apply_stat,
                    auto_apply_threshold=body.auto_apply_threshold,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return _affliction_type_response(row)

    @router.post("/affliction-types/{affliction_type_id}/delete")
    async def delete_affliction_type(
        affliction_type_id: int, body: DeleteAfflictionTypeRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await affliction_types_svc.delete_type(session, affliction_type_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    # ---- Everything else `/staff ...` could do, consolidated here -------
    # Mirrors `panem_bot.cogs.staff.StaffCog` subcommand-for-subcommand
    # (see that file for the Discord-side originals); `/staff scene ...`
    # and `/staff whois` are the only two left bot-only, since both need a
    # specific Discord channel/thread or message link that has no web
    # equivalent here.

    async def _find_character_by_name(session: AsyncSession, name: str) -> Character:
        row = (
            await session.execute(select(Character).where(Character.name == name))
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail=error_message("character_not_found"))
        return row

    # ---- Users: find a player by Discord username, edit their characters ----

    def _member_names(member: dict[str, object] | None) -> tuple[str | None, str | None]:
        """(username, display name) out of a Discord guild-member object."""
        if not member:
            return None, None
        user_obj = member.get("user")
        user_obj = user_obj if isinstance(user_obj, dict) else {}
        username = user_obj.get("username")
        display = member.get("nick") or user_obj.get("global_name") or username
        return (
            str(username) if username else None,
            str(display) if display else None,
        )

    @router.get("/users/search", response_model=StaffUserSearchResponse)
    async def search_users(discord_id: int, q: str) -> StaffUserSearchResponse:
        """Find players by Discord username/nickname (Discord's member
        search), a pasted Discord id, or -- as a fallback that works even
        when Discord can't be reached -- a character name. Only players who
        already have a row here (i.e. have used the bot) can be returned;
        each comes back with their non-rejected characters."""
        await _require_staff(discord_id)
        query = q.strip()
        if len(query) < 2:
            raise HTTPException(status_code=400, detail=error_message("query_too_short"))
        factory = _require_session_factory(session_factory)

        members: dict[int, dict[str, object] | None] = {}
        discord_lookup = True
        if query.isdigit() and 15 <= len(query) <= 20:
            members[int(query)] = await discord_staff.fetch_member(
                int(query), bot_token=discord_token, guild_id=discord_guild_id
            )
        else:
            found = await discord_staff.search_members(
                query, bot_token=discord_token, guild_id=discord_guild_id, limit=10
            )
            if found is None:
                discord_lookup = False
            else:
                for member in found:
                    user_obj = member.get("user")
                    if isinstance(user_obj, dict) and str(user_obj.get("id", "")).isdigit():
                        members[int(user_obj["id"])] = member

        async with session_scope(factory) as session:
            # Character-name fallback (and the only path when Discord is
            # unreachable): owners of any character whose name contains the query.
            owner_rows = (
                await session.execute(
                    select(User.discord_id)
                    .join(Character, Character.user_id == User.id)
                    .where(
                        Character.name.ilike(f"%{query}%"),
                        Character.status != CharacterStatus.REJECTED.value,
                    )
                    .distinct()
                    .limit(10)
                )
            ).scalars()
            for owner_discord_id in owner_rows:
                members.setdefault(int(owner_discord_id), None)

            users = (
                (await session.execute(select(User).where(User.discord_id.in_(list(members)))))
                .scalars()
                .all()
            )
            users = sorted(users, key=lambda u: u.id)[:10]
            by_user: dict[int, list[Character]] = {u.id: [] for u in users}
            if users:
                chars = (
                    (
                        await session.execute(
                            select(Character)
                            .where(
                                Character.user_id.in_(list(by_user)),
                                Character.status != CharacterStatus.REJECTED.value,
                            )
                            .order_by(Character.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                for character in chars:
                    by_user[character.user_id].append(character)

            # Names for owners found only through a character name -- one
            # REST call each, at most 10.
            missing = [u.discord_id for u in users if members.get(u.discord_id) is None]
            if missing and discord_lookup:
                fetched = await asyncio.gather(
                    *(
                        discord_staff.fetch_member(
                            did, bot_token=discord_token, guild_id=discord_guild_id
                        )
                        for did in missing
                    )
                )
                for did, member in zip(missing, fetched, strict=True):
                    members[did] = member

            results = []
            for user in users:
                username, display = _member_names(members.get(user.discord_id))
                results.append(
                    StaffUserResult(
                        discord_id=str(user.discord_id),
                        username=username,
                        display_name=display,
                        banned=user.banned_at is not None,
                        max_characters_override=user.max_characters_override,
                        characters=[_staff_character_view(c) for c in by_user[user.id]],
                    )
                )
        return StaffUserSearchResponse(query=query, results=results, discord_lookup=discord_lookup)

    def _role_id_for_district(district_id: int, roles: list[dict[str, object]]) -> int | None:
        """The role gating a district's forum, resolved the way the bot and
        `scripts/setup_guild.py` resolve it: an `.env` override id if one is
        set, otherwise the role named after the district."""
        override = (district_role_overrides or {}).get(district_id, 0)
        if override:
            return override
        district = content.districts.get(district_id)
        if district is None:
            return None
        for role in roles:
            if role.get("name") == district.name and str(role.get("id", "")).isdigit():
                return int(str(role["id"]))
        return None

    async def _sync_district_roles(
        *,
        owner_discord_id: int,
        old_district_id: int,
        new_district_id: int,
        keep_old_role: bool,
        staff_discord_id: int,
        character_name: str,
    ) -> StaffRoleSyncResult:
        if not discord_token or not discord_guild_id:
            return StaffRoleSyncResult(
                note="Discord isn't configured here; roles were not changed."
            )
        member = await discord_staff.fetch_member(
            owner_discord_id, bot_token=discord_token, guild_id=discord_guild_id
        )
        if member is None:
            return StaffRoleSyncResult(
                note="Couldn't find this player in the Discord server; roles were not changed."
            )
        roles = await discord_staff.fetch_guild_roles(
            bot_token=discord_token, guild_id=discord_guild_id
        )
        if roles is None:
            return StaffRoleSyncResult(
                note="Couldn't read the server's roles from Discord; roles were not changed."
            )
        reason = (
            f"Panem staff {staff_discord_id}: moved {character_name} to district {new_district_id}"
        )
        result = StaffRoleSyncResult()
        notes: list[str] = []
        held = {int(r) for r in member.get("roles", [])}

        new_role = _role_id_for_district(new_district_id, roles)
        if new_role is None:
            notes.append("No Discord role found for the new district.")
        elif new_role in held:
            result.added = True
        else:
            result.added = await discord_staff.set_member_role(
                owner_discord_id,
                new_role,
                add=True,
                bot_token=discord_token,
                guild_id=discord_guild_id,
                reason=reason,
            )
            if not result.added:
                notes.append(
                    "Couldn't add the new district role (check the bot's Manage Roles permission)."
                )

        old_role = _role_id_for_district(old_district_id, roles)
        if keep_old_role:
            notes.append("Kept the old district role: they have another character there.")
        elif old_role is None:
            notes.append("No Discord role found for the old district.")
        elif old_role not in held:
            result.removed = True
        else:
            result.removed = await discord_staff.set_member_role(
                owner_discord_id,
                old_role,
                add=False,
                bot_token=discord_token,
                guild_id=discord_guild_id,
                reason=reason,
            )
            if not result.removed:
                notes.append("Couldn't remove the old district role.")
        result.note = " ".join(notes) or None
        return result

    @router.patch("/characters/{character_id}", response_model=StaffEditCharacterResponse)
    async def edit_character(
        character_id: int, body: StaffEditCharacterRequest
    ) -> StaffEditCharacterResponse:
        """Change a player's character: name, age, gender, appearance,
        backstory, home district, job and proxy tag. See
        `panem_shared.character_admin` for the rules (notably what a home
        district change does to the character's location)."""
        await _require_staff(body.discord_id)
        changes = {
            key: getattr(body, key)
            for key in body.model_fields_set
            if key in character_admin_svc.EDITABLE_FIELDS
        }
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await session.get(Character, character_id)
            if character is None or character.status == CharacterStatus.REJECTED.value:
                raise HTTPException(status_code=404, detail=error_message("character_not_found"))
            try:
                edit = await character_admin_svc.apply_character_edit(
                    session,
                    character,
                    changes,
                    valid_district_ids=set(content.districts),
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc

            owner = await session.get(User, character.user_id)
            owner_discord_id = owner.discord_id if owner is not None else 0
            keep_old_role = False
            if edit.district_changed:
                keep_old_role = (
                    await session.execute(
                        select(func.count())
                        .select_from(Character)
                        .where(
                            Character.user_id == character.user_id,
                            Character.id != character.id,
                            Character.district_id == edit.old_district_id,
                            Character.status.in_(
                                [CharacterStatus.PENDING.value, CharacterStatus.APPROVED.value]
                            ),
                        )
                    )
                ).scalar_one() > 0
            if edit.changes:
                session.add(
                    StaffAction(
                        staff_discord_id=body.discord_id,
                        action="edit_character",
                        target=str(character.id),
                        payload={
                            "owner_discord_id": owner_discord_id,
                            "changes": {k: [old, new] for k, (old, new) in edit.changes.items()},
                        },
                    )
                )
            view = _staff_character_view(character)
            character_name = character.name

        roles: StaffRoleSyncResult | None = None
        if edit.district_changed and body.sync_roles and owner_discord_id:
            assert edit.new_district_id is not None
            roles = await _sync_district_roles(
                owner_discord_id=owner_discord_id,
                old_district_id=edit.old_district_id,
                new_district_id=edit.new_district_id,
                keep_old_role=keep_old_role,
                staff_discord_id=body.discord_id,
                character_name=character_name,
            )
        if edit.changes:

            def _short(value: object) -> str:
                text = "--" if value is None else str(value)
                return text if len(text) <= 80 else text[:77] + "..."

            await discord_staff.post_staff_log(
                channel_id=log_channel_id,
                bot_token=discord_token,
                action="edit_character",
                staff_discord_id=body.discord_id,
                target=str(character_id),
                target_label=f"**{character_name}** (owner <@{owner_discord_id}>)",
                payload={
                    field: f"{_short(old)} -> {_short(new)}"
                    for field, (old, new) in sorted(edit.changes.items())
                },
            )
        return StaffEditCharacterResponse(
            character=view,
            changed=sorted(edit.changes),
            warnings=edit.warnings,
            roles=roles,
        )

    @router.get("/goods", response_model=list[StaffGoodOption])
    async def list_goods() -> list[StaffGoodOption]:
        return [
            StaffGoodOption(id=good.id, name=good.name)
            for good in sorted(content.goods.values(), key=lambda g: g.name)
        ]

    @router.post("/give/money", response_model=StaffGiveMoneyResponse)
    async def give_money(body: StaffGiveMoneyRequest) -> StaffGiveMoneyResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            character.money = max(0, character.money + body.amount)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="give_money",
                    target=str(character.id),
                    payload={"amount": body.amount},
                )
            )
            new_balance = character.money
        return StaffGiveMoneyResponse(character_name=body.character_name, new_balance=new_balance)

    @router.post("/give/item", response_model=StaffGiveItemResponse)
    async def give_item(body: StaffGiveItemRequest) -> StaffGiveItemResponse:
        await _require_staff(body.discord_id)
        good = content.goods.get(body.good_id)
        if good is None:
            raise HTTPException(status_code=404, detail=error_message("staff_good_not_found"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            owner_id = str(character.id)
            inv = await session.get(Inventory, (OwnerKind.CHARACTER.value, owner_id, good.id))
            current = inv.qty if inv is not None else 0
            new_qty = max(0, current + body.qty)
            if inv is None:
                inv = Inventory(
                    owner_kind=OwnerKind.CHARACTER.value,
                    owner_id=owner_id,
                    good_id=good.id,
                    qty=new_qty,
                )
                session.add(inv)
            else:
                inv.qty = new_qty
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="give_item",
                    target=str(character.id),
                    payload={"good": good.id, "qty": body.qty},
                )
            )
        return StaffGiveItemResponse(
            character_name=body.character_name,
            good_id=good.id,
            good_name=good.name,
            new_qty=new_qty,
        )

    @router.post("/give/position", response_model=StaffGivePositionResponse)
    async def give_position(body: StaffGivePositionRequest) -> StaffGivePositionResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            held = set(character.positions)
            if body.grant:
                held.add(body.position.value)
            else:
                held.discard(body.position.value)
            character.positions = sorted(held)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="give_position",
                    target=str(character.id),
                    payload={"position": body.position.value, "grant": body.grant},
                )
            )
            positions = character.positions
        return StaffGivePositionResponse(character_name=body.character_name, positions=positions)

    @router.post("/give/job", response_model=StaffGiveJobResponse)
    async def give_job(body: StaffGiveJobRequest) -> StaffGiveJobResponse:
        await _require_staff(body.discord_id)
        try:
            characters_svc.validate_job_title(body.job_title)
        except ServiceError as exc:
            raise _http_from_service_error(exc) from exc
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            character.job_title = body.job_title
            character.shift_phase = body.shift_phase.value
            if body.illicit is not None:
                character.job_is_illicit = body.illicit
            character.job_started_tick = None
            character.consecutive_missed = 0
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="give_job",
                    target=str(character.id),
                    payload={
                        "job_title": body.job_title,
                        "shift_phase": body.shift_phase.value,
                        "illicit": body.illicit,
                    },
                )
            )
        return StaffGiveJobResponse(
            character_name=body.character_name,
            job_title=body.job_title,
            shift_phase=body.shift_phase.value,
        )

    @router.post("/give/mastery", response_model=StaffGiveMasteryResponse)
    async def give_mastery(body: StaffGiveMasteryRequest) -> StaffGiveMasteryResponse:
        await _require_staff(body.discord_id)
        if body.shifts_completed is None and body.level is None:
            raise HTTPException(status_code=400, detail=error_message("mastery_needs_value"))
        if body.shifts_completed is not None and body.shifts_completed < 0:
            raise HTTPException(status_code=400, detail=error_message("invalid_shifts_completed"))
        new_shifts = (
            body.shifts_completed
            if body.shifts_completed is not None
            else constants.JOB_LEVEL_SHIFT_THRESHOLDS[body.level.value]  # type: ignore[union-attr]
        )
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            character.shifts_completed = new_shifts
            new_level = job_levels.job_level_for_shifts(new_shifts)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="give_mastery",
                    target=str(character.id),
                    payload={"shifts_completed": new_shifts, "level": new_level.value},
                )
            )
        return StaffGiveMasteryResponse(
            character_name=body.character_name, shifts_completed=new_shifts, level=new_level.value
        )

    @router.post("/character/kill", response_model=StaffKillResponse)
    async def kill_character(body: StaffKillRequest) -> StaffKillResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            character.status = CharacterStatus.DEAD.value
            reason = body.reason.strip() if body.reason and body.reason.strip() else None
            character.death_cause = reason
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="kill",
                    target=str(character.id),
                    payload={"reason": reason},
                )
            )
        return StaffKillResponse(character_name=body.character_name)

    @router.post("/character/note")
    async def note_character(body: StaffNoteRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="note",
                    target=str(character.id),
                    payload={"text": body.text},
                )
            )
        return {"logged": True}

    @router.post("/character/delete-pending", response_model=StaffDeletePendingResponse)
    async def delete_pending_character(
        body: StaffDeletePendingRequest,
    ) -> StaffDeletePendingResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _find_character_by_name(session, body.character_name)
            if character.status != CharacterStatus.PENDING.value:
                raise HTTPException(status_code=400, detail=error_message("not_pending"))
            char_id = character.id
            await session.delete(character)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="delete_pending",
                    target=str(char_id),
                    payload={"name": body.character_name, "reason": body.reason},
                )
            )
        return StaffDeletePendingResponse(character_name=body.character_name)

    @router.post("/character/limit", response_model=StaffCharacterLimitResponse)
    async def set_character_limit(body: StaffCharacterLimitRequest) -> StaffCharacterLimitResponse:
        await _require_staff(body.discord_id)
        if body.limit is not None and body.limit < 0:
            raise HTTPException(status_code=400, detail=error_message("invalid_limit"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user = await characters_svc.get_or_create_user(session, body.target_discord_id)
            user.max_characters_override = body.limit
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="character_limit",
                    target=str(body.target_discord_id),
                    payload={"limit": body.limit},
                )
            )
        return StaffCharacterLimitResponse(
            target_discord_id=body.target_discord_id, limit=body.limit
        )

    @router.post("/capitol-authorization", response_model=StaffCapitolAuthorizeResponse)
    async def set_capitol_authorization(
        body: StaffCapitolAuthorizeRequest,
    ) -> StaffCapitolAuthorizeResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            user = await characters_svc.get_or_create_user(session, body.target_discord_id)
            user.capitol_authorized_at = dt.datetime.now(dt.UTC) if body.authorized else None
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="capitol_authorize" if body.authorized else "capitol_revoke",
                    target=str(body.target_discord_id),
                )
            )
        return StaffCapitolAuthorizeResponse(
            target_discord_id=body.target_discord_id, authorized=body.authorized
        )

    @router.post("/ban")
    async def ban_user(body: StaffBanRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            row = (
                await session.execute(select(User).where(User.discord_id == body.target_discord_id))
            ).scalar_one_or_none()
            if row is None:
                row = User(discord_id=body.target_discord_id)
                session.add(row)
                await session.flush()
            row.banned_at = dt.datetime.now(dt.UTC)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="ban",
                    target=str(body.target_discord_id),
                )
            )
        return {"banned": True}

    @router.post("/housing/set-price", response_model=StaffHousingSetPriceResponse)
    async def set_housing_price(body: StaffHousingSetPriceRequest) -> StaffHousingSetPriceResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            property_ = await session.get(Property, body.property_id)
            if property_ is None:
                raise HTTPException(status_code=404, detail=error_message("housing_not_found"))
            property_.asking_price = body.price
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="housing_set_price",
                    target=str(body.property_id),
                    payload={"price": body.price},
                )
            )
        return StaffHousingSetPriceResponse(property_id=body.property_id, price=body.price)

    @router.post("/engagement/timeout", response_model=StaffEngagementTimeoutResponse)
    async def set_engagement_timeout(
        body: StaffEngagementTimeoutRequest,
    ) -> StaffEngagementTimeoutResponse:
        await _require_staff(body.discord_id)
        if body.minutes < 1:
            raise HTTPException(status_code=400, detail=error_message("invalid_minutes"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            settings_row = await session.get(EngagementSettings, 1)
            if settings_row is None:
                settings_row = EngagementSettings(id=1, idle_timeout_minutes=body.minutes)
                session.add(settings_row)
            else:
                settings_row.idle_timeout_minutes = body.minutes
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="engagement_set_timeout",
                    target="engagement_settings",
                    payload={"minutes": body.minutes},
                )
            )
        return StaffEngagementTimeoutResponse(minutes=body.minutes)

    @router.post("/exhaustion/duration", response_model=StaffExhaustionDurationResponse)
    async def set_exhaustion_duration(
        body: StaffExhaustionDurationRequest,
    ) -> StaffExhaustionDurationResponse:
        await _require_staff(body.discord_id)
        if body.ticks < 1:
            raise HTTPException(status_code=400, detail=error_message("invalid_ticks"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            settings_row = await session.get(ExhaustionSettings, 1)
            if settings_row is None:
                settings_row = ExhaustionSettings(id=1, passed_out_ticks=body.ticks)
                session.add(settings_row)
            else:
                settings_row.passed_out_ticks = body.ticks
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="exhaustion_set_duration",
                    target="exhaustion_settings",
                    payload={"ticks": body.ticks},
                )
            )
        return StaffExhaustionDurationResponse(ticks=body.ticks)

    @router.get("/district/{district_id}", response_model=StaffDistrictStateResponse)
    async def district_state(district_id: int, discord_id: int) -> StaffDistrictStateResponse:
        await _require_staff(discord_id)
        if district_id not in content.districts:
            raise HTTPException(status_code=404, detail=error_message("invalid_district"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            row = await session.get(DistrictState, district_id)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=error_message("district_state_not_seeded")
                )
            return StaffDistrictStateResponse(
                district_id=district_id,
                district_name=content.district(district_id).name,
                crisis_level=row.crisis_level,
                crisis_kind=row.crisis_kind,
                unrest=row.unrest,
                peacekeeper_pressure=row.peacekeeper_pressure,
                morale=row.morale,
                capitol_favor=row.capitol_favor,
                quota_progress=row.quota_progress,
                quota_target=row.quota_target,
                treasury=row.treasury,
                crackdown_until_tick=row.crackdown_until_tick,
            )

    @router.post("/district/crackdown", response_model=StaffCrackdownResponse)
    async def trigger_crackdown(body: StaffCrackdownRequest) -> StaffCrackdownResponse:
        await _require_staff(body.discord_id)
        if body.district_id not in content.districts:
            raise HTTPException(status_code=404, detail=error_message("invalid_district"))
        duration = body.duration_ticks or constants.CRACKDOWN_DEFAULT_DURATION_TICKS
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            current_tick = await _current_tick(session)
            row = await session.get(DistrictState, body.district_id)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=error_message("district_state_not_seeded")
                )
            row.crackdown_until_tick = current_tick + duration
            row.peacekeeper_pressure = min(
                1.0, row.peacekeeper_pressure + constants.CRACKDOWN_PRESSURE_DELTA
            )
            until_tick = row.crackdown_until_tick
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="crackdown",
                    target=str(body.district_id),
                    payload={"duration_ticks": duration, "until_tick": until_tick},
                )
            )
        return StaffCrackdownResponse(
            district_id=body.district_id, duration_ticks=duration, until_tick=until_tick
        )

    # ---- NPC management (`/staff npc ...`) ------------------------------

    @router.get("/npcs", response_model=list[StaffNpcSummary])
    async def list_district_npcs(district_id: int, discord_id: int) -> list[StaffNpcSummary]:
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            rows = (
                await session.execute(
                    select(Npc).where(Npc.district_id == district_id).order_by(Npc.name)
                )
            ).scalars()
            return [StaffNpcSummary(id=row.id, name=row.name) for row in rows]

    @router.get("/npcs/locations", response_model=list[StaffLocationOption])
    async def list_district_locations(
        district_id: int, discord_id: int
    ) -> list[StaffLocationOption]:
        await _require_staff(discord_id)
        if district_id not in content.districts:
            raise HTTPException(status_code=404, detail=error_message("invalid_district"))
        return [
            StaffLocationOption(id=loc.id, name=loc.name)
            for loc in content.district(district_id).locations
        ]

    @router.get("/npcs/jobs", response_model=list[StaffJobOption])
    async def list_district_jobs(district_id: int, discord_id: int) -> list[StaffJobOption]:
        await _require_staff(discord_id)
        return [
            StaffJobOption(id=job.id, title=job.title)
            for job in content.jobs.values()
            if job.district == district_id
        ]

    async def _find_npc_by_id(session: AsyncSession, npc_id: str) -> Npc:
        row = await session.get(Npc, npc_id)
        if row is None:
            raise HTTPException(status_code=404, detail=error_message("staff_npc_not_found"))
        return row

    @router.post("/npcs/rename", response_model=StaffNpcSummary)
    async def rename_npc(body: StaffNpcRenameRequest) -> StaffNpcSummary:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            npc = await _find_npc_by_id(session, body.npc_id)
            old_name = npc.name
            npc.name = body.new_name
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_rename",
                    target=npc.id,
                    payload={"old_name": old_name, "new_name": body.new_name},
                )
            )
        return StaffNpcSummary(id=body.npc_id, name=body.new_name)

    @router.post("/npcs/background")
    async def set_npc_background(body: StaffNpcBackgroundRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            npc = await _find_npc_by_id(session, body.npc_id)
            npc.backstory_override = body.backstory
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_set_background",
                    target=npc.id,
                    payload={"backstory": body.backstory},
                )
            )
        return {"updated": True}

    @router.post("/npcs/appearance")
    async def set_npc_appearance(body: StaffNpcAppearanceRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            npc = await _find_npc_by_id(session, body.npc_id)
            npc.appearance_override = body.appearance
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_set_appearance",
                    target=npc.id,
                    payload={"appearance": body.appearance},
                )
            )
        return {"updated": True}

    @router.post("/npcs/traits")
    async def set_npc_traits(body: StaffNpcTraitsRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        trait_list = [t_.strip() for t_ in body.traits.split(",") if t_.strip()]
        if not trait_list:
            raise HTTPException(status_code=400, detail=error_message("npc_needs_trait"))
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            npc = await _find_npc_by_id(session, body.npc_id)
            npc.traits = trait_list
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_set_traits",
                    target=npc.id,
                    payload={"traits": trait_list},
                )
            )
        return {"updated": True}

    @router.post("/npcs/speech")
    async def set_npc_speech(body: StaffNpcSpeechRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            npc = await _find_npc_by_id(session, body.npc_id)
            npc.speech_style = {**npc.speech_style, "tone": body.tone}
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_set_speech",
                    target=npc.id,
                    payload={"tone": body.tone},
                )
            )
        return {"updated": True}

    @router.post("/npcs/add", response_model=StaffNpcSummary)
    async def add_npc(body: StaffNpcAddRequest) -> StaffNpcSummary:
        await _require_staff(body.discord_id)
        if body.district_id not in content.districts:
            raise HTTPException(status_code=404, detail=error_message("invalid_district"))
        district_content = content.district(body.district_id)
        location = next(
            (loc for loc in district_content.locations if loc.id == body.home_location_id), None
        )
        if location is None:
            raise HTTPException(status_code=404, detail=error_message("invalid_location"))
        trait_list = [t_.strip() for t_ in body.traits.split(",") if t_.strip()]
        if not trait_list:
            raise HTTPException(status_code=400, detail=error_message("npc_needs_trait"))
        job_row = content.jobs.get(body.job_id) if body.job_id else None
        if body.job_id and (job_row is None or job_row.district != body.district_id):
            raise HTTPException(status_code=404, detail=error_message("invalid_job"))
        npc_gender = body.gender if body.gender else random.choice(list(Gender)).value
        npc_id = f"staff_{body.district_id}_{uuid.uuid4().hex[:8]}"
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            row = Npc(
                id=npc_id,
                district_id=body.district_id,
                name=body.name,
                age=body.age,
                gender=npc_gender,
                job_id=job_row.id if job_row is not None else None,
                home_location_id=body.home_location_id,
                location_id=body.home_location_id,
                traits=trait_list,
                speech_style={"tone": speech_tone(trait_list)},
                backstory_override=body.backstory,
                appearance_override=body.appearance,
            )
            session.add(row)
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="npc_add",
                    target=npc_id,
                    payload={
                        "name": body.name,
                        "district": body.district_id,
                        "home_location": body.home_location_id,
                    },
                )
            )
        return StaffNpcSummary(id=npc_id, name=body.name)

    # ---------------------------------------------------- Ambient Music

    @router.get("/ambient", response_model=list[AmbientTrackResponse])
    async def list_staff_ambient_tracks(discord_id: int) -> list[AmbientTrackResponse]:
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        try:
            async with session_scope(factory) as session:
                tracks = await ambient_svc.list_ambient_tracks(session)
                return [
                    AmbientTrackResponse(
                        id=t.id,
                        title=t.title,
                        file_url=f"/{t.file_path}",
                        scope=t.scope,
                        district_id=t.district_id,
                        location_id=t.location_id,
                        channel_id=t.channel_id,
                    )
                    for t in tracks
                ]
        except Exception as exc:
            logger.warning("Could not list ambient tracks (table may not exist yet): %s", exc)
            return []

    @router.post("/ambient/upload", response_model=AmbientTrackResponse)
    async def upload_staff_ambient_track(
        discord_id: int = Form(...),
        title: str = Form(...),
        scope: str = Form("global"),
        district_id: str | None = Form(None),
        location_id: str | None = Form(None),
        channel_id: str | None = Form(None),
        file: UploadFile = File(...),  # noqa: B008 -- FastAPI's own sentinel-default idiom
    ) -> AmbientTrackResponse:
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)

        parsed_district_id: int | None = None
        if district_id is not None and str(district_id).strip():
            with contextlib.suppress(ValueError):
                parsed_district_id = int(str(district_id).strip())

        clean_location_id = location_id.strip() if location_id and location_id.strip() else None
        clean_channel_id = channel_id.strip() if channel_id and channel_id.strip() else None

        file_bytes = await file.read()
        # `static_dir` (this router's own parameter) is already resolved to
        # `STATIC_DIR` by `create_app` when the caller passes none -- no
        # second fallback needed, and `STATIC_DIR` isn't defined in this
        # module anyway (it's `app.py`'s own constant).
        rel_path = ambient_svc.save_ambient_audio_bytes(
            file_bytes, file.filename or "track.mp3", static_dir
        )
        async with session_scope(factory) as session:
            try:
                track = await ambient_svc.create_ambient_track(
                    session,
                    title=title,
                    file_path=rel_path,
                    scope=scope,
                    district_id=parsed_district_id,
                    location_id=clean_location_id,
                    channel_id=clean_channel_id,
                    created_by_staff_discord_id=discord_id,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return AmbientTrackResponse(
                id=track.id,
                title=track.title,
                file_url=f"/{track.file_path}",
                scope=track.scope,
                district_id=track.district_id,
                location_id=track.location_id,
                channel_id=track.channel_id,
            )

    @router.post("/ambient/{track_id}/delete")
    async def delete_staff_ambient_track(
        track_id: int, body: DeleteAmbientTrackRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await ambient_svc.delete_ambient_track(session, track_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    @router.get("/flags", response_model=FeatureFlagsResponse)
    async def list_feature_flags(discord_id: int) -> FeatureFlagsResponse:
        """Backs the Staff tab's flags panel -- same `/staff feature list`
        catalog `panem_bot.cogs.staff` serves, so either surface can be
        used interchangeably to toggle a beta tab/command/system."""
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            overrides = await feature_flags_svc.list_states(session)
        flags = [
            FeatureFlagSummary(
                key=key,
                description=description,
                state=overrides.get(key, feature_flags_svc.FlagState.ENABLED).value,
            )
            for key, description in feature_flags_svc.KNOWN_FLAGS.items()
        ]
        flags += [
            FeatureFlagSummary(key=key, description=None, state=state.value)
            for key, state in overrides.items()
            if key not in feature_flags_svc.KNOWN_FLAGS
        ]
        return FeatureFlagsResponse(flags=flags)

    @router.post("/flags/set")
    async def set_feature_flag(body: FeatureFlagSetRequest) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        clean_key = body.key.strip()
        if not clean_key:
            raise HTTPException(status_code=400, detail=error_message("invalid_key"))
        try:
            state = feature_flags_svc.FlagState(body.state)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=error_message("invalid_state")) from exc
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await feature_flags_svc.set_state(
                session, clean_key, state, updated_by_discord_id=body.discord_id
            )
            session.add(
                StaffAction(
                    staff_discord_id=body.discord_id,
                    action="feature_set",
                    target=clean_key,
                    payload={"state": state.value},
                )
            )
        return {"ok": True}

    return router


class DistrictLorePersonResponse(BaseModel):
    id: int
    district_id: int
    role: str
    name: str
    character_id: int | None = None
    character_name: str | None = None
    is_active: bool
    notes: str


class DistrictLoreResponse(BaseModel):
    district_id: int
    classification: str | None = None
    adjectives: list[str] = Field(default_factory=list)
    accent_notes: str = ""
    urban_rural_notes: str = ""
    academy_name: str | None = None
    academy_notes: str = ""
    games_history: str = ""
    regime_notes: str = ""
    opinions: dict[str, str] = Field(default_factory=dict)
    misc_notes: str = ""
    updated_by: int | None = None
    people: list[DistrictLorePersonResponse] = Field(default_factory=list)


class DistrictLoreCatalogResponse(BaseModel):
    districts: list[DistrictLoreResponse]


class UpsertDistrictLoreRequest(BaseModel):
    discord_id: int
    classification: str | None = None
    adjectives: list[str] = Field(default_factory=list)
    accent_notes: str = ""
    urban_rural_notes: str = ""
    academy_name: str | None = None
    academy_notes: str = ""
    games_history: str = ""
    regime_notes: str = ""
    opinions: dict[str, str] = Field(default_factory=dict)
    misc_notes: str = ""


class CreateDistrictLorePersonRequest(BaseModel):
    discord_id: int
    role: str
    name: str
    character_id: int | None = None
    is_active: bool = True
    notes: str = ""


class UpdateDistrictLorePersonRequest(BaseModel):
    discord_id: int
    role: str | None = None
    name: str | None = None
    character_id: int | None = None
    character_id_set: bool = False
    is_active: bool | None = None
    notes: str | None = None


class DeleteDistrictLorePersonRequest(BaseModel):
    discord_id: int


class PanemHistoryEntryResponse(BaseModel):
    id: int
    keywords: list[str]
    text: str
    created_by_staff_discord_id: int


class PanemHistoryCatalogResponse(BaseModel):
    entries: list[PanemHistoryEntryResponse]


class CreatePanemHistoryEntryRequest(BaseModel):
    discord_id: int
    keywords: list[str] = Field(default_factory=list)
    text: str = ""


class DeletePanemHistoryEntryRequest(BaseModel):
    discord_id: int


class WorldLoreResponse(BaseModel):
    alternate_universe_notes: str = ""


class UpdateWorldLoreRequest(BaseModel):
    discord_id: int
    alternate_universe_notes: str = ""


def _panem_history_entry_response(row: PanemHistoryEntry) -> PanemHistoryEntryResponse:
    return PanemHistoryEntryResponse(
        id=row.id,
        keywords=list(row.keywords),
        text=row.text,
        created_by_staff_discord_id=row.created_by_staff_discord_id,
    )


def _district_lore_person_response(row: DistrictLorePerson) -> DistrictLorePersonResponse:
    return DistrictLorePersonResponse(
        id=row.id,
        district_id=row.district_id,
        role=row.role,
        name=row.name,
        character_id=row.character_id,
        character_name=row.character.name if row.character is not None else None,
        is_active=row.is_active,
        notes=row.notes,
    )


def _district_lore_response(
    district_id: int, lore: DistrictLore | None, people: list[DistrictLorePerson]
) -> DistrictLoreResponse:
    base = DistrictLoreResponse(district_id=district_id)
    if lore is not None:
        base = DistrictLoreResponse(
            district_id=district_id,
            classification=lore.classification,
            adjectives=list(lore.adjectives),
            accent_notes=lore.accent_notes,
            urban_rural_notes=lore.urban_rural_notes,
            academy_name=lore.academy_name,
            academy_notes=lore.academy_notes,
            games_history=lore.games_history,
            regime_notes=lore.regime_notes,
            opinions=dict(lore.opinions),
            misc_notes=lore.misc_notes,
            updated_by=lore.updated_by,
        )
    base.people = [_district_lore_person_response(p) for p in people]
    return base


def build_district_lore_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Activity's staff-only History tab: staff-authored district
    context (adjectives, accent notes, urban/rural feel, career academy
    naming, a natural-language Games-performance summary, opinions of other
    districts, inner/outlier classification, and victor/mentor rosters)
    that `panem_bot.services.dialogue` folds a short, capped excerpt of
    into an NPC's prompt (see `panem_shared.district_lore.prompt_summary`).

    Every route here re-checks `discord_staff.fetch_is_staff` itself, same
    posture as `build_staff_router` -- this is staff-only content (district
    opinions, regime notes) that a player's own dashboard session should
    never be able to read or write just by knowing the URL, not only a
    write-time check."""
    router = APIRouter(prefix="/activity/dashboard/history", tags=["dashboard"])

    async def _require_staff(discord_id: int) -> None:
        ok = await discord_staff.fetch_is_staff(
            discord_id,
            bot_token=discord_token,
            guild_id=discord_guild_id,
            staff_role_ids=staff_role_ids,
            staff_user_ids=staff_user_ids,
        )
        if not ok:
            raise HTTPException(status_code=403, detail=error_message("staff_only"))

    @router.get("/districts", response_model=DistrictLoreCatalogResponse)
    async def all_district_lore(discord_id: int) -> DistrictLoreCatalogResponse:
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            lore_by_district = {
                row.district_id: row for row in await district_lore_svc.list_lore(session)
            }
            people_by_district: dict[int, list[DistrictLorePerson]] = {}
            for person in await district_lore_svc.list_people_all(session):
                people_by_district.setdefault(person.district_id, []).append(person)
            districts = [
                _district_lore_response(
                    did, lore_by_district.get(did), people_by_district.get(did, [])
                )
                for did in range(13)
            ]
            return DistrictLoreCatalogResponse(districts=districts)

    @router.get("/districts/{district_id}", response_model=DistrictLoreResponse)
    async def one_district_lore(district_id: int, discord_id: int) -> DistrictLoreResponse:
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            lore = await district_lore_svc.get_lore(session, district_id)
            people = await district_lore_svc.list_people(session, district_id)
            return _district_lore_response(district_id, lore, people)

    @router.put("/districts/{district_id}", response_model=DistrictLoreResponse)
    async def save_district_lore(
        district_id: int, body: UpsertDistrictLoreRequest
    ) -> DistrictLoreResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                lore = await district_lore_svc.upsert_lore(
                    session,
                    district_id,
                    classification=body.classification,
                    adjectives=body.adjectives,
                    accent_notes=body.accent_notes,
                    urban_rural_notes=body.urban_rural_notes,
                    academy_name=body.academy_name,
                    academy_notes=body.academy_notes,
                    games_history=body.games_history,
                    regime_notes=body.regime_notes,
                    opinions=body.opinions,
                    misc_notes=body.misc_notes,
                    updated_by=body.discord_id,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            people = await district_lore_svc.list_people(session, district_id)
            return _district_lore_response(district_id, lore, people)

    @router.post("/districts/{district_id}/people", response_model=DistrictLorePersonResponse)
    async def create_district_lore_person(
        district_id: int, body: CreateDistrictLorePersonRequest
    ) -> DistrictLorePersonResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                row = await district_lore_svc.create_person(
                    session,
                    district_id=district_id,
                    role=body.role,
                    name=body.name,
                    character_id=body.character_id,
                    is_active=body.is_active,
                    notes=body.notes,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            if row.character_id is not None:
                await session.refresh(row, attribute_names=["character"])
            return _district_lore_person_response(row)

    @router.patch("/people/{person_id}", response_model=DistrictLorePersonResponse)
    async def update_district_lore_person(
        person_id: int, body: UpdateDistrictLorePersonRequest
    ) -> DistrictLorePersonResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                row = await district_lore_svc.update_person(
                    session,
                    person_id,
                    role=body.role,
                    name=body.name,
                    character_id=body.character_id,
                    character_id_set=body.character_id_set,
                    is_active=body.is_active,
                    notes=body.notes,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            await session.refresh(row, attribute_names=["character"])
            return _district_lore_person_response(row)

    @router.post("/people/{person_id}/delete")
    async def delete_district_lore_person(
        person_id: int, body: DeleteDistrictLorePersonRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await district_lore_svc.delete_person(session, person_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    # ---------------------------------------------------- Panem-wide history

    @router.get("/panem-history", response_model=PanemHistoryCatalogResponse)
    async def list_panem_history(discord_id: int) -> PanemHistoryCatalogResponse:
        """The nation-wide counterpart to the per-district sections above --
        `panem_shared.lore.PanemHistoryEntry` rows every NPC in every
        district can draw on when a proxied line matches one of an entry's
        keywords (`panem_bot.services.dialogue`), previously only
        manageable via `/staff lore history-add|remove|list`."""
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            entries = await lore_svc.list_history_entries(session)
            return PanemHistoryCatalogResponse(
                entries=[_panem_history_entry_response(e) for e in entries]
            )

    @router.post("/panem-history", response_model=PanemHistoryEntryResponse)
    async def create_panem_history(
        body: CreatePanemHistoryEntryRequest,
    ) -> PanemHistoryEntryResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                entry = await lore_svc.add_history_entry(
                    session,
                    keywords=body.keywords,
                    text=body.text,
                    created_by_staff_discord_id=body.discord_id,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return _panem_history_entry_response(entry)

    @router.post("/panem-history/{entry_id}/delete")
    async def delete_panem_history(
        entry_id: int, body: DeletePanemHistoryEntryRequest
    ) -> dict[str, bool]:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                await lore_svc.delete_history_entry(session, entry_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"deleted": True}

    @router.get("/world-lore", response_model=WorldLoreResponse)
    async def get_world_lore(discord_id: int) -> WorldLoreResponse:
        """`panem_shared.lore.WorldLoreSettings`'s singleton "Alternate
        Universe" notes -- unconditional background every NPC in the
        nation keeps in mind, unlike the keyword-gated history entries
        above. Previously only manageable via `/staff lore au-set|au-show`."""
        await _require_staff(discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            row = await lore_svc.get_world_lore(session)
            return WorldLoreResponse(
                alternate_universe_notes=row.alternate_universe_notes if row is not None else ""
            )

    @router.put("/world-lore", response_model=WorldLoreResponse)
    async def save_world_lore(body: UpdateWorldLoreRequest) -> WorldLoreResponse:
        await _require_staff(body.discord_id)
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            try:
                row = await lore_svc.set_world_lore(
                    session, alternate_universe_notes=body.alternate_universe_notes
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            return WorldLoreResponse(alternate_universe_notes=row.alternate_universe_notes)

    return router


def build_ambient_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    router = APIRouter(prefix="/activity/dashboard/ambient", tags=["dashboard"])

    @router.get("/tracks", response_model=list[AmbientTrackResponse])
    async def get_ambient_tracks(
        district_id: int | None = None,
        location_id: str | None = None,
        channel_id: str | None = None,
    ) -> list[AmbientTrackResponse]:
        factory = _require_session_factory(session_factory)
        try:
            async with session_scope(factory) as session:
                tracks = await ambient_svc.get_matching_ambient_tracks(
                    session, district_id=district_id, location_id=location_id, channel_id=channel_id
                )
                return [
                    AmbientTrackResponse(
                        id=t.id,
                        title=t.title,
                        file_url=f"/{t.file_path}",
                        scope=t.scope,
                        district_id=t.district_id,
                        location_id=t.location_id,
                        channel_id=t.channel_id,
                    )
                    for t in tracks
                ]
        except Exception as exc:
            logger.warning("Could not fetch ambient tracks (table may not exist yet): %s", exc)
            return []

    return router


# ============================================================== Hobbies


class HobbySelectedSummary(BaseModel):
    hobby_id: str
    name: str
    verb: str
    description: str
    level: str
    sessions_played: int
    on_cooldown: bool
    owns_tool: bool
    tool_name: str | None = None


class HobbyAvailableSummary(BaseModel):
    hobby_id: str
    name: str
    description: str
    tool_name: str | None = None


class HobbiesStatusResponse(BaseModel):
    max_hobbies: int
    selected: list[HobbySelectedSummary]
    available: list[HobbyAvailableSummary]


class HobbySelectRequest(BaseModel):
    discord_id: int
    hobby_id: str


class HobbySelectResponse(BaseModel):
    hobby_id: str
    name: str
    tool_name: str | None = None


class HobbyForgetRequest(BaseModel):
    discord_id: int
    hobby_id: str


class HobbyPlayRequest(BaseModel):
    discord_id: int
    hobby_id: str
    # Whether the canvas minigame (`static/hobby.js` + `games/fishing.js`/
    # `games/gardening.js`/`games/bake.js`) landed its own win condition --
    # required (not defaulted) on purpose, the same AND-gate `/hobby play`'s
    # Discord-side `HobbyTimingView` already enforces: a session can only
    # succeed if *both* the minigame and the probability roll below hit,
    # so there's no way to skip straight to the roll by omitting this.
    timing_hit: bool


class HobbyPlayResponse(BaseModel):
    success: bool
    collectible_name: str | None = None
    collectible_rarity: str | None = None
    chain_started: bool = False
    leveled_up_to: str | None = None


def _hobby_summary_rows(
    content: ContentBundle,
    owned: list[CharacterHobby],
    inventory_by_good: dict[str, int],
    current_tick: int,
) -> tuple[list[HobbySelectedSummary], list[HobbyAvailableSummary]]:
    owned_ids = {row.hobby_id for row in owned}
    selected = []
    for row in owned:
        hobby = content.hobbies.get(row.hobby_id)
        if hobby is None:
            continue
        owns_tool = hobbies_svc.has_tool(hobby, inventory_by_good)
        on_cooldown = (
            row.last_played_tick is not None
            and current_tick - row.last_played_tick < constants.HOBBY_SESSION_COOLDOWN_TICKS
        )
        tool_name = content.goods[hobby.tool_good_id].name if hobby.tool_good_id else None
        selected.append(
            HobbySelectedSummary(
                hobby_id=hobby.id,
                name=hobby.name,
                verb=hobby.verb,
                description=hobby.description,
                level=hobby_levels.hobby_level_for_sessions(row.sessions_played).value,
                sessions_played=row.sessions_played,
                on_cooldown=on_cooldown,
                owns_tool=owns_tool,
                tool_name=tool_name,
            )
        )
    available = [
        HobbyAvailableSummary(
            hobby_id=hobby.id,
            name=hobby.name,
            description=hobby.description,
            tool_name=content.goods[hobby.tool_good_id].name if hobby.tool_good_id else None,
        )
        for hobby in content.hobbies.values()
        if hobby.id not in owned_ids
    ]
    return selected, available


def build_hobbies_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Hobbies tab's REST surface -- mirrors `/hobby select|forget|
    play` (`panem_shared.hobbies`). `/play` requires `timing_hit` (the
    dashboard's own canvas minigame result, from `static/hobby.js` +
    `games/fishing.js`/`games/gardening.js`/`games/bake.js`) exactly the
    same way Discord's `/hobby play` requires its `HobbyTimingView`
    button press to land first -- success is `timing_hit AND` the usual
    probability roll, never the roll alone."""
    router = APIRouter(prefix="/activity/dashboard/hobbies", tags=["dashboard"])

    async def _inventory_by_good(session: AsyncSession, character_id: int) -> dict[str, int]:
        rows = (
            (
                await session.execute(
                    select(Inventory).where(
                        Inventory.owner_kind == OwnerKind.CHARACTER.value,
                        Inventory.owner_id == str(character_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        return {row.good_id: row.qty for row in rows}

    @router.get("/{character_id}/status", response_model=HobbiesStatusResponse)
    async def hobbies_status(character_id: int, discord_id: int) -> HobbiesStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            owned = await hobbies_svc.selected_hobbies(session, character.id)
            inventory_by_good = await _inventory_by_good(session, character.id)
            selected, available = _hobby_summary_rows(
                content, owned, inventory_by_good, current_tick
            )
        return HobbiesStatusResponse(
            max_hobbies=constants.MAX_HOBBIES_PER_CHARACTER, selected=selected, available=available
        )

    @router.post("/{character_id}/select", response_model=HobbySelectResponse)
    async def hobbies_select(character_id: int, body: HobbySelectRequest) -> HobbySelectResponse:
        factory = _require_session_factory(session_factory)
        hobby = content.hobbies.get(body.hobby_id)
        if hobby is None:
            raise HTTPException(status_code=404, detail=error_message("hobby_not_found"))
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="hobbies",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await hobbies_svc.select_hobby(session, character, body.hobby_id, content)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        tool_name = content.goods[hobby.tool_good_id].name if hobby.tool_good_id else None
        return HobbySelectResponse(hobby_id=hobby.id, name=hobby.name, tool_name=tool_name)

    @router.post("/{character_id}/forget")
    async def hobbies_forget(character_id: int, body: HobbyForgetRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="hobbies",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await hobbies_svc.forget_hobby(session, character, body.hobby_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/play", response_model=HobbyPlayResponse)
    async def hobbies_play(character_id: int, body: HobbyPlayRequest) -> HobbyPlayResponse:
        factory = _require_session_factory(session_factory)
        hobby = content.hobbies.get(body.hobby_id)
        if hobby is None:
            raise HTTPException(status_code=404, detail=error_message("hobby_not_found"))
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            character_hobby = (
                await session.execute(
                    select(CharacterHobby).where(
                        CharacterHobby.character_id == character.id,
                        CharacterHobby.hobby_id == body.hobby_id,
                    )
                )
            ).scalar_one_or_none()
            if character_hobby is None:
                raise HTTPException(status_code=400, detail=error_message("hobby_not_selected"))
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="hobbies",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            current_tick = await _current_tick(session)
            try:
                hobbies_svc.check_can_play(character_hobby, current_tick)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            inventory_by_good = await _inventory_by_good(session, character.id)
            owns_tool = hobbies_svc.has_tool(hobby, inventory_by_good)
            probability = hobbies_svc.session_success_probability(
                hobby, character_hobby.sessions_played, owns_tool
            )
            rng = random.Random()
            success = body.timing_hit and rng.random() < probability
            outcome = await hobbies_svc.resolve_session(
                session,
                character=character,
                character_hobby=character_hobby,
                hobby=hobby,
                content=content,
                current_tick=current_tick,
                success=success,
                rng=rng,
            )
            collectible_name = outcome.collectible.name if outcome.collectible else None
            collectible_rarity = outcome.collectible.rarity.value if outcome.collectible else None
        return HobbyPlayResponse(
            success=outcome.success,
            collectible_name=collectible_name,
            collectible_rarity=collectible_rarity,
            chain_started=outcome.chain_started,
            leveled_up_to=outcome.leveled_up_to.value if outcome.leveled_up_to else None,
        )

    return router


# =============================================================== Museum


class MuseumSlotSummary(BaseModel):
    slot_id: int
    wing: str
    position: int
    collectible_id: str
    name: str
    rarity: str
    description: str


class MuseumUndonatedSummary(BaseModel):
    instance_id: int
    collectible_id: str
    name: str
    rarity: str
    source: str


class MuseumResponse(BaseModel):
    slots: list[MuseumSlotSummary]
    undonated: list[MuseumUndonatedSummary]
    presets: list[str]


class MuseumDonateRequest(BaseModel):
    discord_id: int
    instance_id: int


class MuseumDonateResponse(BaseModel):
    collectible_id: str
    name: str
    reward: int


class MuseumOrganizeRequest(BaseModel):
    discord_id: int
    slot_id: int
    wing: str
    position: int = 0


class MuseumPresetRequest(BaseModel):
    discord_id: int
    preset: str


def build_museum_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The Museum tab's REST surface (`panem_shared.museum`) -- a
    character's own collection only; viewing someone else's museum stays
    a `/museum view` Discord-only feature for now."""
    router = APIRouter(prefix="/activity/dashboard/museum", tags=["dashboard"])

    @router.get("/{character_id}/status", response_model=MuseumResponse)
    async def museum_get(character_id: int, discord_id: int) -> MuseumResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            slots = await museum_svc.museum_slots(session, character.id)
            slot_summaries = []
            for slot in slots:
                instance = await session.get(CollectibleInstance, slot.collectible_instance_id)
                collectible = (
                    content.collectibles.get(instance.collectible_id) if instance else None
                )
                if collectible is None:
                    continue
                slot_summaries.append(
                    MuseumSlotSummary(
                        slot_id=slot.id,
                        wing=slot.wing,
                        position=slot.position,
                        collectible_id=collectible.id,
                        name=collectible.name,
                        rarity=collectible.rarity.value,
                        description=collectible.description,
                    )
                )
            instances = await museum_svc.undonated_instances(session, character.id)
            undonated = []
            for instance in instances:
                collectible = content.collectibles.get(instance.collectible_id)
                if collectible is None:
                    continue
                undonated.append(
                    MuseumUndonatedSummary(
                        instance_id=instance.id,
                        collectible_id=collectible.id,
                        name=collectible.name,
                        rarity=collectible.rarity.value,
                        source=instance.source,
                    )
                )
        return MuseumResponse(
            slots=slot_summaries, undonated=undonated, presets=list(constants.MUSEUM_PRESETS)
        )

    @router.post("/{character_id}/donate", response_model=MuseumDonateResponse)
    async def museum_donate(character_id: int, body: MuseumDonateRequest) -> MuseumDonateResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            current_tick = await _current_tick(session)
            try:
                collectible, reward = await museum_svc.donate(
                    session,
                    character=character,
                    instance_id=body.instance_id,
                    content=content,
                    current_tick=current_tick,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return MuseumDonateResponse(
            collectible_id=collectible.id, name=collectible.name, reward=reward
        )

    @router.post("/{character_id}/organize")
    async def museum_organize(character_id: int, body: MuseumOrganizeRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                await museum_svc.move(
                    session,
                    character=character,
                    slot_id=body.slot_id,
                    wing=body.wing,
                    position=body.position,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/preset")
    async def museum_preset(character_id: int, body: MuseumPresetRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            try:
                await museum_svc.apply_preset(
                    session, character_id=character.id, preset=body.preset, content=content
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    return router


# ============================================================== Weather


class WeatherEventSummary(BaseModel):
    kind: str
    severity: int
    status: str
    predicted_start_tick: int
    actual_start_tick: int | None = None
    actual_end_tick: int | None = None


class WeatherDayForecast(BaseModel):
    day_index: int
    season: str
    condition: str
    temp_low: int
    temp_high: int
    # Any still-`FORECAST`-status event (thunderstorm/blizzard/etc) whose
    # `predicted_start_tick` falls on this day -- `None` on an ordinary
    # clear/rain/snow day. Separate from `WeatherStatusResponse.active_
    # event`/`upcoming_event` below (which stay singular for `home.js`'s
    # hero panel): this is what lets the 10-day forecast list show each
    # day's own predicted event inline instead of just one at a time.
    event: WeatherEventSummary | None = None


class WeatherPropertySummary(BaseModel):
    property_id: int
    kind: str
    damage_level: int
    prep: dict[str, int]


class WeatherStatusResponse(BaseModel):
    district_id: int
    today: WeatherDayForecast | None = None
    tomorrow: WeatherDayForecast | None = None
    active_event: WeatherEventSummary | None = None
    upcoming_event: WeatherEventSummary | None = None
    property: WeatherPropertySummary | None = None
    # Today plus the next 9 days (10 total, matching `constants.WEATHER_
    # FORECAST_LEAD_DAYS`'s rolling generation window) -- `today`/
    # `tomorrow` above stay as they were for whatever already reads them,
    # this is purely additive for the Weather tab's own 10-day view.
    forecast_days: list[WeatherDayForecast] = Field(default_factory=list)


class WeatherPrepareRequest(BaseModel):
    discord_id: int
    kind: str


class WeatherPrepareResponse(BaseModel):
    kind: str
    level: int


class WeatherRepairRequest(BaseModel):
    discord_id: int
    points: int


class WeatherRepairResponse(BaseModel):
    points: int
    cost: int
    damage_level: int


def _forecast_summary(
    row: WeatherForecast, day_index: int, event: WeatherEvent | None = None
) -> WeatherDayForecast:
    return WeatherDayForecast(
        day_index=day_index,
        season=row.season,
        condition=row.condition,
        temp_low=row.temp_low,
        temp_high=row.temp_high,
        event=_event_summary(event) if event is not None else None,
    )


def _event_summary(row: WeatherEvent) -> WeatherEventSummary:
    return WeatherEventSummary(
        kind=row.kind,
        severity=row.severity,
        status=row.status,
        predicted_start_tick=row.predicted_start_tick,
        actual_start_tick=row.actual_start_tick,
        actual_end_tick=row.actual_end_tick,
    )


def build_weather_router(*, session_factory: async_sessionmaker[AsyncSession] | None) -> APIRouter:
    """The Weather tab's REST surface (`panem_shared.weather`) -- forecast
    lookups plus property prep/repair. Generation itself (forecasts,
    activating/ending events) stays `panem_bot.cogs.weather`'s poll; this
    only ever reads what that poll has already written, the same split
    `/weather forecast` and `/housing prepare|repair` already use on the
    Discord side."""
    router = APIRouter(prefix="/activity/dashboard/weather", tags=["dashboard"])

    @router.get("/{character_id}/status", response_model=WeatherStatusResponse)
    async def weather_status(character_id: int, discord_id: int) -> WeatherStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district_id = character.current_district_id
            current_tick = await _current_tick(session)
            today_index = simtime.day_index(current_tick)
            # Literal `+ 1` ("tomorrow"), not `+ constants.WEATHER_
            # FORECAST_LEAD_DAYS` -- see that constant's own docstring
            # (it now governs the 10-day generation/display window below,
            # not what counts as "the actual next calendar day" here).
            lead_index = today_index + 1

            today_row = await session.get(WeatherForecast, (district_id, today_index))
            tomorrow_row = await session.get(WeatherForecast, (district_id, lead_index))
            active = await weather_svc.active_event_for_district(session, district_id)
            upcoming = (
                await session.execute(
                    select(WeatherEvent)
                    .where(
                        WeatherEvent.district_id == district_id,
                        WeatherEvent.status == WeatherEventStatus.FORECAST.value,
                    )
                    .order_by(WeatherEvent.day_index)
                    .limit(1)
                )
            ).scalar_one_or_none()

            # The 10-day-ahead view: today plus the next 9 days, each with
            # whatever `FORECAST`-status event (if any) lands on it --
            # `WEATHER_FORECAST_LEAD_DAYS`'s own rolling-window generation
            # (see `panem_bot.cogs.weather`'s poll) is what keeps all of
            # these rows already sitting ready; a day missing a row just
            # doesn't get an entry (the same cold-start/just-deployed gap
            # that constant's docstring already documents).
            day_indices = list(
                range(today_index, today_index + constants.WEATHER_FORECAST_LEAD_DAYS)
            )
            window_rows = (
                (
                    await session.execute(
                        select(WeatherForecast).where(
                            WeatherForecast.district_id == district_id,
                            WeatherForecast.day_index.in_(day_indices),
                        )
                    )
                )
                .scalars()
                .all()
            )
            window_events = (
                (
                    await session.execute(
                        select(WeatherEvent).where(
                            WeatherEvent.district_id == district_id,
                            WeatherEvent.status == WeatherEventStatus.FORECAST.value,
                            WeatherEvent.day_index.in_(day_indices),
                        )
                    )
                )
                .scalars()
                .all()
            )
            events_by_day = {event.day_index: event for event in window_events}
            forecast_days = [
                _forecast_summary(row, row.day_index, events_by_day.get(row.day_index))
                for row in sorted(window_rows, key=lambda row: row.day_index)
            ]

            property_summary = None
            if character.housing_property_id is not None:
                home = await session.get(Property, character.housing_property_id)
                if home is not None:
                    property_summary = WeatherPropertySummary(
                        property_id=home.id,
                        kind=home.kind,
                        damage_level=home.damage_level,
                        prep=dict(home.weather_prep),
                    )
        return WeatherStatusResponse(
            district_id=district_id,
            today=_forecast_summary(today_row, today_index) if today_row else None,
            tomorrow=_forecast_summary(tomorrow_row, lead_index) if tomorrow_row else None,
            active_event=_event_summary(active) if active else None,
            upcoming_event=_event_summary(upcoming) if upcoming else None,
            property=property_summary,
            forecast_days=forecast_days,
        )

    @router.post("/{character_id}/prepare", response_model=WeatherPrepareResponse)
    async def weather_prepare(
        character_id: int, body: WeatherPrepareRequest
    ) -> WeatherPrepareResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            home = (
                await session.get(Property, character.housing_property_id)
                if character.housing_property_id is not None
                else None
            )
            if home is None:
                raise HTTPException(status_code=400, detail=error_message("weather_no_property"))
            try:
                level = await weather_svc.prepare_property(
                    session, character=character, property_row=home, kind=body.kind
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return WeatherPrepareResponse(kind=body.kind, level=level)

    @router.post("/{character_id}/repair", response_model=WeatherRepairResponse)
    async def weather_repair(
        character_id: int, body: WeatherRepairRequest
    ) -> WeatherRepairResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            home = (
                await session.get(Property, character.housing_property_id)
                if character.housing_property_id is not None
                else None
            )
            if home is None:
                raise HTTPException(status_code=400, detail=error_message("weather_no_property"))
            try:
                cost = await weather_svc.repair_property(
                    session, character=character, property_row=home, points=body.points
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            damage_level = home.damage_level
        return WeatherRepairResponse(points=body.points, cost=cost, damage_level=damage_level)

    return router


# ============================================================= Bulletin


class BulletinEntrySummary(BaseModel):
    entry_id: int
    tag: str
    title: str
    body: str
    district_id: int | None = None
    posted_tick: int
    event_tick: int | None = None
    requirements: str | None = None
    danger_level: int | None = None
    interested: bool = False
    category: str | None = None
    hidden: bool = False
    image_url: str | None = None
    # Every entry's owner-ness, surfaced so the frontend can tell "Retract"
    # (the real, owner-only removal -- only ever true for a player's own
    # post) apart from "Hide" (the per-viewer removal everyone else, and
    # system entries, get instead).
    is_own_post: bool = False


class BulletinBoardResponse(BaseModel):
    entries: list[BulletinEntrySummary]


class BulletinPostRequest(BaseModel):
    discord_id: int
    title: str
    body: str = ""
    event_tick: int | None = None
    requirements: str | None = None
    npc_hosted: bool = False
    world_wide: bool = False
    image_url: str | None = None


class BulletinRetractRequest(BaseModel):
    discord_id: int
    entry_id: int


class BulletinInterestRequest(BaseModel):
    discord_id: int
    entry_id: int
    interested: bool = True


class BulletinHideRequest(BaseModel):
    discord_id: int
    entry_id: int
    hidden: bool = True


class BulletinRemindRequest(BaseModel):
    discord_id: int
    entry_id: int
    lead_ticks: int = 1


class BulletinOrganizeRequest(BaseModel):
    discord_id: int
    entry_id: int
    position: int
    category: str | None = None


class BulletinResetRequest(BaseModel):
    discord_id: int


def build_bulletin_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Bulletin tab's REST surface (`panem_shared.bulletin`) -- the
    board itself, posting/retracting, interest marking, reminders, and
    per-viewer drag-organize. Nothing here ever posts a *system* entry
    (weather/global-event/rumor) -- those only ever come from `panem_bot.
    cogs.weather`'s poll, `panem_bot.cogs.rumors`'s spawn loop, and
    `/staff event create|conclude`."""
    router = APIRouter(prefix="/activity/dashboard/bulletin", tags=["dashboard"])

    @router.get("/{character_id}/board", response_model=BulletinBoardResponse)
    async def bulletin_board(character_id: int, discord_id: int) -> BulletinBoardResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, discord_id)
            rows = await bulletin_svc.board_for(
                session, district_id=character.current_district_id, viewer_user_id=user.id
            )
            entries = [
                BulletinEntrySummary(
                    entry_id=entry.id,
                    tag=entry.tag,
                    title=entry.title,
                    body=entry.body,
                    district_id=entry.district_id,
                    posted_tick=entry.posted_tick,
                    event_tick=entry.event_tick,
                    requirements=entry.requirements,
                    danger_level=entry.danger_level,
                    interested=bool(state.interested) if state is not None else False,
                    category=state.category if state is not None else None,
                    hidden=bool(state.hidden) if state is not None else False,
                    is_own_post=entry.posted_by_user_id == user.id,
                    image_url=entry.image_url,
                )
                for entry, state in rows
            ]
        return BulletinBoardResponse(entries=entries)

    @router.post("/{character_id}/post")
    async def bulletin_post(character_id: int, body: BulletinPostRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            current_tick = await _current_tick(session)
            try:
                await bulletin_svc.post_player_entry(
                    session,
                    user=user,
                    tag="NPC hosted" if body.npc_hosted else "Player hosted",
                    title=body.title,
                    body=body.body,
                    district_id=None if body.world_wide else character.current_district_id,
                    location_id=None if body.world_wide else character.location_id,
                    posted_tick=current_tick,
                    event_tick=body.event_tick,
                    requirements=body.requirements,
                    npc_hosted=body.npc_hosted,
                    image_url=body.image_url,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/retract")
    async def bulletin_retract(character_id: int, body: BulletinRetractRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await bulletin_svc.retract(session, user=user, entry_id=body.entry_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/interest")
    async def bulletin_interest(
        character_id: int, body: BulletinInterestRequest
    ) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await bulletin_svc.set_interest(
                    session, user=user, entry_id=body.entry_id, interested=body.interested
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/hide")
    async def bulletin_hide(character_id: int, body: BulletinHideRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await bulletin_svc.set_hidden(
                    session, user=user, entry_id=body.entry_id, hidden=body.hidden
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/remind")
    async def bulletin_remind(character_id: int, body: BulletinRemindRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            entry = await session.get(BulletinEntry, body.entry_id)
            if entry is None:
                raise HTTPException(
                    status_code=404, detail=error_message("bulletin_entry_not_found")
                )
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            current_tick = await _current_tick(session)
            try:
                await bulletin_svc.schedule_reminder(
                    session,
                    user=user,
                    entry=entry,
                    lead_ticks=body.lead_ticks,
                    current_tick=current_tick,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/organize")
    async def bulletin_organize(
        character_id: int, body: BulletinOrganizeRequest
    ) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                await bulletin_svc.move_entry(
                    session,
                    user=user,
                    entry_id=body.entry_id,
                    position=body.position,
                    category=body.category,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return {"ok": True}

    @router.post("/{character_id}/reset-organize")
    async def bulletin_reset_organize(
        character_id: int, body: BulletinResetRequest
    ) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            user = await characters_svc.get_or_create_user(session, body.discord_id)
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="bulletin",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            await bulletin_svc.reset_organization(session, user_id=user.id)
        return {"ok": True}

    return router


# ============================================================= Reactions


class ReactionOptionSummary(BaseModel):
    choice: str
    label: str


class ReactionPendingSummary(BaseModel):
    log_id: int
    scenario_id: str
    prompt: str
    options: list[ReactionOptionSummary]
    expires_in_seconds: float


class ReactionsStatusResponse(BaseModel):
    archetype_score: float
    archetype_label: str
    pending: ReactionPendingSummary | None = None


class ReactionsRespondRequest(BaseModel):
    discord_id: int
    choice: Literal["good", "neutral", "evil"]


class ReactionsRespondResponse(BaseModel):
    archetype_score: float
    archetype_label: str


def _reaction_pending_summary(log: ReactionEventLog, *, now: dt.datetime) -> ReactionPendingSummary:
    scenario = reactions_svc.SCENARIOS[log.scenario_id]
    expires_at = log.created_at + dt.timedelta(seconds=constants.REACTION_EVENT_CHOICE_SECONDS)
    return ReactionPendingSummary(
        log_id=log.id,
        scenario_id=scenario.id,
        prompt=scenario.prompt,
        options=[
            ReactionOptionSummary(choice=opt.choice.value, label=opt.label)
            for opt in scenario.options
        ],
        expires_in_seconds=max(0.0, (expires_at - now).total_seconds()),
    )


def build_reactions_router(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Reactions tab's REST surface (`panem_shared.reactions`) -- the
    character's current archetype standing, plus triggering/answering a
    pop-up. Unlike `weather`'s router, this one *does* generate fresh
    state of its own: `/status` is also the one place a brand new pop-up
    ever gets rolled (`reactions_svc.maybe_trigger_from_dashboard`), on
    the theory that a player only ever polls this while the Activity
    dashboard is actually open in front of them -- there is no more
    `panem_bot.cogs.reactions` background loop DMing one to someone who
    isn't there to see it. `app.js`'s own global poll (not the Reactions
    tab specifically -- a pop-up can land while any tab is open) is what
    calls `/status` on a timer; answering happens through the floating
    window that poll opens, which posts to `/respond` below."""
    router = APIRouter(prefix="/activity/dashboard/reactions", tags=["dashboard"])

    @router.get("/{character_id}/status", response_model=ReactionsStatusResponse)
    async def reactions_status(character_id: int, discord_id: int) -> ReactionsStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            archetype_score = character.archetype_score
            now = dt.datetime.now(dt.UTC)
            log = await reactions_svc.latest_pending(session, character_id=character.id, now=now)
            if log is None:
                # This poll only ever runs while the Activity dashboard is
                # open (see `maybe_trigger_from_dashboard`'s own docstring)
                # -- the one and only place a fresh pop-up can still come
                # from, now that the old DM-pushing background loop is
                # gone. `app.js` polls this unconditionally (not gated on
                # the Reactions tab being hidden -- a pop-up floats above
                # whichever tab is open), so a beta-locked-out player
                # still calls this every few seconds; rather than 403 that
                # noisily, just never roll them a fresh one -- the same
                # "this tab's effects don't reach you until you can see
                # it" rule as every other beta-gated system, applied here
                # as a quiet no-op instead of a refusal.
                reactions_state = await feature_flags_svc.get_state(
                    session, feature_flags_svc.tab_key("reactions")
                )
                is_staff = await discord_staff.fetch_is_staff(
                    discord_id,
                    bot_token=discord_token,
                    guild_id=discord_guild_id,
                    staff_role_ids=staff_role_ids,
                    staff_user_ids=staff_user_ids,
                )
                if feature_flags_svc.is_allowed(reactions_state, is_staff=is_staff):
                    current_tick = await _current_tick(session)
                    log = await reactions_svc.maybe_trigger_from_dashboard(
                        session,
                        character=character,
                        current_tick=current_tick,
                        rng=random.Random(),
                    )
                    if log is not None:
                        await session.flush()
            pending = _reaction_pending_summary(log, now=now) if log is not None else None
        return ReactionsStatusResponse(
            archetype_score=archetype_score,
            archetype_label=reactions_svc.archetype_label(archetype_score),
            pending=pending,
        )

    @router.post("/{character_id}/respond", response_model=ReactionsRespondResponse)
    async def reactions_respond(
        character_id: int, body: ReactionsRespondRequest
    ) -> ReactionsRespondResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            now = dt.datetime.now(dt.UTC)
            log = await reactions_svc.latest_pending(session, character_id=character.id, now=now)
            if log is None:
                raise HTTPException(status_code=404, detail=error_message("reaction_none_pending"))
            try:
                new_score = await reactions_svc.respond(
                    session, character=character, log=log, choice=ReactionChoice(body.choice)
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return ReactionsRespondResponse(
            archetype_score=new_score, archetype_label=reactions_svc.archetype_label(new_score)
        )

    return router


# ================================================================ Events


class PersonalEventChainSummary(BaseModel):
    chain_id: int
    step: int
    item_name: str
    found_how: str
    found_district_id: int
    target_npc_name: str | None = None
    expires_tick: int | None = None


class EventsStatusResponse(BaseModel):
    chain: PersonalEventChainSummary | None = None


class EventsMysteryRequest(BaseModel):
    discord_id: int


class EventsMysteryResponse(BaseModel):
    owner_npc_name: str
    clue: str


class EventsDeliverRequest(BaseModel):
    discord_id: int


class EventsDeliverResponse(BaseModel):
    npc_name: str
    money: int
    reputation: float


class GlobalEventSummary(BaseModel):
    event_id: int
    hobby_id: str
    hobby_name: str
    name: str
    description: str
    district_id: int | None = None
    status: str
    starts_tick: int
    ends_tick: int
    in_range: bool


class GlobalEventListResponse(BaseModel):
    events: list[GlobalEventSummary]


class GlobalEventLeaderboardEntry(BaseModel):
    rank: int
    character_name: str
    score: float
    attempts: int


class GlobalEventLeaderboardResponse(BaseModel):
    event_name: str
    entries: list[GlobalEventLeaderboardEntry]


def _lost_item_chain_summary(chain: PersonalEventChain) -> PersonalEventChainSummary:
    return PersonalEventChainSummary(
        chain_id=chain.id,
        step=chain.step,
        item_name=chain.state.get("item_name", ""),
        found_how=chain.state.get("found_how", ""),
        found_district_id=chain.state.get("found_district_id", 0),
        target_npc_name=chain.state.get("target_npc_name"),
        expires_tick=chain.expires_tick,
    )


async def _active_lost_item_chain(
    session: AsyncSession, character_id: int
) -> PersonalEventChain | None:
    for chain in await personal_events_svc.active_chains(session, character_id):
        if chain.chain_kind == "lost_item":
            return chain
    return None


def build_events_router(
    *, content: ContentBundle, session_factory: async_sessionmaker[AsyncSession] | None
) -> APIRouter:
    """The Events tab's REST surface -- a character's own personal
    mystery chain (`panem_shared.personal_events`, currently only the
    `lost_item` chain hobbies can start) plus the global-event listing/
    leaderboard (`panem_shared.global_events`). Starting a chain stays a
    side effect of playing a hobby (`/activity/dashboard/hobbies`) --
    there's no "start a mystery" button here, same as there's no
    `/event start` Discord command -- and joining a global event is
    likewise just playing its hobby while it's `ACTIVE`, not a separate
    sign-up action."""
    router = APIRouter(prefix="/activity/dashboard/events", tags=["dashboard"])

    @router.get("/{character_id}/status", response_model=EventsStatusResponse)
    async def events_status(character_id: int, discord_id: int) -> EventsStatusResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            chain = await _active_lost_item_chain(session, character.id)
            summary = _lost_item_chain_summary(chain) if chain is not None else None
        return EventsStatusResponse(chain=summary)

    @router.post("/{character_id}/mystery", response_model=EventsMysteryResponse)
    async def events_mystery(
        character_id: int, body: EventsMysteryRequest
    ) -> EventsMysteryResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            chain = await _active_lost_item_chain(session, character.id)
            if chain is None:
                raise HTTPException(status_code=404, detail=error_message("chain_none_active"))
            current_tick = await _current_tick(session)
            try:
                result = await personal_events_svc.investigate(
                    session, chain=chain, current_tick=current_tick, rng=random.Random()
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return EventsMysteryResponse(owner_npc_name=result.owner_npc_name, clue=result.clue)

    @router.post("/{character_id}/deliver", response_model=EventsDeliverResponse)
    async def events_deliver(
        character_id: int, body: EventsDeliverRequest
    ) -> EventsDeliverResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            chain = await _active_lost_item_chain(session, character.id)
            if chain is None:
                raise HTTPException(status_code=404, detail=error_message("chain_none_active"))
            current_tick = await _current_tick(session)
            try:
                result = await personal_events_svc.deliver(
                    session, character=character, chain=chain, current_tick=current_tick
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
        return EventsDeliverResponse(
            npc_name=result.npc_name, money=result.money, reputation=result.reputation
        )

    @router.get("/{character_id}/global", response_model=GlobalEventListResponse)
    async def events_global_list(character_id: int, discord_id: int) -> GlobalEventListResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district_id = character.current_district_id
            rows = (
                (
                    await session.execute(
                        select(GlobalEvent)
                        .where(
                            GlobalEvent.status.in_(
                                (GlobalEventStatus.SCHEDULED.value, GlobalEventStatus.ACTIVE.value)
                            )
                        )
                        .order_by(GlobalEvent.starts_tick)
                    )
                )
                .scalars()
                .all()
            )
            summaries = [
                GlobalEventSummary(
                    event_id=event.id,
                    hobby_id=event.hobby_id,
                    hobby_name=(
                        content.hobbies[event.hobby_id].name
                        if event.hobby_id in content.hobbies
                        else event.hobby_id
                    ),
                    name=event.name,
                    description=event.description,
                    district_id=event.district_id,
                    status=event.status,
                    starts_tick=event.starts_tick,
                    ends_tick=event.ends_tick,
                    in_range=event.district_id is None or event.district_id == district_id,
                )
                for event in rows
            ]
        return GlobalEventListResponse(events=summaries)

    @router.get(
        "/{character_id}/global/{event_id}/leaderboard",
        response_model=GlobalEventLeaderboardResponse,
    )
    async def events_global_leaderboard(
        character_id: int, event_id: int, discord_id: int
    ) -> GlobalEventLeaderboardResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            event = await session.get(GlobalEvent, event_id)
            if event is None:
                raise HTTPException(status_code=404, detail=error_message("global_event_not_found"))
            event_name = event.name
            entries = await global_events_svc.leaderboard(session, event_id, limit=10)
            summaries = []
            for rank, entry in enumerate(entries, start=1):
                entry_character = await session.get(Character, entry.character_id)
                summaries.append(
                    GlobalEventLeaderboardEntry(
                        rank=rank,
                        character_name=(
                            entry_character.name
                            if entry_character is not None
                            else f"#{entry.character_id}"
                        ),
                        score=entry.score,
                        attempts=entry.attempts,
                    )
                )
        return GlobalEventLeaderboardResponse(event_name=event_name, entries=summaries)

    return router


# ================================================================ Rumors


class RumorRelatedSummary(BaseModel):
    """What a rumor is actually about, if anything -- only ever surfaced
    on `RumorSummary.resolution` once a rumor is fully investigated (see
    that field's own comment), never before, so a resolution is a payoff
    for exhausting the investigation, not a spoiler available for free."""

    kind: str  # "weather_event" | "global_event"
    name: str
    district_id: int | None = None
    status: str
    severity: int | None = None  # weather_event only
    predicted_start_tick: int | None = None  # weather_event only
    hobby_name: str | None = None  # global_event only
    starts_tick: int | None = None  # global_event only


class RumorSummary(BaseModel):
    rumor_id: int
    text: str
    origin: str
    reliability_pct: int
    investigation_count: int
    investigations_remaining: int
    expires_tick: int | None = None
    # Populated only once `investigations_remaining <= 0` -- the "clear
    # instructions for how to resolve it" the fully-investigated rumor
    # earns. `None` at that cap either means the rumor was pure
    # free-floating flavor with nothing concrete behind it to begin with
    # (most rumors), or that `reliability_pct` landed too low/ambiguous
    # to call it either way -- the frontend tells those two cases apart
    # via `reliability_pct` itself, already in hand.
    resolution: RumorRelatedSummary | None = None


class RumorBoardResponse(BaseModel):
    district_id: int
    rumors: list[RumorSummary]


class RumorInvestigateRequest(BaseModel):
    discord_id: int
    rumor_id: int
    # The dashboard's "Spot the Odd One Out" minigame result (`static/
    # rumor_investigate.js` + `games/odd_one_out.js`) -- required, not
    # defaulted, the same AND-gate every other dashboard minigame's
    # result field already enforces (see `HobbyPlayRequest.timing_hit`).
    # Losing it still consumes one of the capped investigation slots
    # (`panem_shared.rumors.investigate`'s own docstring) but never moves
    # `reliability_pct`.
    success: bool


class RumorInvestigateResponse(BaseModel):
    rumor_id: int
    finding: str
    reliability_pct: int
    reliability_delta: int


class RumorDeleteRequest(BaseModel):
    discord_id: int
    rumor_id: int


def _related_kind_label(kind: str) -> str:
    return kind.replace("_", " ").title()


async def _rumor_resolution(
    session: AsyncSession, rumor: Rumor, content: ContentBundle
) -> RumorRelatedSummary | None:
    if rumor.related_kind == "weather_event" and rumor.related_id is not None:
        event = await session.get(WeatherEvent, rumor.related_id)
        if event is None:
            return None
        return RumorRelatedSummary(
            kind="weather_event",
            name=_related_kind_label(event.kind),
            district_id=event.district_id,
            status=event.status,
            severity=event.severity,
            predicted_start_tick=event.predicted_start_tick,
        )
    if rumor.related_kind == "global_event" and rumor.related_id is not None:
        event = await session.get(GlobalEvent, rumor.related_id)
        if event is None:
            return None
        hobby = content.hobbies.get(event.hobby_id)
        return RumorRelatedSummary(
            kind="global_event",
            name=event.name,
            district_id=event.district_id,
            status=event.status,
            hobby_name=hobby.name if hobby is not None else event.hobby_id,
            starts_tick=event.starts_tick,
        )
    return None


def build_rumors_router(
    *,
    content: ContentBundle,
    session_factory: async_sessionmaker[AsyncSession] | None,
    discord_token: str = "",
    discord_guild_id: int = 0,
    staff_role_ids: frozenset[int] = frozenset(),
    staff_user_ids: frozenset[int] = frozenset(),
) -> APIRouter:
    """The Rumors tab's REST surface (`panem_shared.rumors`) -- every
    rumor currently floating around the character's own current
    district, investigating one (via the dashboard's own minigame, see
    `RumorInvestigateRequest.success`), and deleting one outright (a real
    delete of the one shared row -- a rumor has no per-viewer anything to
    hide the way a bulletin entry does). Spawning stays `panem_bot.cogs.
    weather`'s poll (for a rumor tied to a real event) and `panem_bot.
    cogs.rumors`'s spawn loop (for a free-floating one) -- there's no
    "start a rumor" player action to mirror here, same as Discord has
    none."""
    router = APIRouter(prefix="/activity/dashboard/rumors", tags=["dashboard"])

    @router.get("/{character_id}/board", response_model=RumorBoardResponse)
    async def rumors_board(character_id: int, discord_id: int) -> RumorBoardResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=discord_id, character_id=character_id
            )
            district_id = character.current_district_id
            rows = await rumors_svc.district_rumors(session, district_id)
            summaries = []
            for rumor in rows:
                count = await rumors_svc.investigation_count(session, rumor.id)
                remaining = max(0, constants.RUMOR_MAX_INVESTIGATIONS - count)
                resolution = (
                    await _rumor_resolution(session, rumor, content) if remaining <= 0 else None
                )
                summaries.append(
                    RumorSummary(
                        rumor_id=rumor.id,
                        text=rumor.text,
                        origin=rumor.origin,
                        reliability_pct=rumor.reliability_pct,
                        investigation_count=count,
                        investigations_remaining=remaining,
                        expires_tick=rumor.expires_tick,
                        resolution=resolution,
                    )
                )
        return RumorBoardResponse(district_id=district_id, rumors=summaries)

    @router.post("/{character_id}/investigate", response_model=RumorInvestigateResponse)
    async def rumors_investigate(
        character_id: int, body: RumorInvestigateRequest
    ) -> RumorInvestigateResponse:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            character = await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="rumors",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            try:
                rumor = await rumors_svc.get_rumor(session, body.rumor_id)
                current_tick = await _current_tick(session)
                log = await rumors_svc.investigate(
                    session,
                    character_id=character.id,
                    rumor=rumor,
                    current_tick=current_tick,
                    rng=random.Random(),
                    success=body.success,
                )
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            reliability_pct = rumor.reliability_pct
            finding = log.finding
            reliability_delta = log.reliability_delta
        return RumorInvestigateResponse(
            rumor_id=body.rumor_id,
            finding=finding,
            reliability_pct=reliability_pct,
            reliability_delta=reliability_delta,
        )

    @router.post("/{character_id}/delete")
    async def rumors_delete(character_id: int, body: RumorDeleteRequest) -> dict[str, bool]:
        factory = _require_session_factory(session_factory)
        async with session_scope(factory) as session:
            await _resolve_owned_character(
                session, discord_id=body.discord_id, character_id=character_id
            )
            await _require_tab_access(
                session,
                discord_id=body.discord_id,
                tab_name="rumors",
                discord_token=discord_token,
                discord_guild_id=discord_guild_id,
                staff_role_ids=staff_role_ids,
                staff_user_ids=staff_user_ids,
            )
            # 404s on an already-gone rumor via `get_rumor` rather than a
            # silent no-op -- consistent with every other dashboard
            # delete-ish action (`bulletin_retract`, ...) treating "gone
            # already" as not found, not success.
            try:
                await rumors_svc.get_rumor(session, body.rumor_id)
            except ServiceError as exc:
                raise _http_from_service_error(exc) from exc
            await rumors_svc.delete_rumor(session, body.rumor_id)
        return {"ok": True}

    return router
