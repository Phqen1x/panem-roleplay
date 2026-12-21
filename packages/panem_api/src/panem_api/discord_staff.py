"""Server-side Discord REST helpers backing the dashboard's role-gated
surfaces (`build_staff_router`'s staff-only routes and `build_theme_
router`'s donor-only routes, both in `dashboard_routes.py`). `panem_api`
has no gateway connection the way `panem_bot` does -- `PanemBot.is_staff`
checks a live `discord.Member`'s cached roles -- so this hits Discord's
REST API directly with the same bot token, same as the one-off
webhook-edit calls already in `app.py`."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

import httpx

from panem_shared.logging import get_logger

logger = get_logger(component="api")

DISCORD_API_BASE = "https://discord.com/api/v10"


def _auth(bot_token: str) -> dict[str, str]:
    return {"Authorization": f"Bot {bot_token}"}


async def fetch_member(discord_id: int, *, bot_token: str, guild_id: int) -> dict[str, Any] | None:
    """Discord's guild-member object (`user`, `nick`, `roles`, ...) for one
    member, or `None` when it can't be had -- unconfigured, a network error,
    or a non-200 (most commonly a 404 for someone who isn't in the guild)."""
    if not bot_token or not guild_id:
        return None
    url = f"{DISCORD_API_BASE}/guilds/{guild_id}/members/{discord_id}"
    async with httpx.AsyncClient() as http_client:
        try:
            response = await http_client.get(url, headers=_auth(bot_token))
        except httpx.HTTPError as exc:
            logger.warning("member_lookup_failed", discord_id=discord_id, error=str(exc))
            return None
    if response.status_code != 200:
        return None
    member = response.json()
    return member if isinstance(member, dict) else None


async def _fetch_member_role_ids(
    discord_id: int, *, bot_token: str, guild_id: int
) -> set[int] | None:
    """The one REST lookup every role check below shares. `None` means "the
    lookup couldn't be answered" (see `fetch_member`) -- every caller treats
    that the same as "holds no roles", which is what makes every check below
    fail closed rather than fail open."""
    member = await fetch_member(discord_id, bot_token=bot_token, guild_id=guild_id)
    if member is None:
        return None
    return {int(r) for r in member.get("roles", [])}


async def search_members(
    query: str, *, bot_token: str, guild_id: int, limit: int = 10
) -> list[dict[str, Any]] | None:
    """Guild members whose username or nickname starts with `query`
    (Discord's `members/search`). `None` means the search itself couldn't be
    answered (unconfigured, network error, or a non-200 such as a missing
    permission) -- distinct from `[]`, "answered, nobody matches" -- so a
    caller can tell the person searching that Discord lookup is down rather
    than that the user doesn't exist."""
    if not bot_token or not guild_id or not query.strip():
        return None
    url = f"{DISCORD_API_BASE}/guilds/{guild_id}/members/search"
    async with httpx.AsyncClient() as http_client:
        try:
            response = await http_client.get(
                url,
                params={"query": query.strip()[:100], "limit": max(1, min(limit, 100))},
                headers=_auth(bot_token),
            )
        except httpx.HTTPError as exc:
            logger.warning("member_search_failed", error=str(exc))
            return None
    if response.status_code != 200:
        logger.warning("member_search_failed", status=response.status_code)
        return None
    data = response.json()
    return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else None


async def fetch_guild_roles(*, bot_token: str, guild_id: int) -> list[dict[str, Any]] | None:
    if not bot_token or not guild_id:
        return None
    url = f"{DISCORD_API_BASE}/guilds/{guild_id}/roles"
    async with httpx.AsyncClient() as http_client:
        try:
            response = await http_client.get(url, headers=_auth(bot_token))
        except httpx.HTTPError as exc:
            logger.warning("guild_roles_failed", error=str(exc))
            return None
    if response.status_code != 200:
        return None
    data = response.json()
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else None


async def set_member_role(
    discord_id: int,
    role_id: int,
    *,
    add: bool,
    bot_token: str,
    guild_id: int,
    reason: str,
) -> bool:
    """Grant (`add=True`) or revoke a role. `True` on success. Needs the bot
    to hold Manage Roles with a role above the one being changed; a failure
    is reported to the caller rather than raised, since role sync is a
    best-effort follow-on to a database change that already succeeded."""
    if not bot_token or not guild_id:
        return False
    url = f"{DISCORD_API_BASE}/guilds/{guild_id}/members/{discord_id}/roles/{role_id}"
    headers = {**_auth(bot_token), "X-Audit-Log-Reason": reason[:400]}
    async with httpx.AsyncClient() as http_client:
        try:
            response = await (http_client.put if add else http_client.delete)(url, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("member_role_update_failed", discord_id=discord_id, error=str(exc))
            return False
    if response.status_code >= 300:
        logger.warning(
            "member_role_update_failed",
            discord_id=discord_id,
            role_id=role_id,
            status=response.status_code,
        )
        return False
    return True


async def fetch_is_staff(
    discord_id: int, *, bot_token: str, guild_id: int, staff_role_id: int
) -> bool:
    """Mirrors `PanemBot.is_staff` for a process with no gateway connection:
    fetches the member's role ids from Discord's REST API and checks for
    `staff_role_id` among them. Any of these being unconfigured, or the
    lookup failing/404ing (not a member of the guild), reads as "not
    staff" -- fails closed, and is the actual enforcement point (never
    trust a client-supplied flag for a privilege decision -- see
    `build_staff_router`'s own docstring)."""
    if not staff_role_id:
        return False
    role_ids = await _fetch_member_role_ids(discord_id, bot_token=bot_token, guild_id=guild_id)
    return role_ids is not None and staff_role_id in role_ids


async def fetch_has_any_role(
    discord_id: int, *, bot_token: str, guild_id: int, role_ids: Collection[int]
) -> bool:
    """The donor-gate counterpart to `fetch_is_staff`, generalized to a set
    of role ids rather than one -- a donor perk is commonly granted by more
    than one role tier (`Settings.donor_role_id_set()`). True if the member
    holds at least one of `role_ids`; same fail-closed posture as `fetch_
    is_staff` for an unconfigured/unreachable lookup."""
    if not role_ids:
        return False
    member_role_ids = await _fetch_member_role_ids(
        discord_id, bot_token=bot_token, guild_id=guild_id
    )
    return member_role_ids is not None and not member_role_ids.isdisjoint(role_ids)


async def post_staff_log(*, channel_id: int, bot_token: str, content: str) -> None:
    """Best-effort: posts a one-line audit summary to the same log channel
    `panem_bot`'s `log_staff_action` uses, so a dashboard-issued staff
    action shows up in the same place a Discord-issued one does. A missing
    channel_id/token or a failed request just means no log line -- the
    `StaffAction` DB row every staff route writes is the durable record,
    same "logging must never fail the action" posture as `_post_to_log_
    channel` on the bot side."""
    if not bot_token or not channel_id:
        return
    url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
    async with httpx.AsyncClient() as http_client:
        try:
            response = await http_client.post(
                url, json={"content": content}, headers={"Authorization": f"Bot {bot_token}"}
            )
        except httpx.HTTPError as exc:
            logger.warning("staff_log_post_failed", channel_id=channel_id, error=str(exc))
            return
    if response.status_code >= 300:
        logger.warning("staff_log_post_failed", channel_id=channel_id, status=response.status_code)
