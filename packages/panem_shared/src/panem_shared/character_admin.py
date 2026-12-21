"""Staff edits to another player's character (the dashboard Staff tab's
"Users" panel: search a username, change their characters' district and
other details).

Lives in `panem_shared` (not `panem_api`) so the rules stay testable without
an HTTP layer and reusable by a future bot command. Players edit their own
characters through `panem_bot`'s `/character edit` and the dashboard's
character endpoints, which are deliberately limited (a district is chosen
once, from the Discord role, at creation); this is the staff override that
can change anything on that list, including the home district.

Validation reuses `panem_shared.characters` (the same name/age/appearance/
backstory/job/proxy-tag rules and the case-insensitive name uniqueness a
player's own edit goes through) so staff can't create a character state the
rest of the code assumes can't exist.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from panem_shared import characters as characters_svc
from panem_shared import constants
from panem_shared.db.models import ApartmentLease, Character, Property
from panem_shared.enums import DayPhase, Gender, OwnerKind
from panem_shared.errors import ValidationFailed

EDITABLE_FIELDS: tuple[str, ...] = (
    "name",
    "age",
    "gender",
    "appearance",
    "backstory",
    "district_id",
    "job_title",
    "shift_phase",
    "proxy_tag",
)


@dataclass(slots=True)
class EditResult:
    """What an edit actually did. `changes` holds only fields whose value
    differs from what was stored (`{field: (old, new)}`), so a save that
    re-submits the form unchanged is a harmless no-op with an empty dict."""

    changes: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    old_district_id: int = 0
    new_district_id: int | None = None
    moved_to_new_home: bool = False

    @property
    def district_changed(self) -> bool:
        return self.new_district_id is not None


def _clean_text(value: object, *, reason: str) -> str:
    if not isinstance(value, str):
        raise ValidationFailed(reason)
    return value.strip()


async def apply_character_edit(
    session: AsyncSession,
    character: Character,
    changes: Mapping[str, object],
    *,
    valid_district_ids: Collection[int],
) -> EditResult:
    """Validate `changes` (only the keys present are touched; an explicit
    `None` clears a nullable field) and apply them to `character`.

    Raises `ValidationFailed` with a `reason_key` on the first problem and
    leaves the row untouched (every check runs before anything is set).

    Moving the **home district** (`district_id`):
    * A character who is currently *at* their old home is relocated to the
      new one -- `current_district_id` follows, and `location_id`/`x`/`y`
      reset to unset, exactly like a freshly created character, since their
      old coordinates mean nothing in a different district's map.
    * A character who is away (travelling or visiting elsewhere) keeps
      their current place; if that place happens to be the new home they
      are simply home now (`away_since_tick` cleared).
    * Property and leases in the old district are left alone (a move
      doesn't dispossess anyone) and reported in `warnings`.
    """
    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise ValidationFailed("unknown_field", fields=", ".join(sorted(unknown)))
    if not changes:
        raise ValidationFailed("nothing_to_change")

    new: dict[str, Any] = {}

    if "name" in changes:
        new["name"] = _clean_text(changes["name"], reason="invalid_name")
    if "age" in changes:
        age = changes["age"]
        if isinstance(age, bool) or not isinstance(age, int):
            raise ValidationFailed(
                "invalid_age",
                min=constants.CHARACTER_AGE_MIN,
                max=constants.CHARACTER_AGE_MAX,
            )
        new["age"] = age
    if "gender" in changes:
        gender = changes["gender"]
        if gender is not None and gender not in {g.value for g in Gender}:
            raise ValidationFailed("invalid_gender")
        new["gender"] = gender
    if "appearance" in changes:
        new["appearance"] = _clean_text(changes["appearance"], reason="invalid_appearance")
    if "backstory" in changes:
        new["backstory"] = _clean_text(changes["backstory"], reason="invalid_backstory")
    if "district_id" in changes:
        district_id = changes["district_id"]
        if (
            isinstance(district_id, bool)
            or not isinstance(district_id, int)
            or district_id not in valid_district_ids
        ):
            raise ValidationFailed("invalid_district")
        new["district_id"] = district_id
    if "job_title" in changes:
        title = changes["job_title"]
        if title is None or (isinstance(title, str) and not title.strip()):
            new["job_title"] = None
        else:
            title = _clean_text(title, reason="invalid_job_title")
            characters_svc.validate_job_title(title)
            new["job_title"] = title
    if "shift_phase" in changes:
        phase = changes["shift_phase"]
        if phase is not None and phase not in {p.value for p in DayPhase}:
            raise ValidationFailed("invalid_shift_phase")
        new["shift_phase"] = phase
    if "proxy_tag" in changes:
        tag = changes["proxy_tag"]
        if tag is None or (isinstance(tag, str) and not tag.strip()):
            new["proxy_tag"] = None
        else:
            tag = _clean_text(tag, reason="invalid_proxy_tag")
            characters_svc.validate_proxy_tag(tag)
            new["proxy_tag"] = tag

    # The same cross-field rules creation enforces, run against the values
    # the character would end up with (an unchanged field keeps its stored
    # value), so e.g. shrinking a name can't dodge the age check.
    characters_svc.validate_character_fields(
        district_id=new.get("district_id", character.district_id),
        name=new.get("name", character.name),
        age=new.get("age", character.age),
        appearance=new.get("appearance", character.appearance),
        backstory=new.get("backstory", character.backstory),
    )
    if "name" in new and new["name"].lower() != character.name.lower():
        await characters_svc.ensure_name_available(
            session, new["name"], exclude_character_id=character.id
        )

    result = EditResult(old_district_id=character.district_id)
    for key, value in new.items():
        old = getattr(character, key)
        if old != value:
            result.changes[key] = (old, value)

    if "job_title" in result.changes and new["job_title"] is None:
        # A character with no job has no shift phase, mastery clock, or
        # missed-shift streak -- mirror what Story mode (no job) looks like.
        new.setdefault("shift_phase", None)
        if character.shift_phase is not None:
            result.changes.setdefault("shift_phase", (character.shift_phase, None))
        character.job_started_tick = None
        character.consecutive_missed = 0

    for key in result.changes:
        setattr(character, key, new[key])

    if "district_id" in result.changes:
        old_home, new_home = result.changes["district_id"]
        result.new_district_id = new_home
        at_old_home = (
            character.current_district_id == old_home and character.in_transit_until_tick is None
        )
        if at_old_home:
            character.current_district_id = new_home
            character.location_id = None
            character.x = None
            character.y = None
            character.away_since_tick = None
            result.moved_to_new_home = True
        elif character.current_district_id == new_home:
            character.away_since_tick = None
        result.warnings.extend(await _old_district_holdings(session, character.id, old_home))

    return result


async def _old_district_holdings(
    session: AsyncSession, character_id: int, old_district_id: int
) -> list[str]:
    owned = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Property)
                .where(
                    Property.owner_kind == OwnerKind.CHARACTER.value,
                    Property.owner_id == character_id,
                    Property.district_id == old_district_id,
                )
            )
        ).scalar_one()
    )
    leased = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ApartmentLease)
                .join(Property, Property.id == ApartmentLease.property_id)
                .where(
                    ApartmentLease.tenant_character_id == character_id,
                    Property.district_id == old_district_id,
                )
            )
        ).scalar_one()
    )
    warnings: list[str] = []
    if owned:
        warnings.append(
            f"Still owns {owned} propert{'y' if owned == 1 else 'ies'} in the old district."
        )
    if leased:
        warnings.append(
            f"Still leasing {leased} apartment{'' if leased == 1 else 's'} in the old district."
        )
    return warnings
