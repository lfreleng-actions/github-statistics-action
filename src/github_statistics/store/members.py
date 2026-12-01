# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Public members of the member organisations (design §6.1, §7.1)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta

from . import codec
from .aggregates import AggregateStore
from .base import marks
from .models import Member


class MemberStore(AggregateStore):
    """The member lists each run reads and the classifier consults."""

    def replace_members(self, org: str, logins: Iterable[str], today: date) -> None:
        """Record ``logins`` as the public members of ``org`` as read ``today``.

        Organisation names and logins match whatever their case, as
        GitHub's do, so the rows of every spelling of ``org`` are stored
        under ``org``, and a login listed under a new spelling extends its
        spell under that spelling. Each row is one spell of public
        membership (design §6.1): a login the previous read listed extends
        its spell to ``today``, one not listed then opens a spell, and one
        no longer listed keeps its spell, ended on its ``last_seen``. A
        spell the organisation's first read opened is marked so. A second
        read on one day ends the spells it drops the day before, or drops
        those opened today, except that a dropped first-read spell keeps
        its mark, ended the day before.
        """
        current = {login.lower(): login for login in logins}
        seen = codec.day(today)
        yesterday = codec.day(today - timedelta(days=1))
        with self._transaction() as connection:
            read = connection.execute(
                "SELECT first_read, last_read FROM member_reads WHERE org = lower(?)",
                (org,),
            ).fetchone()
            first_read, last_read = read or (seen, None)
            # (lower-cased login, first_seen) -> (last_seen, on_first_read, login)
            spells: dict[tuple[str, str], tuple[str, int, str]] = {}
            for login, first, last, opening in connection.execute(
                "SELECT login, first_seen, last_seen, on_first_read FROM members"
                " WHERE lower(org) = lower(?)",
                (org,),
            ):
                key = login.lower(), first
                spells[key] = max(
                    spells.get(key, (last, opening, login)), (last, opening, login)
                )
            ongoing = {
                key[0]: key for key, held in spells.items() if held[0] == last_read
            }
            for folded, key in ongoing.items():
                if folded in current or last_read != seen:
                    continue
                _, opening, login = spells.pop(key)
                if key[1] != seen:
                    spells[key] = (yesterday, opening, login)
                elif opening:
                    spells[folded, yesterday] = (yesterday, opening, login)
            for folded, login in current.items():
                key = ongoing.get(folded, (folded, seen))
                opening = spells[key][1] if key in spells else int(read is None)
                spells[key] = (seen, opening, login)
            connection.execute(
                "DELETE FROM members WHERE lower(org) = lower(?)", (org,)
            )
            connection.executemany(
                "INSERT INTO members (org, login, first_seen, last_seen, on_first_read)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    (org, login, first, last, opening)
                    for (_, first), (last, opening, login) in spells.items()
                ),
            )
            connection.execute(
                "INSERT OR REPLACE INTO member_reads (org, first_read, last_read)"
                " VALUES (lower(?), ?, ?)",
                (org, first_read, seen),
            )

    def members(self, org: str) -> list[Member]:
        """The public members of ``org`` on its latest read, by login."""
        rows = self._connection.execute(
            "SELECT m.* FROM members AS m JOIN member_reads AS r"
            " ON r.org = lower(m.org) AND r.last_read = m.last_seen"
            " WHERE m.org = ? ORDER BY m.login",
            (org,),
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
            "SELECT DISTINCT login FROM members AS m JOIN member_reads AS r"
            " ON r.org = lower(m.org) AND r.last_read = m.last_seen"
            f" WHERE r.org IN ({marks(len(folded))}) ORDER BY login",
            folded,
        )
        return [login for (login,) in rows]

    def member_spells(
        self, orgs: Iterable[str]
    ) -> list[tuple[str, date | None, date | None]]:
        """Every stored spell of public membership of any of ``orgs``.

        Rows are ``(login, first, last)``, sorted. ``first`` is ``None``
        for a spell the organisation's first read opened, since nothing
        earlier is known; ``last`` is ``None`` for one its latest read saw.
        """
        folded = sorted({org.lower() for org in orgs})
        if not folded:
            return []
        rows = self._connection.execute(
            "SELECT m.login, CASE WHEN m.on_first_read THEN NULL"
            " ELSE m.first_seen END,"
            " NULLIF(m.last_seen, r.last_read)"
            " FROM members AS m JOIN member_reads AS r ON r.org = lower(m.org)"
            f" WHERE r.org IN ({marks(len(folded))})"
            " ORDER BY m.login, m.first_seen",
            folded,
        )
        return [(login, _day(first), _day(last)) for login, first, last in rows]


def _day(text: str | None) -> date | None:
    """A stored day, or ``None`` for an open end."""
    return None if text is None else codec.parse_day(text)
