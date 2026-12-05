# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Replay the fuzz harnesses' seeds, and prove each oracle can fail."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from github_statistics.client import (
    ClientError,
    ForeignHostError,
    Transport,
    TransportError,
)
from github_statistics.client.policy import parse_retry_after

ROOT = Path(__file__).resolve().parents[1]
HARNESSES = ("fuzz_config", "fuzz_paths", "fuzz_resolve")
# Split so this file does not match the discovery rule it checks.
NEEDLE = "import" + " atheris"


def _harness(name: str) -> ModuleType:
    """Import ``fuzz/<name>.py``; the module is cached in `sys.modules`."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "fuzz" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("name", "index"),
    [(name, index) for name in HARNESSES for index in range(len(_harness(name).SEEDS))],
)
def test_seed_meets_contract(name: str, index: int) -> None:
    _harness(name).check(_harness(name).SEEDS[index])


def test_harnesses_match_the_discovery_rule() -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "*.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        pytest.skip("not a git checkout")
    found = {
        path
        for path in listed.stdout.split()
        if NEEDLE in (ROOT / path).read_text(encoding="utf-8")
    }
    assert found == {f"fuzz/{name}.py" for name in HARNESSES}


# Negative controls: each oracle rejects a result that breaks its contract.


def _config() -> object:
    config = _harness("fuzz_config")
    return config.loads(json.dumps({"targets": [{"owner": "acme"}]}))


def test_config_oracle_rejects_unprintable_error() -> None:
    config = _harness("fuzz_config")
    with pytest.raises(config.ContractBreach):
        config.require_printable_error(config.ConfigError("bad \udcff"))


def test_config_oracle_rejects_a_result_that_is_not_a_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _harness("fuzz_config")
    with pytest.raises(config.ContractBreach):
        config.require_model(None)
    monkeypatch.setattr(config, "loads", lambda raw: None)
    with pytest.raises(config.ContractBreach):
        config.check(b'{"targets": [{"owner": "acme"}]}')


def test_config_check_round_trips_a_planted_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _harness("fuzz_config")
    monkeypatch.setattr(config, "dump", lambda value: {})
    with pytest.raises(config.ContractBreach):
        config.check(config.planted(0, 365, 3, 7, b"acme"))


def test_config_oracle_rejects_a_dump_that_does_not_load() -> None:
    config = _harness("fuzz_config")
    with pytest.raises(config.ContractBreach):
        config.require_round_trip(_config(), "{}")


def test_config_oracle_rejects_a_different_model() -> None:
    config = _harness("fuzz_config")
    other = config.loads(json.dumps({"targets": [{"owner": "other"}]}))
    with pytest.raises(config.ContractBreach):
        config.require_same_model(_config(), other)
    with pytest.raises(config.ContractBreach):
        config.require_same_model(_config(), config.ConfigError("refused"))


def test_config_oracle_rejects_a_wrong_verdict() -> None:
    config = _harness("fuzz_config")
    valid = config.plan(config.planted(0, 365, 3, 7, b"acme")[1:])
    invalid = config.plan(config.planted(0, 365, 3, 7, b"acme\n")[1:])
    with pytest.raises(config.ContractBreach):
        config.require_planted(valid, config.ConfigError("refused"))
    with pytest.raises(config.ContractBreach):
        config.require_planted(invalid, _config())
    with pytest.raises(config.ContractBreach):
        config.require_planted(valid, _config())


def test_config_harness_silences_the_loader_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _harness("fuzz_config")
    package = logging.getLogger("github_statistics")
    level = package.level
    try:
        config.silence_logs()
        with caplog.at_level(logging.DEBUG):
            config.check(b'{"targets": [{"owner": "acme", "token_env": "ghp_abc"}]}')
    finally:
        package.setLevel(level)
    assert caplog.records == []


def test_paths_oracle_rejects_a_bad_path_component() -> None:
    paths = _harness("fuzz_paths")
    refused = ValueError("unusable")
    with pytest.raises(paths.ContractBreach):
        paths.require_path_component("acme", refused, refused)
    with pytest.raises(paths.ContractBreach):
        paths.require_path_component("..", "x", "x")
    with pytest.raises(paths.ContractBreach):
        paths.require_path_component("a/b", "a/b", "a/b")
    with pytest.raises(paths.ContractBreach):
        paths.require_path_component("acme!", "other", "other")


def test_paths_oracle_rejects_a_bad_store_path() -> None:
    paths = _harness("fuzz_paths")
    outside = Path("elsewhere", "github.com", "acme", "stats.sqlite")
    with pytest.raises(paths.ContractBreach):
        paths.require_store_path("github.com", "acme", outside, outside)
    good = paths.ROOT / "github.com" / "acme" / "stats.sqlite"
    # The case alone differs, which Windows Path equality would miss.
    other = paths.ROOT / "github.com" / "ACME" / "stats.sqlite"
    with pytest.raises(paths.ContractBreach):
        paths.require_store_path("github.com", "acme", good, other)
    stolen = paths.ROOT / "github.com" / "other" / "stats.sqlite"
    with pytest.raises(paths.ContractBreach):
        paths.require_store_path("github.com", "acme", stolen, stolen)
    with pytest.raises(paths.ContractBreach):
        paths.require_store_path("ghe.example.com", "acme", good, good)


def test_paths_oracle_rejects_a_bad_repository_component() -> None:
    paths = _harness("fuzz_paths")
    with pytest.raises(paths.ContractBreach):
        paths.require_repository_component("a\ud800", ValueError("refused"))
    with pytest.raises(paths.ContractBreach):
        paths.require_repository_component("a\ud800", "a~ed~a0")
    with pytest.raises(paths.ContractBreach):
        paths.require_repository_component("ab", "a")


def test_paths_oracle_rejects_a_bad_repository_dir() -> None:
    paths = _harness("fuzz_paths")
    with pytest.raises(paths.ContractBreach):
        paths.require_repository_dir("acme/x", paths.ROOT / "repos" / "..")
    with pytest.raises(paths.ContractBreach):
        paths.require_repository_dir("acme/x", paths.ROOT / "x")


def test_resolve_oracle_rejects_a_foreign_url() -> None:
    resolve = _harness("fuzz_resolve")
    api = resolve.API_URLS[0]
    with pytest.raises(resolve.ContractBreach):
        resolve.require_contained(api, httpx.URL("https://evil.example/x"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_contained(api, httpx.URL("http://api.github.com/x"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_contained(api, httpx.URL("https://api.github.com:8443/x"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_contained(api, httpx.URL("https://xn--a/x"))
    resolve.require_justified_refusal(api, "https://xn--a/x")


def test_resolve_check_rejects_an_idna_host_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")
    seed = b"\x00https://xn--/x"
    resolve.check(seed)
    monkeypatch.setattr(Transport, "resolve", lambda self, url: httpx.URL(url))
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def test_resolve_oracle_rejects_an_unjustified_refusal() -> None:
    resolve = _harness("fuzz_resolve")
    api = resolve.API_URLS[0]
    with pytest.raises(resolve.ContractBreach):
        resolve.require_justified_refusal(api, "/repos/acme/x")
    with pytest.raises(resolve.ContractBreach):
        resolve.require_justified_refusal(api, "https://api.github.com:443/x")


def test_resolve_oracle_rejects_a_changed_url() -> None:
    resolve = _harness("fuzz_resolve")
    api = resolve.API_URLS[0]
    with pytest.raises(resolve.ContractBreach):
        resolve.require_kept(
            api,
            "https://api.github.com/x?page=2",
            httpx.URL("https://api.github.com/x"),
        )
    with pytest.raises(resolve.ContractBreach):
        resolve.require_kept(
            api,
            "HTTPS://api.github.com/x",
            httpx.URL("https://api.github.com/HTTPS://api.github.com/x"),
        )
    rewritten = httpx.URL("https://api.github.com/repos/acme/x")
    for url in (
        "https://evil.example/steal",
        "HTTP://api.github.com/x",
        "https://[::1/",
    ):
        with pytest.raises(resolve.ContractBreach):
            resolve.require_kept(api, url, rewritten)
        with pytest.raises(resolve.ContractBreach):
            resolve.require_followed(api, url, rewritten)


def _rewriting(self: Transport, url: str) -> httpx.URL:
    """A ``resolve`` that moves any absolute URL onto the API origin."""
    try:
        target = httpx.URL(url) if "://" in url else httpx.URL(self.api_url + url)
    except httpx.InvalidURL:
        return httpx.URL("https://api.github.com/")
    return target.copy_with(scheme="https", host="api.github.com", port=None)


@pytest.mark.parametrize(
    "seed",
    [
        b"\x00https://evil.example/steal",
        b"\x00https:///",
        b"\x00https://[::1/",
        b"\x02/repos/acme/x\nhttps://evil.example/x",
    ],
)
def test_resolve_check_rejects_a_foreign_url_rewritten_onto_the_api(
    monkeypatch: pytest.MonkeyPatch, seed: bytes
) -> None:
    resolve = _harness("fuzz_resolve")
    resolve.check(seed)
    monkeypatch.setattr(Transport, "resolve", _rewriting)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def test_resolve_oracle_rejects_a_misjoined_path() -> None:
    resolve = _harness("fuzz_resolve")
    github, ghe = resolve.API_URLS
    page = "/repos/acme/x?page=2#top"
    resolve.require_joined(github, page, httpx.URL("https://api.github.com" + page))
    for api, outcome in (
        (github, "https://api.github.com/"),
        (github, "https://api.github.com/repos/acme/x"),
        (github, "https://api.github.com/repos/acme/x?page=2"),
        (github, "https://api.github.com/repos/acme/y?page=2#top"),
        (ghe, "https://ghe.example.com/repos/acme/x?page=2#top"),
    ):
        with pytest.raises(resolve.ContractBreach):
            resolve.require_joined(api, page, httpx.URL(outcome))
    bare = "/repos/acme/x?"
    resolve.require_joined(github, bare, httpx.URL("https://api.github.com" + bare))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_joined(
            github, bare, httpx.URL("https://api.github.com/repos/acme/x")
        )


def _rooting(self: Transport, url: str) -> httpx.URL:
    """A ``resolve`` that sends every path to the API root."""
    if "://" in url:
        return httpx.URL(url)
    return httpx.URL(self.api_url + "/")


@pytest.mark.parametrize(
    "seed",
    [
        b"\x00/repos/acme/x?page=2",
        b"\x01/repos/acme/x?page=2",
        b"\x02/repos/acme/x?page=2\n/repositories/2",
        b"\x03/repos/acme/x?page=2\nnext?page=3",
    ],
)
def test_resolve_check_rejects_a_path_rewritten_on_the_api(
    monkeypatch: pytest.MonkeyPatch, seed: bytes
) -> None:
    resolve = _harness("fuzz_resolve")
    resolve.check(seed)
    monkeypatch.setattr(Transport, "resolve", _rooting)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def test_resolve_check_judges_the_path_before_its_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")

    def broken(self: Transport, url: str) -> httpx.URL:
        if "://" in url:
            raise ForeignHostError("refused")
        return httpx.URL("https://evil.example/" + url.lstrip("/"))

    monkeypatch.setattr(Transport, "resolve", broken)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(b"\x02/repos/acme/x\n/next")


def test_resolve_oracle_rejects_an_unjustified_invalid_url() -> None:
    resolve = _harness("fuzz_resolve")
    for api in resolve.API_URLS:
        limit = resolve._MAX_URL_LENGTH - len(api) - 1
        for url in ("https://[::1/", "HTTP://a:b/", "/x\x7f", "x" * (limit + 1)):
            resolve.require_unparsable(api, url)
        for url in (
            "/repos/acme/x",
            ":x://[",
            "//evil:port/x",
            "https://api.github.com/x",
            "x" * limit,
        ):
            with pytest.raises(resolve.ContractBreach):
                resolve.require_unparsable(api, url)


def test_resolve_check_judges_the_url_length_limit() -> None:
    resolve = _harness("fuzz_resolve")
    for mode, api in enumerate(resolve.API_URLS):
        limit = resolve._MAX_URL_LENGTH - len(api) - 1
        for length in (limit, limit + 1):
            assert bytes([mode]) + b"/" + b"x" * length in resolve.SEEDS
        assert resolve._resolve(api, "/" + "x" * limit) is not None
        with pytest.raises(httpx.InvalidURL):
            resolve.transport(api).resolve("x" * (limit + 1))
        assert resolve._resolve(api, "x" * (limit + 1)) is None


def _invalid(self: Transport, url: str) -> httpx.URL:
    """A ``resolve`` that refuses every URL as one ``httpx`` cannot parse."""
    raise httpx.InvalidURL("refused")


@pytest.mark.parametrize(
    "seed",
    [
        b"\x00/repos/acme/x",
        b"\x01https://ghe.example.com/api/v3/x",
        b"\x02/repos/acme/x\n/next",
    ],
)
def test_resolve_check_rejects_a_valid_url_refused_as_invalid(
    monkeypatch: pytest.MonkeyPatch, seed: bytes
) -> None:
    resolve = _harness("fuzz_resolve")
    resolve.check(seed)
    monkeypatch.setattr(Transport, "resolve", _invalid)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def test_resolve_check_ignores_ssl_and_proxy_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    resolve = _harness("fuzz_resolve")
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate\n", encoding="utf-8")
    monkeypatch.setenv("SSL_CERT_FILE", str(bad))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:1")
    resolve.transport.cache_clear()
    try:
        for seed in resolve.SEEDS:
            resolve.check(seed)
        resolve.check(b"\x02/repos/acme/x\n/next")
        assert resolve.SERVER.sent
    finally:
        resolve.transport.cache_clear()


def test_resolve_oracle_rejects_a_wrong_redirect_outcome() -> None:
    resolve = _harness("fuzz_resolve")
    api = resolve.API_URLS[0]
    kept = "https://api.github.com/repositories/2"
    with pytest.raises(resolve.ContractBreach):
        resolve.require_followed(api, None, httpx.URL(kept))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_followed(api, None, ForeignHostError("refused"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_followed(api, kept, resolve.TransportError("failed"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_followed(api, kept, ForeignHostError("refused"))
    with pytest.raises(resolve.ContractBreach):
        resolve.require_followed(api, kept, httpx.URL("https://evil.example/x"))


def test_resolve_oracle_rejects_a_foreign_request_sent() -> None:
    resolve = _harness("fuzz_resolve")
    api = resolve.API_URLS[0]
    resolve.require_sent_contained(api, [httpx.URL("https://api.github.com/x")])
    with pytest.raises(resolve.ContractBreach):
        resolve.require_sent_contained(
            api,
            [
                httpx.URL("https://api.github.com/x"),
                httpx.URL("https://evil.example/steal"),
            ],
        )


async def _unfollowed(
    self: Transport, call: object, charge: bool, progress: object
) -> httpx.Response:
    """A ``_follow`` that returns every redirect unfollowed."""
    return await self._retrying(call, charge, progress)  # type: ignore[arg-type]


async def _unguarded(
    self: Transport, call: Any, charge: bool, progress: Any
) -> httpx.Response:
    """A ``_follow`` that joins the ``Location`` with no exception handler."""
    response = await self._retrying(call, charge, progress)
    await response.aclose()
    joined = call.target.join(response.headers["location"])
    call = type(call)(self.resolve(str(joined)), call.headers)
    return await self._retrying(call, charge, progress)


def test_resolve_check_rejects_a_follow_that_leaks_the_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")
    # httpx parses this Location, but joining it raises ValueError.
    seed = b"\x02/repos/acme/x\ns:////e].b.c"
    resolve.check(seed)
    monkeypatch.setattr(Transport, "_follow", _unguarded)
    with pytest.raises((resolve.ContractBreach, ValueError)):
        resolve.check(seed)
    monkeypatch.setattr(Transport, "_follow", _unfollowed)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def _failing(error: Exception) -> Any:
    """A ``_follow`` that sends the first request, then raises ``error``."""

    async def follow(self: Transport, call: Any, charge: bool, progress: Any) -> None:
        with contextlib.suppress(ClientError):
            await (await self._retrying(call, charge, progress)).aclose()
        raise error

    return follow


def _wandering(error: Exception | None) -> Any:
    """A ``_follow`` that sends elsewhere on the API, then raises ``error``,
    or follows the redirect when ``error`` is ``None``."""

    async def follow(
        self: Transport, call: Any, charge: bool, progress: Any
    ) -> httpx.Response:
        other = type(call)(self.resolve("/unrelated"), call.headers)
        await (await self._retrying(call, charge, progress)).aclose()
        await (await self._retrying(other, charge, progress)).aclose()
        if error is not None:
            raise error
        return await _unguarded(self, call, charge, progress)

    return follow


@pytest.mark.parametrize(
    ("location", "error"),
    [
        # httpx parses this Location, but joining it raises ValueError.
        (b"s:////e].b.c", TransportError("bad Location")),
        (b"https://evil.example/steal", ForeignHostError("refused")),
        (b"/repositories/2", None),
    ],
)
def test_resolve_check_rejects_a_stray_request_on_the_api(
    monkeypatch: pytest.MonkeyPatch, location: bytes, error: Exception | None
) -> None:
    resolve = _harness("fuzz_resolve")
    seed = b"\x02/repos/acme/x\n" + location
    resolve.check(seed)
    monkeypatch.setattr(Transport, "_follow", _wandering(error))
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


def test_resolve_check_judges_a_redirect_httpx_cannot_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")
    # httpx gives "http:evil.example" the request's host, then cannot parse it.
    unbuildable = b"\x02/repos/acme/x\nhttp:evil.example"
    resolve.check(unbuildable)
    monkeypatch.setattr(Transport, "_follow", _failing(httpx.InvalidURL("leak")))
    with pytest.raises(httpx.InvalidURL):
        resolve.check(unbuildable)
    monkeypatch.setattr(Transport, "_follow", _failing(resolve.TransportError("x")))
    resolve.check(unbuildable)
    for location in (b"/repositories/2", b"https://api.github.com/repositories/2"):
        with pytest.raises(resolve.ContractBreach):
            resolve.check(b"\x02/repos/acme/x\n" + location)


async def _leaky(
    self: Transport, call: Any, charge: bool, progress: Any
) -> httpx.Response:
    """A ``_follow`` that sends to the ``Location`` before it resolves it."""
    response = await self._retrying(call, charge, progress)
    await response.aclose()
    joined = call.target.join(response.headers["location"])
    await self._retrying(type(call)(joined, call.headers), charge, progress)
    call = type(call)(self.resolve(str(joined)), call.headers)
    return await self._retrying(call, charge, progress)


def test_resolve_check_rejects_a_request_sent_before_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")
    seed = b"\x02/repos/acme/x\nhttps://evil.example/steal"
    resolve.check(seed)
    monkeypatch.setattr(Transport, "_follow", _leaky)
    with pytest.raises(resolve.ContractBreach):
        resolve.check(seed)


async def _ascii_only(
    self: Transport, call: Any, charge: bool, progress: Any
) -> httpx.Response:
    """A ``_follow`` that cannot encode a non-ASCII ``Location``."""
    response = await self._retrying(call, charge, progress)
    await response.aclose()
    location = response.headers["location"].encode("ascii").decode()
    call = type(call)(self.resolve(str(call.target.join(location))), call.headers)
    return await self._retrying(call, charge, progress)


def test_resolve_check_lets_a_redirect_encoding_failure_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve = _harness("fuzz_resolve")
    seed = b"\x02/repos/acme/x\n/\xe9t\xe9"
    resolve.check(seed)
    monkeypatch.setattr(Transport, "_follow", _ascii_only)
    with pytest.raises(UnicodeEncodeError):
        resolve.check(seed)


def _unencodable(self: Transport, url: str) -> httpx.URL:
    """A ``resolve`` that fails to encode every URL."""
    raise UnicodeEncodeError("ascii", url, 0, 1, "refused")


@pytest.mark.parametrize(
    "seed",
    [
        b"\x00/repos/acme/x",
        b"\x00https://api.github.com/organizations/1/repos?page=2",
        b"\x01/repos/acme/x?",
    ],
)
def test_resolve_check_lets_a_direct_encoding_failure_escape(
    monkeypatch: pytest.MonkeyPatch, seed: bytes
) -> None:
    resolve = _harness("fuzz_resolve")
    resolve.check(seed)
    monkeypatch.setattr(Transport, "resolve", _unencodable)
    with pytest.raises(UnicodeEncodeError):
        resolve.check(seed)
    resolve.check(b"\x00/x\xed\xa0\x80")


@pytest.mark.parametrize(
    ("value", "outcome"),
    [
        ("5", None),
        ("5", 6.0),
        ("0000000000000005", None),
        ("0000000000000005", 6.0),
        ("1" + "0" * 308, None),
        ("1" + "0" * 309, 1e308),
        ("x", -1.0),
        ("x", float("inf")),
        ("x", 5),
    ],
)
def test_resolve_oracle_rejects_a_bad_retry_after(value: str, outcome: object) -> None:
    resolve = _harness("fuzz_resolve")
    with pytest.raises(resolve.ContractBreach):
        resolve.require_retry_after(value, outcome)


@pytest.mark.parametrize(
    "value", ["0000000000000005", "9" * 30, "1" + "0" * 309, "0" * 400 + "7"]
)
def test_resolve_oracle_accepts_a_long_retry_after(value: str) -> None:
    resolve = _harness("fuzz_resolve")
    resolve.require_retry_after(value, parse_retry_after(value))
