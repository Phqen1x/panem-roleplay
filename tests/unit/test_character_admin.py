from __future__ import annotations

import pytest

from panem_shared import character_admin
from panem_shared.db.models import Character, Property, User
from panem_shared.enums import CharacterStatus, OwnerKind, PropertyKind
from panem_shared.errors import ValidationFailed

DISTRICTS = {0, 1, 2, 3}


async def make_character(db_session, *, discord_id: int = 9001, **overrides: object) -> Character:
    user = User(discord_id=discord_id)
    db_session.add(user)
    await db_session.flush()
    kwargs: dict[str, object] = dict(
        user_id=user.id,
        district_id=1,
        current_district_id=1,
        name="Wren",
        age=20,
        gender="female",
        appearance="Tall.",
        backstory="From the mines.",
        status=CharacterStatus.APPROVED.value,
        location_id="square",
        x=5.0,
        y=6.0,
        job_title="Miner",
        shift_phase="morning",
    )
    kwargs.update(overrides)
    character = Character(**kwargs)  # type: ignore[arg-type]
    db_session.add(character)
    await db_session.flush()
    return character


async def edit(db_session, character: Character, **changes: object):
    return await character_admin.apply_character_edit(
        db_session, character, changes, valid_district_ids=DISTRICTS
    )


class TestPlainFields:
    async def test_edits_identity_fields_and_reports_only_real_changes(self, db_session):
        c = await make_character(db_session)
        result = await edit(
            db_session, c, name="Wren Ash", age=21, appearance="Short.", backstory="From the mines."
        )
        assert (c.name, c.age, c.appearance) == ("Wren Ash", 21, "Short.")
        assert set(result.changes) == {"name", "age", "appearance"}  # backstory unchanged
        assert result.changes["age"] == (20, 21)
        assert not result.district_changed

    async def test_resubmitting_current_values_is_a_no_op(self, db_session):
        c = await make_character(db_session)
        result = await edit(db_session, c, name="Wren", age=20)
        assert result.changes == {}

    async def test_values_are_stripped(self, db_session):
        c = await make_character(db_session)
        await edit(db_session, c, name="  Kat  ", backstory="  Hello.  ")
        assert (c.name, c.backstory) == ("Kat", "Hello.")

    async def test_gender_can_be_set_and_cleared(self, db_session):
        c = await make_character(db_session)
        await edit(db_session, c, gender="nonbinary")
        assert c.gender == "nonbinary"
        await edit(db_session, c, gender=None)
        assert c.gender is None

    @pytest.mark.parametrize(
        ("changes", "reason"),
        [
            ({"name": "R2D2"}, "invalid_name"),
            ({"name": ""}, "invalid_name"),
            ({"age": 3}, "invalid_age"),
            ({"age": "twenty"}, "invalid_age"),
            ({"age": True}, "invalid_age"),
            ({"gender": "robot"}, "invalid_gender"),
            ({"appearance": "x" * 5000}, "invalid_appearance"),
            ({"backstory": "x" * 5000}, "invalid_backstory"),
            ({"district_id": 99}, "invalid_district"),
            ({"district_id": "1"}, "invalid_district"),
            ({"shift_phase": "teatime"}, "invalid_shift_phase"),
            ({"proxy_tag": "/"}, "invalid_proxy_tag"),
            ({"job_title": "x" * 500}, "invalid_job_title"),
            ({"hair": "red"}, "unknown_field"),
            ({}, "nothing_to_change"),
        ],
    )
    async def test_rejects_bad_input_and_leaves_the_row_untouched(
        self, db_session, changes, reason
    ):
        c = await make_character(db_session)
        before = (c.name, c.age, c.gender, c.district_id, c.shift_phase)
        with pytest.raises(ValidationFailed) as exc:
            await edit(db_session, c, **changes)
        assert exc.value.reason_key == reason
        assert (c.name, c.age, c.gender, c.district_id, c.shift_phase) == before

    async def test_one_bad_field_applies_none_of_the_others(self, db_session):
        c = await make_character(db_session)
        with pytest.raises(ValidationFailed):
            await edit(db_session, c, name="Kat", age=3)
        assert c.name == "Wren"


class TestNameUniqueness:
    async def test_cannot_take_another_characters_name_even_with_different_case(self, db_session):
        await make_character(db_session, discord_id=1, name="Kat")
        c = await make_character(db_session, discord_id=2, name="Wren")
        with pytest.raises(ValidationFailed) as exc:
            await edit(db_session, c, name="kAT")
        assert exc.value.reason_key == "name_taken"

    async def test_can_change_the_case_of_your_own_name(self, db_session):
        c = await make_character(db_session, name="Wren")
        await edit(db_session, c, name="WREN")
        assert c.name == "WREN"

    async def test_a_rejected_applications_name_is_free(self, db_session):
        await make_character(
            db_session, discord_id=1, name="Kat", status=CharacterStatus.REJECTED.value
        )
        c = await make_character(db_session, discord_id=2, name="Wren")
        await edit(db_session, c, name="Kat")
        assert c.name == "Kat"


class TestJobAndProxy:
    async def test_job_title_and_shift_phase(self, db_session):
        c = await make_character(db_session)
        await edit(db_session, c, job_title="Baker", shift_phase="evening")
        assert (c.job_title, c.shift_phase) == ("Baker", "evening")

    async def test_clearing_the_job_clears_the_shift_state_too(self, db_session):
        c = await make_character(db_session, consecutive_missed=2, job_started_tick=10)
        result = await edit(db_session, c, job_title=None)
        assert c.job_title is None
        assert c.shift_phase is None
        assert (c.consecutive_missed, c.job_started_tick) == (0, None)
        assert "shift_phase" in result.changes

    async def test_blank_proxy_tag_clears_it(self, db_session):
        c = await make_character(db_session, proxy_tag="w:")
        await edit(db_session, c, proxy_tag="  ")
        assert c.proxy_tag is None


class TestHomeDistrictMove:
    async def test_character_at_home_is_relocated_to_the_new_district(self, db_session):
        c = await make_character(db_session, away_since_tick=None)
        result = await edit(db_session, c, district_id=2)
        assert c.district_id == 2
        assert c.current_district_id == 2
        assert (c.location_id, c.x, c.y) == (None, None, None)
        assert result.district_changed
        assert result.old_district_id == 1
        assert result.new_district_id == 2
        assert result.moved_to_new_home

    async def test_character_away_keeps_their_current_place(self, db_session):
        c = await make_character(db_session, current_district_id=3, away_since_tick=7)
        result = await edit(db_session, c, district_id=2)
        assert (c.district_id, c.current_district_id) == (2, 3)
        assert c.location_id == "square"
        assert c.away_since_tick == 7
        assert not result.moved_to_new_home

    async def test_moving_home_to_wherever_they_already_are_ends_the_away_state(self, db_session):
        c = await make_character(db_session, current_district_id=3, away_since_tick=7)
        await edit(db_session, c, district_id=3)
        assert c.away_since_tick is None
        assert c.location_id == "square"

    async def test_character_in_transit_is_not_teleported(self, db_session):
        c = await make_character(db_session, in_transit_until_tick=50, transit_destination_id=3)
        result = await edit(db_session, c, district_id=2)
        assert c.current_district_id == 1
        assert not result.moved_to_new_home

    async def test_same_district_is_not_a_move(self, db_session):
        c = await make_character(db_session)
        result = await edit(db_session, c, district_id=1, age=22)
        assert not result.district_changed
        assert c.location_id == "square"

    async def test_owned_property_in_the_old_district_is_reported_not_taken(self, db_session):
        c = await make_character(db_session)
        prop = Property(
            district_id=1,
            kind=PropertyKind.HOUSE.value,
            tier="apprentice",
            owner_kind=OwnerKind.CHARACTER.value,
            owner_id=c.id,
            for_sale=False,
            suggested_price=500.0,
        )
        db_session.add(prop)
        await db_session.flush()
        result = await edit(db_session, c, district_id=2)
        assert any("1 property" in w for w in result.warnings)
        assert prop.owner_id == c.id

    async def test_no_warning_when_they_hold_nothing_there(self, db_session):
        c = await make_character(db_session)
        assert (await edit(db_session, c, district_id=2)).warnings == []
