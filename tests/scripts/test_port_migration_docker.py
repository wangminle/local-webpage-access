"""BUG-1585：真实 Compose 回环映射的迁移及补偿，使用本地已有镜像。"""

import os
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

from local_webpage_access import port_migration as pm
from local_webpage_access.models import DesiredState, InstanceManifest, Status
from local_webpage_access.visibility_store import set_instance_policy
from tests.scripts.test_port_migration_p06 import _seed_workspace


@pytest.mark.skipif(
    not os.environ.get("LWA_MIGRATION_TEST_IMAGE"),
    reason="设置 LWA_MIGRATION_TEST_IMAGE 为含 python3 的本地镜像以验证真实容器迁移",
)
@pytest.mark.parametrize("inject_failure", [False, True])
def test_live_docker_migration_and_rollback(tmp_path: Path, inject_failure: bool) -> None:
    ws, reg, ids = _seed_workspace(tmp_path, with_container=True)
    name = f"lwa-migration-{uuid.uuid4().hex[:12]}"
    path = ws.app_manifest_path("demo")
    image = os.environ["LWA_MIGRATION_TEST_IMAGE"]
    try:
        manifest = InstanceManifest.load(path)
        manifest.desiredState = DesiredState.RUNNING
        manifest.status = Status.RUNNING
        manifest.container.projectName = name
        manifest.container.image = image
        manifest.save(path)
        reg.upsert_from_manifest(manifest)
        for iid in ids:
            set_instance_policy(reg, iid, {"private": []})
        with reg.txn() as tx:
            tx.execute("DELETE FROM workspace_meta WHERE key='visibility_private_gateway_ports'")
            tx.execute("DELETE FROM ports WHERE port IN (19998,19999)")
    finally:
        reg.close()
    (ws.static_gateway / "visibility-routes.json").unlink()
    config = ws.config_path.read_text(encoding="utf-8")
    ws.config_path.write_text(
        config.replace("17801", "17800").replace("0.0.0.0", "127.0.0.1").replace("9443", "17943"),
        encoding="utf-8",
    )
    compose_file = path.parent / "docker" / "compose.yaml"
    compose_file.write_text(yaml.safe_dump({"services": {"app": {
        "image": image, "pull_policy": "never",
        "entrypoint": ["sh", "-c", "cd /tmp && exec python3 -m http.server 3000"],
        "ports": ["127.0.0.1:19000:3000"],
    }}}), encoding="utf-8")

    def compose(*args: str) -> str:
        return subprocess.check_output(
            ["docker", "compose", "-f", str(compose_file), "-p", name, *args],
            text=True, timeout=60,
        ).strip()

    def assert_running(port: int) -> None:
        assert compose("port", "app", "3000") == f"127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as response:
                    assert response.status == 200
                    return
            except OSError:
                time.sleep(0.2)
        pytest.fail(f"容器后端 {port} 未就绪")

    try:
        compose("up", "--no-build", "-d")
        assert_running(19000)
        listeners = [{"host": "127.0.0.1", "port": 19000, "process": "docker"}]
        preview = pm.preview_port_migration(ws, listeners=listeners)
        target = next(
            item["targetPort"] for item in preview["items"]
            if item["kind"] == "backend" and item.get("instance_id") == "demo"
        )
        calls = []

        def apply_routes(workspace, config):
            port = InstanceManifest.load(path).container.hostPort
            assert_running(port)
            calls.append(port)
            return {"ok": True, "verified": True}

        def fault(stage: str):
            if inject_failure and stage == "commit":
                return RuntimeError("模拟提交故障")
            return None

        options = dict(operation_id=name, route_applier=apply_routes)
        try:
            result = pm.apply_port_migration(
                ws, confirmed=True, preview_digest=preview["digest"],
                listeners=listeners, fault_injector=fault, **options,
            )
        except pm.PortMigrationError as exc:
            assert inject_failure and "模拟提交故障" in str(exc)
            assert exc.result["status"] == "rolled_back"
        else:
            assert not inject_failure and result["status"] == "completed"
            assert_running(target)
            assert pm.rollback_port_migration(ws, **options)["status"] == "rolled_back"
        assert calls == [target, 19000]
        assert_running(19000)
        assert pm._migration_listener_state("127.0.0.1", target) == "closed"
    finally:
        compose("down", "--timeout", "2")
