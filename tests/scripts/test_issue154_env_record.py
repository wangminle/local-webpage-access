"""issue #154：v2 基线旧实例缺 last-good 业务环境的官方迁移路径 ``lwa env record``。

V0.9.15+ 的 BUG-998 保护要求替换容器前有 ``.env-good`` 记录；V0.9.14 及更早部署的
实例没有，且 v2 指纹无法证明 ``.env.local`` 与成功部署一致，形成「不替换容器就没有
last-good、没有 last-good 就不能替换容器」的死循环。官方迁移路径：读取运行容器的
``Config.Env``，与 ``docker/.env.local`` 逐键比对，全等才补记 last-good；不等时默认拒绝并
只列键名（不泄漏取值），显式 ``--force`` 才可确认记录。
"""

from __future__ import annotations

import shutil
import stat

import pytest
from typer.testing import CliRunner

from local_webpage_access import lifecycle, rebuild_txn
from local_webpage_access.errors import HostingError, LifecycleError
from local_webpage_access.models import DesiredState, Status
from tests.scripts.test_s2_04_convergence import _baseline

IID = "api"
GOOD = "API_KEY=secret-1\nMODE=\"prod\"\n# comment\nexport REGION=eu\n"


def _env_local(workspace):
    return workspace.app_env_local_path(IID)


def _good_dir(workspace):
    return workspace.app_docker(IID) / rebuild_txn.LAST_GOOD_DIRNAME


def _seed_v2_legacy(workspace, registry, config, env_text: str | None = GOOD):
    """V0.9.14 形态：v2 指纹、无 .env-good、.env.local 存在。"""
    manifest = _baseline(workspace, registry, config)
    if env_text is not None:
        _env_local(workspace).write_text(env_text, encoding="utf-8")
    manifest.status = Status.RUNNING
    manifest.desiredState = DesiredState.RUNNING
    manifest.deploymentFingerprints["runtimeConfigHashVersion"] = 2
    manifest.deploymentFingerprints["runtimeConfigHash"] = (
        lifecycle._compute_runtime_config_fingerprint(
            workspace.app_compose_path(IID), workspace.app_env_path(IID)
        )
    )
    manifest.save(workspace.app_manifest_path(IID))
    registry.upsert_from_manifest(manifest)
    shutil.rmtree(_good_dir(workspace), ignore_errors=True)
    return manifest


CONTAINER_ENV_OK = {
    "PATH": "/usr/bin",  # 镜像自带，.env.local 未涉及的键必须被忽略
    "API_KEY": "secret-1",
    "MODE": "prod",
    "REGION": "eu",
}


class _FakeRuntime:
    env: dict[str, str] | None = CONTAINER_ENV_OK

    def __init__(self, workspace=None, registry=None) -> None:
        self.workspace = workspace

    def container_env(self, instance_id):
        return None if type(self).env is None else dict(type(self).env)


@pytest.fixture()
def fake_env_runtime(monkeypatch):
    _FakeRuntime.env = dict(CONTAINER_ENV_OK)
    monkeypatch.setattr("local_webpage_access.lifecycle.DockerRuntime", _FakeRuntime, raising=False)
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRuntime)
    return _FakeRuntime


# ---------------------------------------------------------------- 解析 / 比对


def test_parse_env_file_handles_quotes_export_comments(tmp_path) -> None:
    path = tmp_path / ".env.local"
    path.write_text(
        "A=1\n"
        "B=\"two words\"\n"
        "C='lit $x'\n"
        "export D=4 # inline\n"
        "# whole comment\n"
        "\n"
        "E=${OTHER}\n"
        "F\n",
        encoding="utf-8",
    )
    values, unverifiable = rebuild_txn.parse_env_file(path)
    assert values["A"] == "1"
    assert values["B"] == "two words"
    assert values["C"] == "lit $x"  # 单引号字面量，不插值
    assert values["D"] == "4"
    assert "E" not in values and "F" not in values
    assert set(unverifiable) == {"E", "F"}  # 插值 / 继承宿主：无法与容器逐键证明


def test_parse_env_file_handles_quoted_inline_comments_empty_and_escaped_backslash(
    tmp_path,
) -> None:
    path = tmp_path / ".env.local"
    path.write_text(
        "\ufeff"
        'Q_DBL="hello world" # trailing comment\n'
        "Q_SGL='lit # not comment' # trailing comment\n"
        "EMPTY_CMT= # empty before comment\n"
        "HASH_VAL=#literal\n"
        'ESC_BS="a\\\\nb"\n',
        encoding="utf-8",
    )
    values, unverifiable = rebuild_txn.parse_env_file(path)
    assert unverifiable == []
    assert values["Q_DBL"] == "hello world"
    assert values["Q_SGL"] == "lit # not comment"
    assert values["EMPTY_CMT"] == ""
    assert values["HASH_VAL"] == "#literal"
    assert values["ESC_BS"] == "a\\nb"


def test_compare_reports_changed_and_missing_without_values() -> None:
    diff = rebuild_txn.compare_env_to_container(
        {"A": "1", "B": "2", "C": "3"}, [], {"A": "1", "B": "x"}
    )
    assert diff.changed == ["B"]
    assert diff.missing == ["C"]
    assert not diff.matches


# ---------------------------------------------------------------- 记录


def test_record_when_container_env_matches_unblocks_replacement(
    workspace, registry, config, fake_env_runtime
) -> None:
    manifest = _seed_v2_legacy(workspace, registry, config)
    # 记录前：官方保护仍阻断替换（死循环的起点）
    with pytest.raises(HostingError, match="lwa env record"):
        rebuild_txn.ensure_env_rollback_ready(workspace, manifest)

    result = lifecycle.record_instance_env(workspace, registry, IID)

    assert result.recorded and result.matches and not result.already_recorded
    copy = _good_dir(workspace) / ".env.local"
    assert copy.read_bytes() == _env_local(workspace).read_bytes()
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert (_good_dir(workspace) / "recorded").is_file()
    # 记录后保护放行
    rebuild_txn.ensure_env_rollback_ready(workspace, manifest)
    events = [e["message"] for e in registry.list_events(IID)]
    assert any("last-good" in m and "env record" in m for m in events)
    assert not any("secret-1" in m for m in events)  # 审计不泄漏取值


def test_record_refuses_when_container_env_differs(
    workspace, registry, config, fake_env_runtime
) -> None:
    _seed_v2_legacy(workspace, registry, config)
    fake_env_runtime.env = {**CONTAINER_ENV_OK, "API_KEY": "stale-secret"}
    del fake_env_runtime.env["REGION"]

    with pytest.raises(LifecycleError) as excinfo:
        lifecycle.record_instance_env(workspace, registry, IID)

    message = str(excinfo.value)
    assert "API_KEY" in message and "REGION" in message
    assert "stale-secret" not in message and "secret-1" not in message  # 只列键名
    assert "--force" in message
    assert not (_good_dir(workspace) / "recorded").exists()


def test_force_records_despite_diff_and_audits_it(
    workspace, registry, config, fake_env_runtime
) -> None:
    _seed_v2_legacy(workspace, registry, config)
    fake_env_runtime.env = {**CONTAINER_ENV_OK, "API_KEY": "stale-secret"}

    result = lifecycle.record_instance_env(workspace, registry, IID, force=True)

    assert result.recorded and not result.matches and result.changed == ["API_KEY"]
    assert (_good_dir(workspace) / "recorded").is_file()
    events = [e["message"] for e in registry.list_events(IID)]
    assert any("--force" in m and "API_KEY" in m for m in events)


def test_record_is_noop_when_already_recorded(
    workspace, registry, config, fake_env_runtime
) -> None:
    _seed_v2_legacy(workspace, registry, config)
    lifecycle.record_instance_env(workspace, registry, IID)
    before = (_good_dir(workspace) / ".env.local").read_bytes()
    _env_local(workspace).write_text("API_KEY=changed\n", encoding="utf-8")

    result = lifecycle.record_instance_env(workspace, registry, IID)

    assert result.already_recorded and not result.recorded
    assert (_good_dir(workspace) / ".env.local").read_bytes() == before  # 不覆盖旧记录


def test_unverifiable_keys_require_force(workspace, registry, config, fake_env_runtime) -> None:
    _seed_v2_legacy(workspace, registry, config, env_text="API_KEY=${FROM_SHELL}\n")
    fake_env_runtime.env = {"API_KEY": "anything"}
    with pytest.raises(LifecycleError, match=r"(?s)API_KEY.*--force"):
        lifecycle.record_instance_env(workspace, registry, IID)
    assert lifecycle.record_instance_env(workspace, registry, IID, force=True).recorded


def test_record_without_container_fails_closed(
    workspace, registry, config, fake_env_runtime
) -> None:
    _seed_v2_legacy(workspace, registry, config)
    fake_env_runtime.env = None  # 无运行/已创建容器
    with pytest.raises(LifecycleError, match="容器"):
        lifecycle.record_instance_env(workspace, registry, IID)
    assert not (_good_dir(workspace) / "recorded").exists()


def test_record_missing_env_file_while_compose_references_it_is_refused(
    workspace, registry, config, fake_env_runtime
) -> None:
    """compose 引用 .env.local 但现场缺文件：容器可能带有值，不能记录为「无文件」。"""
    _seed_v2_legacy(workspace, registry, config, env_text=None)
    compose = workspace.app_compose_path(IID)
    compose.write_text(
        compose.read_text(encoding="utf-8") + "\n# env_file: .env.local\n", encoding="utf-8"
    )
    with pytest.raises(LifecycleError, match=r"(?s)文件缺失.*--force"):
        lifecycle.record_instance_env(workspace, registry, IID)
    assert not (_good_dir(workspace) / "recorded").exists()


def test_record_without_env_file_and_no_reference_records_absence(
    workspace, registry, config, fake_env_runtime
) -> None:
    _seed_v2_legacy(workspace, registry, config, env_text=None)
    compose = workspace.app_compose_path(IID)
    compose.write_text(
        compose.read_text(encoding="utf-8").replace(".env.local", ".env.none"), encoding="utf-8"
    )
    result = lifecycle.record_instance_env(workspace, registry, IID)
    assert result.recorded and result.env_file_absent
    assert not (_good_dir(workspace) / ".env.local").exists()
    assert (_good_dir(workspace) / "recorded").is_file()


# ---------------------------------------------------------------- CLI


def test_cli_env_record_success_and_mismatch(
    workspace, registry, config, fake_env_runtime, monkeypatch
) -> None:
    from local_webpage_access.cli import app

    _seed_v2_legacy(workspace, registry, config)

    class _Keep:
        def __init__(self, reg):
            self._reg = reg

        def __getattr__(self, name):
            return getattr(self._reg, name)

        def close(self):
            return None

    monkeypatch.setattr(
        "local_webpage_access.cli.env.open_workspace_registry",
        lambda: (workspace, config, _Keep(registry)),
    )
    runner = CliRunner()

    fake_env_runtime.env = {**CONTAINER_ENV_OK, "MODE": "dev"}
    bad = runner.invoke(app, ["env", "record", IID])
    assert bad.exit_code == 1
    assert "MODE" in bad.output and "dev" not in bad.output.lower().replace("mode", "")
    assert not (_good_dir(workspace) / "recorded").exists()

    fake_env_runtime.env = dict(CONTAINER_ENV_OK)
    ok = runner.invoke(app, ["env", "record", IID])
    assert ok.exit_code == 0, ok.output
    assert (_good_dir(workspace) / "recorded").is_file()
