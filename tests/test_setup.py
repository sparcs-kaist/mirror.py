"""Tests for mirror.command.setup provisioning logic."""

import importlib
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest
from click import ClickException
from click.testing import CliRunner

from mirror.__main__ import main

setup_mod = importlib.import_module("mirror.command.setup")


def _redirect_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(setup_mod, "_BASH_COMPLETION_PATH", tmp_path / "share/bash-completion/completions/mirror")
    monkeypatch.setattr(setup_mod, "_CONFIG_PATH", tmp_path / "etc/mirror/config.json")
    monkeypatch.setattr(setup_mod, "_SYSTEMD_PATH", tmp_path / "etc/systemd/system")
    (tmp_path / "etc/systemd/system").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(setup_mod, "_DIRECTORIES", [
        tmp_path / "etc/mirror",
        tmp_path / "var/run/mirror",
        tmp_path / "var/lib/mirror",
        tmp_path / "var/log/mirror",
        tmp_path / "var/log/mirror/packages",
        tmp_path / "var/www/mirror",
    ])


def _patch_happy_path(monkeypatch):
    monkeypatch.setattr(setup_mod.BashComplete, "_check_version", staticmethod(lambda: None))
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(setup_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(setup_mod, "command_exists", lambda b: True)
    monkeypatch.setattr(setup_mod.shutil, "which", lambda b: "/opt/mirror/bin/mirror")
    monkeypatch.setattr(
        setup_mod.subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(setup_mod, "print_formatted_text", print)


def test_setup_aborts_when_not_root(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "print_formatted_text", print)
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(setup_mod.platform, "system", lambda: "Linux")

    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    config_path = tmp_path / "etc/mirror/config.json"
    assert not config_path.exists()
    assert not setup_mod._BASH_COMPLETION_PATH.exists()
    for d in [
        tmp_path / "var/run/mirror",
        tmp_path / "var/lib/mirror",
        tmp_path / "var/log/mirror",
    ]:
        assert not d.exists()


def test_setup_cli_exits_nonzero_when_not_root(monkeypatch):
    """The setup command must report a failed precondition to the shell."""
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(setup_mod.platform, "system", lambda: "Linux")

    result = CliRunner().invoke(main, ["setup"])

    assert result.exit_code == 1
    assert "platform requirements" in result.output


def test_setup_aborts_when_not_linux(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "print_formatted_text", print)
    monkeypatch.setattr(setup_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 0)

    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    config_path = tmp_path / "etc/mirror/config.json"
    assert not config_path.exists()
    assert not setup_mod._BASH_COMPLETION_PATH.exists()
    for d in [
        tmp_path / "var/run/mirror",
        tmp_path / "var/lib/mirror",
    ]:
        assert not d.exists()


@pytest.mark.parametrize("missing", ["rsync", "lftp", "bandersnatch"])
def test_setup_fails_on_missing_required_binary(monkeypatch, tmp_path, capsys, missing):
    _redirect_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(setup_mod, "print_formatted_text", print)
    monkeypatch.setattr(setup_mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(setup_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        setup_mod,
        "command_exists",
        lambda b: b != missing,
    )

    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    config_path = tmp_path / "etc/mirror/config.json"
    assert not config_path.exists()
    assert not setup_mod._BASH_COMPLETION_PATH.exists()
    for d in setup_mod._DIRECTORIES:
        assert not d.exists()

    captured = capsys.readouterr()
    assert missing in captured.out
    assert "Setup aborted" in captured.out


def test_setup_warns_on_missing_optional_git(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    monkeypatch.setattr(setup_mod, "command_exists", lambda b: b != "git")

    setup_mod.setup()

    config_path = tmp_path / "etc/mirror/config.json"
    assert config_path.exists()
    captured = capsys.readouterr()
    assert "git" in captured.out
    assert "bundled fallback" in captured.out


@pytest.mark.parametrize("directory", ["bin", 'mirror space$HOME%h"\\/bin'])
def test_setup_uses_executable_from_relative_path(monkeypatch, tmp_path, directory):
    which = setup_mod.shutil.which
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    monkeypatch.setattr(setup_mod.shutil, "which", which)
    target = tmp_path / "launcher"
    target.write_text("#!/bin/sh\nexit 0\n")
    target.chmod(0o755)
    executable = tmp_path / directory / "mirror"
    executable.parent.mkdir(parents=True)
    executable.symlink_to(target)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", directory)

    setup_mod.setup()

    escaped_directory = directory.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    for unit, command in [("mirror.service", "daemon"), ("mirror-worker.service", "worker")]:
        content = (setup_mod._SYSTEMD_PATH / unit).read_text()
        assert f'ExecStart="{tmp_path}/{escaped_directory}/mirror" {command} --config /etc/mirror/config.json' in content
        assert str(target) not in content


@pytest.mark.parametrize("executable", [None, "/tmp/bad\npath/mirror"])
def test_setup_aborts_before_writes_for_invalid_mirror_path(monkeypatch, tmp_path, capsys, executable):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    monkeypatch.setattr(setup_mod.shutil, "which", lambda b: executable)
    calls = []
    monkeypatch.setattr(setup_mod.subprocess, "run", lambda *a, **kw: calls.append(a))
    for name in ["mirror.service", "mirror-worker.service"]:
        (setup_mod._SYSTEMD_PATH / name).write_text("existing unit")

    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    assert "Setup aborted" in capsys.readouterr().out
    assert not calls
    assert not setup_mod._CONFIG_PATH.exists()
    assert not setup_mod._BASH_COMPLETION_PATH.exists()
    assert all(not path.exists() for path in setup_mod._DIRECTORIES)
    for name in ["mirror.service", "mirror-worker.service"]:
        assert (setup_mod._SYSTEMD_PATH / name).read_text() == "existing unit"


def test_setup_skips_existing_config(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    config_path = tmp_path / "etc/mirror/config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel_content = '{"sentinel": true}'
    config_path.write_text(sentinel_content)
    config_path.chmod(0o644)
    original_owner = (config_path.stat().st_uid, config_path.stat().st_gid)

    setup_mod.setup()

    assert config_path.read_text() == sentinel_content
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert (config_path.stat().st_uid, config_path.stat().st_gid) == original_owner
    captured = capsys.readouterr()
    assert "skipping config write" in captured.out.lower()


def test_setup_writes_default_config_when_absent(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    setup_mod.setup()

    config_path = tmp_path / "etc/mirror/config.json"
    assert config_path.exists()
    loaded = json.loads(config_path.read_text())
    assert isinstance(loaded, dict)
    assert loaded["packages"] == {}
    assert "plugins" not in loaded["settings"]


@pytest.mark.parametrize("umask", [0o022, 0o077, 0o777])
def test_config_is_private_from_creation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, umask: int) -> None:
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(setup_mod, "_CONFIG_PATH", config_path)
    original_open = os.open
    creation_modes = []

    def inspect_open(path, flags: int, mode: int = 0o777) -> int:
        fd = original_open(path, flags, mode)
        creation_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(setup_mod.os, "open", inspect_open)
    previous_umask = os.umask(umask)
    try:
        assert setup_mod._write_default_config_if_absent() is True
    finally:
        os.umask(previous_umask)

    assert creation_modes == [0o600 & ~umask]
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert json.loads(config_path.read_text()) == setup_mod.DEFAULT_CONFIG


@pytest.mark.parametrize("target_type", ["symlink", "dangling_symlink", "directory", "fifo"])
def test_setup_rejects_non_regular_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture, target_type: str) -> None:
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    config_path = setup_mod._CONFIG_PATH
    config_path.parent.mkdir(parents=True)
    target = tmp_path / "target.json"
    if target_type == "symlink":
        target.write_text('{"password": "synthetic-secret"}')
        target.chmod(0o644)
        config_path.symlink_to(target)
    elif target_type == "dangling_symlink":
        config_path.symlink_to(target)
    elif target_type == "directory":
        config_path.mkdir()
    else:
        os.mkfifo(config_path, 0o644)

    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    assert "An error occurred during setup" in capsys.readouterr().out
    assert not (setup_mod._SYSTEMD_PATH / "mirror.service").exists()
    if target_type == "symlink":
        assert target.read_text() == '{"password": "synthetic-secret"}'
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
    elif target_type == "dangling_symlink":
        assert not target.exists()


def test_setup_reports_config_permission_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    config_path = setup_mod._CONFIG_PATH
    config_path.parent.mkdir(parents=True)
    config_path.write_text('{"sentinel": true}')
    config_path.chmod(0o644)

    def fail_chmod(fd: int, mode: int) -> None:
        raise PermissionError("cannot protect config")

    monkeypatch.setattr(setup_mod.os, "fchmod", fail_chmod)
    with pytest.raises(ClickException) as exc_info:
        setup_mod.setup()
    assert exc_info.value.exit_code == 1

    assert "cannot protect config" in capsys.readouterr().out
    assert config_path.read_text() == '{"sentinel": true}'
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o644
    assert not (setup_mod._SYSTEMD_PATH / "mirror.service").exists()


def test_setup_creates_all_directories(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    setup_mod.setup()

    for d in setup_mod._DIRECTORIES:
        assert d.exists() and d.is_dir()
        expected_mode = 0o700 if d.as_posix().endswith("/var/run/mirror") else 0o755
        assert stat.S_IMODE(d.stat().st_mode) == expected_mode


def test_setup_directory_modes_ignore_umask(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    old_umask = os.umask(0o077)
    try:
        setup_mod._ensure_directories()
    finally:
        os.umask(old_umask)

    for d in setup_mod._DIRECTORIES:
        expected_mode = 0o700 if d.as_posix().endswith("/var/run/mirror") else 0o755
        assert stat.S_IMODE(d.stat().st_mode) == expected_mode


def test_setup_invokes_systemctl_daemon_reload(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    calls = []

    def fake_run(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("args"))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)

    setup_mod.setup()

    assert len(calls) == 1
    assert calls[0] == ["systemctl", "daemon-reload"]


def test_setup_warns_when_systemctl_fails(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    monkeypatch.setattr(
        setup_mod.subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    )

    setup_mod.setup()

    captured = capsys.readouterr()
    assert "boom" in captured.out


def test_setup_warns_when_systemctl_binary_missing(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    def raise_not_found(*a, **kw):
        raise FileNotFoundError(2, "No such file or directory", "systemctl")

    monkeypatch.setattr(setup_mod.subprocess, "run", raise_not_found)

    setup_mod.setup()

    out = capsys.readouterr().out
    assert "'systemctl' not found" in out
    edit_pos = out.find("Edit /etc/mirror/config.json")
    enable_pos = out.find("systemctl enable")
    assert edit_pos != -1 and enable_pos != -1, out
    assert edit_pos < enable_pos
    config_path = tmp_path / "etc/mirror/config.json"
    assert config_path.exists()


def test_default_config_has_no_legacy_plugins_key():
    from mirror.config.config import DEFAULT_CONFIG

    assert "plugins" not in DEFAULT_CONFIG["settings"]
    assert DEFAULT_CONFIG["packages"] == {}
    assert DEFAULT_CONFIG["settings"]["logfolder"] == "/var/log/mirror/ftpsync"
    assert DEFAULT_CONFIG["settings"]["ftpsync"]["maintainer"] == "Admins <admins@example.com>"


def test_systemd_unit_files_declare_worker_ordering(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    setup_mod.setup()

    master_unit = (tmp_path / "etc/systemd/system" / "mirror.service").read_text()
    worker_unit = (tmp_path / "etc/systemd/system" / "mirror-worker.service").read_text()

    after_lines = [
        line for line in master_unit.splitlines()
        if line.startswith("After=")
    ]
    wants_lines = [
        line for line in master_unit.splitlines()
        if line.startswith("Wants=")
    ]
    assert after_lines, master_unit
    assert wants_lines, master_unit

    after_targets = set()
    for line in after_lines:
        after_targets.update(line[len("After=") :].split())
    wants_targets = set()
    for line in wants_lines:
        wants_targets.update(line[len("Wants=") :].split())

    assert "mirror-worker.service" in after_targets, after_targets
    assert "mirror-worker.service" in wants_targets, wants_targets
    assert "mirror.service" not in worker_unit


def test_required_directories_are_declared():
    fresh = importlib.reload(importlib.import_module("mirror.command.setup"))
    expected = {
        Path("/etc/mirror"),
        Path("/var/run/mirror"),
        Path("/var/lib/mirror"),
        Path("/var/log/mirror"),
        Path("/var/log/mirror/packages"),
        Path("/var/www/mirror"),
    }
    assert set(fresh._DIRECTORIES) == expected


def test_required_binaries_are_declared():
    fresh = importlib.reload(importlib.import_module("mirror.command.setup"))
    assert set(fresh._REQUIRED_BINARIES) == {"rsync", "lftp", "bandersnatch"}


def test_next_steps_edit_config_before_enable_when_fresh(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)

    setup_mod.setup()

    out = capsys.readouterr().out
    edit_pos = out.find("Edit /etc/mirror/config.json")
    enable_pos = out.find("systemctl enable")
    assert edit_pos != -1, out
    assert enable_pos != -1, out
    assert edit_pos < enable_pos, "edit-config guidance must precede enable/start"


def test_setup_installs_completion_with_restrictive_umask(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    previous_umask = os.umask(0o077)
    try:
        setup_mod.setup()
    finally:
        os.umask(previous_umask)

    path = setup_mod._BASH_COMPLETION_PATH
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o755
    assert '_MIRROR_COMPLETE=bash_complete' in path.read_text()


def test_completion_refresh_replaces_symlink_without_writing_target(monkeypatch, tmp_path):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    setup_mod.setup()
    path = setup_mod._BASH_COMPLETION_PATH
    source = path.read_text()
    target = tmp_path / 'unrelated'
    target.write_text('preserve me')
    path.unlink()
    path.symlink_to(target)

    setup_mod.setup()

    assert not path.is_symlink()
    assert path.read_text() == source
    assert target.read_text() == 'preserve me'
    assert not list(path.parent.glob('.mirror-*'))


def test_completion_failure_preserves_existing_file_and_setup(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    path = setup_mod._BASH_COMPLETION_PATH
    path.parent.mkdir(parents=True)
    path.write_text('existing completion')

    def fail_replace(self, target):
        raise PermissionError('completion replacement denied')

    monkeypatch.setattr(Path, 'replace', fail_replace)
    setup_mod.setup()

    assert path.read_text() == 'existing completion'
    assert not list(path.parent.glob('.mirror-*'))
    assert setup_mod._CONFIG_PATH.exists()
    output = capsys.readouterr().out
    assert 'Warning: Bash completion installation failed' in output
    assert 'systemctl enable' in output


@pytest.mark.parametrize(('words', 'index', 'expected'), [
    ('mirror t', 1, 'tui'),
    ('mirror daemon --co', 2, '--config'),
    ('mirror config re', 2, 'reload'),
])
def test_generated_completion_in_bash(monkeypatch, tmp_path, words, index, expected):
    _redirect_paths(monkeypatch, tmp_path)
    setup_mod._install_bash_completion()
    executable_dir = Path(sys.executable).parent
    env = dict(os.environ, PATH=f'{executable_dir}:{os.environ["PATH"]}')
    path = setup_mod._BASH_COMPLETION_PATH
    subprocess.run(['bash', '-n', str(path)], check=True)
    result = subprocess.run(
        ['bash', '--noprofile', '--norc', '-c',
         ('source "$1"; read -ra COMP_WORDS <<< "$2"; COMP_CWORD=$3; '
         '_mirror_completion mirror; printf "%s\\n" "${COMPREPLY[@]}"'),
         'completion-test', str(path), words, str(index)],
        env=env, capture_output=True, text=True, check=True,
    )
    assert result.stdout.splitlines() == [expected]


def test_completion_import_failure_does_not_block_setup(monkeypatch, tmp_path, capsys):
    _redirect_paths(monkeypatch, tmp_path)
    _patch_happy_path(monkeypatch)
    monkeypatch.setitem(sys.modules, 'mirror.__main__', None)

    setup_mod.setup()

    assert setup_mod._CONFIG_PATH.exists()
    assert (setup_mod._SYSTEMD_PATH / 'mirror.service').exists()
    assert not setup_mod._BASH_COMPLETION_PATH.exists()
    output = capsys.readouterr().out
    assert 'Warning: Bash completion installation failed' in output
    assert 'systemctl enable' in output
