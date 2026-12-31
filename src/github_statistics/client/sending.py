# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""How ``Transport`` sends a request: redirects, retries and one attempt.

``Sender`` holds the send loop that ``Transport`` (design §4.1) runs every
request through, apart from its construction, URL containment and public
API, so each module stays small enough to review whole. It is not used on
its own: ``Transport`` sets every attribute it declares and supplies
``resolve``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .accounting import Ledger, RequestStats
from .budget import Budget
from .cooldown import ALL, Cooldown
from .errors import AuthError, BudgetExhaustedError, TransportError
from .policy import (
    REDIRECT_STATUSES,
    UNSENT,
    rate_limit_delay,
    retry_kind,
    secondary_limit,
)

log = logging.getLogger(__name__)

MAX_WAIT = 120.0
FIRST_BACKOFF = 1.0
MAX_REDIRECTS = 5

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class _Call:
    """One request: a REST ``GET``, or a GraphQL query ``POST`` with its body."""

    target: httpx.URL
    headers: dict[str, str]
    json: Any = None
    graphql: bool = False

    @property
    def method(self) -> str:
        """``POST`` for a GraphQL query, ``GET`` for anything else."""
        return "POST" if self.graphql else "GET"


@dataclass
class _Progress:
    """Retries and waiting spent on one request, across all its redirect hops."""

    retries: int = 0
    waited: float = 0.0
    sent: bool = False


class Sender:
    """The send loop of ``Transport``; see its docstring for the policy."""

    budget: Budget | None
    max_retries: int
    max_wait: float
    stats: RequestStats
    _rejected: bool
    _cooldown: Cooldown
    _ledger: Ledger
    _sleep: Sleep
    _semaphore: asyncio.Semaphore
    _client: httpx.AsyncClient

    def resolve(self, url: str) -> httpx.URL:
        """``url`` made absolute against the API; ``Transport`` defines it."""
        raise NotImplementedError

    @property
    def rest_left(self) -> int | None:
        """REST requests this transport may still spend, if budgeted."""
        if self.budget is None:
            return None
        return self.budget.rest_left

    @property
    def rest_exhausted(self) -> bool:
        """True once the budget has no REST request left."""
        return self.rest_left == 0

    async def _follow(
        self, call: _Call, charge: bool, progress: _Progress
    ) -> httpx.Response:
        """Send a ``GET``, following same-origin redirects up to ``MAX_REDIRECTS``."""
        hops = 0
        while True:
            response = await self._retrying(call, charge, progress)
            location = response.headers.get("location")
            if (
                response.status_code not in REDIRECT_STATUSES
                or location is None
                or hops >= MAX_REDIRECTS
            ):
                return response
            await response.aclose()
            try:
                joined = call.target.join(location)
            except (httpx.InvalidURL, ValueError):
                where = call.target.copy_with(query=None)
                raise TransportError(f"{call.method} {where}: bad Location") from None
            call = _Call(self.resolve(str(joined)), call.headers)
            hops += 1
            log.debug("following %s to %s", response.status_code, call.target.path)

    async def _retrying(
        self, call: _Call, charge: bool, progress: _Progress
    ) -> httpx.Response:
        """Send ``call`` under the retry policy, spending from ``progress``."""
        method, target = call.method, call.target
        budget = self.budget
        chargeable = charge and budget is not None and not call.graphql
        resource = self._cooldown.resource(target, call.graphql)
        while True:
            retries, waited = progress.retries, progress.waited
            delay = FIRST_BACKOFF * 2**retries
            scope = resource
            discard: httpx.Response | None = None
            try:
                response = await self._attempt(call, chargeable, progress)
            except httpx.TransportError as exc:
                if retries >= self.max_retries or waited + delay > self.max_wait:
                    raise TransportError(
                        f"{method} {target.copy_with(query=None)} failed after "
                        f"{retries} retries: {type(exc).__name__}"
                    ) from exc
                kind = "transport"
            else:
                if response.status_code == 401:
                    await response.aclose()
                    raise AuthError(
                        f"GitHub rejected the token (401) for {method} {target.path}"
                    )
                why = retry_kind(response)
                if why is None:
                    return response
                kind = why
                if kind == "rate_limit":
                    delay = rate_limit_delay(response, delay)
                    scope = ALL if secondary_limit(response) else resource
                final = retries >= self.max_retries or waited + delay > self.max_wait
                if kind == "rate_limit" and final:
                    self._cooldown.stop(scope)
                    if budget is not None:
                        await response.aclose()
                        if call.graphql:
                            budget.exhaust_graphql()
                        raise BudgetExhaustedError(
                            f"rate limited past the retries for {method} {target.path}"
                        )
                if final:
                    return response
                discard = response
            # Paused before the first await, so no queued attempt slips past.
            pause = None
            if kind == "rate_limit":
                pause = self._cooldown.pause(scope, self._sleep(delay))
            if discard is not None:
                await discard.aclose()
            if chargeable and self.rest_exhausted:
                raise self._ledger.refusal(f"{method} {target.path}", retry=True)
            progress.retries += 1
            progress.waited += delay
            self.stats.retries[kind] += 1
            log.debug("retrying %s %s in %.1fs (%s)", method, target.path, delay, kind)
            await (self._sleep(delay) if pause is None else asyncio.shield(pause))

    def _refuse_rejected(self, label: str) -> None:
        """Raise ``AuthError`` once GitHub has rejected this transport's token."""
        if self._rejected:
            raise AuthError(f"GitHub rejected the token earlier; not sending {label}")

    async def _attempt(
        self, call: _Call, chargeable: bool, progress: _Progress
    ) -> httpx.Response:
        """Send one attempt, reserving its REST request first when ``chargeable``.

        It waits out a rate-limit pause on its resource before taking a
        connection slot, and gives the slot back to wait again if a pause
        began meanwhile, so a paused resource never blocks another's
        traffic. Once it holds a slot, an attempt raises unsent after a
        ``401`` on this transport, and raises ``BudgetExhaustedError``
        unsent once a terminal rate limit has stopped its resource, or
        for a query once GraphQL is stopped.
        """
        label = f"{call.method} {call.target.path}"
        resource = self._cooldown.resource(call.target, call.graphql)
        while True:
            await self._cooldown.wait(resource)
            await self._semaphore.acquire()
            if not self._cooldown.held(resource):
                break
            self._semaphore.release()
        try:
            self._refuse_rejected(label)
            budget = self.budget
            spent = f"the {resource} rate limit is spent; not sending {label}"
            if self._cooldown.stopped(resource):
                raise BudgetExhaustedError(spent)
            if call.graphql and budget is not None and budget.graphql_stopped:
                raise self._ledger.refusal(label, resource="graphql", spent=spent)
            self._ledger.reserve(label, rest=chargeable)
            self.stats.requests += 1
            try:
                response = await self._client.request(
                    call.method, call.target, json=call.json, headers=call.headers
                )
            except UNSENT:
                self._ledger.refund(rest=chargeable)
                raise
            except BaseException as exc:
                progress.sent = True
                if isinstance(exc, (ValueError, httpx.InvalidURL)):  # bad Location
                    raise TransportError(f"{label}: {type(exc).__name__}") from None
                raise
            progress.sent = True
            if response.status_code == 401:
                self._rejected = True
        finally:
            self._semaphore.release()
        self._ledger.record(response, graphql=call.graphql, rest=chargeable)
        return response
