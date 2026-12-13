"""Access control, role safety checks, and guild resolution helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Protocol, Sequence

if TYPE_CHECKING:
    import discord


class RoleComparable(Protocol):
    """Minimal role/position interface for unit-testable safety checks."""

    def __ge__(self, other: object) -> bool: ...


class MemberLike(Protocol):
    """Minimal member interface used by `can_act_on`."""

    id: int
    top_role: RoleComparable


class GuildLike(Protocol):
    """Minimal guild interface used by `can_act_on`."""

    owner_id: int | None
    me: MemberLike

    def get_member(self, user_id: int) -> MemberLike | None: ...


def is_trusted_admin(user_id: int, admin_user_ids: Iterable[int]) -> bool:
    """Return True iff `user_id` is in the configured `ADMIN_USER_IDS` set.

    This is the sole source of truth for bot admin access in both servers and DMs.
    """
    return user_id in admin_user_ids


def is_allowed_guild(guild_id: int | None, allowed_guild_ids: Iterable[int]) -> bool:
    """Return True iff `guild_id` is present in `allowed_guild_ids`."""
    return guild_id is not None and guild_id in allowed_guild_ids


def can_act_on(
    guild: GuildLike,
    actor_id: int,
    target: MemberLike,
    admin_user_ids: Iterable[int],
) -> str | None:
    """Return an error reason if the moderator or bot cannot act on `target`, else None."""
    if guild.owner_id is not None and target.id == guild.owner_id:
        return "You can't do that to the server owner."
    if target.id == actor_id:
        return "You can't do that to yourself."
    if target.id == guild.me.id:
        return "I can't do that to myself."

    if not is_trusted_admin(actor_id, admin_user_ids):
        actor_member = guild.get_member(actor_id)
        if actor_member is None or target.top_role >= actor_member.top_role:
            return "That member's top role is equal to or higher than yours."

    if target.top_role >= guild.me.top_role:
        return "That member's top role is equal to or higher than mine. Move my role higher."
    return None


def can_manage_role(
    guild: discord.Guild,
    actor_id: int,
    role: discord.Role,
    admin_user_ids: Iterable[int],
) -> str | None:
    """Return an error reason if `role` cannot be assigned or removed by the bot."""
    if not is_trusted_admin(actor_id, admin_user_ids):
        actor_member = guild.get_member(actor_id)
        if actor_member is None or role >= actor_member.top_role:
            return "That role is above or equal to your top role."
    if role.is_default() or role.managed:
        return "I can't manage that role (default or integration-managed)."
    if role >= guild.me.top_role:
        return "I can't manage that role because it is equal to or above my top role."
    return None


def resolve_guild_from_list(
    guilds: Sequence[discord.Guild],
    allowed_guild_ids: Iterable[int],
    current_guild: discord.Guild | None,
    server_option: str | None,
) -> tuple[discord.Guild | None, str | None]:
    """Resolve target guild from either the current guild or an explicit `server` option."""
    allowed_set = set(allowed_guild_ids)
    if server_option and server_option.strip():
        needle = server_option.strip()
        for g in guilds:
            if g.id in allowed_set and (str(g.id) == needle or g.name.lower() == needle.lower()):
                return g, None
        return None, "Selected server was not found or is not in ALLOWED_GUILD_IDS."

    if current_guild is not None:
        if current_guild.id not in allowed_set:
            return None, "This server is not authorized to use this bot."
        return current_guild, None

    return None, "When using this command in a DM, please pick a `server`."
