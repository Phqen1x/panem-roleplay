"""The tick loop (Plan §4.1, FR-TCK-2/3/5).

One tick: load `WorldState` from the persisted `WorldClock`, run
`FIXED_ORDER` against it, persist every returned event as an
(unannounced) `WorldEvent` row, and commit -- all inside one DB
transaction (FR-TCK-3). Only once that commit succeeds are events
published to Redis and their rows marked `announced=True`; a crash
between commit and that follow-up write leaves rows `announced=False`
for `recover_pending_events` to re-publish on the next startup (NFR-7),
rather than losing them or replaying the tick itself.

A tick that raises is retried once (a fresh session, same persisted
tick); a second failure pauses the loop and raises an alert on
`SIM_ALERTS_CHANNEL` instead of silently wedging or skipping the tick.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid

import redis.asyncio as redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from panem_shared import constants
from panem_shared.content.loader import ContentBundle
from panem_shared.db.models import (
    AfflictionType,
    ApartmentLease,
    Character,
    CharacterAffliction,
    DistrictState,
    ExhaustionSettings,
    MarketPrice,
    Memory,
    Npc,
    NpcSchedule,
    Property,
    PropertyAuction,
    RelationshipRow,
    Shift,
    Shipment,
    WorldClock,
)
from panem_shared.db.models import WorldEvent as WorldEventRow
from panem_shared.db.session import session_scope
from panem_shared.enums import ShiftResult
from panem_shared.events import AnyWorldEvent, parse_event, publish
from panem_shared.logging import get_logger
from panem_shared.redis_keys import SIM_ALERTS_CHANNEL, positions_key
from panem_sim.rng import tick_rng
from panem_sim.state import TickContext, WorldState
from panem_sim.systems import FIXED_ORDER
from panem_sim.systems.time import advance

logger = get_logger()


async def _load_state(session: AsyncSession) -> tuple[WorldState, WorldClock]:
    clock = await session.get(WorldClock, 1)
    if clock is None:
        clock = WorldClock(id=1, tick=0)
        session.add(clock)
        await session.flush()

    districts = {
        row.district_id: row for row in (await session.execute(select(DistrictState))).scalars()
    }
    npcs = {row.id: row for row in (await session.execute(select(Npc))).scalars()}
    schedules: dict[str, list[NpcSchedule]] = {}
    for row in (await session.execute(select(NpcSchedule))).scalars():
        schedules.setdefault(row.npc_id, []).append(row)
    characters = {row.id: row for row in (await session.execute(select(Character))).scalars()}
    open_shifts = list(
        (await session.execute(select(Shift).where(Shift.result.is_(None)))).scalars()
    )
    completed_shifts = list(
        (
            await session.execute(
                select(Shift).where(
                    Shift.result == ShiftResult.COMPLETED.value,
                    Shift.completed_at.is_not(None),
                    Shift.completed_at > clock.tick - constants.TICKS_PER_DAY,
                )
            )
        ).scalars()
    )
    market_prices = {
        (row.district_id, row.good_id): row
        for row in (await session.execute(select(MarketPrice))).scalars()
    }
    relationships = {
        (row.subject_kind, row.subject_id, row.object_kind, row.object_id): row
        for row in (await session.execute(select(RelationshipRow))).scalars()
    }
    memories = {row.id: row for row in (await session.execute(select(Memory))).scalars()}
    properties = {row.id: row for row in (await session.execute(select(Property))).scalars()}
    apartment_leases = {
        row.id: row for row in (await session.execute(select(ApartmentLease))).scalars()
    }
    property_auctions = {
        row.id: row
        for row in (
            await session.execute(select(PropertyAuction).where(PropertyAuction.status == "open"))
        ).scalars()
    }
    shipments = {
        row.id: row
        for row in (
            await session.execute(select(Shipment).where(Shipment.expires_tick > clock.tick))
        ).scalars()
    }
    exhaustion_settings = await session.get(ExhaustionSettings, 1)
    affliction_types = list((await session.execute(select(AfflictionType))).scalars())
    active_afflictions: dict[int, list[CharacterAffliction]] = {}
    for affliction_row in (
        await session.execute(
            select(CharacterAffliction)
            .where(CharacterAffliction.cured_at.is_(None))
            .options(selectinload(CharacterAffliction.affliction_type))
        )
    ).scalars():
        active_afflictions.setdefault(affliction_row.character_id, []).append(affliction_row)

    state = WorldState(
        districts=districts,
        npcs=npcs,
        npc_schedules=schedules,
        characters=characters,
        open_shifts=open_shifts,
        completed_shifts=completed_shifts,
        market_prices=market_prices,
        relationships=relationships,
        memories=memories,
        properties=properties,
        apartment_leases=apartment_leases,
        property_auctions=property_auctions,
        shipments=shipments,
        affliction_types=affliction_types,
        active_afflictions=active_afflictions,
        exhaustion_settings=exhaustion_settings,
    )
    return state, clock


def _event_row(event: AnyWorldEvent) -> WorldEventRow:
    district_id = getattr(event, "district_id", None)
    return WorldEventRow(
        id=uuid.UUID(event.id),
        tick=event.tick,
        kind=event.kind,
        district_id=district_id,
        payload=event.model_dump(mode="json"),
        announced=False,
    )


async def _run_tick_once(
    session_factory: async_sessionmaker[AsyncSession],
    content: ContentBundle,
    world_seed: str,
) -> tuple[list[AnyWorldEvent], WorldState]:
    async with session_scope(session_factory) as session:
        state, clock = await _load_state(session)
        tick, phase, day, month = advance(clock.tick)
        ctx = TickContext(
            tick=tick,
            phase=phase,
            day=day,
            month=month,
            rng=tick_rng(world_seed, tick),
            content=content,
        )

        events: list[AnyWorldEvent] = []
        for system in FIXED_ORDER:
            events.extend(system(state, ctx))

        clock.tick = tick
        clock.updated_at = dt.datetime.now(dt.UTC)
        for event in events:
            session.add(_event_row(event))
        for shift in state.new_shifts:
            session.add(shift)
        for history_row in state.new_job_history:
            session.add(history_row)
        for price_row in state.new_market_prices:
            session.add(price_row)
        for relationship_row in state.new_relationships:
            session.add(relationship_row)
        for memory_row in state.new_memories:
            session.add(memory_row)
        for auction_row in state.new_property_auctions:
            session.add(auction_row)
        for shipment_row in state.new_shipments:
            session.add(shipment_row)
        for affliction_row in state.new_character_afflictions:
            session.add(affliction_row)
        if state.deleted_memory_ids:
            await session.execute(delete(Memory).where(Memory.id.in_(state.deleted_memory_ids)))
        if state.deleted_shipment_ids:
            await session.execute(
                delete(Shipment).where(Shipment.id.in_(state.deleted_shipment_ids))
            )
        if state.deleted_apartment_lease_ids:
            await session.execute(
                delete(ApartmentLease).where(
                    ApartmentLease.id.in_(state.deleted_apartment_lease_ids)
                )
            )

    return events, state


def _district_positions(state: WorldState, district_id: int) -> str:
    return json.dumps(
        {
            "npcs": [
                {
                    "id": npc.id,
                    "name": npc.name,
                    "x": npc.x,
                    "y": npc.y,
                    "location_id": npc.location_id,
                }
                for npc in state.npcs.values()
                if npc.district_id == district_id
            ],
            "characters": [
                {
                    "id": character.id,
                    "name": character.name,
                    "x": character.x,
                    "y": character.y,
                    "location_id": character.location_id,
                }
                for character in state.characters.values()
                if character.current_district_id == district_id
            ],
        }
    )


async def _publish_positions(
    redis_client: redis.Redis, content: ContentBundle, state: WorldState
) -> None:
    """Live NPC/character positions for the Activity's map (Phase 5) --
    a plain Redis SET per district, not a durable `WorldEvent`: this is
    "what does the map look like right now", freely overwritten every
    tick, with no announced/replay contract behind it. Best-effort: a
    Redis hiccup here shouldn't fail the tick or trigger FR-TCK-3's
    retry/alert path, which exists for the DB transaction, not this."""
    for district_id in content.districts:
        try:
            await redis_client.set(
                positions_key(district_id), _district_positions(state, district_id)
            )
        except Exception:
            logger.warning("positions_publish_failed", district_id=district_id)


async def _publish_and_mark_announced(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
    events: list[AnyWorldEvent],
) -> None:
    if not events:
        return
    for event in events:
        await publish(redis_client, event)
    ids = [uuid.UUID(event.id) for event in events]
    async with session_scope(session_factory) as session:
        rows = (
            await session.execute(select(WorldEventRow).where(WorldEventRow.id.in_(ids)))
        ).scalars()
        for row in rows:
            row.announced = True


async def run_tick(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
    content: ContentBundle,
    world_seed: str,
) -> list[AnyWorldEvent]:
    """Run exactly one tick, retrying once on failure (FR-TCK-3). Raises
    (after alerting) if both attempts fail -- callers must treat that as
    fatal and stop the loop rather than skip ahead to the next tick."""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            events, state = await _run_tick_once(session_factory, content, world_seed)
        except Exception as exc:
            last_error = exc
            logger.error("tick_failed", attempt=attempt, error=str(exc))
            continue
        await _publish_and_mark_announced(session_factory, redis_client, events)
        await _publish_positions(redis_client, content, state)
        return events

    assert last_error is not None
    await redis_client.publish(
        SIM_ALERTS_CHANNEL, f"Tick failed twice in a row, pausing: {last_error}"
    )
    raise last_error


async def recover_pending_events(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
) -> int:
    """Re-publish any `world_events` rows a previous run committed but
    never confirmed sent (`announced=False`), then mark them announced.
    Call once at startup, before the loop begins ticking (NFR-7)."""
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(WorldEventRow)
                    .where(~WorldEventRow.announced)
                    .order_by(WorldEventRow.tick)
                )
            )
            .scalars()
            .all()
        )
        pending = [parse_event(row.kind, row.payload) for row in rows]

    await _publish_and_mark_announced(session_factory, redis_client, pending)
    if pending:
        logger.warning("recovered_pending_events", count=len(pending))
    return len(pending)


async def run_forever(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: redis.Redis,
    content: ContentBundle,
    world_seed: str,
    interval_seconds: int,
) -> None:
    """Loop ticking forever at `interval_seconds`. A tick that still fails
    after `run_tick`'s own retry is logged and left for the next interval
    to retry (the clock didn't advance, since `_run_tick_once` rolled its
    transaction back), rather than propagating and taking the whole
    process down -- a bad tick should degrade the sim, not kill it.
    Consecutive failures with the same error are logged once, not once
    per interval; a new/different error, or a success, resets that."""
    await recover_pending_events(session_factory, redis_client)
    last_tick_error: str | None = None
    while True:
        start = asyncio.get_event_loop().time()
        try:
            events = await run_tick(session_factory, redis_client, content, world_seed)
        except Exception as exc:
            error_repr = f"{type(exc).__name__}: {exc}"
            if error_repr != last_tick_error:
                logger.error("tick_loop_paused", error=error_repr)
                last_tick_error = error_repr
        else:
            last_tick_error = None
            logger.info("tick_done", event_count=len(events))
        elapsed = asyncio.get_event_loop().time() - start
        await asyncio.sleep(max(0.0, interval_seconds - elapsed))
