"""`fetch_member` retries a 429 instead of reading it as "not in the guild"."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from panem_api import discord_staff


def _resp(
    status: int, body: object = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status, json=body if body is not None else {}, headers=headers)


@pytest.mark.asyncio
async def test_429_then_200_returns_the_member() -> None:
    get = AsyncMock(side_effect=[_resp(429, {"retry_after": 0.01}), _resp(200, {"roles": ["5"]})])
    with (
        patch.object(httpx.AsyncClient, "get", get),
        patch.object(discord_staff.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        member = await discord_staff.fetch_member(1, bot_token="t", guild_id=2)
    assert member == {"roles": ["5"]}
    assert get.await_count == 2
    sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_persistent_429_gives_up_closed_after_three_tries() -> None:
    get = AsyncMock(return_value=_resp(429, {"retry_after": 99}))
    with (
        patch.object(httpx.AsyncClient, "get", get),
        patch.object(discord_staff.asyncio, "sleep", AsyncMock()) as sleep,
    ):
        member = await discord_staff.fetch_member(1, bot_token="t", guild_id=2)
    assert member is None
    assert get.await_count == 3
    assert all(c.args[0] <= 2.0 for c in sleep.await_args_list)


@pytest.mark.asyncio
async def test_404_is_not_retried() -> None:
    get = AsyncMock(return_value=_resp(404))
    with patch.object(httpx.AsyncClient, "get", get):
        assert await discord_staff.fetch_member(1, bot_token="t", guild_id=2) is None
    assert get.await_count == 1
