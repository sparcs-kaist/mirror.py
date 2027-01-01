"""npm feed boundaries, content validation, streaming and HTTP error handling."""

import base64
import hashlib
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import Mock

import pytest

from mirror.sync import _npm_registry as npm


class _Response(io.BytesIO):
    def getheader(self, key: str) -> str:
        return str(len(self.getvalue()))


def _document(name: str = "@test/demo", content: bytes = b"archive") -> dict:
    return {
        "name": name, "_rev": "1-a",
        "versions": {"1.0.0": {"dist": {
            "tarball": f"{npm.REGISTRY}/{name}/-/demo-1.0.0.tgz",
            "integrity": "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode(),
            "shasum": hashlib.sha1(content).hexdigest(),
        }}},
    }


def _registry(*replies: object) -> npm.Registry:
    client = npm.Registry()
    client._opener = Mock()
    client._opener.open.side_effect = [
        _Response(json.dumps(reply).encode()) if isinstance(reply, dict) else reply for reply in replies
    ]
    return client


@pytest.mark.parametrize("name", ["", ".", "..", "@x/..", "/tmp", "a/b", "@scope/a/b", "a\\b", "%2f", "@a/%2e", "a\nb", "a?b"])
def test_invalid_package_name_never_reaches_network(name: str) -> None:
    registry = _registry()
    with pytest.raises(npm.RegistryError):
        registry.document(name)
    registry._opener.open.assert_not_called()


@pytest.mark.parametrize("url", [
    "https://registry.npmjs.org.evil.test/@test/demo/-/foo.tgz",
    "https://registry.npmjs.org:443/@test/demo/-/foo.tgz",
    "https://registry.npmjs.org/@test/demo/-/%2f..%2fdata.tgz",
    "https://registry.npmjs.org/@test/other/-/demo.tgz",
    "https://registry.npmjs.org/@test/demo/-/demo.tgz#foo",
    "https://registry.npmjs.org/@test/demo/-/demo.tgz?secret=1",
    "https://u:p@registry.npmjs.org/@test/demo/-/demo.tgz",
    "http://registry.npmjs.org/@test/demo/-/demo.tgz",
    "file:///etc/passwd",
])
def test_archive_origin_and_path(url: str) -> None:
    document = _document()
    document["versions"]["1.0.0"]["dist"]["tarball"] = url
    with pytest.raises(npm.RegistryError):
        npm.parse_files(document["name"], document)


def test_redirect_cannot_downgrade_or_change_origin() -> None:
    request = urllib.request.Request(npm.REGISTRY + "/demo")
    for destination in ("http://registry.npmjs.org/demo", "https://other.org/x", "https://user@registry.npmjs.org/"):
        with pytest.raises(npm.RegistryError):
            npm._Redirect().redirect_request(request, io.BytesIO(), 302, "redirect", {}, destination)


def test_integrity_selection_legacy_fallback_and_no_downgrade() -> None:
    document = _document()
    dist = document["versions"]["1.0.0"]["dist"]
    dist["integrity"] = "sha1-" + base64.b64encode(b"x" * 20).decode() + " " + dist["integrity"]
    archive = npm.parse_files("@test/demo", document)["1.0.0"]
    assert archive.algorithm == "sha512"
    assert archive.matches(io.BytesIO(b"archive"))
    assert not archive.matches(io.BytesIO(b"damaged"))
    for value in ("", "sha512-AAAA", "sha512-not+base64!", "unknown-AAAA", None):
        dist["integrity"] = value
        with pytest.raises(npm.RegistryError):
            npm.parse_files("@test/demo", document)
    del dist["integrity"]
    assert npm.parse_files("@test/demo", document)["1.0.0"].matches(io.BytesIO(b"archive"))
    del dist["shasum"]
    with pytest.raises(npm.RegistryError):
        npm.parse_files("@test/demo", document)


def test_catalog_exclusive_cursor_and_disappearing_boundary() -> None:
    rows = [{"id": name, "value": {"rev": "1-a"}} for name in ("@test/a", "demo", "other")]
    registry = _registry({"rows": rows}, {"rows": rows[1:]})
    assert registry.catalog("@test/a", 2) == ([("demo", "1-a"), ("other", "1-a")], False)
    assert registry.catalog("@test/a", 2) == ([("demo", "1-a"), ("other", "1-a")], True)
    url = registry._opener.open.call_args.args[0]
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["startkey"] == ['"@test/a"']


def test_lookup_posts_a_full_page_without_putting_names_in_the_url() -> None:
    names = ["-", "@test/demo", *[f"pkg-{index}" for index in range(npm.PAGE_SIZE - 2)]]
    client = _registry({"rows": [{"id": name} for name in names[:-1]]})
    assert client.lookup(names) == set(names[:-1])
    request = client._opener.open.call_args.args[0]
    assert request.full_url == npm.REPLICATION + "_all_docs"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"keys": names}
    with pytest.raises(npm.RegistryError, match="redirect"):
        npm._Redirect().redirect_request(request, io.BytesIO(), 302, "redirect", {}, request.full_url)
    with pytest.raises(npm.RegistryError, match="Too many"):
        client.lookup([*names, "another"])
    assert client.lookup([]) == set()
    client._opener.open.assert_called_once()


def test_changes_coalesce_and_preserve_next_run_boundary() -> None:
    events = [
        {"seq": seq, "id": "demo", "changes": [{"rev": f"{seq}-a"}], "deleted": seq == 4}
        for seq in (1, 4, 7)
    ]
    client = _registry({"results": events, "last_seq": 7})
    assert client.changes(0, 5) == ({"demo": ("4-a", True)}, 5)
    for data in ({"results": events, "last_seq": 2}, {"results": [], "last_seq": 0}):
        with pytest.raises(npm.RegistryError):
            _registry(data).changes(0, 10)


def test_download_retries_throttling_and_validates_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    archive = npm.parse_files("@test/demo", _document())["1.0.0"]
    sleep = Mock()
    monkeypatch.setattr(npm.time, "sleep", sleep)
    error = urllib.error.HTTPError(archive.url, 429, "Too many requests", {"Retry-After": "7"}, None)
    registry = _registry(error, _Response(b"archive"), _Response(b"damaged"))
    output = io.BytesIO()
    registry.download(archive, output)
    assert output.getvalue() == b"archive"
    sleep.assert_called_once_with(7)
    with pytest.raises(npm.RegistryError, match="integrity"):
        registry.download(archive, io.BytesIO())


def test_missing_is_distinct_from_server_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(npm.time, "sleep", Mock())
    error = urllib.error.HTTPError(npm.REGISTRY, 404, "not found", {}, None)
    with pytest.raises(npm.Missing):
        _registry(error).document("demo")
    unavailable = urllib.error.HTTPError(npm.REGISTRY, 503, "unavailable", {}, None)
    with pytest.raises(npm.RegistryError, match="503"):
        _registry(unavailable, unavailable, unavailable).document("demo")


def test_bounded_and_complete_metadata_response(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _Response(b"{}")
    response.getheader = Mock(return_value="3")
    with pytest.raises(npm.RegistryError, match="Truncated"):
        _registry(response).document("demo")
    monkeypatch.setattr(npm, "_METADATA_LIMIT", 2)
    with pytest.raises(npm.RegistryError, match="length"):
        _registry({"name": "demo"}).document("demo")
    registry = _registry()
    registry.requests = 0
    with pytest.raises(npm.RunLimit):
        registry.status()
    registry._opener.open.assert_not_called()


def test_long_throttle_stops_other_requests_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    error = urllib.error.HTTPError(npm.REGISTRY, 429, "slow down", {"Retry-After": "3600"}, None)
    client = _registry(error)
    monkeypatch.setattr(npm.time, "time", lambda: 1000)
    for name in ("one", "two"):
        with pytest.raises(npm.RateLimited) as failure:
            client.document(name)
        assert failure.value.until == 4600
    assert client._opener.open.call_count == 1


def test_registry_rejects_malformed_pages_before_advancing() -> None:
    with pytest.raises(npm.RegistryError):
        _registry({"doc_count": 5}).status()
    with pytest.raises(npm.RegistryError):
        _registry({"rows": [{"id": "demo", "value": {}}]}).catalog("", 10)
    with pytest.raises(npm.RegistryError):
        _registry({"rows": [None]}).lookup(["demo"])
    with pytest.raises(npm.RegistryError):
        _registry({"results": [{"id": "demo", "seq": 1, "changes": []}], "last_seq": 1}).changes(0, 1)
