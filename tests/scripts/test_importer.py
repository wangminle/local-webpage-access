"""importer 模块测试（WBS-07）。"""

from __future__ import annotations

import copy
import zipfile
from pathlib import Path

import pytest

from local_webpage_access.config import Config
from local_webpage_access.errors import PathError, RecognitionError, ZipImportError
from local_webpage_access.importer import (
    Importer,
    extract_html_title,
    find_homepage_index,
    is_auto_titleized_name,
    refresh_display_name_from_homepage,
    resolve_auto_display_name,
    slugify,
    titleize,
)
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    Runtime,
    ServingMode,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from tests.scripts.test_gateway_service import fake_gateway as _fake_gateway_fixture  # noqa: F401

# ---- merged imports ----
import shutil
import stat
from typer.testing import CliRunner
from local_webpage_access import lifecycle
from local_webpage_access import rebuild_txn
from local_webpage_access.errors import HostingError
from local_webpage_access.errors import LifecycleError
from tests.scripts.test_lifecycle import _baseline as _baseline__issue154_env_record
import logging
from subprocess import CompletedProcess
from local_webpage_access import build_process
from local_webpage_access.atomic_io import atomic_write_text
from local_webpage_access.autostart import MacLaunchdBackend
from local_webpage_access.doctor import STATUS_OK
from local_webpage_access.doctor import check_port_contention
from local_webpage_access.gateway_service import GatewayState
from local_webpage_access.gateway_service import read_state
from local_webpage_access.gateway_service import start_gateway
from local_webpage_access.gateway_service import stop_gateway
from local_webpage_access.gateway_service import write_state
from local_webpage_access.import_activity import import_activity_lock
from local_webpage_access.lifecycle import _observe_static_status
from local_webpage_access.models import ResourceProfile
from local_webpage_access.static_gateway import StaticGateway
import json
import plistlib
import shlex
import threading
import time
from local_webpage_access import autostart as asm
from local_webpage_access.access import refresh_network_entries
from local_webpage_access.dockerfile_templates import _to_exec_form
from local_webpage_access.hosting import _clear_container_identity
from local_webpage_access.hosting import _compensate_build_first
from local_webpage_access.hosting import _split_shell_and_segments
from local_webpage_access.hosting import build_and_host_frontend
from local_webpage_access.hosting import sync_dir
from local_webpage_access.lifecycle import instance_lock
from local_webpage_access.models import ContainerConfig
from local_webpage_access.scanner import _flask_empty_db_condition
from local_webpage_access import manager_api
from local_webpage_access.hosting import _resolve_host_build_command
from local_webpage_access.path_alias import set_instance_path_alias
from local_webpage_access.static_gateway import _replace_entry_certificate_files
import os
from local_webpage_access.frontend_staleness import LEVEL_CLEAN
from local_webpage_access.frontend_staleness import LEVEL_SUSPECTED
from local_webpage_access.frontend_staleness import LEVEL_UNKNOWN
from local_webpage_access.frontend_staleness import check_frontend_artifacts_staleness
from tests.scripts._helpers import make_container_manifest
import http.server
import socketserver
from local_webpage_access.access import _OPENAPI_MAX_BYTES
from local_webpage_access.access import _fetch_json
from local_webpage_access.access import _load_openapi_methods


# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def workspace(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def registry(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


@pytest.fixture()
def importer(workspace: Workspace, registry: Registry) -> Importer:
    return Importer(workspace, Config(), registry)


def _make_zip(zip_path: Path, files: dict[str, str]) -> Path:
    """创建一个 zip，files 为 {成员路径: 内容}。"""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, content in files.items():
            zf.writestr(member, content)
    return zip_path


# ---- slug ------------------------------------------------------------------


def test_slugify_basic() -> None:
    assert slugify("My Cool App!") == "my-cool-app"


def test_slugify_collapses_hyphens() -> None:
    assert slugify("a---b") == "a-b"


def test_slugify_empty_fallback() -> None:
    assert slugify("!!!") == "instance"


def test_slugify_cjk_only_falls_back_to_instance() -> None:
    """纯中文无法产生 ASCII slug，slugify 仍回退 instance。"""
    assert slugify("分布式唤醒示意图") == "instance"


def test_slug_basis_prefers_path_when_name_is_cjk() -> None:
    """BUG：纯中文 --name 不应把所有导入都抢成 id=instance。"""
    from local_webpage_access.importer import slug_basis_for_id

    assert slug_basis_for_id(
        name="分布式唤醒示意图", path_stem="multidevices-arbitration-simulator"
    ) == ("multidevices-arbitration-simulator")
    assert slugify(slug_basis_for_id(name="分布式唤醒示意图", path_stem="src")) == "src"
    # 名称本身含 ASCII 时仍用名称
    assert slug_basis_for_id(name="Demo 演示", path_stem="src") == "Demo 演示"
    assert slugify(slug_basis_for_id(name="Demo 演示", path_stem="src")) == "demo"


def test_slugify_truncates() -> None:
    assert len(slugify("x" * 100)) <= 40


def test_titleize() -> None:
    assert titleize("my-cool-app") == "My Cool App"


def test_extract_html_title_basic() -> None:
    assert extract_html_title("<html><head><title>AI 评审</title></head></html>") == "AI 评审"


def test_extract_html_title_entities_and_whitespace() -> None:
    html = "<html><title>\n  Foo&amp;Bar  Demo\n</title></html>"
    assert extract_html_title(html) == "Foo&Bar Demo"


def test_extract_html_title_preserves_entity_angle_brackets() -> None:
    """CHK-152/BUG-436：须先去标签再 unescape，否则 &lt;Admin&gt; 会被当标签删掉。"""
    html = "<html><title>&lt;Admin&gt; Dashboard</title></html>"
    assert extract_html_title(html) == "<Admin> Dashboard"


def test_extract_html_title_missing_or_empty() -> None:
    assert extract_html_title("<html><body>no title</body></html>") is None
    assert extract_html_title("<html><title>  </title></html>") is None


def test_find_homepage_index_prefers_root(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<title>Root</title>", encoding="utf-8")
    nested = tmp_path / "site"
    nested.mkdir()
    (nested / "index.html").write_text("<title>Nested</title>", encoding="utf-8")
    assert find_homepage_index(tmp_path) == tmp_path / "index.html"


def test_find_homepage_index_nested_fallback(tmp_path: Path) -> None:
    nested = tmp_path / "public"
    nested.mkdir()
    (nested / "index.html").write_text("<title>Nested</title>", encoding="utf-8")
    assert find_homepage_index(tmp_path) == nested / "index.html"


def test_find_homepage_index_supports_dist_and_build(tmp_path: Path) -> None:
    """CHK-152/BUG-435：预构建包只有 dist/index.html 或 build/index.html 时须能解析标题。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<title>Dist App</title>", encoding="utf-8")
    assert find_homepage_index(tmp_path) == dist / "index.html"
    assert resolve_auto_display_name(tmp_path, slug="dist-app") == "Dist App"

    build_root = tmp_path / "build-only"
    build_root.mkdir()
    build = build_root / "build"
    build.mkdir()
    (build / "index.html").write_text("<title>Build App</title>", encoding="utf-8")
    assert find_homepage_index(build_root) == build / "index.html"
    assert resolve_auto_display_name(build_root, slug="build-app") == "Build App"


def test_resolve_auto_display_name_prefers_html_title(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(
        "<html><title>Distributed Wake Demo</title></html>", encoding="utf-8"
    )
    assert resolve_auto_display_name(tmp_path, slug="distributed-wake-demo") == (
        "Distributed Wake Demo"
    )


def test_resolve_auto_display_name_falls_back_to_titleize(tmp_path: Path) -> None:
    assert resolve_auto_display_name(tmp_path, slug="my-cool-app") == "My Cool App"


def test_import_uses_html_title_as_display_name(
    importer: Importer, registry: Registry, tmp_path: Path
) -> None:
    zip_path = _make_zip(
        tmp_path / "ai-review-prd-v0-2-7.zip",
        {"index.html": ("<html><head><title>AI Review · PRD</title></head><body>hi</body></html>")},
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.name == "AI Review · PRD"
    row = registry.get_instance(result.instance_id)
    assert row is not None
    assert row["name"] == "AI Review · PRD"


def test_import_explicit_name_overrides_html_title(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_zip(
        tmp_path / "demo.zip",
        {"index.html": "<html><title>From HTML</title></html>"},
    )
    result = importer.import_zip(zip_path, name="My Custom Site")
    assert result.manifest.name == "My Custom Site"


def test_is_auto_titleized_name() -> None:
    assert is_auto_titleized_name("Ai Review Prd V0 2 7", "ai-review-prd-v0-2-7")
    assert is_auto_titleized_name(
        "Ai Review Prd V0 2 7", "ai-review-prd-v0-2-7", name_source="slug"
    )
    assert not is_auto_titleized_name("Keep Me", "keep-me", name_source="user")
    assert not is_auto_titleized_name("AI Review · PRD", "ai-review-prd-v0-2-7")
    assert not is_auto_titleized_name(
        "AI Review · PRD", "ai-review-prd-v0-2-7", name_source="html_title"
    )


def test_refresh_display_name_from_homepage_updates_auto_name(
    workspace: Workspace, registry: Registry, importer: Importer, tmp_path: Path
) -> None:
    zip_path = _make_zip(
        tmp_path / "demo-site.zip",
        {"index.html": "<html><body>no title yet</body></html>"},
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.name == "Demo Site"
    current = workspace.app_current(result.instance_id)
    (current / "index.html").write_text("<html><title>真实站点名</title></html>", encoding="utf-8")
    new_name = refresh_display_name_from_homepage(workspace, registry, result.instance_id)
    assert new_name == "真实站点名"
    row = registry.get_instance(result.instance_id)
    assert row is not None and row["name"] == "真实站点名"
    loaded = InstanceManifest.load(workspace.app_manifest_path(result.instance_id))
    assert loaded.name == "真实站点名"


def test_refresh_display_name_preserves_registered_host_port(
    workspace: Workspace, registry: Registry, importer: Importer, tmp_path: Path
) -> None:
    """BUG-410：显示名回填不得清空只存在于 registry 的 host_port。"""
    zip_path = _make_zip(
        tmp_path / "port-demo.zip",
        {"index.html": "<html><body>no title</body></html>"},
    )
    result = importer.import_zip(zip_path)
    instance_id = result.instance_id
    # 模拟 hosting 已登记端口，但未回写到 manifest.hostPort
    registry.upsert_static_site(instance_id, {"hostPort": 21001})
    manifest = InstanceManifest.load(workspace.app_manifest_path(instance_id))
    assert manifest.static is not None
    manifest.static.hostPort = None
    manifest.save(workspace.app_manifest_path(instance_id))
    assert registry.get_static_site(instance_id)["host_port"] == 21001

    (workspace.app_current(instance_id) / "index.html").write_text(
        "<html><title>端口保留测试</title></html>", encoding="utf-8"
    )
    assert refresh_display_name_from_homepage(workspace, registry, instance_id) == "端口保留测试"
    site = registry.get_static_site(instance_id)
    assert site is not None
    assert site["host_port"] == 21001
    row = registry.get_instance(instance_id)
    assert row is not None and row["name"] == "端口保留测试"


def test_refresh_display_name_skips_user_custom_name(
    workspace: Workspace, registry: Registry, importer: Importer, tmp_path: Path
) -> None:
    zip_path = _make_zip(
        tmp_path / "demo.zip",
        {"index.html": "<html><title>HTML Title</title></html>"},
    )
    result = importer.import_zip(zip_path, name="Keep Me")
    assert refresh_display_name_from_homepage(workspace, registry, result.instance_id) is None
    row = registry.get_instance(result.instance_id)
    assert row is not None and row["name"] == "Keep Me"


def test_refresh_display_name_holds_lock_and_rereads_manifest(
    workspace: Workspace,
    registry: Registry,
    importer: Importer,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """CHK-152/BUG-434：回填须持 instance_lock 并在锁内重读，避免覆盖并发状态写入。"""
    import contextlib

    from local_webpage_access.models import DesiredState, Status

    zip_path = _make_zip(
        tmp_path / "lock-demo.zip",
        {"index.html": "<html><body>no title</body></html>"},
    )
    result = importer.import_zip(zip_path)
    instance_id = result.instance_id
    manifest_path = workspace.app_manifest_path(instance_id)
    (workspace.app_current(instance_id) / "index.html").write_text(
        "<html><title>锁内回填</title></html>", encoding="utf-8"
    )

    lock_held = False
    saved_under_lock = False
    original_save = InstanceManifest.save

    def checked_save(self, path):
        nonlocal saved_under_lock
        saved_under_lock = lock_held
        return original_save(self, path)

    import local_webpage_access.lifecycle as lifecycle_mod

    real_lock = lifecycle_mod.instance_lock

    @contextlib.contextmanager
    def tracked_lock(ws, iid, **kwargs):
        nonlocal lock_held
        with real_lock(ws, iid, **kwargs):
            # 模拟并发 start：锁内、回填重读之前，运行态已写入磁盘
            live = InstanceManifest.load(manifest_path)
            live.desiredState = DesiredState.RUNNING
            live.status = Status.RUNNING
            original_save(live, manifest_path)
            lock_held = True
            try:
                yield
            finally:
                lock_held = False

    monkeypatch.setattr(InstanceManifest, "save", checked_save)
    monkeypatch.setattr(lifecycle_mod, "instance_lock", tracked_lock)

    assert refresh_display_name_from_homepage(workspace, registry, instance_id) == "锁内回填"
    assert saved_under_lock is True
    loaded = InstanceManifest.load(manifest_path)
    assert loaded.name == "锁内回填"
    assert loaded.desiredState == DesiredState.RUNNING
    assert loaded.status == Status.RUNNING


# ---- 基础导入 --------------------------------------------------------------


def test_import_static_html(importer: Importer, workspace: Workspace, tmp_path: Path) -> None:
    zip_path = _make_zip(
        tmp_path / "demo.zip",
        {"index.html": "<html><body>hi</body></html>", "style.css": "body{}"},
    )
    result = importer.import_zip(zip_path)

    assert result.instance_id == "demo"
    assert result.detection.kind == Kind.STATIC
    assert result.manifest.kind == Kind.STATIC
    assert result.manifest.runtime == Runtime.SHARED_STATIC
    # 识别成功 → stopped（可启动）；仅 detection.pending 才 status=pending
    assert result.manifest.status == Status.STOPPED
    assert result.manifest.lastError is None

    # 目录结构
    assert workspace.app_original_zip("demo").is_file()
    assert (workspace.app_current("demo") / "index.html").is_file()
    assert (workspace.app_current("demo") / "style.css").is_file()
    assert workspace.app_public("demo").is_dir()
    assert workspace.app_data("demo").is_dir()
    assert workspace.app_docker("demo").is_dir()
    assert workspace.app_manifest_path("demo").is_file()

    # zip hash 落盘
    assert result.zip_hash
    assert len(result.zip_hash) == 64
    assert result.manifest.sourceZipHash == result.zip_hash


def test_import_writes_registry(importer: Importer, registry: Registry, tmp_path: Path) -> None:
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": "<html></html>"})
    result = importer.import_zip(zip_path)
    row = registry.get_instance(result.instance_id)
    assert row is not None
    assert row["kind"] == "static"
    assert row["status"] == "stopped"

    events = registry.list_events(result.instance_id)
    assert any(e["event_type"] == "import" for e in events)


# ---- 单层根目录拍平 --------------------------------------------------------


def test_import_flattens_single_root(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    zip_path = _make_zip(
        tmp_path / "wrapped.zip",
        {
            "my-project/index.html": "<html></html>",
            "my-project/style.css": "body{}",
        },
    )
    result = importer.import_zip(zip_path)
    # 拍平后 current/ 直接包含 index.html
    assert (workspace.app_current(result.instance_id) / "index.html").is_file()
    assert not (workspace.app_current(result.instance_id) / "my-project").exists()


def test_import_no_flatten_when_multiple_roots(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    zip_path = _make_zip(
        tmp_path / "multi.zip",
        {
            "index.html": "<html></html>",
            "subdir/a.txt": "a",
        },
    )
    result = importer.import_zip(zip_path)
    assert (workspace.app_current(result.instance_id) / "index.html").is_file()
    assert (workspace.app_current(result.instance_id) / "subdir" / "a.txt").is_file()


# ---- 同名冲突 --------------------------------------------------------------


def test_import_same_name_appends_suffix(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": "<html></html>"})
    r1 = importer.import_zip(zip_path)
    r2 = importer.import_zip(zip_path)
    assert r1.instance_id == "demo"
    assert r2.instance_id == "demo-2"


def test_import_claim_retries_when_directory_wins_race(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """BUG-127：同 slug 目录被并发抢占后，原子 claim 自动尝试 -2。"""
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": "<html></html>"})
    original_mkdir = Path.mkdir
    raced = False

    def racing_mkdir(path, *args, **kwargs):  # noqa: ANN001
        nonlocal raced
        if path == workspace.app_dir("demo") and kwargs.get("exist_ok") is False:
            if not raced:
                raced = True
                original_mkdir(path, parents=True, exist_ok=False)
                raise FileExistsError(path)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    result = importer.import_zip(zip_path)

    assert result.instance_id == "demo-2"
    assert workspace.app_dir("demo").is_dir()
    assert workspace.app_manifest_path("demo-2").is_file()


def test_import_custom_name(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": "<html></html>"})
    result = importer.import_zip(zip_path, name="My Custom Site")
    assert result.instance_id == "my-custom-site"
    assert result.manifest.name == "My Custom Site"


# ---- zip slip 防护 ---------------------------------------------------------


def test_import_rejects_zip_slip(importer: Importer, tmp_path: Path) -> None:
    """构造包含路径穿越成员的 zip，应被拒绝。

    BUG-049 后 audit_zip_members 在解压前集中拦截，错误消息为
    「zip 成员安全审计未通过（zip_slip）」；运行时路径校验作为兜底，
    仍产出「检测到路径穿越（zip slip）」消息。
    """
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<html></html>")
        # 手动写入一个 ../escape.txt 成员
        info = zipfile.ZipInfo("../escape.txt")
        zf.writestr(info, "pwned")
    with pytest.raises(ZipImportError, match="zip_slip"):
        importer.import_zip(zip_path)


def test_import_rejects_zip_symlink(importer: Importer, tmp_path: Path) -> None:
    """构造包含符号链接成员的 zip，应被 audit_zip_members 拦截（BUG-049）。

    symlink 成员的 external_attr 高 16 位为 S_IFLNK 模式，audit_zip_members
    检测到后以 critical 拒绝，杜绝指向解压目录外的符号链接。
    """
    import stat as stat_mod

    zip_path = tmp_path / "symlink.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<html></html>")
        info = zipfile.ZipInfo("link.txt")
        # 设置 S_IFLNK 模式位（符号链接）
        info.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(ZipImportError, match="zip_symlink"):
        importer.import_zip(zip_path)


# ---- 错误处理 --------------------------------------------------------------


def test_import_missing_file(importer: Importer, tmp_path: Path) -> None:
    with pytest.raises(ZipImportError, match="不存在"):
        importer.import_zip(tmp_path / "nope.zip")


def test_import_not_zip(importer: Importer, tmp_path: Path) -> None:
    fake = tmp_path / "fake.zip"
    fake.write_text("not a zip")
    with pytest.raises(ZipImportError):
        importer.import_zip(fake)


def test_import_wrong_extension(importer: Importer, tmp_path: Path) -> None:
    tar_path = tmp_path / "demo.tar"
    tar_path.write_bytes(b"")
    with pytest.raises(ZipImportError, match="仅支持"):
        importer.import_zip(tar_path)


# ---- 清理 ------------------------------------------------------------------


def test_failed_import_cleans_up(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path, monkeypatch
) -> None:
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": "<html></html>"})

    # 让扫描器抛错来触发失败路径
    def boom(_dir: Path):
        raise RuntimeError("scan boom")

    monkeypatch.setattr(importer.scanner, "detect", boom)
    with pytest.raises(ZipImportError):
        importer.import_zip(zip_path)

    # 目录应被清理
    assert not workspace.app_dir("demo").exists()
    assert registry.get_instance("demo") is None


# ---- 不同项目类型 ----------------------------------------------------------


def test_import_node_frontend(importer: Importer, tmp_path: Path) -> None:
    import json

    zip_path = _make_zip(
        tmp_path / "spa.zip",
        {
            "package.json": json.dumps(
                {
                    "dependencies": {"react": "^18.0.0"},
                    "scripts": {"build": "vite build"},
                }
            ),
        },
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.kind == Kind.NODE
    assert result.manifest.runtime == Runtime.SHARED_STATIC


_NODE_STDLIB_SERVER = """\
const http = require('http');
const server = http.createServer((req, res) => {
  res.end('ok');
});
server.listen(process.env.PORT || 3000);
"""

_PYTHON_STDLIB_SERVER = """\
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'ok')

port = int(os.environ.get('PORT', '8000'))
HTTPServer(('0.0.0.0', port), Handler).serve_forever()
"""


def test_import_node_stdlib_http_is_container_not_pending_static(
    importer: Importer, tmp_path: Path
) -> None:
    """BUG-844：无框架的 Node 内置 http 必须生成容器计划，不能退回 pending 静态草稿。"""
    import json

    zip_path = _make_zip(
        tmp_path / "node-http.zip",
        {
            "package.json": json.dumps({"name": "node-http"}),
            "server.js": _NODE_STDLIB_SERVER,
        },
    )
    manifest = importer.import_zip(zip_path).manifest
    assert manifest.kind == Kind.NODE
    assert manifest.runtime == Runtime.DOCKER_COMPOSE
    assert manifest.servingMode == ServingMode.CONTAINER
    assert manifest.status == Status.STOPPED
    assert manifest.container is not None
    assert manifest.entry is not None
    assert manifest.entry.start is not None and "server.js" in manifest.entry.start
    assert manifest.deploymentPlans
    assert manifest.selectedPlanId


def test_import_python_stdlib_http_is_container_not_pending_static(
    importer: Importer, tmp_path: Path
) -> None:
    """BUG-844：仅 server.py + http.server 的零依赖 Python 服务同样必须落成容器。"""
    zip_path = _make_zip(
        tmp_path / "py-http.zip",
        {"server.py": _PYTHON_STDLIB_SERVER},
    )
    manifest = importer.import_zip(zip_path).manifest
    assert manifest.kind == Kind.PYTHON
    assert manifest.runtime == Runtime.DOCKER_COMPOSE
    assert manifest.servingMode == ServingMode.CONTAINER
    assert manifest.status == Status.STOPPED
    assert manifest.container is not None
    assert manifest.entry is not None
    assert manifest.entry.start == "python server.py"
    assert manifest.deploymentPlans


def test_import_python_stdlib_http_with_uv_lock_uses_uv_sync(
    importer: Importer, tmp_path: Path
) -> None:
    """BUG-854：pyproject.toml + uv.lock 的 stdlib-http 项目，候选层 install 必须
    与 scanner._python_install_command 的权威优先级一致走 uv sync，不得被
    pyproject.toml 劫持成 pip install .。"""
    zip_path = _make_zip(
        tmp_path / "py-http-uv.zip",
        {
            "server.py": _PYTHON_STDLIB_SERVER,
            "pyproject.toml": '[project]\nname="py-http-uv"\nversion="0.1.0"\ndependencies=[]\n',
            "uv.lock": 'version = 1\n\n[[package]]\nname = "py-http-uv"\nversion = "0.1.0"\n',
        },
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.entry is not None
    assert result.manifest.entry.install == "uv sync"
    python_candidates = [c for c in result.detection.candidates if c.kind == "python"]
    assert python_candidates, "应生成 Python stdlib-http 候选"
    assert python_candidates[0].entry.install == "uv sync"


def test_import_python_stdlib_http_with_empty_uv_lock_falls_back(
    importer: Importer, tmp_path: Path
) -> None:
    """BUG-854 / issue #13：空壳 uv.lock 不算可用安装源，候选层回退 pyproject 分支。"""
    zip_path = _make_zip(
        tmp_path / "py-http-empty-uv.zip",
        {
            "server.py": _PYTHON_STDLIB_SERVER,
            "pyproject.toml": '[project]\nname="x"\nversion="0.1.0"\ndependencies=[]\n',
            "uv.lock": "version = 1\n",
        },
    )
    result = importer.import_zip(zip_path)
    python_candidates = [c for c in result.detection.candidates if c.kind == "python"]
    assert python_candidates
    assert python_candidates[0].entry.install == "pip install ."


def test_import_html_with_stdlib_helper_stays_static(
    importer: Importer, tmp_path: Path
) -> None:
    """有 index.html、又没有 Python 工程文件时，http.server 辅助脚本不得抢走静态站。"""
    zip_path = _make_zip(
        tmp_path / "site.zip",
        {
            "index.html": "<html><title>Site</title></html>",
            "server.py": _PYTHON_STDLIB_SERVER,
        },
    )
    manifest = importer.import_zip(zip_path).manifest
    assert manifest.kind == Kind.STATIC
    assert manifest.runtime == Runtime.SHARED_STATIC
    assert manifest.status == Status.STOPPED


def test_cli_import_node_stdlib_http(workspace: Workspace, tmp_path: Path, monkeypatch) -> None:
    """BUG-844：CLI 导入与 Importer 同一条链，零依赖 Node HTTP 不得登记成静态 pending。"""
    import json

    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    init_workspace(workspace.root)
    monkeypatch.chdir(workspace.root)
    zip_path = _make_zip(
        tmp_path / "cli-node-http.zip",
        {
            "package.json": json.dumps({"name": "cli-node-http"}),
            "server.js": _NODE_STDLIB_SERVER,
        },
    )
    result = CliRunner().invoke(app, ["import", str(zip_path)])
    assert result.exit_code == 0, result.output
    saved = next(workspace.apps.glob("*/local-web.json"))
    manifest = InstanceManifest.load(saved)
    assert manifest.kind == Kind.NODE
    assert manifest.runtime == Runtime.DOCKER_COMPOSE
    assert manifest.status == Status.STOPPED


def test_import_python_backend(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n"},
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.kind == Kind.PYTHON
    assert result.manifest.runtime == Runtime.DOCKER_COMPOSE
    assert result.manifest.container is not None
    assert result.manifest.container.internalPort == 8000


def test_import_unrecognized_marks_pending(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_zip(tmp_path / "mystery.zip", {"notes.txt": "hello"})
    result = importer.import_zip(zip_path)
    assert result.manifest.status == Status.PENDING
    assert result.manifest.lastError is not None


def test_import_non_index_html_is_static_stopped(importer: Importer, tmp_path: Path) -> None:
    """非 index 文件名的 HTML 包应识别为静态且落盘 stopped（非 pending）。"""
    zip_path = _make_zip(
        tmp_path / "chapters.zip",
        {"kakeya-3d-chapters.html": "<html><title>K</title></html>"},
    )
    result = importer.import_zip(zip_path)
    assert result.detection.pending is False
    assert result.detection.form == "static"
    assert result.manifest.status == Status.STOPPED
    assert result.manifest.kind == Kind.STATIC


# ---- 回归测试：BUG-003 ----------------------------------------------------
#
# BUG-003：导入时把 zip 文件大小写进 data_size_bytes（列语义应为 data/ 目录大小）


def test_import_data_size_is_data_dir_not_zip(
    importer: Importer, registry: Registry, tmp_path: Path
) -> None:
    """data_size_bytes 应记录 data/ 目录大小（导入时为 0），不是 zip 文件大小。"""
    # 制造一个明显大于 0 的 zip（填充内容）
    payload = "x" * 4096
    zip_path = _make_zip(tmp_path / "demo.zip", {"index.html": f"<html>{payload}</html>"})
    zip_size = zip_path.stat().st_size
    assert zip_size > 0

    result = importer.import_zip(zip_path)
    resources = registry.get_resources(result.instance_id)
    assert resources is not None
    # source_size_bytes 记录 current/ 解压后大小，应 > 0
    assert resources["source_size_bytes"] > 0
    # data/ 导入时尚为空 → data_size_bytes 应为 0，绝不能等于 zip 文件大小
    assert resources["data_size_bytes"] == 0
    assert resources["data_size_bytes"] != zip_size


# ---- IMP-001：zip 导入前自动剥离冗余包与缓存 ------------------------------


def _make_zip_with_symlink_members(
    zip_path: Path, plain: dict[str, str], symlinks: dict[str, str]
) -> Path:
    """创建含符号链接成员的 zip。

    plain: {成员路径: 文本内容}
    symlinks: {成员路径: symlink 目标}（external_attr 设为 S_IFLNK）
    """
    import stat as stat_mod

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, content in plain.items():
            zf.writestr(member, content)
        for member, target in symlinks.items():
            info = zipfile.ZipInfo(member)
            info.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
            zf.writestr(info, target)
    return zip_path


def test_import_strips_node_modules_with_bin_symlink(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """含 node_modules/.bin 符号链接的 zip 应一键导入成功（IMP-001）。

    剥离前：node_modules/.bin/vite 是 symlink → audit_zip_members 会判 zip_symlink
    拒绝。剥离后该成员不落盘、不参与审计，导入通过。
    """
    zip_path = _make_zip_with_symlink_members(
        tmp_path / "nodeapp.zip",
        plain={
            "package.json": '{"dependencies":{"vite":"^5.0.0"}}',
            "package-lock.json": '{"lockfileVersion":3}',
            "src/index.ts": "export const x = 1;",
            "node_modules/react/index.js": "module.exports={};",
        },
        symlinks={"node_modules/.bin/vite": "../react/bin/vite.js"},
    )
    result = importer.import_zip(zip_path)

    # 导入成功，sanitized 摘要存在且记录了剥离
    assert result.sanitized is not None
    assert len(result.sanitized.stripped_names) > 0
    assert "node_modules" in result.sanitized.categories
    assert result.sanitized.stripped_symlink_count >= 1

    # 关键保留文件落盘
    current = workspace.app_current(result.instance_id)
    assert (current / "package.json").is_file()
    assert (current / "package-lock.json").is_file()
    assert (current / "src" / "index.ts").is_file()
    # node_modules 不落盘
    assert not (current / "node_modules").exists()

    # security 事件记录了剥离摘要
    events = registry.list_events(result.instance_id)
    security_events = [e for e in events if e["event_type"] == "security"]
    strip_events = [e for e in security_events if "剥离" in e["message"]]
    assert strip_events, [e["message"] for e in events]


def test_import_preserves_lockfile_after_strip(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """剥离冗余包后 lockfile 与源码必须保留（IMP-001）。"""
    zip_path = _make_zip(
        tmp_path / "nodeapp.zip",
        {
            "package.json": '{"dependencies":{}}',
            "package-lock.json": '{"lockfileVersion":3}',
            "pnpm-lock.yaml": "lockfileVersion: '6.0'",
            "node_modules/react/index.js": "x",
            "__pycache__/app.pyc": "x",
            ".DS_Store": "x",
            "src/app.ts": "export {}",
        },
    )
    result = importer.import_zip(zip_path)
    current = workspace.app_current(result.instance_id)
    assert (current / "package-lock.json").is_file()
    assert (current / "pnpm-lock.yaml").is_file()
    assert (current / "src" / "app.ts").is_file()
    assert (current / "package.json").is_file()
    assert not (current / "node_modules").exists()
    assert not (current / "__pycache__").exists()


def test_import_still_rejects_source_symlink_after_strip(
    importer: Importer, tmp_path: Path
) -> None:
    """剥离后业务源码目录的恶意 symlink 仍被拒绝（IMP-001 不削弱安全）。

    src/evil → /etc/passwd 不属于可剥离段，保留后由 audit_zip_members 拒绝。
    """
    zip_path = _make_zip_with_symlink_members(
        tmp_path / "evil.zip",
        plain={"index.html": "<html></html>"},
        symlinks={"src/evil": "/etc/passwd"},
    )
    with pytest.raises(ZipImportError, match="zip_symlink"):
        importer.import_zip(zip_path)


def test_import_strip_regression_absolute_path(importer: Importer, tmp_path: Path) -> None:
    """IMP-001 剥离后，绝对路径成员仍被拒绝（回归不退化）。"""
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<html></html>")
        zf.writestr("/etc/passwd", "stolen")
    with pytest.raises(ZipImportError, match="zip_absolute_path"):
        importer.import_zip(zip_path)


def test_import_clean_zip_has_empty_sanitized(importer: Importer, tmp_path: Path) -> None:
    """无冗余成员的 zip，sanitized 非空但 stripped_names 为空。"""
    zip_path = _make_zip(
        tmp_path / "clean.zip",
        {"index.html": "<html></html>", "style.css": "body{}"},
    )
    result = importer.import_zip(zip_path)
    assert result.sanitized is not None
    assert result.sanitized.stripped_names == ()


# ---- IMP-006：路径别名导入 -------------------------------------------------


def _make_static_zip(zip_path: Path, body: str = "hi") -> Path:
    return _make_zip(
        zip_path,
        {"index.html": f"<html><body>{body}</body></html>", "style.css": "body{}"},
    )


def test_import_with_path_alias_writes_route_mode(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """--path-alias 写入 static.routeMode=name + routeHost；默认行为保持 port。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    result = importer.import_zip(zip_path, path_alias="voiceprint-app-demo")

    static = result.manifest.static
    assert static is not None
    assert static.routeMode == "name"
    assert static.routeHost == "voiceprint-app-demo"
    # registry 静态站点行也应记录
    row = importer.registry.get_static_site(result.instance_id)
    assert row["route_mode"] == "name"
    assert row["route_host"] == "voiceprint-app-demo"


def test_import_without_path_alias_keeps_port_mode(importer: Importer, tmp_path: Path) -> None:
    """不传别名时 routeMode 仍为 port（默认行为不变）。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    result = importer.import_zip(zip_path)
    static = result.manifest.static
    assert static is not None
    assert static.routeMode == "port"
    assert static.routeHost is None


def test_import_path_alias_rejects_reserved(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    with pytest.raises(PathError):
        importer.import_zip(zip_path, path_alias="api")


def test_import_path_alias_rejects_bad_format(importer: Importer, tmp_path: Path) -> None:
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    with pytest.raises(PathError):
        importer.import_zip(zip_path, path_alias="Bad_Alias!")


def test_import_path_alias_rejects_duplicate(
    importer: Importer, registry: Registry, tmp_path: Path
) -> None:
    """两个实例不能用同一个别名。"""
    z1 = _make_static_zip(tmp_path / "a.zip")
    importer.import_zip(z1, path_alias="shared-alias")

    z2 = _make_static_zip(tmp_path / "b.zip")
    with pytest.raises(PathError):
        importer.import_zip(z2, path_alias="shared-alias")


def test_import_path_alias_accepts_container(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """IMP-014：容器实例 import 时可预写 container.routeHost（首启时生成别名片段）。"""
    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n"},
    )
    result = importer.import_zip(zip_path, path_alias="api-alias")
    assert result.manifest.runtime == Runtime.DOCKER_COMPOSE
    container = result.manifest.container
    assert container is not None
    assert container.routeMode == "name"
    assert container.routeHost == "api-alias"
    row = importer.registry.get_container(result.instance_id)
    assert row is not None
    assert row["route_mode"] == "name"
    assert row["route_host"] == "api-alias"
    assert workspace.app_dir(result.instance_id).exists()


def test_import_path_alias_validates_before_write(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """别名校验在写盘前完成，非法别名不留半成品目录。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    with pytest.raises(PathError):
        importer.import_zip(zip_path, path_alias="health")  # 保留字
    # 校验在 ensure_app_dirs 之前 → 不应创建 apps/demo/
    assert not workspace.app_dir("demo").exists()


# ---- IMP-009：实例 zip 原地更新 --------------------------------------------


def _set_desired_running(workspace: Workspace, instance_id: str) -> None:
    """直接改盘上 manifest 的 desiredState=running（模拟已启动实例）。"""
    from local_webpage_access.models import DesiredState, InstanceManifest

    path = workspace.app_manifest_path(instance_id)
    m = InstanceManifest.load(path)
    m.desiredState = DesiredState.RUNNING
    m.save(path)


def test_import_conflict_error_mode(importer: Importer, tmp_path: Path) -> None:
    """on_conflict='error'：slug 冲突不再 silent 建 -2，而是报错并建议 --update。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    importer.import_zip(zip_path)  # 建 demo
    with pytest.raises(ZipImportError, match="--update"):
        importer.import_zip(zip_path, on_conflict="error")


def test_import_conflict_error_mode_is_atomic(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """BUG-313/BUG-370：检查后目录被并发认领时 error 模式不能静默创建 -2。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    original_mkdir = Path.mkdir
    raced = False
    # 故意让预检永远通过，强制冲突只由原子 mkdir claim 裁决。
    monkeypatch.setattr(importer, "_id_taken", lambda _slug: False)

    def racing_mkdir(path, *args, **kwargs):  # noqa: ANN001
        nonlocal raced
        if path == workspace.app_dir("demo") and kwargs.get("exist_ok") is False:
            if not raced:
                raced = True
                original_mkdir(path, parents=True, exist_ok=False)
                raise FileExistsError(path)
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)

    with pytest.raises(ZipImportError, match="已被并发创建.*--update"):
        importer.import_zip(zip_path, on_conflict="error")
    # 并发者已占用原始 slug；error 模式不得改名另建，也不得清掉对方目录。
    assert workspace.app_dir("demo").exists()
    assert not workspace.app_dir("demo-2").exists()


def test_import_conflict_rename_still_default(importer: Importer, tmp_path: Path) -> None:
    """默认 on_conflict='rename' 仍走 -2（daemon 依赖，不能回归）。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    importer.import_zip(zip_path)
    r2 = importer.import_zip(zip_path)  # 默认 rename
    assert r2.instance_id == "demo-2"


def test_update_replaces_content_and_hash(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """更新后 current/ 内容为新版，sourceZipHash 刷新，id/目录不变。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    old_hash = r1.zip_hash

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    result = importer.update_zip(v2, iid, restart=False)

    assert result.skipped is False
    assert result.rebuilt is True
    assert result.instance_id == iid
    assert result.zip_hash != old_hash
    assert result.prev_hash == old_hash
    body = (workspace.app_current(iid) / "index.html").read_text()
    assert "v2" in body

    from local_webpage_access.models import InstanceManifest

    m = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert getattr(m, "sourceZipHash", None) == result.zip_hash


def test_update_migrates_start_export_database_url_to_env(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #15：旧式 start 的 export DATABASE_URL 在 manifest 替换时刻迁入 .env。

    旧管线把 DATABASE_URL 烤在 entry.start 里（.env 无该键）；更新重建
    manifest 后新 start 不再 export，若不迁移，随后 generate_env 会注入
    默认空库——升级后表现为数据全丢。
    """
    from local_webpage_access.models import InstanceManifest

    v1 = _make_zip(
        tmp_path / "demo.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    iid = importer.import_zip(v1).instance_id

    # 模拟旧式部署：DATABASE_URL 烤在 entry.start 的 export 里
    mpath = workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.start = (
        "sh -c 'export DATABASE_URL=sqlite:////app/data/bookshelf.db "
        "&& exec uvicorn main:app --host 0.0.0.0 --port 8000'"
    )
    m.save(mpath)

    v2 = _make_zip(
        tmp_path / "demo-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    importer.update_zip(v2, iid, restart=False)

    env_text = workspace.app_env_path(iid).read_text(encoding="utf-8")
    assert "DATABASE_URL=sqlite:////app/data/bookshelf.db" in env_text
    assert "issue #15" in env_text  # 迁移来源可追溯
    # 新 manifest 的 start 已由管线重建，不再 export；值改由 .env 承载
    m2 = InstanceManifest.load(mpath)
    assert "DATABASE_URL" not in (m2.entry.start or "")


def test_update_start_db_url_migration_skips_existing_env_value(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #15：.env 已有 DATABASE_URL 时不被旧 start 的 export 覆盖（幂等）。"""
    from local_webpage_access.models import InstanceManifest

    v1 = _make_zip(
        tmp_path / "demo.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    iid = importer.import_zip(v1).instance_id

    env_path = workspace.app_env_path(iid)
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        "HOST_PORT=18000\nDATABASE_URL=sqlite:////app/data/app.sqlite\n",
        encoding="utf-8",
    )

    mpath = workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    m.entry.start = (
        "sh -c 'export DATABASE_URL=sqlite:////app/data/bookshelf.db && exec uvicorn main:app'"
    )
    m.save(mpath)

    v2 = _make_zip(
        tmp_path / "demo-v2.zip",
        {"requirements.txt": "fastapi\n", "main.py": "x = 1\n"},
    )
    importer.update_zip(v2, iid, restart=False)

    env_text = env_path.read_text(encoding="utf-8")
    assert env_text.count("DATABASE_URL=") == 1
    assert "sqlite:////app/data/app.sqlite" in env_text


def test_update_start_without_db_url_export_leaves_env_absent(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #15：start 无 export DATABASE_URL 时不创建/改动 .env。"""
    v1 = _make_zip(
        tmp_path / "demo.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    iid = importer.import_zip(v1).instance_id

    v2 = _make_zip(
        tmp_path / "demo-v2.zip",
        {"requirements.txt": "fastapi\n", "main.py": "app=2\n"},
    )
    importer.update_zip(v2, iid, restart=False)

    assert not workspace.app_env_path(iid).exists()


def test_update_same_hash_skips(importer: Importer, workspace: Workspace, tmp_path: Path) -> None:
    """相同 hash 再次更新 → skipped，不 rebuild。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id

    result = importer.update_zip(zip_path, iid, restart=False)
    assert result.skipped is True
    assert result.rebuilt is False
    assert result.needs_restart is False


def test_update_kind_change_keeps_confirmed_shape(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-876：已确认（非 pending）实例的形态是权威值——重扫形态不同不再拒绝、
    也不覆盖：保留既有形态（shape_disagreement 置位 + 告警），内容照常更新。"""
    static_zip = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(static_zip)
    iid = r1.instance_id
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).status == Status.STOPPED

    container_zip = _make_zip(
        tmp_path / "demo-api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "print('hi')"},
    )
    result = importer.update_zip(container_zip, iid, restart=False)

    assert result.rebuilt is True
    assert result.kind_changed is True  # 重扫与既有形态确实不一致
    assert result.shape_disagreement is True  # 但已确认形态保留、不采纳重扫形态

    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.kind == Kind.STATIC
    assert reloaded.runtime == Runtime.SHARED_STATIC
    assert reloaded.status == Status.STOPPED  # 不得被 pending 检测改写为 pending
    assert (workspace.app_current(iid) / "main.py").is_file()  # 内容已照常更新


def test_update_kind_change_rejected_for_pending_instance(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """pending 实例尚无确认形态：重扫形态不同仍拒绝（维持既有守卫语义）。"""
    zip_path = _make_zip(tmp_path / "mystery.zip", {"notes.txt": "hello"})
    iid = importer.import_zip(zip_path).instance_id
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).status == Status.PENDING
    original_body = (workspace.app_current(iid) / "notes.txt").read_text()

    container_zip = _make_zip(
        tmp_path / "demo-api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "print('hi')"},
    )
    with pytest.raises(ZipImportError, match="形态发生变化"):
        importer.update_zip(container_zip, iid, restart=False)

    assert (workspace.app_current(iid) / "notes.txt").read_text() == original_body


def test_update_kind_change_forced(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """--force-kind-change 允许跨形态更新。"""
    static_zip = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(static_zip)
    iid = r1.instance_id

    container_zip = _make_zip(
        tmp_path / "demo-api.zip",
        {"requirements.txt": "fastapi\n", "main.py": "x = 1"},
    )
    result = importer.update_zip(container_zip, iid, restart=False, force_kind_change=True)
    assert result.rebuilt is True
    assert result.kind_changed is True


def test_update_force_kind_change_stops_old_runtime(
    importer: Importer,
    workspace: Workspace,
    registry: Registry,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """BUG-124：跨形态换表前先停止旧 runtime，并恢复原 desiredState。"""
    static_zip = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(static_zip)
    iid = r1.instance_id
    _set_desired_running(workspace, iid)
    old_manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(old_manifest)

    stopped: list[str] = []

    def fake_stop(ws, config, reg, instance_id):  # noqa: ANN001
        stopped.append(instance_id)
        manifest = InstanceManifest.load(ws.app_manifest_path(instance_id))
        manifest.desiredState = DesiredState.STOPPED
        manifest.save(ws.app_manifest_path(instance_id))
        return manifest

    monkeypatch.setattr("local_webpage_access.hosting.stop_instance", fake_stop)
    container_zip = _make_zip(
        tmp_path / "demo-api.zip",
        {"requirements.txt": "fastapi\n", "main.py": "x = 1"},
    )

    result = importer.update_zip(container_zip, iid, restart=False, force_kind_change=True)

    assert stopped == [iid]
    assert result.kind_changed is True
    assert result.manifest.desiredState == DesiredState.RUNNING


def test_update_failure_rolls_back(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """更新过程中扫描抛错 → current/ 与 manifest hash 回滚到更新前。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    original_body = (workspace.app_current(iid) / "index.html").read_text()

    from local_webpage_access.models import InstanceManifest

    original_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )

    # 让 scanner.detect 仅在更新路径（暂存区 .new）触发异常
    from local_webpage_access import importer as importer_mod

    original_detect = importer_mod.Scanner.detect

    def boom_detect(self, path):
        if ".new" in str(path):
            raise RuntimeError("scan boom")
        return original_detect(self, path)

    monkeypatch.setattr(importer_mod.Scanner, "detect", boom_detect)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="scan boom"):
        importer.update_zip(v2, iid, restart=False)

    # current/ 内容未变
    assert (workspace.app_current(iid) / "index.html").read_text() == original_body
    # manifest hash 未变
    post_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )
    assert post_hash == original_hash
    # 暂存区 / 备份目录已清理
    parent = workspace.app_current(iid).parent
    assert not (parent / "current.new").exists()
    assert not (parent / "current.old").exists()


def test_update_failure_after_current_swap_rolls_back(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """current/ 换入后若 manifest 写入失败，也必须回滚到旧 current/。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    original_body = (workspace.app_current(iid) / "index.html").read_text()

    from local_webpage_access import importer as importer_mod
    from local_webpage_access.models import InstanceManifest

    original_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )
    original_save = importer_mod.InstanceManifest.save

    def fail_update_manifest_save(self, path):
        if getattr(self, "sourceZipHash", None) != original_hash:
            raise OSError("manifest write boom")
        return original_save(self, path)

    monkeypatch.setattr(importer_mod.InstanceManifest, "save", fail_update_manifest_save)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="manifest write boom"):
        importer.update_zip(v2, iid, restart=False)

    assert (workspace.app_current(iid) / "index.html").read_text() == original_body
    post_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )
    assert post_hash == original_hash
    assert workspace.app_original_zip(iid).read_bytes() == v1.read_bytes()


def test_update_rollback_failure_preserves_old_current_backup(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    iid = importer.import_zip(v1).instance_id
    original_body = (workspace.app_current(iid) / "index.html").read_text()
    from local_webpage_access import importer as importer_mod
    from local_webpage_access.models import InstanceManifest

    original_hash = InstanceManifest.load(workspace.app_manifest_path(iid)).sourceZipHash
    original_save = importer_mod.InstanceManifest.save

    def fail_update_manifest_save(self, path):
        if self.sourceZipHash != original_hash:
            raise OSError("manifest write boom")
        return original_save(self, path)

    original_replace = importer_mod.os.replace

    def fail_rollback_replace(src, dst):
        if str(src).endswith("current.old") and str(dst).endswith("current"):
            raise OSError("rollback rename boom")
        return original_replace(src, dst)

    monkeypatch.setattr(importer_mod.InstanceManifest, "save", fail_update_manifest_save)
    monkeypatch.setattr(importer_mod.os, "replace", fail_rollback_replace)
    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="manifest write boom"):
        importer.update_zip(v2, iid, restart=False)

    backup = workspace.app_current(iid).parent / "current.old"
    assert (backup / "index.html").read_text() == original_body


def test_update_no_keep_data_failure_restores_data_backup(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path, monkeypatch
) -> None:
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    iid = importer.import_zip(v1).instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"old-data")
    monkeypatch.setattr(
        registry,
        "upsert_resources",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("registry boom")),
    )
    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="registry boom"):
        importer.update_zip(v2, iid, restart=False, keep_data=False)
    assert (data_dir / "app.db").read_bytes() == b"old-data"


@pytest.mark.parametrize("failure_point", ["upsert_resources", "add_event", "backup_rename"])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit, ZipImportError])
def test_update_no_keep_data_interrupt_restores_data(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path,
    monkeypatch, failure_point, error_type,
) -> None:
    """更新提交前中断须恢复旧数据/源码/元数据，并原样抛出异常。"""
    from local_webpage_access import importer as importer_mod

    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    iid = importer.import_zip(v1).instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"old-data")
    original_body = (workspace.app_current(iid) / "index.html").read_bytes()
    original_manifest = workspace.app_manifest_path(iid).read_bytes()
    failure = error_type("update interrupted")
    if failure_point == "backup_rename":
        original_replace = importer_mod.os.replace

        def interrupt_after_backup(src, dst):
            original_replace(src, dst)
            if Path(src) == data_dir:
                raise failure

        monkeypatch.setattr(importer_mod.os, "replace", interrupt_after_backup)
    else:
        original_operation = getattr(registry, failure_point)
        interrupted = False

        def interrupt_once(*args, **kwargs):
            nonlocal interrupted
            if not interrupted:
                interrupted = True
                assert list(data_dir.iterdir()) == []
                raise failure
            return original_operation(*args, **kwargs)

        monkeypatch.setattr(registry, failure_point, interrupt_once)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(error_type) as caught:
        importer.update_zip(v2, iid, restart=False, keep_data=False)

    assert caught.value is failure
    assert (data_dir / "app.db").read_bytes() == b"old-data"
    assert list(data_dir.parent.glob(f"{data_dir.name}.bak-*")) == []
    assert (workspace.app_current(iid) / "index.html").read_bytes() == original_body
    assert workspace.app_manifest_path(iid).read_bytes() == original_manifest
    assert workspace.app_original_zip(iid).read_bytes() == v1.read_bytes()


@pytest.mark.parametrize("recovery_error", [OSError, KeyboardInterrupt])
@pytest.mark.parametrize("recovery_point", ["data", "current"])
def test_update_no_keep_data_interrupt_preserves_data_when_recovery_fails(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path,
    monkeypatch, recovery_error, recovery_point,
) -> None:
    """恢复再次失败/中断时，旧数据仍可恢复，且不掩盖最初的中断。"""
    from local_webpage_access import importer as importer_mod

    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    iid = importer.import_zip(v1).instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"old-data")
    failure = KeyboardInterrupt("update interrupted")

    def interrupt_update(*args, **kwargs):
        raise failure

    original_replace = importer_mod.os.replace

    def fail_recovery(src, dst):
        if (
            recovery_point == "data" and Path(src).name.startswith(f"{data_dir.name}.bak-")
        ) or (recovery_point == "current" and Path(src).name == "current.old"):
            raise recovery_error("recovery failed")
        return original_replace(src, dst)

    monkeypatch.setattr(registry, "upsert_resources", interrupt_update)
    monkeypatch.setattr(importer_mod.os, "replace", fail_recovery)
    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(KeyboardInterrupt) as caught:
        importer.update_zip(v2, iid, restart=False, keep_data=False)

    assert caught.value is failure
    if recovery_point == "data":
        backups = list(data_dir.parent.glob(f"{data_dir.name}.bak-*"))
        assert len(backups) == 1
        assert (backups[0] / "app.db").read_bytes() == b"old-data"
    else:
        assert (data_dir / "app.db").read_bytes() == b"old-data"
        old_current = workspace.app_current(iid).with_name("current.old")
        assert (old_current / "index.html").is_file()


def test_update_no_keep_data_backup_rename_failure_preserves_original_data(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    iid = importer.import_zip(v1).instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"old-data")

    from local_webpage_access import importer as importer_mod

    original_replace = importer_mod.os.replace

    def fail_data_backup(src, dst):
        if Path(src) == data_dir and ".bak-" in Path(dst).name:
            raise OSError("backup rename boom")
        return original_replace(src, dst)

    monkeypatch.setattr(importer_mod.os, "replace", fail_data_backup)
    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="backup rename boom"):
        importer.update_zip(v2, iid, restart=False, keep_data=False)

    assert (data_dir / "app.db").read_bytes() == b"old-data"
    assert list(data_dir.parent.glob(f"{data_dir.name}.bak-*")) == []


def test_update_preserves_data(importer: Importer, workspace: Workspace, tmp_path: Path) -> None:
    """keep_data=True（默认）：data/ 内文件在更新后仍在。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id

    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"SQLite-format-3\x00seed")
    (data_dir / "uploads").mkdir()
    (data_dir / "uploads" / "logo.png").write_bytes(b"\x89PNG")

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    importer.update_zip(v2, iid, restart=False)

    assert (data_dir / "app.db").read_bytes().startswith(b"SQLite-format-3")
    assert (data_dir / "uploads" / "logo.png").read_bytes() == b"\x89PNG"


def test_update_no_keep_data_clears_data(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """keep_data=False：data/ 被清空，registry 资源统计同步归零。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"old-data")

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    importer.update_zip(v2, iid, restart=False, keep_data=False)

    assert not (data_dir / "app.db").exists()
    resources = registry.get_resources(iid)
    assert resources is not None
    assert resources["data_size_bytes"] == 0
    assert list(data_dir.parent.glob(f"{data_dir.name}.bak-*")) == []


def test_update_keep_data_false_preserves_data_when_registry_sync_fails(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path, monkeypatch
) -> None:
    """BUG-348：keep_data=False 时 data 清空须在 registry 同步成功之后；同步失败应保留 data。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    data_dir = workspace.app_data(iid)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "app.db").write_bytes(b"keep-me")

    original = registry.upsert_from_manifest

    def boom(manifest, **kwargs):
        raise RuntimeError("registry sync boom")

    monkeypatch.setattr(registry, "upsert_from_manifest", boom)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="registry sync boom"):
        importer.update_zip(v2, iid, restart=False, keep_data=False)

    assert (data_dir / "app.db").read_bytes() == b"keep-me"
    # 恢复以便后续清理；此处仅断言回滚路径未提前清空 data
    monkeypatch.setattr(registry, "upsert_from_manifest", original)


def test_update_preserves_path_alias(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """IMP-006 路径别名在更新后保留（别名是用户选择，不从 zip 推导）。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1, path_alias="voiceprint")
    iid = r1.instance_id
    assert r1.manifest.static.routeMode == "name"
    assert r1.manifest.static.routeHost == "voiceprint"

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    result = importer.update_zip(v2, iid, restart=False)
    assert result.manifest.static is not None
    assert result.manifest.static.routeMode == "name"
    assert result.manifest.static.routeHost == "voiceprint"


def test_update_preserves_container_path_alias(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """BUG-385：容器实例路径别名在 import --update 后必须保留。

    别名经 alias set / IMP-014 写入 container.routeHost，不从 zip 推导；
    更新重建 manifest 时若未对称保留，管理页 routeUrl 变空，但 Caddy 片段仍残留。
    """
    v1 = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    assert r1.manifest.runtime == Runtime.DOCKER_COMPOSE

    mpath = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    assert manifest.container is not None
    manifest.container.routeMode = "name"
    manifest.container.routeHost = "prd-review"
    manifest.save(mpath)
    registry.upsert_from_manifest(manifest)

    v2 = _make_zip(
        tmp_path / "api-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    result = importer.update_zip(v2, iid, restart=False)
    assert result.manifest.container is not None
    assert result.manifest.container.routeMode == "name"
    assert result.manifest.container.routeHost == "prd-review"

    reloaded = InstanceManifest.load(mpath)
    assert reloaded.container is not None
    assert reloaded.container.routeMode == "name"
    assert reloaded.container.routeHost == "prd-review"

    row = registry.get_container(iid)
    assert row is not None
    assert row.get("route_host") == "prd-review"
    assert row.get("route_mode") == "name"


def test_update_preserves_hostport_registration(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """更新不触碰 registry 的端口登记（hostPort 复用靠 hosting，登记必须不动）。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id

    registry.upsert_static_site(iid, {"hostPort": 18001})
    assert registry.get_static_site(iid)["host_port"] == 18001

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    importer.update_zip(v2, iid, restart=False)

    assert registry.get_static_site(iid)["host_port"] == 18001


def test_update_preserves_static_enabled_and_timestamps(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-321：--update 必须保留 static.enabled / lastStartedAt / lastHealthCheckAt。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id

    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert manifest.static is not None
    manifest.static.enabled = False
    manifest.lastStartedAt = "2026-01-02T03:04:05Z"
    manifest.lastHealthCheckAt = "2026-01-02T03:05:06Z"
    manifest.desiredState = DesiredState.STOPPED
    manifest.status = Status.STOPPED
    manifest.save(workspace.app_manifest_path(iid))

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    result = importer.update_zip(v2, iid, restart=False)

    assert result.manifest.static is not None
    assert result.manifest.static.enabled is False
    assert result.manifest.lastStartedAt == "2026-01-02T03:04:05Z"
    assert result.manifest.lastHealthCheckAt == "2026-01-02T03:05:06Z"
    reloaded = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert reloaded.static is not None
    assert reloaded.static.enabled is False
    assert reloaded.lastStartedAt == "2026-01-02T03:04:05Z"
    assert reloaded.lastHealthCheckAt == "2026-01-02T03:05:06Z"


def test_update_rollback_restores_port_registry_rows(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path, monkeypatch
) -> None:
    """BUG-323：换入后失败回滚须恢复 static_sites/containers 的 host_port。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    registry.upsert_static_site(iid, {"hostPort": 18077})
    assert registry.get_static_site(iid)["host_port"] == 18077

    from local_webpage_access import importer as importer_mod

    original_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )
    original_save = importer_mod.InstanceManifest.save

    def fail_after_swap(self, path):
        if getattr(self, "sourceZipHash", None) != original_hash:
            # 模拟换入后 registry 已被新 manifest 清掉 hostPort 的中间态
            importer.registry.upsert_static_site(iid, {"hostPort": None})
            raise OSError("manifest write boom")
        return original_save(self, path)

    monkeypatch.setattr(importer_mod.InstanceManifest, "save", fail_after_swap)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    with pytest.raises(ZipImportError, match="manifest write boom"):
        importer.update_zip(v2, iid, restart=False)

    row = registry.get_static_site(iid)
    assert row is not None
    assert row["host_port"] == 18077


def test_update_force_kind_change_preserves_hostport_across_static_to_container(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """强制跨形态更新时，也从旧形态登记里迁移 hostPort。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    registry.upsert_static_site(iid, {"hostPort": 18001})

    container_zip = _make_zip(
        tmp_path / "demo-api.zip",
        {"requirements.txt": "fastapi\n", "main.py": "x = 1"},
    )
    result = importer.update_zip(container_zip, iid, restart=False, force_kind_change=True)

    assert result.manifest.container is not None
    assert result.manifest.container.hostPort == 18001
    row = registry.get_container(iid)
    assert row is not None
    assert row["host_port"] == 18001
    assert registry.get_static_site(iid) is None


def test_update_needs_restart_when_running(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """原 desiredState=running + restart=True → needs_restart=True（不实际重启）。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    _set_desired_running(workspace, iid)

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    result = importer.update_zip(v2, iid, restart=True)
    assert result.was_running is True
    assert result.needs_restart is True
    assert result.needs_rebuild is False

    # restart=False（--no-restart）：即使原 running 也不要求重启
    v3 = _make_static_zip(tmp_path / "demo-v3.zip", "v3")
    result2 = importer.update_zip(v3, iid, restart=False)
    assert result2.was_running is True
    assert result2.needs_restart is False
    assert result2.needs_rebuild is False


def test_update_container_needs_rebuild_not_restart(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """DEV-067 / BUG-787：容器 running 更新 → needs_rebuild=True，且保留 containerId。

    身份必须保留：S2-03 先建后换依赖 containerId 非空判定 operation_kind=
    "rebuild"；清空身份会让随后 rebuild 退化为首次部署路径（旧容器被
    compose down、无 .prev 快照与 :prev 标签可回退）。
    """
    from local_webpage_access.models import InstanceManifest

    v1 = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    # 模拟已部署：落库 containerId
    mpath = workspace.app_manifest_path(iid)
    m = InstanceManifest.load(mpath)
    assert m.container is not None
    m.container.containerId = "old-container-id"
    m.container.imageId = "old-image-id"
    m.save(mpath)
    registry.upsert_from_manifest(m)
    _set_desired_running(workspace, iid)

    v2 = _make_zip(
        tmp_path / "api-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    result = importer.update_zip(v2, iid, restart=True)
    assert result.was_running is True
    assert result.needs_rebuild is True
    assert result.needs_restart is False
    assert result.manifest.container is not None
    assert result.manifest.container.containerId == "old-container-id"
    assert result.manifest.container.imageId == "old-image-id"
    # registry 同步后身份登记仍在（S2-03 rebuild 判定 + 端口复用都依赖它）
    row = registry.get_container(iid)
    assert row is not None
    assert row.get("container_id") == "old-container-id"
    assert row.get("image_id") == "old-image-id"

    # --no-restart：身份同样保留，但不要求立即 rebuild
    v3 = _make_zip(
        tmp_path / "api-v3.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=3\n"},
    )
    result2 = importer.update_zip(v3, iid, restart=False)
    assert result2.needs_rebuild is False
    assert result2.needs_restart is False
    assert result2.manifest.container is not None
    assert result2.manifest.container.containerId == "old-container-id"


def test_update_dry_run_container_reports_needs_rebuild(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-113：dry-run 对 running 容器应预告 needs_rebuild（非 restart）。"""
    v1 = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    _set_desired_running(workspace, iid)

    v2 = _make_zip(
        tmp_path / "api-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    result = importer.update_zip(v2, iid, restart=True, dry_run=True)
    assert result.dry_run is True
    assert result.was_running is True
    assert result.needs_rebuild is True
    assert result.needs_restart is False


def test_cli_import_update_dry_run_says_rebuild_for_container(
    workspace: Workspace,
    registry: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-113：CLI --dry-run 对 running 容器输出将 rebuild，而非 restart。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.config import Config
    from local_webpage_access.importer import Importer
    from local_webpage_access.init_workspace import init_workspace

    init_workspace(workspace.root)
    # init 会新建 registry；复用同一路径重新打开
    registry.close()
    reg = Registry(workspace.db_path)
    reg.open()
    try:
        importer = Importer(workspace, Config(), reg)
        v1 = _make_zip(
            tmp_path / "api.zip",
            {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
        )
        r1 = importer.import_zip(v1)
        iid = r1.instance_id
        _set_desired_running(workspace, iid)

        v2 = _make_zip(
            tmp_path / "api-v2.zip",
            {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
        )
        monkeypatch.chdir(workspace.root)
        result = CliRunner().invoke(
            app,
            ["import", str(v2), "--update", iid, "--dry-run"],
        )
        assert result.exit_code == 0, result.output
        assert "将 rebuild" in result.output
        assert "将 restart" not in result.output
    finally:
        reg.close()


def test_update_dry_run_no_writes(importer: Importer, workspace: Workspace, tmp_path: Path) -> None:
    """--dry-run：不写 current/、不生成 .bak、manifest hash 不变。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    original_body = (workspace.app_current(iid) / "index.html").read_text()

    from local_webpage_access.models import InstanceManifest

    pre_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    result = importer.update_zip(v2, iid, restart=False, dry_run=True)
    assert result.dry_run is True
    assert result.rebuilt is False
    assert result.kind_changed is False

    assert (workspace.app_current(iid) / "index.html").read_text() == original_body
    post_hash = getattr(
        InstanceManifest.load(workspace.app_manifest_path(iid)), "sourceZipHash", None
    )
    assert post_hash == pre_hash
    assert not workspace.app_original_zip(iid).with_suffix(".zip.bak").exists()


def test_update_backs_up_original_zip(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """更新时备份 original.zip → original.zip.bak。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    bak = workspace.app_original_zip(iid).with_suffix(".zip.bak")
    assert not bak.exists()

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    importer.update_zip(v2, iid, restart=False)
    assert bak.is_file()
    # .bak 内容是旧 zip（v1）的二进制
    assert bak.read_bytes() == v1.read_bytes()


def test_update_nonexistent_instance_errors(importer: Importer, tmp_path: Path) -> None:
    """更新不存在的实例 → 报错并建议去掉 --update。"""
    zip_path = _make_static_zip(tmp_path / "demo.zip", "v1")
    with pytest.raises(ZipImportError, match="不存在"):
        importer.update_zip(zip_path, "no-such-id", restart=False)


def test_update_event_recorded(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """更新成功后 registry 写入 update 事件。"""
    v1 = _make_static_zip(tmp_path / "demo.zip", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id

    v2 = _make_static_zip(tmp_path / "demo-v2.zip", "v2")
    importer.update_zip(v2, iid, restart=False)

    events = registry.list_events(iid)
    update_events = [e for e in events if e.get("event_type") == "update"]
    assert update_events, "应至少记录一条 update 事件"
    msg = update_events[-1].get("message", "")
    assert "sha256" in msg or "已更新" in msg


def test_kind_changed_helper() -> None:
    """_kind_changed：pending 不算变化；kind/runtime 不同算变化。"""
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import InstanceManifest, Kind, Runtime
    from local_webpage_access.scanner import DetectionResult

    m = InstanceManifest(
        id="x",
        name="x",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
    )
    # pending（未识别）→ 不算变化
    pending_dr = DetectionResult(form="未知", pending=True, notes=["未识别"])
    assert Importer._kind_changed(m, pending_dr) is False

    # static → static：不变
    same_dr = DetectionResult(
        form="静态站点",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
    )
    assert Importer._kind_changed(m, same_dr) is False

    # static → docker（python）：变化
    diff_dr = DetectionResult(
        form="后端容器",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
    )
    assert Importer._kind_changed(m, diff_dr) is True

    # BUG-180：容器实例 + pending（未识别）zip → 判为形态变化。
    # 否则 pending 草稿会把运行中容器改写成 static、删 containers 登记却不停容器，孤儿化。
    from local_webpage_access.models import ContainerConfig

    container_m = InstanceManifest(
        id="c",
        name="c",
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        container=ContainerConfig(
            projectName="c",
            internalPort=5000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
    )
    assert Importer._kind_changed(container_m, pending_dr) is True


# ---- IMP-018：build_manifest 注入资源档位限制 ------------------------------


def test_build_manifest_injects_profile_limits(workspace: Workspace) -> None:
    """IMP-018：medium 档位 → container.resourceLimits = 1g/1.5。"""
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.models import EntryConfig, ResourceProfile
    from local_webpage_access.scanner import DetectionResult

    detection = DetectionResult(
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.MEDIUM,
        internalPort=8000,
        entry=EntryConfig(install="pip install -r requirements.txt", start="uvicorn main:app"),
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id="api",
        display_name="api",
        detection=detection,
        workspace=workspace,
    )
    assert manifest.container is not None
    assert manifest.container.resourceLimits.memory == "1g"
    assert manifest.container.resourceLimits.cpus == "1.5"


def test_build_manifest_small_profile_uses_small_limits(workspace: Workspace) -> None:
    """IMP-018：small 档位 → 256m/0.5（不再是恒定默认 512m）。"""
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.models import EntryConfig, ResourceProfile
    from local_webpage_access.scanner import DetectionResult

    detection = DetectionResult(
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        internalPort=8000,
        entry=EntryConfig(install="pip install -r requirements.txt", start="uvicorn main:app"),
        confidence="high",
    )
    manifest = build_manifest_from_detection(
        instance_id="api",
        display_name="api",
        detection=detection,
        workspace=workspace,
    )
    assert manifest.container.resourceLimits.memory == "256m"


def test_build_manifest_plan_failure_fails_closed(workspace: Workspace, monkeypatch) -> None:
    """BUG-501：generate_plans 失败时容器后端应标记 pending（失败封闭），
    不得退回 servesUi-only 契约导致首页 200 假绿。"""
    from local_webpage_access import candidate_generator
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.models import EntryConfig, ProjectEvidence, ResourceProfile
    from local_webpage_access.scanner import DetectionResult

    detection = DetectionResult(
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        internalPort=8000,
        entry=EntryConfig(
            install="pip install -r requirements.txt",
            start="uvicorn main:app",
        ),
        confidence="high",
        evidence=ProjectEvidence(root="."),
    )

    def boom(evidence):
        raise RuntimeError("plan generation boom")

    monkeypatch.setattr(candidate_generator, "generate_plans", boom)
    manifest = build_manifest_from_detection(
        instance_id="api",
        display_name="api",
        detection=detection,
        workspace=workspace,
    )
    assert manifest.status == Status.PENDING
    assert manifest.capabilityContract is None


def test_build_manifest_empty_plans_fails_closed(workspace: Workspace, tmp_path: Path) -> None:
    """BUG-505：scanner 识别为容器（如 manage.py 无 Django 依赖）但候选层
    计划为空时，manifest 应 pending（失败封闭），不得 STOPPED + servesUi-only 假绿。"""
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.scanner import Scanner

    (tmp_path / "manage.py").write_text("#!/usr/bin/env python\n")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="x"\nversion="0.1"\ndependencies=[]\n'
    )
    detection = Scanner().detect(tmp_path)
    assert detection.runtime == Runtime.DOCKER_COMPOSE
    assert detection.pending is False  # 扫描层识别成功

    manifest = build_manifest_from_detection(
        instance_id="dj",
        display_name="dj",
        detection=detection,
        workspace=workspace,
    )
    assert manifest.status == Status.PENDING
    assert manifest.capabilityContract is None
    assert detection.pending is True
    assert any("计划为空" in n for n in detection.notes)


# ---- IMP-015：导入检测 .env.example 登记事件 ------------------------------


def test_import_env_example_records_event(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """IMP-015：zip 含 .env.example → 导入后登记 env_example_detected 事件。"""
    zip_path = _make_zip(
        tmp_path / "demo.zip",
        {
            "requirements.txt": "fastapi\n",
            ".env.example": "API_KEY=changeme\n",
        },
    )
    result = importer.import_zip(zip_path)
    events = importer.registry.list_events(result.instance_id)
    types = [e.get("event_type") for e in events]
    assert "env_example_detected" in types


# ---- CHK-178：路径别名与 builtin 后端 / 重扫保留 --------------------------


@pytest.fixture()
def builtin_importer(workspace: Workspace, registry: Registry) -> Importer:
    """强制 builtin 后端的导入器（模拟 Caddy 不可用降级）。"""
    return Importer(workspace, Config(staticGateway="builtin"), registry)


def test_import_path_alias_rejected_on_builtin_backend(
    builtin_importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """CHK-178/P2：builtin 后端无统一别名入口，导入期应拒绝 --path-alias。

    否则写出 routeMode=name/routeHost 但实际访问不到（CLI 还会展示假 URL）。
    与运行时 set_instance_path_alias 的 builtin 拦截（path_alias.py）对称。
    """
    zip_path = _make_static_zip(tmp_path / "demo.zip")
    with pytest.raises(RecognitionError, match="Caddy"):
        builtin_importer.import_zip(zip_path, path_alias="voiceprint")
    # 拒绝在写盘前 → 不应留下半成品实例目录
    assert not workspace.app_dir("demo").exists()


def test_import_path_alias_rejected_on_builtin_container(
    builtin_importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """CHK-178/P2：容器实例在 builtin 后端同样拒绝 --path-alias。"""
    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n"},
    )
    with pytest.raises(RecognitionError, match="Caddy"):
        builtin_importer.import_zip(zip_path, path_alias="api-alias")
    assert not workspace.app_dir("api").exists()


def test_rescan_preserves_static_path_alias(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """CHK-178/P2：``lwa scan`` 重扫静态实例不得清空已配置的路径别名。

    复现：import --path-alias → apply_detection_to_manifest 重建 manifest 时
    未透传 path_alias，routeMode/name + routeHost 被重置为 port/None。
    """
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_static_zip(tmp_path / "demo.zip")
    r1 = importer.import_zip(zip_path, path_alias="voiceprint")
    iid = r1.instance_id
    assert r1.manifest.static.routeMode == "name"
    assert r1.manifest.static.routeHost == "voiceprint"

    # 模拟 lwa scan：重新扫描并应用
    scanner = Scanner()
    current_dir = workspace.app_current(iid)
    detection = scanner.detect(current_dir)
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    fresh = apply_detection_to_manifest(manifest, detection, workspace)
    assert fresh.static is not None
    assert fresh.static.routeMode == "name"
    assert fresh.static.routeHost == "voiceprint"


def test_rescan_preserves_container_path_alias(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """CHK-178/P2：``lwa scan`` 重扫容器实例同样保留路径别名（IMP-014）。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(zip_path, path_alias="prd-review")
    iid = r1.instance_id
    assert r1.manifest.runtime == Runtime.DOCKER_COMPOSE
    assert r1.manifest.container.routeMode == "name"
    assert r1.manifest.container.routeHost == "prd-review"

    scanner = Scanner()
    current_dir = workspace.app_current(iid)
    detection = scanner.detect(current_dir)
    manifest = InstanceManifest.load(workspace.app_manifest_path(iid))
    fresh = apply_detection_to_manifest(manifest, detection, workspace)
    assert fresh.container is not None
    assert fresh.container.routeMode == "name"
    assert fresh.container.routeHost == "prd-review"


def test_rescan_preserves_build_env(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """DEV-132：``lwa scan`` / import --update 重建 manifest 不得清空 buildEnv。

    复现口径：entry.build 烤入 VITE_BASE 的老方案在 --update 后被重置（entry
    不透传），别名实例 rebuild 白屏；buildEnv 作为保留清单成员须存活。
    """
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_static_zip(tmp_path / "demo.zip")
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id
    assert r1.manifest.buildEnv is None  # 新导入默认不设（不误导用户改字段）

    # 用户显式配置构建环境变量后重扫
    mpath = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.buildEnv = {"VITE_BASE": "/voiceprint/"}
    manifest.buildBaseFromAlias = True
    manifest.redundancyAcknowledged = True
    manifest.save(mpath)

    scanner = Scanner()
    detection = scanner.detect(workspace.app_current(iid))
    fresh = apply_detection_to_manifest(manifest, detection, workspace)
    assert fresh.buildEnv == {"VITE_BASE": "/voiceprint/"}
    assert fresh.buildBaseFromAlias is True
    assert fresh.redundancyAcknowledged is True
    # 深拷贝：与旧 manifest 不共享可变结构
    fresh.buildEnv["VITE_BASE"] = "/mutated/"
    assert manifest.buildEnv == {"VITE_BASE": "/voiceprint/"}


def test_rescan_preserves_external_lan_observation(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """同形态重扫不得丢掉 externalLanObservation；是否失效由读取时的指纹判断。"""
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_static_zip(tmp_path / "demo.zip")
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id
    observation = {
        "vantage": "lan-client",
        "protocol": "http",
        "evidence": "page",
        "observedAt": "2026-10-22T08:00:00Z",
        "fingerprint": "nat|172.22.148.94|10.180.105.74",
        "statusCode": 200,
        "url": "http://10.180.105.74:18000",
    }
    mpath = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.network.externalLanObservation = observation
    manifest.save(mpath)

    detection = Scanner().detect(workspace.app_current(iid))
    fresh = apply_detection_to_manifest(manifest, detection, workspace)
    assert fresh.network.externalLanObservation is not None
    assert fresh.network.externalLanObservation["url"] == observation["url"]
    assert fresh.network.externalLanObservation["observedAt"] == observation["observedAt"]
    assert fresh.network.externalLanObservation["fingerprint"] == observation["fingerprint"]
    fresh.network.externalLanObservation["url"] = "http://10.180.105.74:1"
    assert manifest.network.externalLanObservation["url"] == observation["url"]


# ---- BUG-469：import --path-alias 不得绕过绝对 SPA 资源硬守卫 --------------


def test_import_path_alias_rejects_absolute_spa_assets(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """BUG-469：import --path-alias 须执行与 set_instance_path_alias 同等的硬守卫。

    入口 HTML 含 ``/assets/...`` 时不得写出 routeMode=name/routeHost，
    否则用户可绕过设别名门禁，首次启动仍生成不可用别名路由。
    """
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    zip_path = _make_zip(
        tmp_path / "spa.zip",
        {
            "index.html": (
                "<!doctype html><html><head>"
                '<script type="module" src="/assets/app.js"></script>'
                "</head><body>spa</body></html>"
            ),
            "assets/app.js": "console.log(1);",
        },
    )
    with pytest.raises(RecognitionError, match="绝对路径资源|白屏|IMP-023"):
        importer.import_zip(zip_path, path_alias="broken-spa")
    assert not workspace.app_dir("spa").exists()


def test_import_path_alias_allows_relative_spa_assets(
    importer: Importer, workspace: Workspace, tmp_path: Path, monkeypatch
) -> None:
    """相对资源路径的 SPA 仍允许 import --path-alias。"""
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway.detect_backend",
        lambda self: "caddy",
    )
    zip_path = _make_zip(
        tmp_path / "ok-spa.zip",
        {
            "index.html": (
                "<!doctype html><html><head>"
                '<script type="module" src="./assets/app.js"></script>'
                "</head><body>spa</body></html>"
            ),
            "assets/app.js": "console.log(1);",
        },
    )
    result = importer.import_zip(zip_path, path_alias="ok-spa")
    assert result.manifest.static is not None
    assert result.manifest.static.routeMode == "name"
    assert result.manifest.static.routeHost == "ok-spa"


# ---- issue #12：源 .env 检测登记事件 ----------------------------------------


def test_import_source_env_records_event(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #12：zip 含 .env -> 导入后登记 env_detected 事件（不静默吞掉）。"""
    zip_path = _make_zip(
        tmp_path / "demo-env.zip",
        {
            "requirements.txt": "fastapi\n",
            ".env": "SECRET_TOKEN=abc\n",
        },
    )
    result = importer.import_zip(zip_path)
    events = importer.registry.list_events(result.instance_id)
    matched = [e for e in events if e.get("event_type") == "env_detected"]
    assert len(matched) == 1
    assert ".env.local" in matched[0].get("message", "")
    # 事件里绝不携带值，只描述迁移路径。
    assert "abc" not in matched[0].get("message", "")


def test_import_no_source_env_no_event(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #12 反例：无源 .env 时不登记 env_detected。"""
    zip_path = _make_zip(
        tmp_path / "demo-noenv.zip",
        {"requirements.txt": "fastapi\n"},
    )
    result = importer.import_zip(zip_path)
    events = importer.registry.list_events(result.instance_id)
    types = [e.get("event_type") for e in events]
    assert "env_detected" not in types


# ---- BUG-591：sourceSubdir 项目的 .env 检测 ---------------------------------


def test_import_subdir_env_records_event(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-591：sourceSubdir 项目内（如 backend/）的 .env 不得静默失效。

    复现：.dockerignore 用 ``**/.env`` 排除所有层级 .env，但导入检测只查
    current/.env 根目录；backend/.env 被静默排除、无任何警告。修复后应登记
    env_detected 事件且消息含相对路径 backend/.env。
    """
    zip_path = _make_zip(
        tmp_path / "mono.zip",
        {
            # 根级文件避免 zip 单层根目录被拍平（backend/ 保持为子目录）
            "README.md": "# mono\n",
            "backend/requirements.txt": "flask\n",
            "backend/app.py": "app = None\n",
            "backend/.env": "SECRET_TOKEN=abc\n",
        },
    )
    result = importer.import_zip(zip_path)
    assert result.manifest.sourceSubdir == "backend"
    events = importer.registry.list_events(result.instance_id)
    matched = [e for e in events if e.get("event_type") == "env_detected"]
    assert len(matched) == 1
    message = matched[0].get("message", "")
    assert "backend/.env" in message
    assert ".env.local" in message
    # 事件里绝不携带值，只描述迁移路径。
    assert "abc" not in message


def test_import_root_and_subdir_env_record_two_events(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-591：根目录与子目录同时有 .env 时两处都应登记（含各自相对路径）。"""
    zip_path = _make_zip(
        tmp_path / "mono2.zip",
        {
            # 根级文件避免 zip 单层根目录被拍平（backend/ 保持为子目录）
            "README.md": "# mono\n",
            "backend/requirements.txt": "flask\n",
            "backend/app.py": "app = None\n",
            ".env": "ROOT_TOKEN=root\n",
            "backend/.env": "SUB_TOKEN=sub\n",
        },
    )
    result = importer.import_zip(zip_path)
    events = importer.registry.list_events(result.instance_id)
    matched = [e for e in events if e.get("event_type") == "env_detected"]
    assert len(matched) == 2
    messages = [e.get("message", "") for e in matched]
    assert any("backend/.env" in m for m in messages)
    assert any("backend/.env" not in m for m in messages)


# ---- BUG-584：重扫/更新不得清空 verificationOverrides -----------------------


def _set_probe_overrides(manifest: InstanceManifest, manifest_path: Path) -> dict:
    """模拟 lwa probe set：写入覆盖层并落盘，返回覆盖层原文。"""
    from local_webpage_access.verification_config import set_verification_overrides

    overrides = {
        "probes": [{"path": "/ready", "expectedStatus": 200}],
        "disableAutoProbes": True,
    }
    set_verification_overrides(manifest, copy.deepcopy(overrides))
    manifest.save(manifest_path)
    return overrides


def _assert_probe_overrides(manifest: InstanceManifest) -> None:
    from local_webpage_access.verification_config import get_verification_overrides

    ov = get_verification_overrides(manifest)
    assert ov.get("disableAutoProbes") is True
    assert [p.get("path") for p in ov.get("probes") or []] == ["/ready"]


def test_rescan_preserves_verification_overrides(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-584：``lwa scan`` 重扫不得清空用户配置的 verificationOverrides。

    复现：apply_detection_to_manifest 重建 manifest 时未透传
    verificationOverrides，fresh.verificationOverrides = None。
    """
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id
    manifest_path = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(manifest_path)
    _set_probe_overrides(manifest, manifest_path)

    # 模拟 lwa scan：重新扫描并应用
    scanner = Scanner()
    detection = scanner.detect(workspace.app_current(iid))
    fresh = apply_detection_to_manifest(manifest, detection, workspace)
    assert fresh.verificationOverrides is not None
    _assert_probe_overrides(fresh)
    # 深拷贝隔离：改 fresh 不得影响旧 manifest 的覆盖层
    fresh_ov = fresh.verificationOverrides
    assert isinstance(fresh_ov, dict)
    fresh_ov["disableAutoProbes"] = False
    _assert_probe_overrides(manifest)


def test_update_zip_preserves_verification_overrides(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-584：``import --update`` 重建 manifest 不得清空 verificationOverrides。"""
    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id
    manifest_path = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(manifest_path)
    _set_probe_overrides(manifest, manifest_path)

    zip_v2 = _make_zip(
        tmp_path / "api-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    result = importer.update_zip(zip_v2, iid, restart=False)
    assert result.manifest.verificationOverrides is not None
    _assert_probe_overrides(result.manifest)
    # 落盘 manifest 同样保留
    saved = InstanceManifest.load(manifest_path)
    _assert_probe_overrides(saved)


# ---- issue #19：更新后 discovered 健康探针不得降级 ---------------------------


def _make_fastapi_zip(zip_path: Path, route_path: str, body_marker: str) -> Path:
    """构造带健康路由声明的 FastAPI 包（扫描层可识别 + 探针层可发现）。"""
    return _make_zip(
        zip_path,
        {
            "requirements.txt": "fastapi\nuvicorn\n",
            "main.py": (
                "from fastapi import FastAPI\n"
                "app = FastAPI()\n\n"
                f'@app.get("{route_path}")\n'
                "def health():\n"
                f'    return {{"ok": "{body_marker}"}}\n'
            ),
        },
    )


def _contract_probes(manifest: InstanceManifest) -> list[dict]:
    """取 manifest 选中计划的 requiredProbes（list[dict]）。"""
    contract = manifest.capabilityContract or {}
    return list(contract.get("requiredProbes") or [])


def test_update_zip_keeps_discovered_health_probe(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #19：``import --update`` 后 /api/health 仍为 source=discovered。

    复现根因：更新管线先把 staging 原子改名成 current、再调
    apply_detection_to_manifest 生成部署计划；此时 detection.evidence.root
    仍指向已不存在的 ``current.new``，_discover_health_probes 静默返回空，
    契约降级为 guessed /health。对 current/ 重新扫描则立即得到 discovered。
    """
    v1 = _make_fastapi_zip(tmp_path / "api.zip", "/api/health", "v1")
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    # 基线：首导即 discovered /api/health（无 guessed 混入）
    probes1 = _contract_probes(r1.manifest)
    discovered1 = [p for p in probes1 if p["source"] == "discovered"]
    assert [(p["path"], p["method"]) for p in discovered1] == [("/api/health", "GET")]

    v2 = _make_fastapi_zip(tmp_path / "api-v2.zip", "/api/health", "v2")
    result = importer.update_zip(v2, iid, restart=False)

    probes2 = _contract_probes(result.manifest)
    discovered2 = [p for p in probes2 if p["source"] == "discovered"]
    assert [(p["path"], p["method"]) for p in discovered2] == [("/api/health", "GET")]
    # 不再回退到 guessed /health（guessed 只在无发现时作为诊断保留）
    guessed = [p for p in probes2 if p["source"] == "guessed"]
    assert guessed == []
    # 落盘 manifest 与内存一致
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert _contract_probes(saved) == probes2


def test_update_zip_refreshes_probe_on_endpoint_change(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #19：新版本把 /api/health 改成 /ready 时，契约只保留新端点。"""
    v1 = _make_fastapi_zip(tmp_path / "api.zip", "/api/health", "v1")
    iid = importer.import_zip(v1).instance_id

    v2 = _make_fastapi_zip(tmp_path / "api-v2.zip", "/ready", "v2")
    result = importer.update_zip(v2, iid, restart=False)

    probes = _contract_probes(result.manifest)
    discovered = [p for p in probes if p["source"] == "discovered"]
    assert [p["path"] for p in discovered] == ["/ready"]
    # 旧端点不得残留
    assert all("/api/health" != p["path"] for p in probes)


def test_update_zip_discovered_probe_with_overrides_preserved(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #19：discovered 探针与 verificationOverrides 在同一次更新中并存保留。"""
    v1 = _make_fastapi_zip(tmp_path / "api.zip", "/api/health", "v1")
    iid = importer.import_zip(v1).instance_id
    manifest_path = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(manifest_path)
    _set_probe_overrides(manifest, manifest_path)

    v2 = _make_fastapi_zip(tmp_path / "api-v2.zip", "/api/health", "v2")
    result = importer.update_zip(v2, iid, restart=False)

    # 探针不降级
    probes = _contract_probes(result.manifest)
    assert [p["path"] for p in probes if p["source"] == "discovered"] == ["/api/health"]
    # 覆盖层仍保留（BUG-584 与 issue #19 组合场景）
    _assert_probe_overrides(result.manifest)


def test_discover_health_probes_warns_on_missing_root(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """issue #19：扫描根不存在时必须留 WARNING（含路径），不得静默返回空。

    不依赖全局 logging 配置：setup_logging 会把 ``local_webpage_access`` 父
    logger 的 propagate 置 False 并跨测试残留，caplog 的 handler 挂在 root，
    故必须把 handler 直接加到 candidate_generator 子 logger 上（项目惯例，
    见 test_lifecycle.test_remove_writes_stage_orphan_events）。
    """
    import logging

    from local_webpage_access.candidate_generator import (
        DeploymentCandidate,
        _discover_health_probes,
        log as cg_log,
    )
    from local_webpage_access.models import ProjectEvidence

    missing_root = tmp_path / "gone" / "current.new"
    evidence = ProjectEvidence(root=str(missing_root))
    backend = DeploymentCandidate(
        kind="python",
        runtime="docker_compose",
        servingMode="container",
        form="backend-container",
    )

    cg_log.addHandler(caplog.handler)
    orig_level = cg_log.level
    cg_log.setLevel(logging.WARNING)
    try:
        probes = _discover_health_probes(evidence, backend)
    finally:
        cg_log.removeHandler(caplog.handler)
        cg_log.setLevel(orig_level)

    assert probes == []
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert any(str(missing_root) in r.getMessage() for r in warnings), (
        "缺失扫描根应记录含路径的 WARNING"
    )


# ---- issue #23：scan / import --update 重建不得清空 buildHooks / preStart ----


def test_rescan_preserves_build_hooks_and_prestart(
    importer: Importer, workspace: Workspace, tmp_path: Path
) -> None:
    """issue #23：lwa scan 经 apply_detection_to_manifest 不得清空钩子。

    git 源更新同样经 apply_detection（再汇入 _update_zip_locked），本断言覆盖
    共用入口；zip --update 另见 test_update_preserves_build_hooks_and_prestart。
    """
    from local_webpage_access.importer import apply_detection_to_manifest
    from local_webpage_access.scanner import Scanner

    zip_path = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(zip_path)
    iid = r1.instance_id
    mpath = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.buildHooks = ["chown -R 1000:1000 /app/runtime"]
    manifest.preStart = "echo hi"
    manifest.hostBuild = "cd frontend && npm run build"
    manifest.systemDeps = ["ffmpeg"]
    manifest.desiredAlias = "funasr-workbench"
    manifest.aliasLiveVerifiedAt = "2026-09-15T15:23:00Z"
    manifest.aliasLiveVerifiedFor = "funasr-workbench"
    manifest.consecutiveReconcileFailures = 3
    manifest.reconcileCircuitManual = True
    manifest.save(mpath)

    scanner = Scanner()
    detection = scanner.detect(workspace.app_current(iid))
    fresh = apply_detection_to_manifest(
        InstanceManifest.load(mpath), detection, workspace
    )
    assert fresh.buildHooks == ["chown -R 1000:1000 /app/runtime"]
    assert fresh.preStart == "echo hi"
    assert fresh.hostBuild == "cd frontend && npm run build"
    assert fresh.systemDeps == ["ffmpeg"]
    assert fresh.desiredAlias == "funasr-workbench"
    assert fresh.aliasLiveVerifiedFor == "funasr-workbench"
    assert fresh.consecutiveReconcileFailures == 3
    assert fresh.reconcileCircuitManual is True


def test_update_preserves_build_hooks_and_prestart(
    importer: Importer, workspace: Workspace, registry: Registry, tmp_path: Path
) -> None:
    """issue #23：import --update（及 git/folder 汇入的 _update_zip_locked）保留钩子。"""
    v1 = _make_zip(
        tmp_path / "api.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=1\n"},
    )
    r1 = importer.import_zip(v1)
    iid = r1.instance_id
    mpath = workspace.app_manifest_path(iid)
    manifest = InstanceManifest.load(mpath)
    manifest.buildHooks = ["chown -R 1000:1000 /app/runtime"]
    manifest.preStart = "echo hi"
    manifest.hostBuild = "cd frontend && npm run build"
    manifest.save(mpath)
    registry.upsert_from_manifest(manifest)

    v2 = _make_zip(
        tmp_path / "api-v2.zip",
        {"requirements.txt": "fastapi\nuvicorn\n", "main.py": "app=2\n"},
    )
    result = importer.update_zip(v2, iid, restart=False)
    assert result.manifest.buildHooks == ["chown -R 1000:1000 /app/runtime"]
    assert result.manifest.preStart == "echo hi"
    assert result.manifest.hostBuild == "cd frontend && npm run build"
    reloaded = InstanceManifest.load(mpath)
    assert reloaded.buildHooks == ["chown -R 1000:1000 /app/runtime"]
    assert reloaded.preStart == "echo hi"
    assert reloaded.hostBuild == "cd frontend && npm run build"


# ---- merged from test_issue154_env_record.py ----

IID = "api"
GOOD = "API_KEY=secret-1\nMODE=\"prod\"\n# comment\nexport REGION=eu\n"


def _env_local(workspace):
    return workspace.app_env_local_path(IID)


def _good_dir(workspace):
    return workspace.app_docker(IID) / rebuild_txn.LAST_GOOD_DIRNAME


def _seed_v2_legacy(workspace, registry, config, env_text: str | None = GOOD):
    """V0.9.14 形态：v2 指纹、无 .env-good、.env.local 存在。"""
    manifest = _baseline__issue154_env_record(workspace, registry, config)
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


# ---- merged from test_issue157_error_paths.py ----

def test_permission_error_still_calls_single_process_kill(monkeypatch) -> None:
    class Proc:
        pid = 4321
        killed = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    proc = Proc()
    monkeypatch.setattr(build_process.os, "getpgid", lambda pid: 99)
    monkeypatch.setattr(build_process.os, "killpg", lambda *args: (_ for _ in ()).throw(PermissionError("denied")))
    monkeypatch.setattr(build_process.sys, "platform", "linux")
    build_process.kill_process_tree(proc, grace_seconds=0)
    assert proc.killed is True


def test_launchd_disable_requires_final_unloaded(monkeypatch) -> None:
    backend = MacLaunchdBackend()
    monkeypatch.setattr(backend, "is_enabled", lambda name, runner: False)
    monkeypatch.setattr(backend, "is_loaded", lambda name, runner: True)
    def runner(cmd, **kwargs):
        return CompletedProcess(cmd, 0, "", "")

    _outcomes, ok = backend.disable("manager", runner)
    assert ok is False


def test_import_activity_closes_fd_when_lock_setup_fails(workspace: Workspace, monkeypatch) -> None:
    closed: list[int] = []
    monkeypatch.setattr(
        "local_webpage_access.import_activity.ensure_lockable",
        lambda fd: (_ for _ in ()).throw(OSError("read-only")),
    )
    monkeypatch.setattr(
        "local_webpage_access.import_activity.os.close",
        lambda fd: closed.append(fd),
    )
    with pytest.raises(OSError, match="read-only"):
        with import_activity_lock(workspace):
            pass
    assert len(closed) == 1


def test_static_status_falls_back_to_http_when_pid_read_fails(workspace, registry, config, monkeypatch) -> None:
    iid = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
    )
    registry.upsert_from_manifest(manifest)
    registry.upsert_static_site(iid, {"enabled": True, "hostPort": 18000})
    pid_path = workspace.run / f"static-{iid}.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("123", encoding="utf-8")
    original_read = Path.read_text

    def fail_pid_read(self, *args, **kwargs):
        if self == pid_path:
            raise PermissionError("denied")
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_pid_read)
    monkeypatch.setattr(StaticGateway, "health_check", lambda self, port: True)
    assert _observe_static_status(workspace, config, registry, iid) == Status.RUNNING


def test_gateway_log_keeps_previous_pid(workspace, config, _fake_gateway_fixture, caplog) -> None:  # noqa: F811
    write_state(workspace, GatewayState(enabled=True, pid=123, started_at="old", port=8080))
    _fake_gateway_fixture["pid"] = 999
    _fake_gateway_fixture["admin_alive"] = True
    workspace.run.mkdir(parents=True, exist_ok=True)
    (workspace.run / "caddy.pid").write_text("999", encoding="utf-8")
    with caplog.at_level(logging.INFO):
        start_gateway(workspace, config)
    assert "json pid=123，live pid=999" in caplog.text


def test_doctor_allows_empty_entry_port_set(workspace, monkeypatch) -> None:
    config = Config(staticGateway="caddy", staticGatewayPort=None, gatewayTls="off")
    gateway = StaticGateway(workspace, config)
    pid_path = gateway.caddy_pid_path()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("123", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.doctor._list_listeners", lambda port: [("caddy", "123")])
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
    result = check_port_contention(workspace, config)
    assert result.status == STATUS_OK


def test_stop_gateway_failure_preserves_pid(workspace, config, _fake_gateway_fixture) -> None:  # noqa: F811
    write_state(workspace, GatewayState(enabled=True, pid=12345, started_at="old", port=8080))
    _fake_gateway_fixture["backend"] = "builtin"
    _fake_gateway_fixture["admin_alive"] = True
    _fake_gateway_fixture["stop_ok"] = False
    assert stop_gateway(workspace, config) is False
    state = read_state(workspace)
    assert state is not None
    assert state.enabled is False
    assert state.pid == 12345


def test_atomic_write_failure_preserves_previous_file(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    monkeypatch.setattr("local_webpage_access.atomic_io.os.replace", lambda *args: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError, match="full"):
        atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    monkeypatch.undo()
    atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "new"


# ---- merged from test_issue157_followup.py ----

def _zip(path: Path, body: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("index.html", body)
    return path


def test_retry_restores_old_current_instead_of_deleting_it(workspace, registry, monkeypatch) -> None:
    importer = Importer(workspace, Config(), registry)
    iid = importer.import_zip(_zip(workspace.root / "v1.zip", "v1")).instance_id
    from local_webpage_access import importer as importer_mod

    original_save = importer_mod.InstanceManifest.save
    original_hash = InstanceManifest.load(workspace.app_manifest_path(iid)).sourceZipHash
    original_replace = importer_mod.os.replace

    def fail_manifest(self, path):
        if self.sourceZipHash != original_hash:
            raise OSError("manifest failed")
        return original_save(self, path)

    def fail_rollback(src, dst):
        if str(src).endswith("current.old"):
            raise OSError("rollback failed")
        return original_replace(src, dst)

    monkeypatch.setattr(importer_mod.InstanceManifest, "save", fail_manifest)
    monkeypatch.setattr(importer_mod.os, "replace", fail_rollback)
    with pytest.raises(ZipImportError):
        importer.update_zip(_zip(workspace.root / "v2.zip", "v2"), iid, restart=False)
    assert not workspace.app_current(iid).exists()
    assert (workspace.app_current(iid).parent / "current.old" / "index.html").read_text() == "v1"

    monkeypatch.undo()
    monkeypatch.setattr(
        importer_mod.Scanner,
        "detect",
        lambda self, path: (_ for _ in ()).throw(RuntimeError("second scan failed")),
    )
    with pytest.raises(ZipImportError, match="second scan failed"):
        importer.update_zip(_zip(workspace.root / "v3.zip", "v3"), iid, restart=False)
    assert (workspace.app_current(iid) / "index.html").read_text() == "v1"


def test_container_compensation_fails_closed_when_http_passes_without_new_id(
    workspace, registry, monkeypatch
) -> None:
    iid = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="old-container",
            imageId="old-image",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    _clear_container_identity(workspace, manifest)

    class FakeRuntime:
        def down(self, _iid):
            return None

        def up(self, _iid):
            return None

        def container_id(self, _iid):
            return None

        def image_id(self, _iid):
            return None

    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_generated", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_last_good_env", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_previous_image_tag", lambda manifest: None)
    monkeypatch.setattr("local_webpage_access.hosting._wait_for_http", lambda port: True)
    monkeypatch.setattr("local_webpage_access.hosting.time.sleep", lambda _s: None)
    with pytest.raises(HostingError, match="回滚未完成"):
        _compensate_build_first(workspace, registry, FakeRuntime(), manifest, 18000, 1, RuntimeError("boom"))
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.status == Status.FAILED
    assert saved.container.containerId is None
    assert saved.container.imageId is None
    assert "无法确认新容器 ID" in (saved.lastError or "")


def test_container_compensation_allows_delayed_container_id(
    workspace, registry, monkeypatch
) -> None:
    iid = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="old-container",
            imageId="old-image",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    _clear_container_identity(workspace, manifest)

    class DelayedRuntime:
        def __init__(self):
            self.lookups = 0

        def down(self, _iid):
            return None

        def up(self, _iid):
            return None

        def container_id(self, _iid):
            self.lookups += 1
            return "new-container" if self.lookups >= 4 else None

        def image_id(self, _iid):
            return "new-image"

    runtime = DelayedRuntime()
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_generated", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_last_good_env", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_previous_image_tag", lambda manifest: None)
    monkeypatch.setattr("local_webpage_access.hosting._wait_for_http", lambda port: True)
    monkeypatch.setattr("local_webpage_access.hosting.time.sleep", lambda _s: None)
    with pytest.raises(HostingError, match="恢复服务"):
        _compensate_build_first(workspace, registry, runtime, manifest, 18000, 1, RuntimeError("boom"))
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.status == Status.RUNNING
    assert saved.container.containerId == "new-container"
    assert saved.container.imageId == "new-image"
    assert runtime.lookups == 4


def test_container_compensation_keeps_old_image_when_new_image_missing(
    workspace, registry, monkeypatch
) -> None:
    """身份尚未清空时，新 imageId 拿不到不得把旧值覆盖成 None。"""
    iid = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="old-container",
            imageId="old-image",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)

    class FakeRuntime:
        def down(self, _iid):
            return None

        def up(self, _iid):
            return None

        def container_id(self, _iid):
            return "new-container"

        def image_id(self, _iid):
            return None

    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_generated", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_last_good_env", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_previous_image_tag", lambda manifest: None)
    monkeypatch.setattr("local_webpage_access.hosting._wait_for_http", lambda port: True)
    monkeypatch.setattr("local_webpage_access.hosting.time.sleep", lambda _s: None)
    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        _compensate_build_first(workspace, registry, FakeRuntime(), manifest, 18000, 1, RuntimeError("boom"))
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.status == Status.RUNNING
    assert saved.container.containerId == "new-container"
    assert saved.container.imageId == "old-image"


def test_sync_cleanup_failure_keeps_committed_tree(tmp_path: Path, monkeypatch) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "new.txt").write_text("new", encoding="utf-8")
    (dst / "old.txt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        "local_webpage_access.hosting._remove_path",
        lambda path: (_ for _ in ()).throw(OSError("cleanup denied")),
    )
    sync_dir(src, dst)
    assert (dst / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (dst / "old.txt").exists()


def test_refresh_lock_contention_skips_instance(workspace, registry, config, monkeypatch) -> None:
    from tests.scripts.test_access import _seed_static

    _seed_static(workspace, registry, "demo")
    monkeypatch.setattr("local_webpage_access.access.resolve_lan_ip", lambda cfg: "192.168.1.50")
    acquired = threading.Event()
    release = threading.Event()

    def hold():
        with instance_lock(workspace, "demo"):
            acquired.set()
            release.wait(2)

    holder = threading.Thread(target=hold)
    holder.start()
    assert acquired.wait(1)
    started = time.monotonic()
    report = refresh_network_entries(workspace, config, registry)
    release.set()
    holder.join()
    assert "demo" in report.skipped
    assert time.monotonic() - started < 1.0


def test_repair_rebuilds_corrupt_unit(tmp_path: Path, monkeypatch) -> None:
    root, ws, config = _autostart_workspace(tmp_path)
    monkeypatch.setattr(asm, "detect_platform", lambda: "macos")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    backend = asm.MacLaunchdBackend()
    path = backend.unit_path("manager")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": asm.launchd_label("manager")}))

    def runner(cmd, **kwargs):
        from subprocess import CompletedProcess

        return CompletedProcess(cmd, 0, "", "")

    result, _actions = asm.repair(ws, config, runner=runner)
    assert result.enable_ok is True
    assert asm.unit_points_to_workspace(backend, "manager", root)


def test_install_rejects_corrupt_units_without_override(tmp_path: Path, monkeypatch) -> None:
    root, ws, config = _autostart_workspace(tmp_path)
    monkeypatch.setattr(asm, "detect_platform", lambda: "macos")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    backend = asm.MacLaunchdBackend()
    path = backend.unit_path("manager")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": asm.launchd_label("manager")}))
    original = path.read_bytes()
    with pytest.raises(asm.AutostartError, match="其他工作区"):
        asm.install(ws, config)
    assert path.read_bytes() == original


def _autostart_workspace(tmp_path: Path):
    root = tmp_path / "ws"
    root.mkdir()
    return root, Workspace(root), Config(staticGateway="builtin")


def test_build_registration_failure_finishes_build(workspace, registry, config, monkeypatch) -> None:
    from tests.scripts.test_hosting import _seed_frontend_instance

    _seed_frontend_instance(workspace, registry, "spa")
    original = registry.update_status

    def fail_building(iid, status, **kwargs):
        if status == Status.BUILDING.value:
            raise OSError("status write failed")
        return original(iid, status, **kwargs)

    monkeypatch.setattr(registry, "update_status", fail_building)
    with pytest.raises(OSError, match="status write failed"):
        build_and_host_frontend(workspace, config, registry, "spa")
    builds = registry.list_builds("spa")
    assert builds[0]["status"] == "failed"


def test_atomic_write_tolerates_target_disappearing(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    original_stat = Path.stat

    def disappear_only_target(self, **kwargs):
        if self == path:
            raise FileNotFoundError()
        return original_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", disappear_only_target)
    atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "new"


def test_shell_quote_survives_exec_form_and_nested_split() -> None:
    condition = _flask_empty_db_condition("/tmp/path with space/app.db")
    script = f"if {condition}; then true; fi"
    command = f"sh -c {shlex.quote(script)}"
    assert json.loads(_to_exec_form(command)) == ["sh", "-c", script]
    nested = "echo \"$(printf 'a && b')\" && yarn build"
    assert len(_split_shell_and_segments(nested)) == 2
    nested_parens = "echo $(foo (bar) && baz) && yarn build"
    assert _split_shell_and_segments(nested_parens) == [
        "echo $(foo (bar) && baz) ",
        " yarn build",
    ]


# ---- merged from test_issue157_transactions.py ----

def test_token_rotation_is_serialized(workspace: Workspace) -> None:
    workspace.run.mkdir(parents=True, exist_ok=True)
    (workspace.run / "manager-token.json").write_text(
        json.dumps({"token": "old", "createdAt": "2000-01-01T00:00:00"}), encoding="utf-8"
    )
    barrier = threading.Barrier(2)
    results = []

    def rotate():
        barrier.wait()
        results.append(manager_api.maybe_rotate_token(workspace))

    first = threading.Thread(target=rotate)
    second = threading.Thread(target=rotate)
    first.start()
    second.start()
    first.join()
    second.join()
    assert sorted(item["rotated"] for item in results) == [False, True]
    assert len({item["token"] for item in results}) == 1


def test_rollback_records_new_container_identity(
    workspace, registry, monkeypatch
) -> None:
    iid = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            containerId="old-container",
            imageId="old-image",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    _clear_container_identity(workspace, manifest)

    class FakeRuntime:
        def down(self, _iid):
            return None

        def up(self, _iid):
            return None

        def container_id(self, _iid):
            return "new-container"

        def image_id(self, _iid):
            return "new-image"

    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_generated", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_last_good_env", lambda ws, iid: True)
    monkeypatch.setattr("local_webpage_access.hosting.rebuild_txn.restore_previous_image_tag", lambda manifest: None)
    monkeypatch.setattr("local_webpage_access.hosting._wait_for_http", lambda port: True)
    with pytest.raises(HostingError):
        _compensate_build_first(workspace, registry, FakeRuntime(), manifest, 18000, 1, RuntimeError("boom"))
    saved = InstanceManifest.load(workspace.app_manifest_path(iid))
    assert saved.container.containerId == "new-container"
    assert saved.container.imageId == "new-image"
    assert saved.status == Status.RUNNING


def test_alias_manifest_save_failure_rolls_back_gateway(workspace, registry, config, monkeypatch) -> None:
    iid = "demo"
    from tests.scripts.test_access import _seed_static

    _seed_static(workspace, registry, iid)
    rolled_back = []
    monkeypatch.setattr("local_webpage_access.path_alias.StaticGateway.detect_backend", lambda self: "caddy")
    monkeypatch.setattr(
        "local_webpage_access.path_alias._apply_gateway_alias",
        lambda *args, **kwargs: (True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias._rollback_alias_after_failed_live_verify",
        lambda *args, **kwargs: rolled_back.append(kwargs),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.InstanceManifest.save",
        lambda self, path: (_ for _ in ()).throw(OSError("read-only")),
    )
    with pytest.raises(OSError, match="read-only"):
        set_instance_path_alias(workspace, config, registry, iid, "books", skip_compat_check=True)
    assert len(rolled_back) == 1
    assert rolled_back[0]["previous_alias"] is None


def test_alias_manifest_save_failure_skips_rollback_when_gateway_untouched(
    workspace, registry, config, monkeypatch
) -> None:
    """网关未被改动（如静态实例已停止）时，manifest 保存失败不得回滚/reload_all 拉起 Caddy。"""
    iid = "demo"
    from tests.scripts.test_access import _seed_static

    _seed_static(workspace, registry, iid)
    reloads: list[int] = []
    rolled_back: list[dict] = []
    monkeypatch.setattr("local_webpage_access.path_alias.StaticGateway.detect_backend", lambda self: "caddy")
    monkeypatch.setattr(
        "local_webpage_access.path_alias._apply_gateway_alias",
        lambda *args, **kwargs: (False, False),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.StaticGateway.reload_all",
        lambda self: reloads.append(1),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias._rollback_alias_after_failed_live_verify",
        lambda *args, **kwargs: rolled_back.append(kwargs),
    )
    monkeypatch.setattr(
        "local_webpage_access.path_alias.InstanceManifest.save",
        lambda self, path: (_ for _ in ()).throw(OSError("read-only")),
    )
    with pytest.raises(OSError, match="read-only"):
        set_instance_path_alias(workspace, config, registry, iid, "books", skip_compat_check=True)
    assert rolled_back == []
    assert reloads == []


def test_shell_and_split_ignores_quoted_operators(tmp_path: Path) -> None:
    command = 'echo "a && pnpm run build && b"'
    assert _split_shell_and_segments(command) == [command]
    assert _resolve_host_build_command(command, tmp_path) == command


def test_shell_and_split_restores_outer_quote_after_command_substitution(
    tmp_path: Path, monkeypatch
) -> None:
    command = 'echo "$(printf \'(\')" && pnpm run build'
    assert _split_shell_and_segments(command) == [
        'echo "$(printf \'(\')" ',
        " pnpm run build",
    ]
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: "/usr/bin/corepack" if name == "corepack" else None,
    )
    assert _resolve_host_build_command(
        command, tmp_path, pinned=("pnpm", "9.15.0")
    ) == 'echo "$(printf \'(\')" && corepack pnpm@9.15.0 run build'


def test_certificate_group_replace_restores_old_files(tmp_path: Path, monkeypatch) -> None:
    old_key, old_cert, old_meta = tmp_path / "key.pem", tmp_path / "cert.pem", tmp_path / "meta.json"
    for path, content in ((old_key, "old-key"), (old_cert, "old-cert"), (old_meta, "old-meta")):
        path.write_text(content, encoding="utf-8")
    new_key, new_cert, new_meta = tmp_path / "new-key", tmp_path / "new-cert", tmp_path / "new-meta"
    for path, content in ((new_key, "new-key"), (new_cert, "new-cert"), (new_meta, "new-meta")):
        path.write_text(content, encoding="utf-8")
    original_replace = __import__("os").replace

    def fail_second(src, dst):
        if Path(src).name == "new-cert":
            raise OSError("injected")
        return original_replace(src, dst)

    monkeypatch.setattr("local_webpage_access.static_gateway.os.replace", fail_second)
    with pytest.raises(OSError, match="injected"):
        _replace_entry_certificate_files(
            [(new_key, old_key), (new_cert, old_cert), (new_meta, old_meta)]
        )
    assert old_key.read_text(encoding="utf-8") == "old-key"
    assert old_cert.read_text(encoding="utf-8") == "old-cert"
    assert old_meta.read_text(encoding="utf-8") == "old-meta"


def test_stop_all_builtin_excludes_failed_stop(workspace: Workspace, monkeypatch) -> None:
    gateway = StaticGateway(workspace, Config())
    workspace.run.mkdir(parents=True, exist_ok=True)
    (workspace.run / "static-demo.pid").write_text("4321", encoding="utf-8")
    monkeypatch.setattr(gateway, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(gateway, "_stop_builtin", lambda iid: False)
    monkeypatch.setattr(gateway, "_enumerate_workspace_builtin_pids", lambda: [(4321, "demo")])
    monkeypatch.setattr(gateway, "_kill_process", lambda pid, **kwargs: False)
    assert gateway.stop_all_builtin() == []


def test_start_builtin_cleans_process_when_pid_write_fails(workspace: Workspace, monkeypatch) -> None:
    gateway = StaticGateway(workspace, Config())
    root = workspace.app_public("demo")
    root.mkdir(parents=True, exist_ok=True)

    class Proc:
        pid = 5432

    killed = []
    monkeypatch.setattr("local_webpage_access.static_gateway.subprocess.Popen", lambda *args, **kwargs: Proc())
    monkeypatch.setattr(gateway, "_write_pid", lambda iid, pid: (_ for _ in ()).throw(OSError("read-only")))
    monkeypatch.setattr(
        gateway,
        "_kill_process",
        lambda pid, **kwargs: killed.append((pid, kwargs)) or True,
    )
    with pytest.raises(OSError, match="read-only"):
        gateway._start_builtin("demo", 21000, root)
    assert killed and killed[0][0] == 5432
    assert "demo" not in gateway._procs


# ---- merged from test_dev164_frontend_staleness.py ----

@pytest.fixture()
def env(tmp_path):
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.paths import Workspace
    from local_webpage_access.registry import Registry

    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    yield ws, None, reg
    reg.close()


def _mk(path: Path, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_suspected_when_source_newer(tmp_path: Path) -> None:
    old, new = time.time() - 3600, time.time()
    _mk(tmp_path / "frontend/package.json", old)
    _mk(tmp_path / "frontend/src/App.vue", new)
    _mk(tmp_path / "backend/static/index.html", old)
    verdict = check_frontend_artifacts_staleness(tmp_path)
    assert verdict.level == LEVEL_SUSPECTED
    assert "疑似" in verdict.message and "base" in verdict.suggestion


def test_clean_when_artifact_newer(tmp_path: Path) -> None:
    old, new = time.time() - 3600, time.time()
    _mk(tmp_path / "frontend/package.json", old)
    _mk(tmp_path / "frontend/src/main.ts", old)
    _mk(tmp_path / "backend/static/index.html", new)
    assert check_frontend_artifacts_staleness(tmp_path).level == LEVEL_CLEAN


def test_unknown_without_frontend_source(tmp_path: Path) -> None:
    """backend 形态：产物在树内、前端源在树外（跨仓）→ 无法判断。"""
    _mk(tmp_path / "backend/static/index.html")
    verdict = check_frontend_artifacts_staleness(tmp_path)
    assert verdict.level == LEVEL_UNKNOWN
    assert "前端源码不在导入树内" in verdict.message


def test_not_applicable_without_static_artifacts(tmp_path: Path) -> None:
    _mk(tmp_path / "frontend/package.json")
    assert check_frontend_artifacts_staleness(tmp_path).level is None


def test_node_modules_does_not_affect_staleness(tmp_path: Path) -> None:
    """依赖目录里更新的文件不得把产物判成疑似陈旧；目录不可读也不得中断检查。"""
    old, new = time.time() - 3600, time.time()
    _mk(tmp_path / "frontend/package.json", old)
    _mk(tmp_path / "frontend/src/App.vue", old)
    _mk(tmp_path / "frontend/node_modules/pkg/index.js", new)
    _mk(tmp_path / "backend/static/index.html", new)
    assert check_frontend_artifacts_staleness(tmp_path).level == LEVEL_CLEAN

    blocked = tmp_path / "frontend" / "node_modules"
    blocked.chmod(0)
    try:
        assert check_frontend_artifacts_staleness(tmp_path).level == LEVEL_CLEAN
    finally:
        blocked.chmod(0o755)


def test_unknown_when_mtimes_indistinguishable(tmp_path: Path) -> None:
    now = time.time()
    _mk(tmp_path / "frontend/package.json", now)
    _mk(tmp_path / "frontend/src/a.ts", now)
    _mk(tmp_path / "backend/static/index.html", now)
    assert check_frontend_artifacts_staleness(tmp_path).level == LEVEL_UNKNOWN


def test_doctor_check_warns_for_suspected(env) -> None:
    from local_webpage_access.doctor import (
        STATUS_WARN,
        check_frontend_artifacts_staleness as doc_check,
    )

    ws, _config, reg = env
    manifest = make_container_manifest("staleness")
    manifest.save(ws.app_manifest_path("staleness"))
    reg.upsert_from_manifest(manifest)
    current = ws.app_current("staleness")
    old, new = time.time() - 3600, time.time()
    _mk(current / "frontend/package.json", old)
    _mk(current / "frontend/src/App.vue", new)
    _mk(current / "static/index.html", old)

    r = doc_check(ws, reg)
    assert r.status == STATUS_WARN and "staleness" in r.message and "#61" in (r.suggestion or "")


def test_doctor_check_unknown_is_informational_only(env) -> None:
    from local_webpage_access.doctor import (
        check_frontend_artifacts_staleness as doc_check,
    )

    ws, _config, reg = env
    manifest = make_container_manifest("crossrepo")
    manifest.save(ws.app_manifest_path("crossrepo"))
    reg.upsert_from_manifest(manifest)
    _mk(ws.app_current("crossrepo") / "backend/static/index.html")

    r = doc_check(ws, reg)
    assert r.status == "ok" and "无法判定" in r.message
    assert "hostBuild/preSync 已支持" in r.message
    assert "构建期源码指纹尚未接入" in r.message
    assert "预构建规划中" not in r.message


def test_scanner_notes_suspected_only(tmp_path: Path) -> None:
    from local_webpage_access.scanner import Scanner

    old, new = time.time() - 3600, time.time()
    _mk(tmp_path / "frontend/package.json", old)
    _mk(tmp_path / "frontend/src/main.ts", new)
    _mk(tmp_path / "backend/static/index.html", old)
    (tmp_path / "backend/requirements.txt").write_text("flask\n", encoding="utf-8")
    (tmp_path / "backend/app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8"
    )
    result = Scanner().detect(tmp_path)
    assert any(
        n.startswith("[预检警告] #61") and "疑似" in n for n in result.notes
    )


# ---- merged from test_imp070_openapi.py ----

class _OpenApiHandler(http.server.BaseHTTPRequestHandler):
    STATUS = 200
    BODY = b'{"openapi":"3.1.0","paths":{}}'
    CONTENT_TYPE = "application/json"
    CONTENT_LENGTH = None
    SEND_CONTENT_LENGTH = True

    def do_GET(self):  # noqa: N802
        self.send_response(self.STATUS)
        self.send_header("Content-Type", self.CONTENT_TYPE)
        if self.SEND_CONTENT_LENGTH:
            length = len(self.BODY) if self.CONTENT_LENGTH is None else self.CONTENT_LENGTH
            self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            self.wfile.write(self.BODY)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def _serve(**attrs):
    cls = type("_H", (_OpenApiHandler,), attrs)
    httpd = socketserver.TCPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    return port, httpd


def _url(port: int) -> str:
    return f"http://127.0.0.1:{port}/openapi.json"


def test_fetch_json_returns_object_for_2xx_json():
    port, httpd = _serve()
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc == {"openapi": "3.1.0", "paths": {}}


def test_fetch_json_rejects_html():
    port, httpd = _serve(
        BODY=b"<!doctype html><html></html>",
        CONTENT_TYPE="text/html",
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_401():
    port, httpd = _serve(STATUS=401, BODY=b'{"detail":"Unauthorized"}')
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_404():
    port, httpd = _serve(STATUS=404, BODY=b'{"detail":"Not Found"}')
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_invalid_json():
    port, httpd = _serve(BODY=b"not-json", CONTENT_TYPE="application/json")
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_oversized_declared_body():
    port, httpd = _serve(BODY=b"{}", CONTENT_LENGTH=_OPENAPI_MAX_BYTES + 1)
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


def test_fetch_json_rejects_oversized_stream_without_content_length():
    port, httpd = _serve(
        BODY=b" " * (_OPENAPI_MAX_BYTES + 1),
        SEND_CONTENT_LENGTH=False,
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None


class _ContinuousJsonHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        deadline = time.monotonic() + 3
        try:
            while time.monotonic() < deadline:
                self.wfile.write(b" " * 4096)
                self.wfile.flush()
                time.sleep(0.005)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


class _ChunkedDelayedTrailerJsonHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        body = b'{"openapi":"3.1.0","paths":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self.wfile.write(f"{len(body):X}\r\n".encode() + body + b"\r\n")
            self.wfile.flush()
            for octet in b"0\r\n\r\n":
                time.sleep(0.08)
                self.wfile.write(bytes([octet]))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_rejects_chunked_body_completed_after_deadline():
    httpd = socketserver.ThreadingTCPServer(
        ("127.0.0.1", 0), _ChunkedDelayedTrailerJsonHandler
    )
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 0.35


def test_fetch_json_enforces_total_read_timeout_for_continuous_response():
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _ContinuousJsonHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.1)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 1.0


class _SlowDripJsonHandler(http.server.BaseHTTPRequestHandler):
    """每 20 ms 只吐 1 字节、持续 3 秒：单次 read 会被拖过总时限。"""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        deadline = time.monotonic() + 3
        try:
            while time.monotonic() < deadline:
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_bounds_slow_drip_read_time():
    """慢速滴流的响应也必须按总时限放弃，而不是等单块读满（BUG-1042）。"""
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _SlowDripJsonHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    started = time.monotonic()
    try:
        doc = _fetch_json(_url(port), timeout=0.2)
        elapsed = time.monotonic() - started
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert elapsed < 1.5


def test_fetch_json_accepts_openapi_plus_json_type():
    spec = {"openapi": "3.0.0", "paths": {"/api/x": {"get": {}}}}
    port, httpd = _serve(
        BODY=json.dumps(spec).encode(),
        CONTENT_TYPE="application/openapi+json",
    )
    try:
        doc = _fetch_json(_url(port))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc == spec


def test_load_openapi_methods_prefers_alias_entry(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return {
                "openapi": "3.1.0",
                "paths": {"/api/auth/login": {"post": {"responses": {"200": {}}}}},
            }
        raise AssertionError(f"should stop after alias hit: {url}")

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/auth/login"] == frozenset({"post"})
    assert calls == ["http://127.0.0.1:8080/demo/openapi.json"]


def test_load_openapi_methods_falls_back_to_host_port(monkeypatch):
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return None
        return {
            "openapi": "3.1.0",
            "paths": {"/api/x": {"get": {"responses": {"200": {}}}}},
        }

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/x"] == frozenset({"get"})
    assert calls == [
        "http://127.0.0.1:8080/demo/openapi.json",
        "http://127.0.0.1:18001/openapi.json",
    ]


def test_load_openapi_methods_empty_when_unavailable(monkeypatch):
    monkeypatch.setattr("local_webpage_access.access._fetch_json", lambda *a, **k: None)
    assert (
        _load_openapi_methods(
            Config(staticGateway="caddy", staticGatewayPort=8080),
            "demo",
            host_port=18001,
        )
        == {}
    )


def test_load_openapi_methods_skips_plain_json_and_falls_back(monkeypatch):
    """别名入口普通 JSON 不得当 OpenAPI，应继续试容器直连。"""
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/demo/openapi.json"):
            return {"paths": {"/api/items": {"post": None}}}
        return {
            "openapi": "3.1.0",
            "paths": {"/api/real": {"post": {"responses": {"200": {}}}}},
        }

    monkeypatch.setattr("local_webpage_access.access._fetch_json", fake_fetch)
    methods = _load_openapi_methods(
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        host_port=18001,
    )
    assert methods["/api/real"] == frozenset({"post"})
    assert "/api/items" not in methods
    assert calls == [
        "http://127.0.0.1:8080/demo/openapi.json",
        "http://127.0.0.1:18001/openapi.json",
    ]


class _RedirectOpenApiHandler(http.server.BaseHTTPRequestHandler):
    """别名 /demo/openapi.json 302 到另一应用；直连 /openapi.json 才是本应用。"""

    OTHER_SPEC = {"openapi": "3.1.0", "paths": {"/other/only": {"get": {"responses": {}}}}}
    OWN_SPEC = {"openapi": "3.1.0", "paths": {"/api/demo": {"post": {"responses": {}}}}}

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/demo/openapi.json":
            loc = f"http://127.0.0.1:{self.server.server_address[1]}/other/openapi.json"
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/other/openapi.json":
            body = json.dumps(self.OTHER_SPEC).encode()
        elif path == "/openapi.json":
            body = json.dumps(self.OWN_SPEC).encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: ARG002
        pass


def test_fetch_json_does_not_follow_redirect():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _RedirectOpenApiHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        doc = _fetch_json(f"http://127.0.0.1:{port}/demo/openapi.json")
        followed = _fetch_json(f"http://127.0.0.1:{port}/other/openapi.json")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert doc is None
    assert followed == _RedirectOpenApiHandler.OTHER_SPEC


def test_load_openapi_methods_ignores_cross_alias_redirect():
    """别名规范 302 到另一应用时，不得拿对方规范解释本实例。"""
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _RedirectOpenApiHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        methods = _load_openapi_methods(
            Config(staticGateway="caddy", staticGatewayPort=port),
            "demo",
            host_port=port,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert methods == {"/api/demo": frozenset({"post"})}


# ---- merged from test_bug700_source_subdir_frontend.py ----

def _seed(
    workspace: Workspace,
    registry,
    *,
    source_subdir: str | None,
) -> str:
    """按 sourceSubdir 布局种子化 Python 全栈实例，返回生成的 Dockerfile。"""
    from local_webpage_access.dockerfile_templates import generate_dockerfile

    iid = "bookshelf"
    workspace.ensure_app_dirs(iid)
    current = workspace.app_current(iid)
    app_dir = current / source_subdir if source_subdir else current
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (app_dir / "app.py").write_text("app=1\n", encoding="utf-8")
    # 前端子树固定在仓库根 current/frontend（_frontend_package_dir 的探测位置）
    frontend = current / "frontend"
    frontend.mkdir(parents=True, exist_ok=True)
    (frontend / "package.json").write_text(
        json.dumps({"scripts": {"build": "vite build"}}), encoding="utf-8"
    )
    (frontend / "package-lock.json").write_text('{"lockfileVersion":3}', encoding="utf-8")

    manifest = make_container_manifest(
        iid,
        kind=Kind.PYTHON,
        servingMode=ServingMode.CONTAINER,
        status=Status.STOPPED,
        sourceSubdir=source_subdir,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")


def test_frontend_outside_copy_prefix_gets_explicit_copy(workspace, registry) -> None:
    """BUG-700：sourceSubdir=backend 时前端在前缀之外，必须显式 COPY 进镜像。

    实战现场（home-bookshelf）：final_copy 只拷 current/backend/，前端子树
    不进镜像，npm ci 命中空目录报 EUSAGE。
    """
    docker = _seed(workspace, registry, source_subdir="backend")
    assert "COPY current/frontend/ /app/frontend/" in docker, "前端在前缀之外须显式 COPY"
    assert "WORKDIR /app/frontend" in docker
    assert "/app/frontend/dist" in docker, "dist 探测须用对齐后的构建目录"
    # 显式 COPY 必须在后端 final_copy 之后（依赖层分层顺序不破坏）
    assert docker.index("COPY current/backend/ ./") < docker.index(
        "COPY current/frontend/ /app/frontend/"
    )


def test_frontend_dir_equals_copy_prefix_builds_in_app(workspace, registry) -> None:
    """BUG-700：sourceSubdir 即前端目录时 final_copy 已拷到 /app，不得再进 /app/frontend。"""
    docker = _seed(workspace, registry, source_subdir="frontend")
    assert "COPY current/frontend/ /app/frontend/" not in docker, "final_copy 已覆盖，无需重复 COPY"
    assert "WORKDIR /app/frontend\n" not in docker, "构建目录应是 /app 而非不存在的 /app/frontend"
    assert "WORKDIR /app\n" in docker
    assert "/app/dist" in docker, "dist 探测用 /app/dist（final_copy 落点）"
    assert "RUN npm ci" in docker and "npm run build" in docker


def test_root_layout_frontend_build_unchanged(workspace, registry) -> None:
    """回归：根布局（无 sourceSubdir）行为与 BUG-683/684 既有实现一致。"""
    docker = _seed(workspace, registry, source_subdir=None)
    assert "COPY current/frontend/ /app/frontend/" not in docker, "根布局由 final_copy 覆盖"
    assert "WORKDIR /app/frontend" in docker
    assert "/app/frontend/dist" in docker
