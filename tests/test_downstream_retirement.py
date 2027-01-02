"""Tests for conservative receiver generation retirement."""

import json
import subprocess
from pathlib import Path

from mirror.downstream import retirement
from mirror.downstream.receive import UpstreamPackage


def result(arguments: list[str], stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    """Build a binary command result."""
    return subprocess.CompletedProcess(arguments, returncode, stdout.encode(), b"")


def package(tmp_path: Path) -> UpstreamPackage:
    """Build a plain ZFS receiver package."""
    return UpstreamPackage(
        "debian", "zfs", "tank/debian", None,
        tmp_path / "published", tmp_path / "staging", None,
    )


def generation(spec: UpstreamPackage, guid: str, published_at: int) -> dict:
    """Create one publication and its persisted identity record."""
    archive = spec.staging_root / "origin" / "debian" / guid / "archive"
    archive.mkdir(parents=True)
    descriptor = spec.publication_root / "generations" / guid
    descriptor.mkdir(parents=True)
    manifest = {"version": 1, "generation": guid, "archive": str(archive), "trace": None}
    (descriptor / "publication.json").write_text(json.dumps(manifest))
    (descriptor / "root").symlink_to(archive, target_is_directory=True)
    return {
        "guid": guid,
        "snapshot": f"generation-{guid}",
        "snapshot_name": f"tank/debian@generation-{guid}",
        "descriptor": str(descriptor),
        "publication": manifest,
        "archive_path": str(archive),
        "trace_path": None,
        "trace_generation": None,
        "published_at": published_at,
        "references": [],
    }


def set_current(spec: UpstreamPackage, guid: str) -> None:
    """Point current at one generation."""
    (spec.publication_root / "current").symlink_to(Path("generations") / guid, target_is_directory=True)


def state_for(records: dict[str, dict], current: str) -> dict:
    """Build current receiver state."""
    record = records[current]
    return {
        "generations": records,
        "published_guid": current,
        "received_guid": current,
        "received_snapshot": record["snapshot"],
        "archive_path": record["archive_path"],
        "published_generation_root": str(Path(record["descriptor"]) / "root"),
        "updated_at": int(current),
    }


def install_commands(monkeypatch, mounted: set[str], calls: list[list[str]], *, resume: str = "-", held: bool = False, cloned: bool = False) -> None:
    """Install safe deterministic command responses."""
    monkeypatch.setattr(Path, "is_mount", lambda self: str(self) in mounted)

    def run(arguments):
        calls.append(arguments)
        if "receive_resume_token" in arguments:
            return result(arguments, resume + "\n")
        if arguments[:2] == ["zfs", "list"]:
            name = arguments[-1]
            return result(arguments, f"{name}\t{name.rsplit('-', 1)[1]}\n")
        if arguments[:3] == ["zfs", "holds", "-H"]:
            return result(arguments, "tag\tvalue\n" if held else "")
        if "clones" in arguments:
            return result(arguments, "tank/clone\n" if cloned else "-\n")
        if arguments[0] == "findmnt":
            guid = Path(arguments[-1]).parent.name
            return result(arguments, f"tank/debian@generation-{guid}\n")
        if arguments[0] == "umount":
            mounted.remove(arguments[-1])
            return result(arguments)
        if arguments[:2] == ["zfs", "destroy"]:
            return result(arguments)
        raise AssertionError(arguments)

    monkeypatch.setattr(retirement, "run_command", run)


def test_default_retention_keeps_three_and_removes_only_owned_oldest(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"settings": {}}))
    spec = package(tmp_path)
    records = {str(number): generation(spec, str(number), number) for number in range(1, 5)}
    set_current(spec, "4")
    mounted = {record["archive_path"] for record in records.values()}
    calls: list[list[str]] = []
    install_commands(monkeypatch, mounted, calls)
    state = state_for(records, "4")

    assert retirement.retire_generations(config, spec, "origin", state) == ["1"]
    assert set(state["generations"]) == {"2", "3", "4"}
    assert ["zfs", "destroy", "tank/debian@generation-1"] in calls
    assert not any(option in {"-f", "-r", "-R"} for call in calls for option in call)


def test_resume_hold_or_clone_blocks_retirement(tmp_path: Path, monkeypatch) -> None:
    for condition in ("resume", "hold", "clone"):
        root = tmp_path / condition
        root.mkdir()
        config = root / "config.json"
        config.write_text(json.dumps({"settings": {"zfs_snapshot_keep": 1}}))
        spec = package(root)
        records = {str(number): generation(spec, str(number), number) for number in range(1, 3)}
        set_current(spec, "2")
        calls: list[list[str]] = []
        install_commands(
            monkeypatch,
            {record["archive_path"] for record in records.values()},
            calls,
            resume="1-token" if condition == "resume" else "-",
            held=condition == "hold",
            cloned=condition == "clone",
        )

        assert retirement.retire_generations(config, spec, "origin", state_for(records, "2")) == []
        assert not any(call[:2] == ["zfs", "destroy"] for call in calls)


def test_invalid_snapshot_or_symlink_parent_is_never_destroyed(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"settings": {"zfs_snapshot_keep": 1}}))
    spec = package(tmp_path)
    records = {str(number): generation(spec, str(number), number) for number in range(1, 3)}
    set_current(spec, "2")
    records["1"]["snapshot"] = "../unsafe"
    records["1"]["snapshot_name"] = "tank/debian@../unsafe"
    calls: list[list[str]] = []
    install_commands(monkeypatch, {record["archive_path"] for record in records.values()}, calls)

    assert retirement.retire_generations(config, spec, "origin", state_for(records, "2")) == []
    assert not any(call[:2] == ["zfs", "destroy"] for call in calls)


def test_symlink_publication_root_is_never_destroyed(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"settings": {"zfs_snapshot_keep": 1}}))
    real_publication = tmp_path / "real-publication"
    real_publication.mkdir()
    linked_publication = tmp_path / "linked-publication"
    linked_publication.symlink_to(real_publication, target_is_directory=True)
    spec = UpstreamPackage(
        "debian", "zfs", "tank/debian", None,
        linked_publication, tmp_path / "staging", None,
    )
    records = {str(number): generation(spec, str(number), number) for number in range(1, 3)}
    set_current(spec, "2")
    calls: list[list[str]] = []
    install_commands(monkeypatch, {record["archive_path"] for record in records.values()}, calls)

    assert retirement.retire_generations(config, spec, "origin", state_for(records, "2")) == []
    assert not any(call[:2] == ["zfs", "destroy"] for call in calls)


def test_bootstrap_base_retires_only_after_verified_catch_up(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"settings": {"zfs_snapshot_keep": 1}}))
    spec = package(tmp_path)
    records = {"2": generation(spec, "2", 2)}
    snapshot = "mirrorpy-" + "a" * 32
    records["1"] = {"guid": "1", "snapshot": snapshot, "unpublished": True, "published_at": 1}
    state = state_for(records, "2")
    calls = []
    install_commands(monkeypatch, set(), calls)
    monkeypatch.setattr(retirement, "verify_snapshot", lambda name, guid: False)
    assert retirement.retire_generations(config, spec, "origin", state) == []
    monkeypatch.setattr(retirement, "verify_snapshot", lambda name, guid: guid == "1")
    assert retirement.retire_generations(config, spec, "origin", state) == ["1"]
    assert calls[-1] == ["zfs", "destroy", f"tank/debian@{snapshot}"]
