# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Seed inputs for ``fuzz/fuzz_resolve.py``.

Byte 0 picks the API base and the mode, as that harness describes; the
rest is the URL, or a path, a newline and a ``Location`` header. This
module is data, not a harness: it does not import the fuzzer.
"""

from __future__ import annotations

# aislop-ignore-file hardcoded-url -- the URLs are fixed test inputs, not endpoints

API_URLS = ("https://api.github.com", "https://ghe.example.com/api/v3")
MAX_URL_LENGTH = 65536  # httpx refuses a longer URL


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
    # CPython's punycode codec overflows on this A-label: unparsable.
    _seed(0, "https://\u00e9.xn--99999999999999999999a/"),
    _seed(0, "//\u00e9.xn--99999999999999999999a"),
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
    _seed(2, "/repos/acme/x\nhttps://xn--99999999999999999999a/"),
    _seed(3, "/repos/acme/x\nhttps://ghe.example.com:443/api/v3/repos/acme/y"),
    _seed(3, "/repos/acme/x\nhttps://ghe.example.com:8443/api/v3/x"),
    bytes([0]) + b"/x\xed\xa0\x80",
    bytes([2]) + b"/repos/acme/x\n/\xe9t\xe9",
    bytes([3]) + b"/g/x\nhts:////xn--.\xff.i\xffWWUWWWW2tpi/x",  # httpx keeps the host
    # At the URL length limit and one past: libFuzzer sizes inputs by seed.
    *(
        _seed(mode, "/" + "x" * (MAX_URL_LENGTH - len(api) - 1 + past))
        for mode, api in enumerate(API_URLS)
        for past in (0, 1)
    ),
)
