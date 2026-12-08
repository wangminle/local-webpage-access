"""eval16（2026-12-08）Mac 腿验收暴露的产品缺陷回归。

对应现场证据 ``design/5-checkpoints/2026-12-08-eval16/``：

* BUG-1054：首轮 ``lwa update`` 把 JSON 写法（顶层 flow 映射）的 ``local-web.yml``
  写成两个文档，manager 随即 ``ParserError``，之后所有 ``lwa`` 命令失效；
  BUG-1055：同一份配置上保存构建代理写不进去；
* BUG-1056：daemon / gateway 实际「skipped」却仍被 waitReady 等满 30s 并误报 warning；
* BUG-1057：apt 源全部失败时诊断漏判，失败摘要被 BuildKit 长命令回显淹没；
* BUG-1058：对已保数据移除的实例再次 ``lwa remove`` 刷出 FOREIGN KEY 异常堆栈。

``git fetch`` 失败文案与 apt 的 ``DEBIAN_FRONTEND`` 分别见 test_update_source.py
与 test_dockerfile_templates.py。全部 mock subprocess / manager / daemon / gateway，
不触达真实服务与自启动单元。
"""

from __future__ import annotations

import contextlib

import pytest
import yaml

from local_webpage_access.build_proxy import BuildProxy, write_build_proxy
from local_webpage_access.config import Config, PortPool, load_config
from local_webpage_access.errors import ConfigError
from local_webpage_access.models import (
    ContainerConfig,
    DesiredState,
    EntryConfig,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.updater import UpdateOptions, migrate_config_defaults, run_update

# ---- 配置迁移：顶层 flow 映射 --------------------------------------------------

#: 现场迁移前的原文（2026-12-08-eval16/workspace/local-web.yml.bak），JSON 写法。
EVAL16_ORIGINAL_CONFIG = (
    "{\n"
    '  "managerHost": "127.0.0.1",\n'
    '  "managerPort": 56830,\n'
    '  "instanceBindHost": "127.0.0.1",\n'
    '  "portPool": {\n'
    '    "start": 47100,\n'
    '    "end": 47119\n'
    "  },\n"
    '  "staticGateway": "builtin",\n'
    '  "staticGatewayPort": null\n'
    "}\n"
)


def _write(ws: Workspace, text: str) -> None:
    ws.config_path.parent.mkdir(parents=True, exist_ok=True)
    ws.config_path.write_text(text, encoding="utf-8")


def _read(ws: Workspace) -> str:
    return ws.config_path.read_text(encoding="utf-8")


def test_migrate_keeps_json_style_top_level_as_single_document(workspace: Workspace) -> None:
    """顶层是 JSON 写法时，缺失键并入 ``}`` 之内，文件仍是一个文档。"""
    _write(workspace, EVAL16_ORIGINAL_CONFIG)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert "managerEnabled" in missing and len(missing) > 10
    updated = _read(workspace)
    # 旧实现追加在 ``}`` 之后：YAML 把它读成两个文档，safe_load 直接抛错。
    data = yaml.safe_load(updated)
    assert isinstance(data, dict)
    assert set(missing) <= set(data)
    assert data["managerPort"] == 56830
    assert data["portPool"] == {"start": 47100, "end": 47119}
    assert load_config(workspace).managerPort == 56830
    # 仍是 JSON 写法，原键原样保留
    assert updated.startswith("{\n")
    assert '"managerHost": "127.0.0.1",\n' in updated
    assert updated.rstrip().endswith("}")
    assert updated.count("\n}") == 1
    # 备份是原文；重跑幂等
    backup = workspace.config_path.with_suffix(".yml.bak").read_text(encoding="utf-8")
    assert backup == EVAL16_ORIGINAL_CONFIG
    assert migrate_config_defaults(workspace, Config()) == ([], False)


@pytest.mark.parametrize(
    ("original", "kept_line"),
    [
        (
            "{managerPort: 17800, portPool: {start: 19000, end: 19100}}\n# keep-comment\n",
            "# keep-comment",
        ),
        ("{managerPort: 17800, portPool: {start: 19000, end: 19100},}\n", "managerPort: 17800,"),
        ("{\n  managerPort: 17800  # 端口说明\n}\n", "# 端口说明"),
        ("{}\n", "{"),
        ("# 顶部注释\n---\n{managerPort: 17800, portPool: {start: 19000, end: 19100}}\n", "# 顶部注释"),
    ],
    ids=["single-line", "trailing-comma", "comment-before-close", "empty", "document-start"],
)
def test_migrate_flow_top_level_variants(workspace: Workspace, original: str, kept_line: str) -> None:
    """单行 flow、尾逗号、闭合前注释、空映射、``---`` 头：并入后都必须可加载。"""
    _write(workspace, original)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    updated = _read(workspace)
    assert kept_line in updated
    data = yaml.safe_load(updated)
    if "managerPort" in original:
        assert data["managerPort"] == 17800
    assert "managerEnabled" in data
    assert load_config(workspace).managerEnabled is True


def test_plan_keeps_crlf_when_given_crlf_text() -> None:
    """改写计划直接拿到 CRLF 文本时沿用 CRLF（文件路径经 read_text 已归一为 LF）。"""
    import local_webpage_access.updater as upd

    original = "{\r\n  managerPort: 17800,\r\n  portPool: {start: 19000, end: 19100}\r\n}\r\n"

    plan = upd._plan_config_migration(original, Config().model_dump())

    assert "\n" not in plan.updated.replace("\r\n", "")
    assert plan.updated.endswith("\r\n}\r\n")
    data = yaml.safe_load(plan.updated)
    assert data["managerPort"] == 17800 and "managerEnabled" in data


def test_migrate_flow_nested_missing_children_in_flow_top_level(workspace: Workspace) -> None:
    """顶层 flow 里的嵌套映射缺子键：并入该映射自己的 ``}`` 之内。"""
    _write(workspace, '{\n  "managerPort": 17800,\n  "portPool": {"start": 19000}\n}\n')

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    data = yaml.safe_load(_read(workspace))
    assert data["portPool"] == {"start": 19000, "end": Config().portPool.end}
    assert '"portPool": {"start": 19000, "end": %d}' % Config().portPool.end in _read(workspace)


def test_migrate_keeps_flow_style_of_nested_mapping_in_block_document(workspace: Workspace) -> None:
    """块状文档里的 ``portPool: {start: …}  # 备注`` 保持 flow 写法，备注不丢。"""
    _write(
        workspace,
        "# keep-me\nmanagerPort: 17800\nportPool: {start: 19000}  # 端口池备注\n",
    )

    migrate_config_defaults(workspace, Config())

    updated = _read(workspace)
    assert "# keep-me" in updated
    assert "portPool: {start: 19000, end: %d}  # 端口池备注" % Config().portPool.end in updated
    assert yaml.safe_load(updated)["portPool"] == {
        "start": 19000,
        "end": Config().portPool.end,
    }


def test_migrate_multiline_nested_flow_in_block_document(workspace: Workspace) -> None:
    """跨行的嵌套 flow 映射缺子键：并入自身 ``}`` 之前，不留悬空的半行。"""
    _write(workspace, "managerPort: 17800\nportPool: {\n  start: 19000\n}\nmanagerHost: 127.0.0.1\n")

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    updated = _read(workspace)
    data = yaml.safe_load(updated)
    assert data["portPool"]["end"] == Config().portPool.end
    assert data["managerHost"] == "127.0.0.1"
    assert updated.index("portPool: {") < updated.index("managerHost: 127.0.0.1")


def test_migrate_block_nested_children_still_inserted_into_section(workspace: Workspace) -> None:
    """块状嵌套（既有行为不变）：缺失子键插进该段，后面的注释与键不动。"""
    _write(
        workspace,
        "# head\nmanagerPort: 17800\nportPool:\n  start: 19000\n# next note\nmanagerHost: 127.0.0.1\n",
    )

    migrate_config_defaults(workspace, Config())

    updated = _read(workspace)
    data = yaml.safe_load(updated)
    assert data["portPool"] == {"start": 19000, "end": Config().portPool.end}
    assert data["managerHost"] == "127.0.0.1"
    assert "# next note" in updated and "# head" in updated
    assert updated.index("  end: %d" % Config().portPool.end) < updated.index("# next note")


def test_migrate_persists_legacy_nginx_in_flow_document(workspace: Workspace) -> None:
    """flow 写法的 ``"staticGateway": "nginx"`` 同样持久迁移为 builtin。"""
    _write(
        workspace,
        '{\n  "managerPort": 17800,\n  "staticGateway": "nginx",  # 历史值\n'
        '  "portPool": {"start": 19000, "end": 19100}\n}\n',
    )

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert any("nginx→builtin" in item for item in missing)
    updated = _read(workspace)
    assert '"staticGateway": builtin,  # 历史值' in updated
    assert yaml.safe_load(updated)["staticGateway"] == "builtin"


def test_migrate_refuses_result_that_is_not_a_single_document(workspace: Workspace) -> None:
    """改写结果解析失败时不写盘、不备份，并如实报告原因。"""
    original = "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n...\n"
    _write(workspace, original)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert "managerEnabled" in missing
    assert missing[-1].startswith("未写回：") and "无法解析" in missing[-1]
    assert _read(workspace) == original
    assert not workspace.config_path.with_suffix(".yml.bak").exists()


def test_migrate_refuses_result_that_differs_from_expectation(workspace: Workspace) -> None:
    """重复的 ``portPool`` 段让补齐落到被覆盖的那段：结果与预期不符，拒绝写盘。"""
    original = (
        "managerPort: 17800\n"
        "portPool:\n"
        "  end: 19100\n"
        "portPool:\n"
        "  start: 19000\n"
    )
    _write(workspace, original)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert missing[-1].startswith("未写回：") and "不一致" in missing[-1]
    assert _read(workspace) == original


def test_migrate_writes_inside_save_lock_with_atomic_replace(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读-改-写全程持有配置保存锁，落盘走原子替换。"""
    import local_webpage_access.updater as upd

    _write(workspace, "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n")
    events: list[str] = []
    real_atomic = upd.atomic_write_text

    @contextlib.contextmanager
    def _lock(path):
        events.append("lock-enter")
        yield
        events.append("lock-exit")

    def _atomic(path, text):
        assert events == ["lock-enter"], "写盘必须发生在锁内"
        events.append("atomic-write")
        real_atomic(path, text)

    monkeypatch.setattr(upd, "config_save_lock", _lock)
    monkeypatch.setattr(upd, "atomic_write_text", _atomic)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert events == ["lock-enter", "atomic-write", "lock-exit"]


def test_migrate_rereads_file_after_taking_lock(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁内重读：拿锁之前文件被别的写入方更新过，以锁内读到的内容为准。"""
    import local_webpage_access.updater as upd

    _write(workspace, "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n")
    real_lock = upd.config_save_lock

    @contextlib.contextmanager
    def _lock(path):
        # 排队等锁期间，管理页把端口改成了 17801
        _write(workspace, "managerPort: 17801\nportPool:\n  start: 19000\n  end: 19100\n")
        with real_lock(path):
            yield

    monkeypatch.setattr(upd, "config_save_lock", _lock)

    _missing, written = migrate_config_defaults(workspace, Config())

    assert written is True
    assert load_config(workspace).managerPort == 17801


def test_migrate_lock_unavailable_skips_without_touching_file(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.updater as upd

    original = "managerPort: 17800\nportPool:\n  start: 19000\n  end: 19100\n"
    _write(workspace, original)

    @contextlib.contextmanager
    def _busy(path):
        raise ConfigError("另一个配置保存操作进行中，请稍后重试")
        yield  # pragma: no cover

    monkeypatch.setattr(upd, "config_save_lock", _busy)

    missing, written = migrate_config_defaults(workspace, Config())

    assert written is False
    assert "managerEnabled" in missing
    assert missing[-1] == "未写回：另一个配置保存操作进行中，请稍后重试"
    assert _read(workspace) == original


def test_migrate_noop_leaves_no_lock_file_or_backup(workspace: Workspace) -> None:
    """配置已完整：不建保存锁、不备份、不写盘。"""
    full = Config(portPool=PortPool(start=19000, end=19100)).model_dump()
    original = yaml.safe_dump(full, allow_unicode=True, sort_keys=False)
    _write(workspace, original)

    assert migrate_config_defaults(workspace, Config()) == ([], False)
    assert _read(workspace) == original
    assert not workspace.config_path.with_suffix(".yml.bak").exists()
    assert not list(workspace.config_path.parent.glob(".*.save-lock"))


def test_update_report_does_not_claim_migration_when_nothing_written(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未写回时 migrateConfig 步骤如实说明原因，不再显示「补齐 N 个缺失字段」。"""
    import local_webpage_access.updater as upd

    monkeypatch.setattr(
        upd,
        "run_migrate_config_defaults",
        lambda ws: (["managerEnabled", "未写回：备份失败（disk full）"], False),
    )

    report = run_update(
        workspace, Config(managerEnabled=False), registry, options=_opts()
    )

    step = report.step("migrateConfig")
    assert step is not None and step.status == "skipped"
    assert "未写回：备份失败（disk full）" in step.message
    assert "原文件保持不变" in step.message and "managerEnabled" in step.message
    assert not step.message.startswith("补齐")


# ---- 构建代理：顶层 flow 映射上保存 ---------------------------------------------


def test_write_build_proxy_inserts_into_flow_top_level(workspace: Workspace) -> None:
    """顶层 flow 映射缺 buildProxy：并入 ``}`` 之内，其余键与注释保留。"""
    path = workspace.config_path
    path.write_text(
        "{\n"
        '  "managerPort": 17800,  # 管理页端口\n'
        '  "portPool": {"start": 19000, "end": 19100}\n'
        "}\n",
        encoding="utf-8",
    )

    write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["buildProxy"] == {"enabled": True, "url": "http://127.0.0.1:10812"}
    assert data["managerPort"] == 17800
    assert "# 管理页端口" in text
    assert text.rstrip().endswith("}")
    assert load_config(workspace).buildProxy.url == "http://127.0.0.1:10812"


def test_write_build_proxy_inserts_into_single_line_flow_top_level(workspace: Workspace) -> None:
    path = workspace.config_path
    path.write_text("{managerPort: 17800}\n", encoding="utf-8")

    write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))

    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text) == {
        "managerPort": 17800,
        "buildProxy": {"enabled": True, "url": "http://127.0.0.1:10812"},
    }
    assert text.count("\n") == 1  # 单行映射保持单行


def test_write_build_proxy_replaces_existing_entry_in_flow_top_level(workspace: Workspace) -> None:
    path = workspace.config_path
    path.write_text(
        '{managerPort: 17800, buildProxy: {enabled: false, url: ""}, profile: "default"}\n',
        encoding="utf-8",
    )

    write_build_proxy(path, BuildProxy(enabled=True, url="http://10.1.2.3:8080"))

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["buildProxy"] == {"enabled": True, "url": "http://10.1.2.3:8080"}
    assert data["profile"] == "default" and data["managerPort"] == 17800


def test_write_build_proxy_rejects_duplicate_entry_in_flow_top_level(workspace: Workspace) -> None:
    """flow 映射里残留重复 buildProxy：拒绝写入，磁盘保持原样。"""
    path = workspace.config_path
    original = (
        '{buildProxy: {enabled: false, url: ""}, '
        'buildProxy: {enabled: false, url: "http://stale:1"}}\n'
    )
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ConfigError, match="重复的 buildProxy 段"):
        write_build_proxy(path, BuildProxy(enabled=True, url="http://127.0.0.1:10812"))
    assert path.read_text(encoding="utf-8") == original


# ---- lwa update：waitReady 只等实际重启的服务 -----------------------------------


def _opts(**kw) -> UpdateOptions:
    """默认关闭 doctor/同步/重启/复核，单测按需开启，避免触发真实 subprocess。"""
    base = dict(
        dry_run=False,
        skip_pip=True,
        sync_skills=False,
        sync_templates=False,
        restart_manager=False,
        restart_daemon=False,
        restart_gateway=False,
        restart_instances=False,
        run_doctor=False,
        review_access=False,
        repo=None,
    )
    base.update(kw)
    return UpdateOptions(**base)


def _forbid_autostart(monkeypatch: pytest.MonkeyPatch) -> None:
    """自启动在管路径不应被走到：重启协调一律回「未托管」，拉起直接失败。"""
    import local_webpage_access.cli._common as common

    monkeypatch.setattr(
        common, "coordinated_autostart_restart", lambda ws, name: (None, True, False)
    )

    def _no_start(ws, name, *a, **k):
        pytest.fail(f"不应触达自启动拉起：{name}")

    monkeypatch.setattr(common, "coordinated_autostart_start", _no_start)


def test_update_wait_ready_skips_services_that_were_not_restarted(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """daemon / gateway / manager 都是 skipped：不得再等 30s 并误报「仍未就绪」。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.manager_service as msvc
    import local_webpage_access.updater as upd

    config = Config(managerEnabled=False)
    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: False)
    monkeypatch.setattr(msvc, "is_running", lambda ws, cfg: False)
    monkeypatch.setattr(
        upd,
        "_service_ready",
        lambda name, ws, cfg: pytest.fail(f"未重启的服务不应等待就绪：{name}"),
    )

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=True, restart_gateway=True),
    )

    assert report.step("restartManager").status == "skipped"
    assert report.step("restartDaemon").status == "skipped"
    assert report.step("restartGateway").status == "skipped"
    assert report.step("waitReady") is None
    assert not report.has_warnings


def test_update_wait_ready_waits_only_for_restarted_services(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """daemon 实际重启、gateway 无需重启、manager 跳过：只等 daemon。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.manager_service as msvc
    import local_webpage_access.updater as upd

    config = Config(managerEnabled=False)
    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: True)
    monkeypatch.setattr(dmod, "start_daemon", lambda ws, cfg, **kw: 5252)
    monkeypatch.setattr(msvc, "is_running", lambda ws, cfg: False)
    waited: list[list[str]] = []

    def _fake_wait(ws, cfg, names):
        waited.append(list(names))
        return True, 0.3, []

    monkeypatch.setattr(upd, "_wait_services_ready", _fake_wait)

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=True, restart_gateway=True),
    )

    assert report.step("restartDaemon").status == "ok"
    assert report.step("restartGateway").status == "skipped"
    assert waited == [["daemon"]]
    assert report.step("waitReady").status == "ok"


def test_update_wait_ready_ignores_service_whose_restart_failed(
    workspace: Workspace, registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重启失败的服务不纳入就绪等待：失败已由 restart 步骤报告，不再追加超时 warning。"""
    import local_webpage_access.daemon as dmod
    import local_webpage_access.updater as upd

    _forbid_autostart(monkeypatch)
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: False)
    monkeypatch.setattr(
        upd, "_wait_services_ready", lambda ws, cfg, names: pytest.fail("不应等待就绪")
    )

    report = run_update(
        workspace,
        Config(managerEnabled=False),
        registry,
        options=_opts(restart_daemon=True),
    )

    assert report.step("restartDaemon").status == "failed"
    assert report.step("waitReady") is None


# ---- 构建失败诊断：apt 全源失败与 pip 找不到版本 -------------------------------

#: 与 dockerfile_templates._APT_FAIL_HINT 同文（模板在 apt 切源链失败后必定打印）。
_APT_HINT = (
    "lwa: apt 安装失败。可能是镜像源不可达或过慢——可在 local-web.yml 的 "
    "buildMirrors 中调整 aptMirror / aptFallbacks / aptRetries / aptTimeout / aptBudget，"
    "或把系统包装入 systemDeps 后重试"
)
_PIP_HINT = (
    "lwa: 依赖安装失败。若日志是超时、连接失败或找不到版本，可在 local-web.yml 的 "
    "buildMirrors 中调整 pip / pipFallbacks / pipRetries / pipTimeout，"
    "或 enabled: false 走官方 PyPI；若是编译错误（缺少 gcc 或系统库），换源不会解决"
)
_APT_COMMAND_ECHO = (
    'process "/bin/sh -c set -eux;   rm -f /etc/apt/apt.conf.d/docker-clean;   '
    "echo 'Binary::apt::APT::Keep-Downloaded-Packages \\\"true\\\";' "
    "> /etc/apt/apt.conf.d/keep-cache; ( ( timeout -k 10 35 sh -c apt-get update && "
    "apt-get install -y --no-install-recommends --fix-missing hello ) ) "
    f"|| ( echo '{_APT_HINT}' && exit 1 )\""
)


def _apt_failure_body(source: str, *, fetch_lines: bool) -> str:
    """仿现场 build.log 的 apt 步骤失败输出（set -eux 跟踪行夹在真实报错之间）。"""
    step = [f"#8 [stage-0 3/8] RUN --mount=type=cache,target=/var/cache/apt {source}"]
    step += [
        "#8 0.035 + rm -f /etc/apt/apt.conf.d/docker-clean",
        "#8 0.036 + echo Binary::apt::APT::Keep-Downloaded-Packages \"true\";",
        "#8 0.036 + [ ! -f /tmp/lwa-official-debian.sources ]",
        "#8 0.040 + true",
        f"#8 0.040 + sed -i s/deb.debian.org/{source}/g /etc/apt/sources.list.d/debian.sources",
        "#8 0.041 + timeout -k 10 35 sh -c apt-get update",
    ]
    if fetch_lines:
        step += [
            f"#8 0.052 Err:1 http://{source}/debian trixie InRelease",
            f"#8 0.052 Could not connect to {source}:80 ({source}). - connect (111: Connection refused)",
            f"#8 0.052 Err:2 http://{source}/debian trixie-updates InRelease",
            f"#8 0.052 Unable to connect to {source}:http:",
            "#8 0.052 Reading package lists...",
            f"#8 0.060 W: Failed to fetch http://{source}/debian/dists/trixie/InRelease "
            f"Could not connect to {source}:80 ({source}). - connect (111: Connection refused)",
            "#8 0.060 W: Some index files failed to download. They have been ignored, "
            "or old ones used instead.",
        ]
    step += [
        "#8 0.065 Reading package lists...",
        "#8 0.066 Building dependency tree...",
        "#8 0.067 E: Unable to locate package hello",
        "#8 0.067 + rc=100",
        "#8 0.067 + [ 100 -eq 124 ]",
        "#8 0.067 + [ 100 -eq 137 ]",
        "#8 0.067 + exit 100",
        f"#8 0.069 + echo '{_APT_HINT}'",
        f"#8 0.069 {_APT_HINT}",
        "#8 0.069 + exit 1",
        f"#8 ERROR: {_APT_COMMAND_ECHO} did not complete successfully: exit code: 1",
        "------",
        f" > [stage-0 3/8] RUN --mount=type=cache,target=/var/cache/apt {source}",
        " 0.067 E: Unable to locate package hello",
        f" 0.069 {_APT_HINT}",
        "------",
        "Dockerfile:17",
        "--------------------",
        "",
        "  17 | >>> RUN --mount=type=cache,target=/var/cache/apt set -eux; rm -f …",
        f"  25 | >>>   ( ( timeout -k 10 35 sh -c apt-get update ) ) || ( echo '{_APT_HINT}' && exit 1 );",
        "--------------------",
        "",
        f"failed to solve: {_APT_COMMAND_ECHO} did not complete successfully: exit code: 1",
        "",
        "",
        "View build details: docker-desktop://dashboard/build/x/y/z",
    ]
    return (
        "#1 [internal] load build definition from Dockerfile\n#1 DONE 0.0s\n"
        "#5 DONE 0.0s\n#7 DONE 0.0s\n" + "\n".join(step) + "\n"
    )


def test_classify_apt_all_sources_refused_despite_trace_lines() -> None:
    """apt 源全部拒绝连接：``Err:`` 被 set -x 跟踪行挤出 8 行窗口时仍须归因为镜像源。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    hint = classify_build_failure(_apt_failure_body("127.0.0.1", fetch_lines=True))

    assert hint is not None and hint.kind == "apt" and hint.confidence == "likely"
    assert "镜像源不可达" in hint.summary


def test_classify_apt_package_missing_without_fetch_failure_is_uncertain() -> None:
    """步骤里只有「找不到包」：如实说明可能是包名写错，不断言镜像源不可达。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    hint = classify_build_failure(_apt_failure_body("mirrors.aliyun.com", fetch_lines=False))

    assert hint is not None and hint.kind == "apt" and hint.confidence == "uncertain"
    assert "包名写错" in hint.summary and "镜像源不可达" not in hint.summary


def test_classify_pip_no_matching_distribution() -> None:
    from local_webpage_access.build_diagnostics import classify_build_failure

    text = (
        "#9 DONE 1.2s\n"
        "#10 [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip "
        f"( pip install -r requirements.txt ) || ( echo '{_PIP_HINT}' && exit 1 )\n"
        "#10 0.998 Looking in indexes: http://host.docker.internal:52268/pip-all/bad/simple\n"
        "#10 1.006 ERROR: Could not find a version that satisfies the requirement "
        "Flask==3.1.2 (from versions: none)\n"
        "#10 1.007 ERROR: No matching distribution found for Flask==3.1.2\n"
        "#10 1.245 lwa: 依赖安装失败。若日志是超时、连接失败或找不到版本\n"
        '#10 ERROR: process "/bin/sh -c ( pip install -r requirements.txt ) '
        "|| ( echo 'lwa: 依赖安装失败。若日志是超时' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
        "------\n"
        "Dockerfile:19\n"
        "--------------------\n"
        f"  19 | >>> RUN ( pip install -r requirements.txt ) || ( echo '{_PIP_HINT}' && exit 1 )\n"
        "--------------------\n"
        'failed to solve: process "/bin/sh -c ( pip install ) '
        "|| ( echo 'lwa: 依赖安装失败。若日志是超时' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
    )

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "pip" and hint.confidence == "uncertain"
    assert "No matching distribution" in hint.summary and "pipFallbacks" in hint.summary


def test_classify_pip_source_unreachable_with_connection_error_is_likely() -> None:
    from local_webpage_access.build_diagnostics import classify_build_failure

    text = (
        "#10 1.1 WARNING: Retrying (Retry(total=0)) after connection broken by "
        "'NewConnectionError': Failed to establish a new connection: [Errno 111] "
        "Connection refused': /simple/flask/\n"
        "#10 1.2 ERROR: No matching distribution found for Flask==3.1.2\n"
        "#10 ERROR: process \"/bin/sh -c pip install\" did not complete successfully: exit code: 1\n"
    )

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "pip" and hint.confidence == "likely"
    assert "pip 源不可达" in hint.summary


def test_command_echo_and_dockerfile_excerpt_do_not_drive_classification() -> None:
    """CHK-460 同理：只有命令回显/摘录里出现出口提示与分类关键词、步骤输出里没有，不得归因。"""
    from local_webpage_access.build_diagnostics import classify_build_failure

    def _text(solve_tail: str) -> str:
        return (
            "#12 [stage-0 7/7] RUN cp -r dist /srv\n"
            '#12 ERROR: process "/bin/sh -c cp -r dist /srv && echo \'Failed building wheel '
            f"{_PIP_HINT} {_APT_HINT}' && echo lwa: apt 安装失败\" did not complete successfully\n"
            "------\n"
            " > [stage-0 7/7] RUN cp -r dist /srv && echo 'Failed building wheel "
            f"{_PIP_HINT}'\n"
            "Dockerfile:30\n"
            "  30 | >>> RUN cp -r dist /srv && echo 'Failed building wheel "
            f"{_PIP_HINT}'\n"
            "--------------------\n"
            'failed to solve: process "/bin/sh -c cp -r dist /srv && echo \'lwa: apt 安装失败 '
            "No matching distribution found\" did not complete successfully: exit code: 1"
            + solve_tail
        )

    assert classify_build_failure(_text("\n")) is None
    # 没有闭合引号的异常形态：整行都按命令回显处理，同样不得归因
    unclosed = _text("\n").replace('No matching distribution found" did', "No matching distribution found did")
    assert classify_build_failure(unclosed) is None
    # buildx CLI 前缀形态（定位回退到其前的 #N ERROR:）同理
    buildx = _text("\n").replace(
        "\nfailed to solve: process ", "\nERROR: failed to build: failed to solve: process "
    )
    assert buildx != _text("\n")
    assert classify_build_failure(buildx) is None


def test_failure_region_keeps_non_trace_lines_when_trace_floods_tail() -> None:
    """窗口按非跟踪行计 8 行：跟踪行再多，倒数第 8 条真实输出仍在窗口内。"""
    from local_webpage_access.build_diagnostics import _failure_region

    real = [f"#8 1.{i} real output line {i}" for i in range(8)]
    trace = [f"#8 2.{i} + step_{i}" for i in range(12)]
    blob = (
        "#8 0.1 earliest\n"
        + "\n".join(real)
        + "\n"
        + "\n".join(trace)
        + '\n#8 ERROR: process "/bin/sh -c x" did not complete successfully\n'
    )

    region = _failure_region(blob)

    assert "real output line 0" in region  # 倒数第 8 条非跟踪行
    assert "earliest" not in region
    assert "+ step_11" in region  # 窗口内的跟踪行保留作上下文


def test_error_summary_shows_real_failure_lines_not_command_echo() -> None:
    """摘要附失败步骤的实际输出，不再被 failed-to-solve 的长命令回显占满。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    summary = _error_summary_with_hint(_apt_failure_body("127.0.0.1", fetch_lines=True))

    assert "镜像源不可达：apt 拉取失败" in summary
    assert "E: Unable to locate package hello" in summary
    assert "Connection refused" in summary
    assert "exit code: 1" in summary and "完整命令见 build.log" in summary
    # 长命令回显只剩开头；重复回显、Dockerfile 摘录与跟踪行不再出现
    assert "sed -i s/deb.debian.org" not in summary
    assert "Binary::apt::APT::Keep-Downloaded-Packages" not in summary
    assert ">>> RUN" not in summary
    assert "+ rc=100" not in summary
    assert summary.count("E: Unable to locate package hello") == 1
    assert len(summary) <= 1200


def test_error_summary_keeps_raw_tail_for_plain_docker_errors() -> None:
    """非 BuildKit 构建失败（普通 compose 命令输出）仍附原始尾部。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    text = "service \"app\" refers to undefined network net1: invalid compose project\n"

    assert _error_summary_with_hint(text) == text.strip()


def _buildx_form(text: str) -> str:
    """``docker buildx build`` 的输出形态：failed-to-solve 行首多一层汇总前缀。"""
    replaced = text.replace(
        "\nfailed to solve: process ", "\nERROR: failed to build: failed to solve: process "
    )
    assert replaced != text  # 自证：样本里确有 failed-to-solve 行
    return replaced


@pytest.mark.parametrize("location", ["Dockerfile:17", "Dockerfile:17-25", "Dockerfile.alt:2"])
def test_error_summary_omits_dockerfile_excerpt_location_line(location: str) -> None:
    """Dockerfile 摘录块的定位行不是报错，不得作为残片混进摘要（BUG-1057 复验补修）。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    body = _apt_failure_body("127.0.0.1", fetch_lines=True).replace("Dockerfile:17", location)
    assert location in body  # 自证

    for text in (body, _buildx_form(body)):
        summary = _error_summary_with_hint(text)

        assert "镜像源不可达：apt 拉取失败" in summary
        assert "E: Unable to locate package hello" in summary
        assert location not in summary


def test_error_summary_truncated_command_echo_closes_with_single_quote() -> None:
    """截断后的 failed-to-solve 行：命令开头 + 截断说明 + 原有闭合引号，不多出一个引号。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    body = _apt_failure_body("127.0.0.1", fetch_lines=True)

    for text, solve_prefix in (
        (body, "failed to solve: process "),
        (_buildx_form(body), "ERROR: failed to build: failed to solve: process "),
    ):
        summary = _error_summary_with_hint(text)
        solve_lines = [ln for ln in summary.splitlines() if ln.startswith(solve_prefix)]

        assert len(solve_lines) == 1
        assert "完整命令见 build.log" in solve_lines[0]
        assert solve_lines[0].endswith('build.log）" did not complete successfully: exit code: 1')
        assert "Binary::apt::APT::Keep-Downloaded-Packages" not in summary


def test_failure_region_locates_step_before_buildx_summary_line() -> None:
    """末尾的 ``ERROR: failed to build: failed to solve: …`` 不带步骤号：
    失败步骤须按其前的 ``#N ERROR:`` 定位，否则窗口落在 Dockerfile 摘录上。"""
    from local_webpage_access.build_diagnostics import _failure_region

    region = _failure_region(_buildx_form(_apt_failure_body("127.0.0.1", fetch_lines=True)))

    assert "E: Unable to locate package hello" in region
    assert "Connection refused" in region
    assert "ERROR: failed to build: failed to solve: process " in region


def test_apt_source_refused_is_diagnosed_in_buildx_cli_output() -> None:
    """buildx CLI 形态下同样归因为镜像源不可达，摘要带步骤真实输出（BUG-1057 复验补修）。"""
    from local_webpage_access.build_diagnostics import classify_build_failure
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    text = _buildx_form(_apt_failure_body("127.0.0.1", fetch_lines=True))

    hint = classify_build_failure(text)

    assert hint is not None and hint.kind == "apt" and hint.confidence == "likely"
    assert "镜像源不可达" in hint.summary
    summary = _error_summary_with_hint(text)
    assert "镜像源不可达：apt 拉取失败" in summary
    assert "E: Unable to locate package hello" in summary
    assert "Connection refused" in summary
    assert "exit code: 1" in summary
    assert len(summary) <= 1200


def test_failure_window_stays_inside_the_failing_build_of_an_appended_log() -> None:
    """build.log 追加写：上一次构建里同号步骤的输出不得混进本次失败摘要与归因。"""
    from local_webpage_access.build_diagnostics import classify_build_failure
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    # 第一次构建：源 10.0.0.1 拒绝连接（有拉取失败特征）；
    # 第二次构建：源 127.0.0.1 可达但包不存在（只有「找不到包」）。
    appended = _apt_failure_body("10.0.0.1", fetch_lines=True) + _apt_failure_body(
        "127.0.0.1", fetch_lines=False
    )
    assert appended.count("#8 [stage-0 3/8] RUN") == 2  # 自证：同号步骤头出现两次

    hint = classify_build_failure(appended)

    assert hint is not None and hint.kind == "apt" and hint.confidence == "uncertain"
    summary = _error_summary_with_hint(appended)
    _, _, raw_tail = summary.partition("\n——\n")
    assert "包名写错" in summary and "镜像源不可达：apt 拉取失败" not in summary
    # 上一构建（10.0.0.1）的步骤输出不得出现；「下载源」一行按整段文本列出，不在本例范围
    assert "10.0.0.1" not in raw_tail
    assert "E: Unable to locate package hello" in raw_tail


def test_error_summary_keeps_repeated_error_lines_from_each_failed_source() -> None:
    """主源、备用源依次失败会打出内容相同的报错：都是证据，不得按内容去重；
    只去掉 ERROR 行之后 BuildKit 重复回显的尾行。"""
    from local_webpage_access.docker_runtime import _error_summary_with_hint

    def _attempt(index: str) -> list[str]:
        return [
            f"#10 0.9 Looking in indexes: {index}",
            "#10 1.0 ERROR: Could not find a version that satisfies the requirement "
            "Flask==3.1.2 (from versions: none)",
            "#10 1.1 ERROR: No matching distribution found for Flask==3.1.2",
        ]

    text = (
        "#10 [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip "
        "( pip install -r requirements.txt ) || ( echo 'lwa: 依赖安装失败' && exit 1 )\n"
        + "\n".join(_attempt("http://a/simple") + _attempt("http://b/simple"))
        + f"\n#10 1.2 {_PIP_HINT}\n"
        + '#10 ERROR: process "/bin/sh -c ( pip install -r requirements.txt ) || '
        "( echo 'lwa: 依赖安装失败' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
        "------\n"
        " > [stage-0 5/7] RUN --mount=type=cache,target=/root/.cache/pip ( pip install )\n"
        "------\n"
        + "\n".join(
            line.removeprefix("#10 ") for line in _attempt("http://a/simple")
        )
        + "\n------\n"
        'failed to solve: process "/bin/sh -c ( pip install -r requirements.txt ) || '
        "( echo 'lwa: 依赖安装失败' && exit 1 )\" "
        "did not complete successfully: exit code: 1\n"
    )

    summary = _error_summary_with_hint(text)
    lines = summary.splitlines()

    assert "pip 在当前源找不到可用版本" in summary
    assert summary.count("ERROR: No matching distribution found for Flask==3.1.2") == 2
    assert summary.count("Could not find a version that satisfies") == 2
    positions = [next(i for i, ln in enumerate(lines) if key in ln) for key in (
        "http://a/simple",
        "http://b/simple",
        _PIP_HINT,
        "failed to solve: process ",
    )]
    assert positions == sorted(positions)  # 主源 → 备用源 → 出口提示 → 汇总行，顺序不乱
    assert summary.count(_PIP_HINT) == 1



# ---- 重复 remove：实例行已删时的事件写入 ---------------------------------------

#: 与现场 lwa.log 报错对应的实例（保数据移除后 apps/<id>/ 仍在）。
_GHOST = "eval16-mac-1208-apt-container"


@pytest.fixture()
def lwa_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    """捕获产品日志；返回取记录的函数，并保证「没捕获到」不会被当成「没有 ERROR」。"""
    import logging

    logger = logging.getLogger("local_webpage_access")
    # setup_logging 会把该 logger 的 propagate 关掉，caplog 挂在根 logger 上收不到。
    monkeypatch.setattr(logger, "propagate", True, raising=False)
    caplog.set_level(logging.DEBUG, logger="local_webpage_access")

    def _records() -> list[logging.LogRecord]:
        return [
            r for r in caplog.records if r.name.startswith("local_webpage_access")
        ]

    return _records


def _error_messages(records) -> list[str]:
    return [r.getMessage() for r in records if r.levelno >= 40]


def _instance_row(iid: str) -> dict:
    """instances 表的最小完整行（绕过 manifest，仅用于 registry 层用例）。"""
    now = "2026-12-08T00:00:00"
    return {
        "id": iid,
        "name": iid,
        "version": "1",
        "kind": "static",
        "runtime": "shared-static",
        "serving_mode": "shared-static",
        "resource_profile": "tiny",
        "stack_json": "[]",
        "has_database": 0,
        "database_type": None,
        "database_json": None,
        "desired_state": "stopped",
        "status": "stopped",
        "app_path": None,
        "source_zip_path": None,
        "created_at": now,
        "updated_at": now,
        "last_started_at": None,
        "last_health_check_at": None,
        "last_error": None,
    }


def test_event_for_unregistered_instance_is_recorded_as_orphan(
    workspace: Workspace, registry, lwa_log
) -> None:
    """实例行已删：DockerRuntime 的实例级事件改记 orphan，不再刷 ERROR 堆栈。"""
    from local_webpage_access.docker_runtime import DockerRuntime

    DockerRuntime(workspace, registry)._event(_GHOST, "stop", "容器已停止")

    records = lwa_log()
    assert any("改记为 orphan 事件" in r.getMessage() for r in records), [  # 确实捕获到了
        r.getMessage() for r in records
    ]
    assert _error_messages(records) == []
    events = registry.list_events(None)
    assert events[0]["instance_id"] is None
    assert events[0]["event_type"] == "stop"
    assert events[0]["message"] == f"[instance={_GHOST}] 容器已停止"


def test_add_event_keeps_events_linked_while_instance_row_exists(registry) -> None:
    """实例行存在时事件仍关联到该实例——只有外键失败才降级为 orphan。"""
    registry.upsert_instance(_instance_row(_GHOST))

    event_id = registry.add_event(_GHOST, "stop", "容器已停止")
    linked = [e for e in registry.list_events(_GHOST) if e["id"] == event_id]

    assert linked and linked[0]["instance_id"] == _GHOST
    assert linked[0]["message"] == "容器已停止"


def test_add_event_still_raises_other_integrity_errors(registry) -> None:
    """只有外键失败才降级；其它完整性错误（如 NOT NULL）照常上抛。"""
    from local_webpage_access.errors import RegistryError

    with pytest.raises(RegistryError, match="NOT NULL"):
        registry.add_event(None, None, "缺少事件类型")


def test_repeated_remove_of_kept_data_instance_logs_no_error(
    workspace: Workspace, registry, config, lwa_log, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：实例已从 registry 移除、apps/<id>/ 保留，再 remove 一次不产生 ERROR 日志。"""
    from local_webpage_access import docker_runtime
    from local_webpage_access.lifecycle import remove_instance

    workspace.ensure_app_dirs(_GHOST)
    workspace.app_docker(_GHOST).mkdir(parents=True, exist_ok=True)
    workspace.app_compose_path(_GHOST).write_text("services: {}\n", encoding="utf-8")
    workspace.app_dockerfile_path(_GHOST).write_text("FROM scratch\n", encoding="utf-8")
    InstanceManifest(
        id=_GHOST,
        name=_GHOST,
        version="1",
        kind=Kind.PYTHON,
        stack=["flask"],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{_GHOST}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="cid-ghost",
            hostPort=21000,
        ),
        entry=EntryConfig(install="pip install -r requirements.txt", start="python app.py"),
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
    ).save(workspace.app_manifest_path(_GHOST))

    def _ok(args, *, cwd, log_path=None, timeout=60, env=None):
        return docker_runtime.ComposeResult(args=list(args), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(docker_runtime, "_execute", _ok)
    monkeypatch.setattr("local_webpage_access.hosting._http_ok", lambda port, **kw: False)

    remove_instance(workspace, config, registry, _GHOST)  # registry 里本来就没有这一行

    records = lwa_log()
    messages = [r.getMessage() for r in records]
    assert any("不在 registry 中" in m for m in messages), messages  # 确实捕获到了
    assert _error_messages(records) == []
    assert registry.get_instance(_GHOST) is None
    stops = [e for e in registry.list_events(None) if e["event_type"] == "stop"]
    assert stops and all(e["instance_id"] is None for e in stops)
    assert all(_GHOST in e["message"] for e in stops)  # 实例 ID 仍可追溯
    assert workspace.app_manifest_path(_GHOST).is_file()  # 非 purge：目录保留
