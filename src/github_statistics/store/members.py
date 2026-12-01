# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Public members of the member organisations (design §6.1, §7.1)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from . import codec
from .aggregates import AggregateStore
from .base import marks
from .models import Member


class MemberStore(AggregateStore):
    """The member lists each run reads and the classifier consults."""

    def replace_members(self, org: str, logins: Iterable[str], today: date) -> None:
        """Make ``logins`` the public members of ``org`` as seen ``today``.

        Organisation names match whatever their case, as GitHub's do, so
        the rows of every spelling of ``org`` are replaced and stored
        under ``org``. Logins already stored keep their earliest
        ``first_seen``; logins no longer listed are deleted.
        """
        current = sorted(set(logins))
        seen = codec.day(today)
        with self._transaction() as connection:
            first_seen: dict[str, str] = {}
            for login, first in connection.execute(
                "SELECT login, first_seen FROM members WHERE lower(org) = lower(?)",
                (org,),
            ):
                first_seen[login] = min(first_seen.get(login, first), first)
            connection.execute(
                "DELETE FROM members WHERE lower(org) = lower(?)", (org,)
            )
            connection.executemany(
                "INSERT INTO members (org, login, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?)",
                ((org, login, first_seen.get(login, seen), seen) for login in current),
            )

    def members(self, org: str) -> list[Member]:
        """The stored public members of ``org``, by login."""
        rows = self._connection.execute(
            "SELECT * FROM members WHERE org = ? ORDER BY login", (org,)
        )
        return [codec.member_from_row(row) for row in rows]

    def member_logins(self, orgs: Iterable[str]) -> list[str]:
        """The distinct stored public members of any of ``orgs``, sorted.

        Organisation names match whatever their case, as GitHub's do, so
        a configured ``ACME`` finds the members stored under ``acme``.
        """
        folded = sorted({org.lower() for org in orgs})
        if not folded:
            return []
        rows = self._connection.execute(
            "SELECT DISTINCT login FROM members"
            f" WHERE lower(org) IN ({marks(len(folded))}) ORDER BY login",
            folded,
        )
        return [login for (login,) in rows]
