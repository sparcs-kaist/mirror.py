import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mirror.sync._npm_storage as npm_storage
from mirror.sync._npm_storage import StorageError, Store


def _destination(tmp_path: Path) -> Path:
    return tmp_path / "public" / "npm"


def test_first_open_creates_private_marker_and_reopens(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()

    with Store(destination) as store:
        assert store.dst == destination
        assert destination.is_dir()
        private = destination.parent / ".npm-private"
        assert (private / "owner.json").is_file()
        assert (private / "staging").is_dir()
        assert private.stat().st_mode & 0o777 == 0o700
        marker = json.loads((private / "owner.json").read_text())
        assert marker["destination"] == str(destination)
        assert (marker["device"], marker["inode"]) == (
            destination.stat().st_dev,
            destination.stat().st_ino,
        )

    with Store(destination):
        pass


def test_first_open_rejects_nonempty_destination(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.mkdir(parents=True)
    (destination / "unrelated").write_text("keep")

    with pytest.raises(StorageError, match="must be empty"):
        with Store(destination):
            pass

    assert (destination / "unrelated").read_text() == "keep"


def test_first_open_does_not_repermission_an_unowned_private_directory(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    private = destination.parent / ".npm-private"
    private.mkdir(mode=0o755)
    original_mode = private.stat().st_mode & 0o777

    with pytest.raises(StorageError, match="permissions"):
        with Store(destination):
            pass

    assert private.stat().st_mode & 0o777 == original_mode


def test_store_rejects_root_relative_and_symlinked_destination(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute non-root"):
        Store(Path("relative"))
    with pytest.raises(ValueError, match="absolute non-root"):
        Store(Path("/"))

    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(OSError):
        with Store(linked / "npm"):
            pass


def test_exclusive_lock_is_nonblocking(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()

    with Store(destination):
        with pytest.raises(BlockingIOError):
            with Store(destination):
                pass


def test_publish_and_read_index_atomically(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    first = {"name": "@types/node", "versions": {"1.0.0": {}}}
    second = {"name": "@types/node", "versions": {"2.0.0": {}}}

    with Store(destination) as store:
        assert store.read_index("@types/node") is None
        store.publish_index("@types/node", first)
        assert store.read_index("@types/node") == first
        store.publish_index("@types/node", second)
        assert store.read_index("@types/node") == second

    assert json.loads((destination / "@types/node/index.json").read_text()) == second
    assert not list((destination.parent / ".npm-private/staging").iterdir())


def test_read_index_rejects_invalid_json_and_non_object(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        (destination / "demo/index.json").write_text("invalid")
        with pytest.raises(ValueError, match="invalid JSON"):
            store.read_index("demo")
        (destination / "demo/index.json").write_text("[]")
        with pytest.raises(ValueError, match="must contain an object"):
            store.read_index("demo")


def test_index_size_is_bounded_for_write_and_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        monkeypatch.setattr(npm_storage, "_MAX_INDEX_SIZE", 8)
        with pytest.raises(ValueError, match="exceeds"):
            store.publish_index("large", {"value": "too large"})
        with pytest.raises(ValueError, match="exceeds"):
            store.read_index("demo")


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_replacement_recovers_the_published_generation(tmp_path: Path, committed: bool) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    archive = "@test/demo/-/demo-1.tgz"
    with Store(destination) as store:
        with store.stage(archive) as stream:
            stream.write(b"original")
        store.publish_index("@test/demo", {"_rev": "original"})
    script = """
import os
import sys
from pathlib import Path
from mirror.sync._npm_storage import Store

with Store(Path(sys.argv[1])) as store, store.replacements("@test/demo") as backup:
    with store.stage(sys.argv[2], backup=backup) as stream:
        stream.write(b"updated")
    if sys.argv[3] == "True":
        store.publish_index("@test/demo", {"_rev": "updated"})
    os._exit(17)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(destination), archive, str(committed)],
        timeout=15, capture_output=True, text=True,
    )
    assert result.returncode == 17, result.stderr
    with Store(destination) as store:
        expected = "updated" if committed else "original"
        assert store.read_index("@test/demo")["_rev"] == expected
        assert (destination / archive).read_text() == expected
        assert (destination / archive).stat().st_nlink == 1
        assert not list((store.private / "staging").iterdir())


def test_index_flush_failure_preserves_old_index_and_cleans_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "original"})

        def fail(descriptor: int) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="disk full"):
            store.publish_index("demo", {"name": "updated"})
        assert store.read_index("demo") == {"name": "original"}
        assert not list((store.private / "staging").iterdir())


def test_stage_hides_partial_file_and_records_size(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "demo/-/demo-1.0.0.tgz"

    with Store(destination) as store:
        with store.stage(relative) as output:
            output.write(b"package bytes")
            assert not (destination / relative).exists()
        assert (destination / relative).read_bytes() == b"package bytes"
        assert store.needs_check(relative) is False
        with store.open_file(relative) as input_file:
            assert input_file.read() == b"package bytes"


def test_stage_failure_removes_private_partial(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "demo/-/demo-1.0.0.tgz"

    with Store(destination) as store:
        with pytest.raises(RuntimeError, match="download failed"):
            with store.stage(relative) as output:
                output.write(b"partial")
                raise RuntimeError("download failed")

        assert not (destination / relative).exists()
        assert not list((destination.parent / ".npm-private/staging").iterdir())


def test_failed_atomic_replace_preserves_published_tarball(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "demo/-/demo-1.0.0.tgz"

    with Store(destination) as store:
        with store.stage(relative) as output:
            output.write(b"original")
        real_replace = os.replace

        def reject_tarball(source: str, destination_name: str, **kwargs: object) -> None:
            if source.startswith("tarball."):
                raise OSError("replace failed")
            real_replace(source, destination_name, **kwargs)

        monkeypatch.setattr(os, "replace", reject_tarball)
        with pytest.raises(OSError, match="replace failed"):
            with store.stage(relative) as output:
                output.write(b"replacement")

        assert (destination / relative).read_bytes() == b"original"
        assert not list((destination.parent / ".npm-private/staging").iterdir())


def test_needs_check_detects_size_change_and_record_size_repairs_it(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "demo/-/demo-1.0.0.tgz"

    with Store(destination) as store:
        with store.stage(relative) as output:
            output.write(b"original")
        assert store.has_recorded_size(relative) is True
        with (destination / relative).open("ab") as output:
            output.write(b"changed")
        assert store.needs_check(relative) is True
        assert store.has_recorded_size(relative) is True
        with (destination / relative).open("rb") as input_file:
            store.record_size(input_file)
        assert store.needs_check(relative) is False
        assert store.has_recorded_size("demo/-/missing.tgz") is False


def test_needs_check_handles_missing_and_unsupported_xattrs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "demo/-/demo-1.0.0.tgz"

    with Store(destination) as store:
        with store.stage(relative) as output:
            output.write(b"data")
        try:
            os.removexattr(destination / relative, "user.mirror.size")
        except OSError:
            pass
        else:
            assert store.needs_check(relative) is True
            assert store.has_recorded_size(relative) is False

        def unsupported(*args: object, **kwargs: object) -> bytes:
            raise OSError(getattr(os, "ENOTSUP", 95), "not supported")

        monkeypatch.setattr(os, "getxattr", unsupported)
        assert store.needs_check(relative) is False
        assert store.has_recorded_size(relative) is False

    with Store(destination) as store:
        with pytest.raises(FileNotFoundError):
            store.needs_check("demo/-/missing.tgz")


def test_tarballs_lists_only_safe_regular_tgz_files(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        for relative in (
            "@scope/demo/-/demo-1.0.0.tgz",
            "@scope/demo/-/demo-2.0.0.tgz",
        ):
            with store.stage(relative) as output:
                output.write(relative.encode())
        (destination / "@scope/demo/-/note.txt").write_text("ignore")
        assert store.tarballs("@scope/demo") == {
            "@scope/demo/-/demo-1.0.0.tgz",
            "@scope/demo/-/demo-2.0.0.tgz",
        }

        outside = tmp_path / "outside.tgz"
        outside.write_text("outside")
        (destination / "@scope/demo/-/linked.tgz").symlink_to(outside)
        with pytest.raises(StorageError, match="unsafe npm tarball"):
            store.tarballs("@scope/demo")


@pytest.mark.parametrize("scope", ["", "@scope"])
def test_directory_bookmark_resumes_at_exact_name_across_reopen(tmp_path: Path, scope: str) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        root = destination / scope
        if scope:
            root.mkdir()
        for index in range(2400):
            (root / f"pkg-{index:04}").mkdir()
        entries = list(store.iter_packages())
    assert len(entries) == 2400
    with Store(destination) as store:
        for start in (1, 1310, 2051, 2399):
            tail = [name for name, _, _ in store.iter_packages(*entries[start])]
            assert tail == [name for name, _, _ in entries[start:]]
        # A directory offset saved before a remount may point past its anchor.
        cursor = entries[1][0]
        assert next(store.iter_packages(cursor, 2**62, 2**62))[0] == cursor


def test_vanished_scan_cursor_rewinds_the_affected_directory(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        for name in ("alpha", "beta", "@scope/one", "@scope/two"):
            store.publish_index(name, {"name": name})
        entries = list(store.iter_packages())
        name = entries[1][0]
        store.remove(f"{name}/index.json")
        remaining = {package for package, _, _ in store.iter_packages(name, 2**62, 2**62)}
        assert {entry[0] for entry in entries[2:]} <= remaining
        assert name not in remaining
        with pytest.raises(ValueError):
            list(store.iter_packages("../unsafe"))


def test_iter_packages_walks_every_scope_once_and_rejects_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        names = {"alpha", "@a/first", "@a/second", "@b/first"}
        for name in names:
            store.publish_index(name, {"name": name})
        opened: list[str] = []
        open_directory = store._open_directory

        def track_scope(parts: tuple[str, ...], *, create: bool) -> int:
            if len(parts) == 1 and parts[0].startswith("@"):
                opened.append(parts[0])
            return open_directory(parts, create=create)

        monkeypatch.setattr(store, "_open_directory", track_scope)
        assert {name for name, _, _ in store.iter_packages()} == names
        assert sorted(opened) == ["@a", "@b"]

        opened.clear()
        scope_link = destination / "@a/linked"
        scope_link.symlink_to(destination / "alpha", target_is_directory=True)
        with pytest.raises(StorageError, match="symlink in npm tree"):
            set(store.iter_packages())
        scope_link.unlink()

        (destination / "linked").symlink_to(destination / "alpha", target_is_directory=True)
        with pytest.raises(StorageError, match="symlink in npm tree"):
            list(store.iter_packages())


@pytest.mark.parametrize(
    "path",
    [
        "/absolute/-/file.tgz",
        "../outside/-/file.tgz",
        "demo/../../outside.tgz",
        "demo/file.txt",
        "demo/index.json/extra",
        "@scope/index.json",
    ],
)
def test_managed_operations_reject_unsafe_paths(tmp_path: Path, path: str) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        with pytest.raises(ValueError):
            with store.stage(path):
                pass
        with pytest.raises(ValueError):
            store.remove(path)


def test_refuses_symlink_and_hard_link_targets(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        index = destination / "demo/index.json"
        hard_link = tmp_path / "hard-index.json"
        os.link(index, hard_link)
        with pytest.raises(StorageError, match="hard-linked"):
            store.publish_index("demo", {"name": "changed"})
        with pytest.raises(StorageError, match="hard-linked"):
            store.remove("demo/index.json")
        assert hard_link.exists()

    other = tmp_path / "other"
    other.write_text("other")
    index.unlink()
    index.symlink_to(other)
    with Store(destination) as store:
        with pytest.raises(StorageError, match="non-regular"):
            store.remove("demo/index.json")
    assert other.read_text() == "other"


def test_open_file_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        tarball_directory = destination / "demo/-"
        tarball_directory.mkdir(parents=True)
        fifo = tarball_directory / "demo-1.0.0.tgz"
        os.mkfifo(fifo)
        with pytest.raises(StorageError, match="unsafe"):
            with store.open_file("demo/-/demo-1.0.0.tgz"):
                pass


def test_remove_is_idempotent_and_prunes_empty_directories(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    relative = "@scope/demo/-/demo-1.0.0.tgz"
    with Store(destination) as store:
        with store.stage(relative) as output:
            output.write(b"data")
        store.remove(relative)
        store.remove(relative)
        assert not (destination / "@scope").exists()


def test_remove_rejects_replaced_destination_and_preserves_new_tree(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        moved = destination.with_name("old-npm")
        destination.rename(moved)
        destination.mkdir()
        (destination / "keep").write_text("keep")
        with pytest.raises(StorageError, match="was replaced"):
            store.remove("demo/index.json")
        assert (destination / "keep").read_text() == "keep"
        assert (moved / "demo/index.json").exists()


def test_remove_rejects_tampered_marker_and_preserves_file(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        marker = destination.parent / ".npm-private/owner.json"
        marker.write_text("{}")
        with pytest.raises(StorageError, match="does not match"):
            store.remove("demo/index.json")
        assert (destination / "demo/index.json").exists()


def test_mutation_rejects_replaced_private_directory(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        private = destination.parent / ".npm-private"
        moved = destination.parent / ".old-npm-private"
        private.rename(moved)
        private.mkdir(mode=0o700)
        with pytest.raises(StorageError, match="private directory was replaced"):
            store.publish_index("demo", {"name": "demo"})
        assert not (destination / "demo/index.json").exists()


def test_remove_preserves_unmanaged_files(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination) as store:
        store.publish_index("demo", {"name": "demo"})
        unrelated = destination / "demo/README"
        unrelated.write_text("keep")
        store.remove("demo/index.json")
        assert unrelated.read_text() == "keep"
        with pytest.raises(ValueError, match="not a managed"):
            store.remove("demo/README")


def test_reopen_cleans_only_known_staging_files(tmp_path: Path) -> None:
    destination = _destination(tmp_path)
    destination.parent.mkdir()
    with Store(destination):
        pass
    staging = destination.parent / ".npm-private/staging"
    stale = staging / "tarball.10.20.30.tmp"
    stale.write_bytes(b"partial")

    with Store(destination):
        assert not stale.exists()

    unsafe = staging / "unrelated"
    unsafe.write_bytes(b"keep")
    with pytest.raises(StorageError, match="unsafe entry"):
        with Store(destination):
            pass
    assert unsafe.read_bytes() == b"keep"
