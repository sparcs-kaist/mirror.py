import base64
import json
from pathlib import Path

import pytest

from mirror.downstream.routes import load_routes


def test_host_map_and_ssh_protocols(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    assert load_routes(config, {"debian"}) == {}
    host = {"user": "mirror", "identity_file": "/srv/keys/id", "packages": {"debian": {}, "missing": {}}}
    peer = dict(host, protocol="mirrorpy", port=2222, packages={"debian": {"method": "zfs-ftpsync"}})
    (tmp_path / "downstreams.json").write_text(json.dumps({"a": host, "b": peer}))
    routes = load_routes(config, {"debian"})
    assert list(routes) == ["debian"]
    cmd = routes["debian"]["a"].command("debian", "push")
    assert cmd[-2:] == ["mirror@a", "sync:archive:debian sync:all"]
    assert "StrictHostKeyChecking=yes" in cmd and "BatchMode=yes" in cmd
    cmd = routes["debian"]["b"].command("debian", "hello")
    assert "2222" in cmd
    assert json.loads(base64.urlsafe_b64decode(cmd[-1].split()[1] + "===")) == {"package": "debian", "op": "hello"}


@pytest.mark.parametrize("field,value", [
    ("port", True), ("port", 65536), ("identity_file", "relative"),
    ("user", "-oProxyCommand"), ("packages", {"id;echo": {}}),
    ("packages", {"id": {"method": "zfs"}}), ("protocol", "unknown"),
])
def test_invalid_subscription(tmp_path: Path, field: str, value: object) -> None:
    host = {"user": "mirror", "identity_file": "/key", "packages": {"id": {}}, field: value}
    (tmp_path / "downstreams.json").write_text(json.dumps({"peer": host}))
    with pytest.raises(ValueError):
        load_routes(tmp_path / "config.json", {"id"})
