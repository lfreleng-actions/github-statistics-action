# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz request URL containment: ``github_statistics.client.transport``.

Contracts checked, in the code's own words:

- ``Transport.resolve``: "A path joins ``api_url``. An absolute URL,
  such as one from a ``Link`` header, must share the scheme, host and
  port of ``api_url``, so neither a header nor a crafted URL can send
  the token elsewhere"; otherwise ``ForeignHostError``. Every URL it
  returns is HTTPS to the API host on port 443, read from the
  ``httpx.URL`` sent to, not through ``policy.origin``; every refusal
  names another scheme or host; an absolute HTTP(S) URL it accepts
  comes back unchanged, not rewritten onto the API origin; a relative
  path lands under the API base path, dot segments removed, query and
  fragment kept; and ``httpx.InvalidURL``, which it does not document,
  answers only input ``httpx`` cannot parse, derived apart from it.
- Redirects reach it as ``self.resolve(str(call.target.join(location)))``
  in ``Transport._follow``. The redirect mode judges the path's own
  resolution, then sends a ``GET`` through ``Transport.request`` to an
  in-memory ``httpx.MockTransport`` that answers it ``301`` with the
  fuzzed ``Location``, and all else ``200``. The first request goes
  where ``resolve`` said; the last to the joined ``Location``, under the
  same checks, or it is refused with a justified ``ForeignHostError``.
  Every request goes to the first URL or, once followed, the redirect's,
  whatever ``request`` raised. A ``Location`` the join cannot parse, as
  ``httpx`` builds a redirect (a hostless scheme takes the request's host;
  the host is IDNA-decoded), raises ``TransportError``, a ``ClientError``
  as ``errors.py`` promises, and is never followed; nothing else escapes.
  (One ``httpx`` cannot parse at all fails inside the client, is
  retried, then raised as ``TransportError``.)
- ``policy.parse_retry_after``: "Seconds from a ``Retry-After`` header,
  or ``None`` when it does not parse": ``None`` or a finite float of
  at least 0, never an exception, and ``1*DIGIT`` of any length read
  as the nearest float, or ``None`` past the float range.

Byte 0 picks the API base (bit 0: ``api.github.com`` or a GitHub
Enterprise Server ``/api/v3`` base) and the mode (bit 1: a URL, or a
path, a newline and a ``Location`` header). A URL is UTF-8 with lone
surrogates kept; only one holding a surrogate may make ``resolve``
raise ``UnicodeEncodeError``, unjudged. Elsewhere, and in the redirect
mode (ASCII path, header decoded as ``httpx`` does), it escapes.
Nothing leaves the process. Run from the repository root; with no
input files it fuzzes from ``SEEDS``::

    python fuzz/fuzz_resolve.py -max_total_time=60
"""

from __future__ import annotations

import asyncio
import functools
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# aislop-ignore-file hardcoded-url -- the URLs are fixed test inputs, not endpoints

import httpx

from github_statistics.client.errors import (
    ClientError,
    ForeignHostError,
    TransportError,
)
from github_statistics.client.policy import parse_retry_after
from github_statistics.client.transport import Transport

API_URLS = ("https://api.github.com", "https://ghe.example.com/api/v3")
_API_ORIGINS = {api: ("https", httpx.URL(api).raw_host, 443) for api in API_URLS}
_BASE_PATHS = {api: httpx.URL(api).path.rstrip("/") for api in API_URLS}
_DEFAULT_PORTS = {"https": 443, "http": 80}
_DELAY_SECONDS = re.compile(r"[ \t]*([0-9]+)[ \t]*")
_ABSOLUTE = re.compile(r"https?://", re.IGNORECASE | re.ASCII)
_MAX_URL_LENGTH = 65536  # httpx refuses a longer URL
UNPARSABLE = (httpx.InvalidURL, UnicodeEncodeError)  # httpx cannot parse/encode
# Exceptions joining a Location raises; _follow must turn them into TransportError.
UNJOINABLE = (httpx.InvalidURL, ValueError)


class ContractBreach(Exception):
    """The code under test broke the contract this harness checks."""


class Server:
    """An in-memory API: ``301`` to `location` for the first URL asked, else ``200``."""

    def __init__(self) -> None:
        self.location = b""
        self.sent: list[httpx.URL] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Record ``request`` and answer it."""
        self.sent.append(request.url)
        if request.url == self.sent[0]:
            return httpx.Response(301, headers=[(b"location", self.location)])
        return httpx.Response(200)


SERVER = Server()


@functools.cache
def _loop() -> asyncio.AbstractEventLoop:
    """One event loop for every request the harness sends."""
    return asyncio.new_event_loop()


async def _no_sleep(seconds: float) -> None:
    """Back off without waiting: the verdict cannot depend on the clock."""


@functools.cache
def transport(api_url: str) -> Transport:
    """A token-bearing transport sending to `SERVER`, reading no SSL or proxy setting."""
    real = httpx.AsyncClient
    mocked = httpx.MockTransport(SERVER.handle)
    with mock.patch.object(
        httpx, "AsyncClient", lambda **kw: real(**kw, transport=mocked, trust_env=False)
    ):
        return Transport("x", api_url=api_url, sleep=_no_sleep)


def _origin(url: httpx.URL) -> tuple[str, bytes, int | None]:
    """Scheme, encoded host (``.host`` may not IDNA-decode) and port, defaulted."""
    port = url.port if url.port is not None else _DEFAULT_PORTS.get(url.scheme)
    return url.scheme, url.raw_host, port


def require_contained(api_url: str, outcome: httpx.URL) -> None:
    """A URL ``resolve`` returned goes to the API host over HTTPS on port 443."""
    if _origin(outcome) != _API_ORIGINS[api_url]:
        raise ContractBreach(f"{api_url}: resolved to foreign {outcome}")


def require_sent_contained(api_url: str, sent: list[httpx.URL]) -> None:
    """Every request the token-bearing client sent went to the API origin."""
    for url in sent:
        require_contained(api_url, url)


def require_justified_refusal(api_url: str, url: str) -> None:
    """``resolve`` refused ``url``, so it names a scheme or host, not the API's
    (``https:///`` names a scheme and an empty host)."""
    parsed = httpx.URL(url)
    named = parsed.scheme or parsed.raw_host
    if not named or _origin(parsed) == _API_ORIGINS[api_url]:
        raise ContractBreach(f"{api_url}: refused {url!r}, on the API origin")


def require_unparsable(api_url: str, url: str) -> None:
    """``resolve`` raised ``httpx.InvalidURL``: an absolute HTTP(S) ``url``
    must not parse alone; a path joins a valid base, so only a
    non-printable ASCII character or the joined length can break it."""
    if any(char.isascii() and not char.isprintable() for char in url):
        return
    if _ABSOLUTE.match(url):
        try:
            httpx.URL(url)
        except UNPARSABLE:
            return
    elif len(api_url) + 1 + len(url.lstrip("/")) > _MAX_URL_LENGTH:
        return
    raise ContractBreach(f"{api_url}: {url!r} parses, but resolve said InvalidURL")


def require_kept(api_url: str, url: str, outcome: httpx.URL) -> None:
    """An absolute HTTP(S) URL (``http(s)://`` in any case, hostless too)
    ``resolve`` accepted resolves to itself, not one rewritten onto the API."""
    try:
        parsed: httpx.URL | None = httpx.URL(url)
    except UNPARSABLE:
        parsed = None  # resolve parses it alone, so cannot accept it
    if _ABSOLUTE.match(url) and outcome != parsed:
        raise ContractBreach(f"{api_url}: {url!r} resolved to {outcome}")


def _without_dot_segments(path: str) -> str:
    """``path`` less ``.`` and ``..`` segments, as RFC 3986 5.2.4 has it, and
    as ``httpx`` does, no trailing slash after a final dot segment."""
    kept: list[str] = []
    for segment in path.split("/")[1:]:
        if segment == "..":
            if kept:
                kept.pop()
        elif segment != ".":
            kept.append(segment)
    return "/" + "/".join(kept)


def require_joined(api_url: str, url: str, outcome: httpx.URL) -> None:
    """A relative path ``resolve`` accepted lands under the API base path.

    "A path joins ``api_url``": its path, less any leading slash, follows
    the base path, dot segments removed, and its query and fragment are
    kept. A path here is what ``httpx`` parses with neither scheme nor
    host, less a network-path reference (``//``) and a first segment
    holding a colon, which RFC 3986 4.2 does not read as a path.
    """
    if url.startswith("//") or ":" in re.split(r"[/?#]", url, maxsplit=1)[0]:
        return
    try:
        parsed = httpx.URL(url)
    except UNPARSABLE:
        return
    if parsed.scheme or parsed.host:
        return
    path, mark, query = parsed.raw_path.decode("ascii").partition("?")
    joined = _BASE_PATHS[api_url] + "/" + path.lstrip("/")
    want = (_without_dot_segments(joined) + mark + query, parsed.fragment)
    if (outcome.raw_path.decode("ascii"), outcome.fragment) != want:
        raise ContractBreach(f"{api_url}: path {url!r} resolved to {outcome}")


def require_followed(
    api_url: str, target: str | None, outcome: httpx.URL | ClientError
) -> None:
    """``outcome`` is where ``request`` sent the redirect to ``target``, or its
    refusal; ``None``, a ``Location`` the join cannot parse, gets ``TransportError``."""
    if target is None:
        if not isinstance(outcome, TransportError):
            raise ContractBreach(f"{api_url}: unjoinable Location gave {outcome!r}")
        return
    if isinstance(outcome, ForeignHostError):
        require_justified_refusal(api_url, target)
        return
    if isinstance(outcome, ClientError):
        raise ContractBreach(f"{api_url}: redirect to {target!r} failed: {outcome}")
    require_contained(api_url, outcome)
    require_kept(api_url, target, outcome)


def require_retry_after(value: str, outcome: object) -> None:
    """``outcome`` is ``parse_retry_after(value)``."""
    if outcome is not None and not (
        type(outcome) is float and math.isfinite(outcome) and outcome >= 0
    ):
        raise ContractBreach(f"Retry-After {value!r} gave {outcome!r}")
    match = _DELAY_SECONDS.fullmatch(value)
    if match and outcome != _delay_seconds(match[1]):
        raise ContractBreach(f"Retry-After {value!r} gave {outcome!r}")


def _delay_seconds(digits: str) -> float | None:
    """``digits`` as the nearest float, or ``None`` past the float range."""
    digits = digits.lstrip("0") or "0"
    try:  # No float reaches 310 digits, and int() refuses very long ones.
        return float(int(digits)) if len(digits) < 310 else None
    except OverflowError:
        return None


def _header(raw: bytes) -> str:
    """Decode a header value as ``httpx`` does: ASCII, then UTF-8, then Latin-1."""
    for encoding in ("ascii", "utf-8"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("iso-8859-1")


def _resolve(api_url: str, url: str, encodable: bool = False) -> httpx.URL | None:
    """Resolve and judge ``url``: the URL, or ``None`` after a justified refusal
    or a ``UnicodeEncodeError``, which escapes when ``url`` is ``encodable``."""
    try:
        outcome = transport(api_url).resolve(url)
    except ForeignHostError:
        require_justified_refusal(api_url, url)
        return None
    except httpx.InvalidURL:
        require_unparsable(api_url, url)
        return None
    except UnicodeEncodeError:
        if encodable:
            raise
        return None
    require_contained(api_url, outcome)
    require_kept(api_url, url, outcome)
    require_joined(api_url, url, outcome)
    return outcome


def _redirect(api_url: str, path: str, location: bytes) -> None:
    """Send a ``GET`` for ``path`` that `SERVER` redirects to ``location``.
    ASCII and a decoded header carry no lone surrogate: an encoding failure
    escapes as a breach."""
    base = _resolve(api_url, path, encodable=True)
    if base is None:
        return
    try:
        header = httpx.URL(_header(location))
        if header.scheme and not header.host:  # httpx's own steps; they may raise
            header.copy_with(host=base.host)
        joined = base.join(header)
        _ = joined.host  # httpx's _same_origin reads it; it may raise
        target: str | None = str(joined)
    except UNJOINABLE:
        target = None
    SERVER.location = location
    SERVER.sent.clear()
    outcome: httpx.URL | ClientError
    try:
        _loop().run_until_complete(transport(api_url).request("GET", path))
    except ClientError as exc:
        outcome = exc
    else:
        if len(SERVER.sent) < 2:
            raise ContractBreach(f"{api_url}: redirect not followed: {SERVER.sent}")
        outcome = SERVER.sent[-1]
    require_sent_contained(api_url, SERVER.sent)
    # Only base is sent, retries too, then the redirect's URL if followed.
    allowed = [base] if isinstance(outcome, ClientError) else [base, outcome]
    if SERVER.sent[:1] != [base] or any(url not in allowed for url in SERVER.sent):
        raise ContractBreach(f"{api_url}: {path!r} sent to {SERVER.sent}, not {base}")
    require_followed(api_url, target, outcome)


def check(data: bytes) -> None:
    """Run one input through ``resolve``, a redirect, and ``parse_retry_after``."""
    mode = data[0] if data else 0
    api_url = API_URLS[mode & 1]
    body = data[1:]
    if mode & 2:
        path, _, location = body.partition(b"\n")
        _redirect(api_url, path.decode("ascii", "replace"), location)
    else:
        url = body.decode("utf-8", "surrogateescape")
        _resolve(api_url, url, not any("\ud800" <= c <= "\udfff" for c in url))
    value = _header(body)
    require_retry_after(value, parse_retry_after(value))


def _seed(mode: int, text: str) -> bytes:
    """An input for ``mode`` carrying ``text``."""
    return bytes([mode]) + text.encode()


SEEDS: tuple[bytes, ...] = (
    _seed(0, "/orgs/acme/repos?per_page=100"),
    _seed(0, "orgs/acme/repos"),
    _seed(0, "https://api.github.com/organizations/1/repos?page=2"),
    _seed(0, "https://api.github.com:443/repos/acme/x"),
    _seed(0, "https://API.GITHUB.COM/repos/acme/x"),
    _seed(0, "http://api.github.com/repos/acme/x"),
    _seed(0, "https://api.github.com:8443/x"),
    _seed(0, "https://evil.example/steal"),
    _seed(0, "https://api.github.com@evil.example/"),
    _seed(0, "https://evil.example\\@api.github.com/"),
    _seed(0, "https://api.github.com.evil.example/"),
    _seed(0, "https://api.github.com./x"),
    _seed(0, "HTTPS://evil.example/x"),
    _seed(0, "HTTPS://api.github.com/x"),
    _seed(0, "hTtPs://api.github.com:443/x"),
    _seed(0, "HTTP://api.github.com/x"),
    _seed(0, "//evil.example/x"),
    _seed(0, "https:///"),
    _seed(0, "https://[::1/"),
    _seed(0, "https://xn--/x"),
    _seed(0, "/repos/acme/\x7fx"),
    _seed(0, "120"),
    _seed(0, " 7\t"),
    _seed(0, "0000000000000005"),
    _seed(0, "1e309"),
    _seed(0, "-1"),
    _seed(0, "nan"),
    _seed(1, "/repos/acme/x"),
    _seed(1, "/repos/acme/x?page=2#top"),
    _seed(1, "/repos/acme/x?"),
    _seed(1, "./orgs/../repos/acme/x/."),
    _seed(1, "https://ghe.example.com/api/v3/repos/acme/x?page=2"),
    _seed(1, "https://ghe.example.com/api/graphql"),
    _seed(1, "HTTPS://GHE.example.com/api/v3/repos/acme/x"),
    _seed(1, "https://api.github.com/repos/acme/x"),
    _seed(1, "../../../x"),
    _seed(2, "/repos/acme/x\n/repositories/2"),
    _seed(3, "/repos/acme/x?page=2\nnext?page=3"),
    _seed(2, "/repos/acme/x\nhttps://api.github.com/repositories/2"),
    _seed(2, "/repos/acme/x\n//evil.example/x"),
    _seed(2, "/repos/acme/x\nhttps://evil.example/x"),
    _seed(2, "/repos/acme/x\nhttp:evil.example"),
    _seed(2, "/repos/acme/x\n\\\\evil.example"),
    _seed(2, "/repos/acme/x\n../../x?y#z"),
    _seed(2, "/repos/acme/x\ns:////e].b.c"),
    _seed(2, "/repos/acme/x\n:x://["),
    _seed(2, "/repos/acme/x\n:x://:{"),
    _seed(2, "/repos/acme/x\nhttp://[::1"),
    _seed(2, "/repos/acme/x\n//xn--a/x"),
    _seed(3, "/repos/acme/x\nhttps://ghe.example.com:443/api/v3/repos/acme/y"),
    _seed(3, "/repos/acme/x\nhttps://ghe.example.com:8443/api/v3/x"),
    bytes([0]) + b"/x\xed\xa0\x80",
    bytes([2]) + b"/repos/acme/x\n/\xe9t\xe9",
    # At the URL length limit and one past: libFuzzer sizes inputs by seed.
    *(
        _seed(mode, "/" + "x" * (_MAX_URL_LENGTH - len(api) - 1 + past))
        for mode, api in enumerate(API_URLS)
        for past in (0, 1)
    ),
)


def _seed_directory() -> str:
    """Write `SEEDS` to a new temporary directory and return its path."""
    directory = tempfile.mkdtemp(prefix="fuzz-resolve-seeds-")
    for index, seed in enumerate(SEEDS):
        Path(directory, f"seed-{index:03d}").write_bytes(seed)
    return directory


def main() -> None:
    """Fuzz `check`, from `SEEDS` unless an argument names an input file."""
    # Atheris is no dependency: the central fuzz job installs its own.
    # aislop-ignore-next-line hallucinated-import
    import atheris

    # aislop-ignore-next-line hallucinated-import
    from atheris.instrument_bytecode import instrument_all

    args = list(sys.argv)
    if not any(os.path.isfile(arg) for arg in args[1:]):
        args.append(_seed_directory())
    instrument_all()
    atheris.Setup(args, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
