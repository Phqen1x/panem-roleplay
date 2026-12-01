"""Character lifecycle (Spec §3.1 FR-CHR). Re-exported from
`panem_bot.services.characters` for every existing call site -- moved here
(same reasoning as `panem_shared.jail`/`panem_shared.stealing`) because the
web dashboard's character endpoints (`panem_api.dashboard_routes`) need
this too and `panem_api` cannot import `panem_bot`. Nothing here has ever
depended on discord.py; this was a package-boundary accident, not a real
coupling to fix."""

from __future__ import annotations

import re

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from panem_shared import constants
from panem_shared import layers as layers_svc
from panem_shared.content.schemas import District
from panem_shared.db.models import Character, Shift, User, WorldClock
from panem_shared.enums import CharacterStatus, Gender, RpMode, ShiftResult
from panem_shared.errors import LimitReached, NotAllowed, NotFound, ValidationFailed
from panem_shared.settings import Settings

_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z '\-]{0,31}$")


def max_age_for_district(district_id: int) -> int:
    """Every district (not just the Capitol) allows the full
    `CHARACTER_AGE_MIN`-`CHARACTER_AGE_MAX` range -- kept as a
    district-taking function rather than inlining the constant at each call
    site since callers already have `district_id` in hand and this is the
    one place that age-eligibility policy lives."""
    del district_id
    return constants.CHARACTER_AGE_MAX


def validate_character_fields(
    *, district_id: int, name: str, age: int, appearance: str, backstory: str
) -> None:
    """Raise `ValidationFailed` on the first FR-CHR-2 violation."""
    if not _NAME_RE.match(name) or len(name) > constants.CHARACTER_NAME_MAX_LEN:
        raise ValidationFailed("invalid_name")
    max_age = max_age_for_district(district_id)
    if not (constants.CHARACTER_AGE_MIN <= age <= max_age):
        raise ValidationFailed("invalid_age", min=constants.CHARACTER_AGE_MIN, max=max_age)
    if len(appearance) > constants.CHARACTER_APPEARANCE_MAX_LEN:
        raise ValidationFailed("invalid_appearance", max=constants.CHARACTER_APPEARANCE_MAX_LEN)
    if len(backstory) > constants.CHARACTER_BACKSTORY_MAX_LEN:
        raise ValidationFailed("invalid_backstory", max=constants.CHARACTER_BACKSTORY_MAX_LEN)


def validate_avatar_url(url: str) -> None:
    if len(url) > constants.AVATAR_URL_MAX_LEN:
        raise ValidationFailed("invalid_avatar_url")
    if not url.startswith("https://"):
        raise ValidationFailed("invalid_avatar_url")
    if not url.lower().split("?")[0].endswith(constants.AVATAR_URL_EXTENSIONS):
        raise ValidationFailed("invalid_avatar_url")


_AVATAR_URL_FETCH_TIMEOUT_SECONDS = 6.0


async def verify_avatar_url_reachable(url: str) -> bool:
    """Confirms `url` doesn't just *look* like an image link (`validate_
    avatar_url`'s job) but actually loads one right now -- a faceclaim
    URL that 404s, points at a deleted Imgur post, or needs a login isn't
    "a URL that works" just because it ends in `.png`. Tries a `HEAD`
    first (cheapest); a method/host that rejects it (some image hosts
    405 or 403 a bare `HEAD`) falls back to a streamed `GET`, read only
    far enough to see its headers and closed immediately after -- this
    never needs the image's actual bytes. Any network failure (DNS,
    TLS, timeout, non-2xx, a non-`image/*` content-type) reads as "not
    reachable" -- fails closed, same posture as `discord_staff.
    fetch_is_staff`, since this gates whether a character can be
    created at all."""
    async with httpx.AsyncClient(
        timeout=_AVATAR_URL_FETCH_TIMEOUT_SECONDS, follow_redirects=True
    ) as client:
        try:
            response = await client.head(url)
            if response.status_code >= 400:
                async with client.stream("GET", url) as response:
                    return _is_reachable_image_response(response)
            return _is_reachable_image_response(response)
        except httpx.HTTPError:
            return False


def _is_reachable_image_response(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "")
    return response.status_code < 400 and content_type.lower().startswith("image/")


def validate_job_title(title: str) -> None:
    if not title.strip() or len(title) > constants.JOB_TITLE_MAX_LEN:
        raise ValidationFailed("invalid_job_title")


def validate_proxy_tag(tag: str) -> None:
    if not (constants.PROXY_TAG_MIN_LEN <= len(tag) <= constants.PROXY_TAG_MAX_LEN):
        raise ValidationFailed("invalid_proxy_tag")
    if tag.startswith("/") or tag.startswith("(("):
        raise ValidationFailed("invalid_proxy_tag")


async def get_or_create_user(session: AsyncSession, discord_id: int) -> User:
    user = (
        await session.execute(select(User).where(User.discord_id == discord_id))
    ).scalar_one_or_none()
    if user is not None:
        return user
    user = User(discord_id=discord_id)
    session.add(user)
    await session.flush()
    return user


def effective_max_characters(user: User, settings: Settings) -> int:
    """Everyone gets `settings.max_characters_per_user` active (pending +
    approved) characters at a time unless staff set a per-user override
    with `/staff character_limit` (Spec FR-CHR-1)."""
    return (
        user.max_characters_override
        if user.max_characters_override is not None
        else settings.max_characters_per_user
    )


def is_capitol_authorized(user: User) -> bool:
    """A Capitol (`constants.CAPITOL_DISTRICT_ID`) character is sensitive
    enough (Panem's ruling class, not an ordinary district) that it isn't
    just another autocomplete choice -- staff grant it per user with
    `/staff capitol authorize`, same shape as `effective_max_characters`'s
    override."""
    return user.capitol_authorized_at is not None


async def ensure_name_available(
    session: AsyncSession, name: str, *, exclude_character_id: int | None = None
) -> None:
    """FR-CHR-2: names must be unique (case-insensitively) across every
    character that is or was real. Every by-name lookup in the bot
    (proxying, `/character edit`, `/staff kill`, ...) assumes at most one
    match, so this must hold for pending/approved/retired/dead alike;
    rejected applications never became real characters, so their names are
    free to reuse. This mirrors the partial unique index on `characters`
    and exists to give a friendly `ValidationFailed` instead of a raw
    `IntegrityError` on the (rare) simultaneous-submission race.
    """
    stmt = (
        select(func.count())
        .select_from(Character)
        .where(
            func.lower(Character.name) == name.lower(),
            Character.status != CharacterStatus.REJECTED.value,
        )
    )
    if exclude_character_id is not None:
        stmt = stmt.where(Character.id != exclude_character_id)
    if int((await session.execute(stmt)).scalar_one()) > 0:
        raise ValidationFailed("name_taken", name=name)


async def _active_character_count(session: AsyncSession, user_id: int) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(Character)
        .where(
            Character.user_id == user_id,
            Character.status.in_([CharacterStatus.PENDING.value, CharacterStatus.APPROVED.value]),
        )
    )
    return int(result.scalar_one())


async def create_character(
    session: AsyncSession,
    *,
    user: User,
    district_id: int,
    name: str,
    age: int,
    appearance: str,
    backstory: str,
    job_title: str | None,
    shift_phase: str | None,
    max_characters: int,
    gender: str | None = None,
    avatar_url: str | None = None,
    job_is_illicit: bool = False,
    appearance_layers: dict[str, int] | None = None,
    rp_mode: str = RpMode.SIMULATION.value,
) -> Character:
    """`job_title`/`shift_phase` are only required for Life/Simulation mode
    -- a Story-mode character never works ("no ... work"), so whatever's
    passed for them is discarded and the row is created with both `None`
    and `job_is_illicit=False`, same as it would be for a character that
    never picked a job. `rp_mode` must be a real `RpMode` value; both
    existing callers (the bot's creation wizard, the dashboard's create
    form) already constrain their own mode-select input to the three real
    options, so this is a defensive check, not the primary validation."""
    if user.banned_at is not None:
        raise NotAllowed("banned")
    if rp_mode not in {mode.value for mode in RpMode}:
        raise ValidationFailed("invalid_rp_mode")
    if gender is not None and gender not in {g.value for g in Gender}:
        raise ValidationFailed("invalid_gender")

    validate_character_fields(
        district_id=district_id, name=name, age=age, appearance=appearance, backstory=backstory
    )
    is_story = rp_mode == RpMode.STORY.value
    if is_story:
        job_title = None
        shift_phase = None
        job_is_illicit = False
    else:
        if not job_title or not shift_phase:
            raise ValidationFailed("job_required")
        validate_job_title(job_title)
    # FR-CHR-2: a faceclaim is mandatory, not optional decoration -- every
    # caller (the bot's creation wizard, the dashboard's create form) must
    # resolve either an uploaded image or an external URL to a concrete
    # `avatar_url` (verifying an external one is actually reachable is the
    # caller's job, via `verify_avatar_url_reachable`; this only re-checks
    # the syntactic shape) before ever reaching this call.
    if not avatar_url:
        raise ValidationFailed("avatar_required")
    validate_avatar_url(avatar_url)
    layers = (
        await layers_svc.validate_layer_selection(session, appearance_layers)
        if appearance_layers
        else None
    )
    await ensure_name_available(session, name)

    if await _active_character_count(session, user.id) >= max_characters:
        raise LimitReached("too_many_characters", limit=max_characters)

    character = Character(
        user_id=user.id,
        district_id=district_id,
        current_district_id=district_id,
        name=name,
        age=age,
        gender=gender,
        appearance=appearance,
        backstory=backstory,
        avatar_url=avatar_url or None,
        appearance_layers=layers,
        status=CharacterStatus.PENDING.value,
        job_title=job_title,
        shift_phase=shift_phase,
        job_is_illicit=job_is_illicit,
        rp_mode=rp_mode,
    )
    session.add(character)
    await session.flush()
    return character


async def approve_character(
    session: AsyncSession,
    character: Character,
    *,
    district: District,
) -> Character:
    """FR-CHR-4. The `job_title`/`shift_phase` the player free-typed at
    creation just carry over unchanged -- there's no catalog slot to
    contend for anymore; staff sign off on (or edit, via `/staff give
    job`) whatever's there as part of this same approval, not a separate
    allocation step."""
    if character.status != CharacterStatus.PENDING.value:
        raise NotAllowed("not_pending")

    # Content validation (Spec §5.4) guarantees every district has >= 1 public location.
    public_location = next(loc for loc in district.locations if loc.kind.value == "public")

    character.status = CharacterStatus.APPROVED.value
    character.money = constants.STARTING_MONEY
    character.location_id = public_location.id
    character.current_district_id = district.id

    clock = await session.get(WorldClock, 1)
    if clock is not None:
        from panem_shared.shifts import get_or_open_shift_for_character

        await get_or_open_shift_for_character(session, character, clock.tick)

    await session.flush()
    return character


def reject_character(character: Character) -> Character:
    """Validates the character can be rejected; the caller (cog) logs it to
    Discord and deletes the row -- a rejected application never became a
    real character, so nothing about it is kept in `characters`."""
    if character.status != CharacterStatus.PENDING.value:
        raise NotAllowed("not_pending")
    return character


def request_changes(character: Character) -> Character:
    if character.status != CharacterStatus.PENDING.value:
        raise NotAllowed("not_pending")
    # Already pending; FR-CHR-4 only requires it stay pending and unlock /character edit.
    return character


async def retire_character(session: AsyncSession, character: Character) -> Character:
    if character.status != CharacterStatus.APPROVED.value:
        raise NotAllowed("character_not_approved")

    await session.execute(
        update(Shift)
        .where(Shift.character_id == character.id, Shift.result.is_(None))
        .values(result=ShiftResult.EXCUSED.value)
    )

    character.status = CharacterStatus.RETIRED.value
    character.job_title = None
    character.shift_phase = None
    await session.flush()
    return character


def is_frozen(character: Character) -> bool:
    """FR-CHR-8: a dead character accepts no commands except list/status."""
    return character.status == CharacterStatus.DEAD.value


async def get_character(session: AsyncSession, character_id: int) -> Character:
    character = await session.get(Character, character_id)
    if character is None:
        raise NotFound("character_not_found")
    return character
