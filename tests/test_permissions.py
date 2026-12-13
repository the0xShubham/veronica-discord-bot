"""Unit tests for access control, target safety checks, and DM server resolution."""

from __future__ import annotations

import unittest
from dataclasses import dataclass

from permissions import (
    can_act_on,
    is_allowed_guild,
    is_trusted_admin,
    resolve_guild_from_list,
)


@dataclass(frozen=True)
class FakeRole:
    position: int

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, FakeRole):
            return NotImplemented
        return self.position >= other.position


@dataclass
class FakeMember:
    id: int
    top_role: FakeRole


class FakeGuild:
    def __init__(self, guild_id: int, name: str, owner_id: int, me: FakeMember, members=()):
        self.id = guild_id
        self.name = name
        self.owner_id = owner_id
        self.me = me
        self._members = {m.id: m for m in members}

    def get_member(self, user_id: int) -> FakeMember | None:
        return self._members.get(user_id)


class PermissionsTests(unittest.TestCase):
    def test_admin_check_uses_only_allowlist(self) -> None:
        admins = frozenset({101, 102, 103})
        self.assertTrue(is_trusted_admin(101, admins))
        self.assertTrue(is_trusted_admin(103, admins))
        self.assertFalse(is_trusted_admin(999, admins))
        self.assertFalse(is_trusted_admin(101, frozenset()))

    def test_allowed_guild(self) -> None:
        allowed = frozenset({10, 20})
        self.assertTrue(is_allowed_guild(10, allowed))
        self.assertFalse(is_allowed_guild(30, allowed))
        self.assertFalse(is_allowed_guild(None, allowed))

    def test_can_act_on_safety_checks(self) -> None:
        admins = frozenset({1})
        bot_member = FakeMember(id=50, top_role=FakeRole(5))
        owner = FakeMember(id=99, top_role=FakeRole(1))
        high_member = FakeMember(id=200, top_role=FakeRole(5))
        normal_member = FakeMember(id=300, top_role=FakeRole(2))
        admin_member = FakeMember(id=1, top_role=FakeRole(1))

        guild = FakeGuild(
            guild_id=10,
            name="Private",
            owner_id=99,
            me=bot_member,
            members=(bot_member, owner, high_member, normal_member, admin_member),
        )

        # Cannot act on guild owner even if actor is in ADMIN_USER_IDS
        self.assertIsNotNone(can_act_on(guild, 1, owner, admins))
        # Cannot act on self
        self.assertIsNotNone(can_act_on(guild, 1, admin_member, admins))
        # Cannot act on bot itself
        self.assertIsNotNone(can_act_on(guild, 1, bot_member, admins))
        # Cannot act on member >= bot's top role
        self.assertIsNotNone(can_act_on(guild, 1, high_member, admins))
        # Admin can act on lower-ranked normal member even if admin has low role
        self.assertIsNone(can_act_on(guild, 1, normal_member, admins))
        # Non-admin owner (not in ADMIN_USER_IDS) is NOT treated as bot admin
        self.assertIsNotNone(can_act_on(guild, 99, normal_member, admins))

    def test_resolve_guild_from_dm_and_server(self) -> None:
        bot_member = FakeMember(id=50, top_role=FakeRole(5))
        g1 = FakeGuild(111, "Alpha", 99, bot_member)
        g2 = FakeGuild(222, "Beta", 99, bot_member)
        g3 = FakeGuild(333, "Unlisted", 99, bot_member)
        allowed = frozenset({111, 222})

        # Inside allowed server, defaults to current guild
        resolved, err = resolve_guild_from_list([g1, g2, g3], allowed, g1, None)
        self.assertIsNone(err)
        self.assertEqual(resolved, g1)

        # Inside unlisted server, refuses
        resolved, err = resolve_guild_from_list([g1, g2, g3], allowed, g3, None)
        self.assertIsNone(resolved)
        self.assertIsNotNone(err)

        # In DM without server option, asks for server
        resolved, err = resolve_guild_from_list([g1, g2, g3], allowed, None, None)
        self.assertIsNone(resolved)
        self.assertIn("server", err or "")

        # In DM with server ID or name
        resolved, err = resolve_guild_from_list([g1, g2, g3], allowed, None, "222")
        self.assertIsNone(err)
        self.assertEqual(resolved, g2)

        # In DM selecting an unallowed guild fails
        resolved, err = resolve_guild_from_list([g1, g2, g3], allowed, None, "333")
        self.assertIsNone(resolved)
        self.assertIsNotNone(err)


if __name__ == "__main__":
    unittest.main()
