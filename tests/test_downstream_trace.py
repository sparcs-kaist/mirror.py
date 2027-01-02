"""Tests for bounded downstream trace transfer and publication."""

import hashlib
import io
import json
import os
import struct
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mirror.downstream.trace import (
    STREAM_MAGIC,
    TraceIdentity,
    TraceLimits,
    build_ftpsync_trace,
    get_published_generation,
    publish_generation,
    receive_trace_stream,
    write_trace_stream,
)


@pytest.fixture(autouse=True)
def restore_tmp_permissions(tmp_path: Path) -> Iterator[None]:
    """Restore immutable test generations so pytest can remove them."""
    yield
    for root, dirnames, filenames in os.walk(tmp_path, topdown=False):
        root_path = Path(root)
        for name in filenames:
            path = root_path / name
            if not path.is_symlink():
                os.chmod(path, 0o600)
        for name in dirnames:
            path = root_path / name
            if not path.is_symlink():
                os.chmod(path, 0o700)
        if not root_path.is_symlink():
            os.chmod(root_path, 0o700)


def test_trace_stream_round_trip_is_bound_to_generation(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "upstream").write_bytes(b"trace data")
    nested = source / "nested"
    nested.mkdir()
    (nested / "entry").write_bytes(b"nested data")
    stream = io.BytesIO()

    sent = write_trace_stream(source, stream, "debian", "123")
    stream.seek(0)
    target = tmp_path / "target"
    received = receive_trace_stream(stream, target, "debian", "123")

    assert received == sent
    assert (target / "upstream").read_bytes() == b"trace data"
    assert (target / "nested" / "entry").read_bytes() == b"nested data"


def test_trace_stream_rejects_wrong_generation_without_creating_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "trace").write_text("content")
    stream = io.BytesIO()
    write_trace_stream(source, stream, "debian", "123")
    stream.seek(0)
    target = tmp_path / "target"

    with pytest.raises(ValueError, match="reserved generation"):
        receive_trace_stream(stream, target, "debian", "124")

    assert not target.exists()


def test_trace_stream_removes_target_after_digest_failure(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "trace").write_bytes(b"content")
    stream = io.BytesIO()
    write_trace_stream(source, stream, "debian", "123")
    corrupted = bytearray(stream.getvalue())
    corrupted[-1] ^= 1
    target = tmp_path / "target"

    with pytest.raises(ValueError, match="digest mismatch"):
        receive_trace_stream(io.BytesIO(corrupted), target, "debian", "123")

    assert not target.exists()


def test_trace_stream_never_removes_preexisting_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "trace").write_bytes(b"content")
    stream = io.BytesIO()
    write_trace_stream(source, stream, "debian", "123")
    stream.seek(0)
    target = tmp_path / "target"
    target.mkdir()
    marker = target / "unrelated"
    marker.write_text("keep")

    with pytest.raises(FileExistsError):
        receive_trace_stream(stream, target, "debian", "123")

    assert marker.read_text() == "keep"


def test_trace_stream_rejects_path_traversal(tmp_path: Path) -> None:
    content = b"malicious"
    manifest = json.dumps({
        "version": 1,
        "package_id": "debian",
        "snapshot_guid": "123",
        "files": [{
            "path": "../escaped",
            "size": len(content),
            "mtime_ns": 0,
            "sha256": hashlib.sha256(content).hexdigest(),
        }],
    }, separators=(",", ":")).encode()
    stream = io.BytesIO(struct.pack("!14sQ", STREAM_MAGIC, len(manifest)) + manifest + content)

    with pytest.raises(ValueError, match="unsafe trace path"):
        receive_trace_stream(stream, tmp_path / "target", "debian", "123")

    assert not (tmp_path / "escaped").exists()


def test_trace_stream_rejects_symlink_source(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (source / "link").symlink_to(outside)

    with pytest.raises(ValueError, match="non-regular"):
        write_trace_stream(source, io.BytesIO(), "debian", "123")


def test_trace_stream_enforces_total_limit(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "one").write_bytes(b"1234")
    (source / "two").write_bytes(b"5678")
    limits = TraceLimits(max_files=2, max_file_size=4, max_total_size=7, max_manifest_size=4096)

    with pytest.raises(ValueError, match="total size"):
        write_trace_stream(source, io.BytesIO(), "debian", "123", limits)


def test_build_ftpsync_trace_preserves_upstream_and_adds_local_identity(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "master").write_text("Archive serial: 2026010101\n")
    (upstream / "upstream.example").write_text("Date: old\n")
    (upstream / "_hierarchy.mirror").write_text(
        "upstream.example upstream.example upstream.example root.example\n"
    )
    archive = tmp_path / "archive"
    packages = archive / "dists" / "stable" / "main" / "binary-amd64"
    packages.mkdir(parents=True)
    (packages / "Packages.gz").write_bytes(b"")
    target = tmp_path / "local"
    identity = TraceIdentity(
        mirror_name="mirror.example",
        hostname="mirror.example",
        upstream="upstream.example",
        maintainer="Operators <ops@example.com>",
        country="KR",
    )

    local = build_ftpsync_trace(
        upstream,
        target,
        identity,
        archive,
        datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )

    content = local.read_text()
    assert content.splitlines()[0] == "Fri Jan  2 03:04:05 UTC 2026"
    assert "Archive serial: 2026010101" in content
    assert "Creator: mirror.py zfs-ftpsync" in content
    assert "Used ftpsync version" not in content
    assert "Architectures: amd64" in content
    assert "Transfer-Method: ZFS" in content
    hierarchy = (target / "_hierarchy").read_text().splitlines()
    assert hierarchy[-1] == "mirror.example mirror.example mirror.example upstream.example"
    assert (target / "_hierarchy.mirror").read_text().splitlines() == hierarchy
    assert (target / "_traces").read_text().splitlines() == [
        "master",
        "upstream.example",
        "mirror.example",
    ]


def test_build_ftpsync_trace_retries_from_upstream_baseline(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    (upstream / "_hierarchy.mirror").write_text("peer peer peer root\n")
    identity = TraceIdentity("local", "local.example", "peer")

    build_ftpsync_trace(upstream, tmp_path / "first", identity)
    build_ftpsync_trace(upstream, tmp_path / "second", identity)

    assert (tmp_path / "first" / "_hierarchy").read_text() == (tmp_path / "second" / "_hierarchy").read_text()
    assert (tmp_path / "second" / "_hierarchy").read_text().count("local local.example peer") == 1


@pytest.mark.parametrize("with_trace", [False, True])
def test_publish_generation_atomically_switches_descriptor(tmp_path: Path, with_trace: bool) -> None:
    archive = tmp_path / "archive"
    (archive / "project" / "trace").mkdir(parents=True)
    (archive / "project" / "trace" / "embedded").write_text("stale")
    (archive / "project" / "other").write_text("metadata")
    (archive / "pool").mkdir()
    trace = tmp_path / "trace"
    trace.mkdir()
    (trace / "local").write_text("trace")
    root = tmp_path / "published"

    descriptor = publish_generation(root, "123", archive, trace if with_trace else None)

    assert (root / "current").resolve() == descriptor.resolve()
    if with_trace:
        assert (descriptor / "root" / "project" / "trace").resolve() == trace.resolve()
        assert (descriptor / "root" / "project" / "other").read_text() == "metadata"
    else:
        assert (descriptor / "root").resolve() == archive.resolve()
    assert get_published_generation(root) == {
        "version": 1,
        "generation": "123",
        "archive": str(archive.resolve()),
        "trace": str(trace.resolve()) if with_trace else None,
    }
    if with_trace:
        assert stat_mode(trace) == 0o555
        assert stat_mode(trace / "local") == 0o444


def stat_mode(path: Path) -> int:
    """Return permission bits for a test path."""
    return os.stat(path).st_mode & 0o777


def test_publish_generation_is_idempotent_for_same_paths(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    root = tmp_path / "published"

    first = publish_generation(root, "123", archive)
    second = publish_generation(root, "123", archive)

    assert first == second


def test_publish_generation_preserves_internal_relative_symlinks(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    bookworm = archive / "dists" / "bookworm"
    bookworm.mkdir(parents=True)
    (bookworm / "Release").write_text("release")
    (archive / "dists" / "stable").symlink_to("bookworm", target_is_directory=True)

    descriptor = publish_generation(tmp_path / "published", "123", archive)

    assert (descriptor / "root" / "dists" / "stable" / "Release").read_text() == "release"


@pytest.mark.parametrize("target", ["../outside", "/etc/passwd"])
def test_publish_generation_rejects_symlink_outside_snapshot(tmp_path: Path, target: str) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "outside").write_text("outside")
    (archive / "escape").symlink_to(target)

    with pytest.raises(ValueError, match="escapes the snapshot"):
        publish_generation(tmp_path / "published", "123", archive)

    assert not (tmp_path / "published").exists()


def test_publish_generation_rejects_symlink_chain_outside_snapshot(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "outside").write_text("outside")
    (archive / "second").symlink_to("../outside")
    (archive / "first").symlink_to("second")

    with pytest.raises(ValueError, match="escapes the snapshot"):
        publish_generation(tmp_path / "published", "123", archive)


def test_publish_generation_rejects_external_symlink_that_bounces_inside(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    inside = archive / "inside"
    inside.write_text("inside")
    outside_link = tmp_path / "outside-link"
    outside_link.symlink_to(inside)
    (archive / "bounce").symlink_to(outside_link)

    with pytest.raises(ValueError, match="escapes the snapshot"):
        publish_generation(tmp_path / "published", "123", archive)


def test_publish_generation_rejects_special_file(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    os.mkfifo(archive / "pipe")

    with pytest.raises(ValueError, match="unsafe special file"):
        publish_generation(tmp_path / "published", "123", archive)


def test_publish_generation_rejects_archive_root_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    archive.mkdir()
    alias = tmp_path / "archive-alias"
    alias.symlink_to(archive, target_is_directory=True)

    with pytest.raises(ValueError, match="archive path must not be a symlink"):
        publish_generation(tmp_path / "published", "123", alias)


def test_trace_identity_rejects_unsafe_filename() -> None:
    with pytest.raises(ValueError, match="safe trace filename"):
        TraceIdentity("../outside", "host", "upstream")
