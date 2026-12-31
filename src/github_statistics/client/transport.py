# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""The one HTTP transport every GitHub request goes through (design §4.1).

``Transport`` owns authentication, the concurrency limit, the retry and
backoff policy, redirects, request accounting and the budget charge. The
token goes only to the configured API host, over HTTPS unless the caller
opts out, and is never logged.

The client is read-only by construction (design §9.4): it sends a REST
``GET`` through ``request()`` and a GraphQL query, a ``POST`` to the
GraphQL endpoint, through ``graphql()``, and nothing else. ``request()``
refuses any other method and ``graphql()`` refuses a mutation or a
subscription, both before sending. Every request is therefore safe to
resend, and one retry rule covers them all.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from types import TracebackType
from typing import Any

import httpx

from .accounting import Ledger, RequestStats
from .budget import DEFAULT_ANONYMOUS_RESERVE, DEFAULT_RESERVE, Budget
from .cooldown import ALL, Cooldown
from .errors import ForeignHostError
from .policy import graphql_url, origin, parse_url, with_params
from .sending import MAX_WAIT, Sender, Sleep, _Call, _Progress

DEFAULT_API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "github-statistics"


class Transport(Sender):
    """An async context manager over one ``httpx.AsyncClient``.

    Every request, a REST ``GET`` or a GraphQL query, applies this policy:

    - a transport failure retries with exponential backoff, then raises
      ``TransportError``;
    - a ``401`` raises ``AuthError`` at once, without a retry, and stops
      the transport: every queued or later attempt raises it unsent;
    - a rate limit (``policy.rate_limited``) backs off as
      ``policy.rate_limit_delay`` says, pausing every other attempt for
      its resource, or every resource for a possibly secondary limit,
      until the backoff ends, even if the request is cancelled; one that
      outlasts the retries stops that resource, or every resource, for
      the run, and every later attempt on it raises
      ``BudgetExhaustedError`` unsent;
    - any ``5xx`` retries on the same schedule;
    - a ``GET``'s ``301``, ``302``, ``303``, ``307`` or ``308`` is
      followed, up to ``MAX_REDIRECTS`` hops, when its ``Location``
      shares the API origin, and refused otherwise; any other redirect,
      and any redirect of a GraphQL query, returns unfollowed;
    - anything else returns to the caller, including a ``403`` that is a
      real permission error.

    Backoff starts at one second and doubles, for at most ``max_retries``
    retries and ``max_wait`` seconds of total waiting per request, its
    redirect hops together. When retries run out on a response, that
    last response returns to the caller, unless it is a rate limit and
    the transport has a budget. Every response discarded for a retry or
    a redirect is closed.

    With a ``Budget``, which belongs to this transport alone, every
    chargeable attempt, retries and redirect hops included, reserves one
    REST request before it is sent and raises ``BudgetExhaustedError``
    when none is left; a retry that could not be sent raises it before
    backing off. So does every final rate-limit response, closed first,
    so the collector stops cleanly and keeps its partial coverage. A
    rate-limited GraphQL query retries like any other request; when
    retries run out it raises it and stops the GraphQL budget, and a
    GraphQL attempt checks that stop once it holds a connection slot,
    and raises it unsent.
    """

    def __init__(
        self,
        token: str | None,
        *,
        api_url: str = DEFAULT_API_URL,
        concurrency: int = 8,
        max_retries: int = 5,
        timeout: float = 30.0,
        budget: Budget | None = None,
        sleep: Sleep = asyncio.sleep,
        max_wait: float = MAX_WAIT,
        insecure: bool = False,
    ) -> None:
        """Configure the transport; ``sleep`` is injectable so tests run instantly.

        A token travels over HTTPS alone: an ``api_url`` with any other
        scheme raises ``ValueError`` unless ``insecure`` opts in.
        """
        if concurrency < 1:
            raise ValueError(f"concurrency must be at least 1, not {concurrency}")
        if token is not None and not insecure and httpx.URL(api_url).scheme != "https":
            raise ValueError(f"refusing to send a token to non-HTTPS {api_url!r}")
        self.api_url = api_url.rstrip("/")
        self.graphql_url = graphql_url(self.api_url)
        self.budget = budget
        self.max_retries = max_retries
        self.max_wait = max_wait
        self._token = token
        self._rejected = False
        self._origin = origin(httpx.URL(self.api_url))
        self._cooldown = Cooldown(httpx.URL(self.api_url).path)
        if budget is not None and budget.reserve is None:
            budget.reserve = (
                DEFAULT_RESERVE if token is not None else DEFAULT_ANONYMOUS_RESERVE
            )
        self._ledger = Ledger(budget, authenticated=token is not None)
        self.stats: RequestStats = self._ledger.stats
        self._sleep = sleep
        self._semaphore = asyncio.Semaphore(concurrency)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "User-Agent": USER_AGENT,
            },
        )

    def __repr__(self) -> str:
        """Name the API host only; never the token."""
        return f"Transport(api_url={self.api_url!r})"

    async def __aenter__(self) -> Transport:
        """Enter the context; the client is already open."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the client and its connection pool."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the client and its connection pool, ending any pause."""
        self._cooldown.close()
        await self._client.aclose()

    def stop(self, secondary: bool, resource: str = "graphql") -> None:
        """Stop ``resource``, or every resource if ``secondary``, for the run."""
        self._cooldown.stop(ALL if secondary else resource)

    def resolve(self, url: str) -> httpx.URL:
        """``url`` made absolute against ``api_url``; refuses any other host.

        A path joins ``api_url``. An absolute URL, such as one from a
        ``Link`` header, must share the scheme, host and port of
        ``api_url``, so neither a header nor a crafted URL can send the
        token elsewhere. A scheme is read in any case, as RFC 3986 has it.
        """
        if url[:8].lower().startswith(("http://", "https://")):
            target = parse_url(url)
        else:
            target = httpx.URL(self.api_url + "/" + url.lstrip("/"))
        if (found := origin(target)) != self._origin:
            raise ForeignHostError(
                f"refusing a request to {found[1]!r}: the API host is "
                f"{self._origin[1]!r}"
            )
        return target

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        charge: bool = True,
    ) -> httpx.Response:
        """Issue one REST ``GET`` under the retry policy and return its response.

        ``method`` must be ``GET``: the client is read-only, so any other
        method raises ``ValueError`` before anything is sent. ``params``
        merge into any query ``url`` carries. ``charge=False`` keeps the
        request off the REST budget (for the free ``GET /rate_limit``), and
        an authenticated ``304`` is refunded.
        """
        if method.upper() != "GET":
            raise ValueError(f"the client is read-only; refusing {method} {url}")
        target = with_params(self.resolve(url), params)
        call = _Call(target, self._headers(headers))
        return await self._follow(call, charge, _Progress())

    async def _post_graphql(self, body: Any, estimate: int) -> httpx.Response:
        """Post one query for ``graphql()``, holding ``estimate`` points first.

        Raises ``AuthError`` after a ``401``, before taking any points, and
        ``BudgetExhaustedError`` when they are not left. The query stays off
        the REST budget, and its points come back if no attempt left. A
        redirect returns unfollowed: GitHub does not redirect its GraphQL
        endpoint.
        """
        self._refuse_rejected("POST /graphql")
        budget = self.budget
        if budget is not None and not budget.try_spend_graphql(estimate):
            spent = f"no GraphQL budget left for a query costing {estimate}"
            raise self._ledger.refusal("POST /graphql", resource="graphql", spent=spent)
        target = self.resolve(self.graphql_url)
        call = _Call(target, self._headers(None), body, graphql=True)
        progress = _Progress()
        try:
            return await self._retrying(call, True, progress)
        except BaseException:
            if budget is not None and not progress.sent:
                budget.settle_graphql(estimate, 0)
            raise

    def _headers(self, headers: Mapping[str, str] | None) -> dict[str, str]:
        """``headers`` with the token, for a URL ``resolve`` has accepted."""
        sent = dict(headers or {})
        if self._token is not None:
            sent["Authorization"] = f"Bearer {self._token}"
        return sent

    async def seed_budget(self) -> None:
        """Seed the budget from ``GET /rate_limit``, which costs nothing.

        A server without rate limiting (some GitHub Enterprise Server
        installs answer ``404``) leaves the budget unseeded; any other
        failure raises ``httpx.HTTPStatusError``, and a success with no
        core count raises ``ClientError``, since collecting with an
        unknown reserve could drain the token.
        """
        if self.budget is None:
            return
        response = await self.request("GET", "/rate_limit", charge=False)
        if response.status_code == 404:
            return
        response.raise_for_status()
        self._ledger.seed(response, response.json())
