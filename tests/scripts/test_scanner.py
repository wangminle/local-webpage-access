"""scanner 模块测试（WBS-08）。"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from local_webpage_access.models import EntryConfig, Kind, ResourceProfile, Runtime, ServingMode
from local_webpage_access.paths import Workspace
from local_webpage_access.scanner import DetectionResult, Scanner, summarize

# ---- merged imports ----
import urllib.error
from unittest.mock import MagicMock
from local_webpage_access import hosting
from local_webpage_access.models import ContainerConfig
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Status
import http.server
import threading
from email.message import Message
from local_webpage_access import access
from local_webpage_access.access import InstanceAccessReport
from local_webpage_access.access import UrlProbe
from local_webpage_access.access import _check_api_paths
from local_webpage_access.access import _extract_api_paths
from local_webpage_access.access import _openapi_verbs_for
from local_webpage_access.access import _parse_openapi_methods
from local_webpage_access.config import Config
import logging
from local_webpage_access import candidate_generator
from local_webpage_access.candidate_generator import DeploymentCandidate
from local_webpage_access.candidate_generator import _HEALTH_PATH_RE
from local_webpage_access.candidate_generator import _discover_health_probes
from local_webpage_access.candidate_generator import log as cg_log
from local_webpage_access.models import ProjectEvidence
import socket
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from threading import Thread
from local_webpage_access.health import HealthResult
from local_webpage_access.health import check_health
from local_webpage_access.health import http_ok
from local_webpage_access.models import DatabaseConfig
from local_webpage_access.models import DesiredState
from local_webpage_access.models import StaticConfig
from local_webpage_access.registry import Registry
from local_webpage_access.status import InstanceStatus
from local_webpage_access.status import all_statuses
from local_webpage_access.status import instance_status
from local_webpage_access.status import sync_status
from local_webpage_access.access import _collect_api_paths
from local_webpage_access.access import _extract_js_bundle_paths
from local_webpage_access.access import _resolve_alias_aware_script_urls
from local_webpage_access.access import classify_resource_ref
from local_webpage_access.path_alias import _collect_alias_live_probe_paths
from local_webpage_access.scanner import _is_dev_node_script
from local_webpage_access.package_classifier import classify_and_select


# ---- FileSummary -----------------------------------------------------------


def test_summarize_picks_up_key_files(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"express": "^4.0.0"}, "scripts": {"start": "node ."}})
    )
    summary = summarize(tmp_path)
    assert summary.has_index_html is True
    assert summary.has_package_json is True
    assert "express" in {d.lower() for d in summary.node_deps}
    assert "start" in summary.node_scripts


def test_summarize_collects_sqlite_files(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "app.sqlite").write_bytes(b"")
    summary = summarize(tmp_path)
    assert any("app.sqlite" in f for f in summary.sqlite_files)


# ---- Static ---------------------------------------------------------------


def test_detect_static_html(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "style.css").write_text("body{}")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.STATIC
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.servingMode == ServingMode.SHARED_STATIC
    assert result.form == "static"
    assert result.resourceProfile == ResourceProfile.TINY
    assert result.confidence == "high"
    assert result.pending is False


def test_detect_static_with_subdir_index(tmp_path: Path) -> None:
    sub = tmp_path / "site"
    sub.mkdir()
    (sub / "index.html").write_text("<html></html>")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.STATIC
    assert result.confidence == "high"


# ---- Node frontend --------------------------------------------------------


def test_detect_node_frontend_static(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.form == "frontend-static"
    assert result.resourceProfile == ResourceProfile.TINY
    assert result.entry.build == "npm run build"
    assert result.confidence == "high"


def test_detect_node_uses_ci_when_lockfile_present(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"react": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )
    (tmp_path / "package-lock.json").write_text("{}")
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "npm ci"


def test_detect_node_uses_pnpm_when_pnpm_lock_present(tmp_path: Path) -> None:
    """BUG-041：pnpm 锁文件项目不得误判为 npm ci。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "corepack enable && pnpm install --frozen-lockfile"


def test_detect_node_uses_yarn_when_yarn_lock_present(tmp_path: Path) -> None:
    """BUG-041：yarn 锁文件项目不得误判为 npm ci。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    (tmp_path / "yarn.lock").write_text("# yarn lockfile\n")
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "corepack enable && yarn install --frozen-lockfile"


# ---- Node backend ---------------------------------------------------------


def test_detect_node_backend_container(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.servingMode == ServingMode.CONTAINER
    assert result.form == "backend-container"
    assert result.internalPort == 3000
    assert result.confidence == "high"


def test_detect_node_backend_port_from_scripts_env(tmp_path: Path) -> None:
    """BUG-032：scripts 中 PORT=xxxx 应被识别为容器端口。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "PORT=8080 node server.js"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 8080


def test_detect_node_backend_port_from_scripts_flag(tmp_path: Path) -> None:
    """BUG-032：scripts 中 --port xxxx（及 --port=xxxx）应被识别。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js --port 4000"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 4000


def test_detect_node_port_prefers_start_over_vite_dev(tmp_path: Path) -> None:
    """BUG-322：express+vite 时不应被 dev/build 的 Vite 端口覆盖。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0", "vite": "^5.0.0"},
                "scripts": {
                    "start": "node server.js",
                    "dev": "vite --port 5173",
                    "build": "vite build --port 5173",
                },
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 3000


def test_detect_node_port_from_dev_when_no_start(tmp_path: Path) -> None:
    """BUG-322：无 start 时可读 dev 脚本端口。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"dev": "PORT=4000 node server.js"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 4000


def test_detect_node_invalid_port_left_none(tmp_path: Path) -> None:
    """BUG-322：非法端口（如 99999）不得写入 internalPort。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "PORT=99999 node server.js"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.internalPort is None
    assert result.pending is True
    assert result.confidence == "low"
    assert any("端口非法" in n for n in result.notes)


def test_detect_node_unknown_pending(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"lodash": "^4.0.0"}, "scripts": {}})
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "low"


# ---- Python ---------------------------------------------------------------


def test_detect_python_fastapi(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.servingMode == ServingMode.CONTAINER
    assert "fastapi" in result.stack
    assert result.internalPort == 8000
    assert result.entry.start is not None
    assert "uvicorn" in result.entry.start
    assert result.confidence == "high"


def test_detect_python_fastapi_app_main_module(tmp_path: Path) -> None:
    """BUG-455：仅有 app/main.py 时应推断 app.main:app，不得硬编码 main:app。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    result = Scanner().detect(tmp_path)
    assert result.entry is not None
    assert result.entry.start is not None
    assert "app.main:app" in result.entry.start
    assert "uvicorn main:app" not in result.entry.start


def test_detect_python_fastapi_alembic_prepend(tmp_path: Path) -> None:
    """IMP-052：存在 alembic.ini 时自动前置 alembic upgrade head。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\nalembic\n")
    (tmp_path / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    result = Scanner().detect(tmp_path)
    assert result.entry is not None
    start = result.entry.start or ""
    assert "alembic upgrade head" in start
    assert "app.main:app" in start
    assert any("alembic" in n.lower() for n in result.notes)


def test_detect_python_fastapi_root_main_without_alembic(tmp_path: Path) -> None:
    """根 main.py 且无 alembic.ini：保持 uvicorn main:app，不包 sh -c。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    result = Scanner().detect(tmp_path)
    assert result.entry is not None
    start = result.entry.start or ""
    assert start.startswith("uvicorn main:app")
    assert "alembic" not in start


def test_detect_python_flask_port(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("flask\n")
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 5000
    assert "flask" in result.entry.start


def test_python_multi_framework_port_command_consistent() -> None:
    """BUG-181：flask+gunicorn 等多框架下 internalPort 与启动命令端口须一致，
    且与 matched（源自 set 迭代）顺序无关。"""
    from local_webpage_access.scanner import (
        _infer_python_port,
        _python_start_command,
        _select_python_framework,
    )

    for order in (["flask", "gunicorn"], ["gunicorn", "flask"]):
        assert _select_python_framework(order) == "flask"
        assert _infer_python_port(None, order) == 5000
        cmd = _python_start_command(order, None)
        assert cmd is not None
        # IMP-066：已声明 gunicorn 时为 gunicorn 绑定形式；端口语义不变
        assert "0.0.0.0:5000" in cmd
        assert "gunicorn" in cmd


@pytest.mark.parametrize(
    "framework,needle",
    [
        ("sanic", "sanic"),
        ("tornado", "python app.py"),
        ("starlette", "uvicorn"),
        ("gunicorn", "gunicorn"),
    ],
)
def test_python_secondary_frameworks_have_start_command(
    tmp_path: Path, framework: str, needle: str
) -> None:
    """PYTHON_WEB 内框架须有启动命令，避免高置信度却 CMD 为空。"""
    (tmp_path / "requirements.txt").write_text(f"{framework}\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.confidence == "high"
    assert result.entry is not None
    assert result.entry.start is not None
    assert needle in result.entry.start


def test_detect_python_streamlit_is_medium(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("streamlit\n")
    result = Scanner().detect(tmp_path)
    assert result.resourceProfile == ResourceProfile.MEDIUM
    assert result.internalPort == 8501


def test_detect_python_no_framework_pending(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("requests\nnumpy\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "low"


# ---- issue#1：零依赖 stdlib HTTP 弱信号识别 ---------------------------------


def test_detect_stdlib_http_with_requirements(tmp_path: Path) -> None:
    """有 requirements.txt 但无框架，顶层 server.py 用 http.server：识别为 backend-container。"""
    (tmp_path / "requirements.txt").write_text("# 空依赖清单\n")
    (tmp_path / "server.py").write_text(
        "import http.server\nfrom socketserver import ThreadingMixIn\n\ndef main():\n    pass\n"
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.form == "backend-container"
    assert result.confidence == "medium"
    assert result.entry.start == "python server.py"


def test_detect_stdlib_http_no_python_files(tmp_path: Path) -> None:
    """完全零工程文件（无 requirements/pyproject）：仅 server.py 也能路由到 Python 分支。"""
    (tmp_path / "server.py").write_text(
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "\n"
        "HTTPServer(('0.0.0.0', 8000), BaseHTTPRequestHandler).serve_forever()\n"
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.form == "backend-container"
    # 零依赖：install 为 None，避免容器构建 pip install 落空
    assert result.entry.install is None
    assert result.entry.start == "python server.py"


def test_detect_stdlib_http_prefers_server_py_over_app_py(tmp_path: Path) -> None:
    """server.py / app.py / main.py 并存时按固定优先级取第一个命中的。"""
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "app.py").write_text("import http.server\n")
    (tmp_path / "main.py").write_text("import socketserver\n")
    (tmp_path / "server.py").write_text("import http.server\n")
    result = Scanner().detect(tmp_path)
    assert result.entry.start == "python server.py"


def test_detect_stdlib_http_ignores_comment_only_import(tmp_path: Path) -> None:
    """注释里的 http.server 不算信号；无 import 仍 pending。"""
    (tmp_path / "requirements.txt").write_text("requests\n")
    (tmp_path / "server.py").write_text("# import http.server（注释，不算）\nimport os\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True


def test_detect_stdlib_http_no_false_positive_on_foreign_module(tmp_path: Path) -> None:
    """BUG-534：from mypkg import socketserver 不算 stdlib-http（AST 精确匹配）。"""
    (tmp_path / "requirements.txt").write_text("requests\n")
    (tmp_path / "server.py").write_text("from mypkg import socketserver\nimport mysocketserver\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True


def test_detect_stdlib_http_syntax_error_file_not_matched(tmp_path: Path) -> None:
    """BUG-534：语法错误文件解析失败，保守视为未命中。"""
    (tmp_path / "requirements.txt").write_text("requests\n")
    (tmp_path / "server.py").write_text("import http.server\ndef broken(:\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True


def test_detect_stdlib_http_with_sqlite_is_fullstack(tmp_path: Path) -> None:
    """CHK-225 低危：stdlib-http + SQLite 文件应升 fullstack-sqlite，不得硬编码 backend-container。"""
    (tmp_path / "server.py").write_text(
        "import http.server\nimport sqlite3\nhttp.server.test()\n"
    )
    (tmp_path / "app.db").write_bytes(b"")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.stack == ["stdlib-http"]
    assert result.hasDatabase is True
    assert result.form == "fullstack-sqlite"
    assert result.database is not None
    assert result.database.type == "sqlite"


def test_stdlib_http_yields_to_static_index(tmp_path: Path) -> None:
    """CHK-225：index.html + import http.server 预览脚本应保持 static 高置信度。

    stdlib 弱信号不得抢占更强的静态站信号（否则 high 置信度静态站被降级为
    medium 置信度容器应用，且零依赖场景构建会失败）。
    """
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "server.py").write_text("import http.server\nhttp.server.test()\n")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.STATIC
    assert result.form == "static"
    assert result.confidence == "high"
    assert "stdlib-http" not in (result.stack or [])


def test_detect_python_uv_lock_uses_uv_sync(tmp_path: Path) -> None:
    """issue #13：仅含 [[package]] 记录的有效 lock 才走 uv sync。"""
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.115.0"\n'
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "uv sync"


def test_detect_python_empty_uv_lock_falls_back_to_requirements(tmp_path: Path) -> None:
    """issue #13：空壳 uv.lock（无包记录）+ 有效 requirements.txt → 回退 pip 分支并留 note。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "pyproject.toml").write_text("version = 1\n")
    (tmp_path / "uv.lock").write_text(
        'version = 1\nrevision = "abc"\nrequires-python = ">=3.13"\n'
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "pip install -r requirements.txt"
    assert any("uv.lock" in n and "空壳" in n for n in result.notes)


def test_detect_python_empty_uv_lock_no_deps_install_none(tmp_path: Path) -> None:
    """issue #13：空壳 lock 不算依赖文件——stdlib 零依赖服务 install=None（CHK-225 路径）。"""
    (tmp_path / "uv.lock").write_text('version = 1\nrequires-python = ">=3.13"\n')
    (tmp_path / "server.py").write_text(
        "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
        "HTTPServer(('0.0.0.0', 8000), BaseHTTPRequestHandler).serve_forever()\n"
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.install is None
    assert result.entry.start == "python server.py"


def test_detect_python_broken_uv_lock_no_silent_downgrade(tmp_path: Path) -> None:
    """issue #13：TOML 损坏的 lock 不静默降级——保持 uv sync 并在 notes 诊断。

    即使文本里残留 [[package]] 标记也不做字符串计数兜底（会把"损坏"与
    "空壳"两种故障混为一谈），损坏必须显式暴露给用户。
    """
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    (tmp_path / "uv.lock").write_text(
        "this is [not valid toml\n[[package]]\nname = fastapi\n"
    )
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "uv sync"
    assert any("损坏" in n for n in result.notes)


def test_uv_lock_state_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """issue #13：读取失败 → UNREADABLE（不静默换源），而非按空壳回退。"""
    from local_webpage_access.scanner import _uv_lock_state

    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\n")
    original_read = Path.read_text

    def _raise_for_lock(self: Path, *args: object, **kwargs: object) -> str:
        if self == lock:
            raise OSError("permission denied")
        return original_read(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _raise_for_lock)
    assert _uv_lock_state(lock).name == "UNREADABLE"


# ---- SQLite + fullstack ---------------------------------------------------


def test_detect_fullstack_sqlite_python(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("fastapi\nsqlalchemy\n")
    (tmp_path / "app.db").write_bytes(b"")
    result = Scanner().detect(tmp_path)
    assert result.hasDatabase is True
    assert result.form == "fullstack-sqlite"
    assert result.database is not None
    assert result.database.type == "sqlite"


# ---- Heavy DB -------------------------------------------------------------


def test_detect_heavy_db_marks_pending(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("fastapi\npsycopg2\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "medium"
    assert "psycopg2" in result.notes[0]
    assert result.kind == Kind.PYTHON


def test_detect_pipfile_only_heavy_db_fills_python_kind(tmp_path: Path) -> None:
    """Pipfile-only + heavy DB：pending 但仍应填 kind=python（_fill_language 须认 has_pipfile）。"""
    (tmp_path / "Pipfile").write_text('[packages]\nfastapi = "*"\npsycopg2 = "*"\n')
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.kind == Kind.PYTHON
    assert "psycopg2" in result.notes[0]


# ---- Unknown --------------------------------------------------------------


def test_detect_unknown_marks_pending(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("hello")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "low"


def test_detect_arbitrary_html_as_static(tmp_path: Path) -> None:
    """任意可打开的 .html（不必叫 index.html）应识别为纯静态。"""
    (tmp_path / "kakeya-3d-chapters.html").write_text(
        "<html><body>ok</body></html>", encoding="utf-8"
    )
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "three.min.js").write_text("/* stub */", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "static"
    assert result.kind == Kind.STATIC
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.confidence == "high"


def test_detect_missing_dir(tmp_path: Path) -> None:
    result = Scanner().detect(tmp_path / "does-not-exist")
    assert result.pending is True
    assert result.confidence == "low"


# ---- Django port ----------------------------------------------------------


def test_detect_python_django(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("django\n")
    result = Scanner().detect(tmp_path)
    assert result.internalPort == 8000
    assert "manage.py" in result.entry.start


# ---- 回归测试：BUG-004/005/008 -------------------------------------------
#
# BUG-004：summarize 把顶层文件重复计入 total_files / sqlite_files
# BUG-005：Pipfile 用 requirements 的行解析器解析（Pipfile 其实是 TOML）
# BUG-008：has_manage_py 采集了但从未用于 Django 识别


def test_summarize_does_not_double_count_top_level_files(tmp_path: Path) -> None:
    """BUG-004：3 个顶层文件 → total_files=3（不是 5），sqlite_files 不重复。"""
    (tmp_path / "index.html").write_text("x")
    (tmp_path / "style.css").write_text("x")
    (tmp_path / "data.db").write_bytes(b"")
    summary = summarize(tmp_path)
    assert summary.total_files == 3
    assert summary.sqlite_files == ["data.db"]


def test_summarize_counts_subdir_files_once(tmp_path: Path) -> None:
    """子目录文件应被统计且只统计一次。"""
    (tmp_path / "index.html").write_text("x")  # 顶层 1
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("x")  # 子目录 1
    (tmp_path / "sub" / "data.sqlite3").write_bytes(b"")  # 子目录 sqlite
    summary = summarize(tmp_path)
    assert summary.total_files == 3
    assert summary.sqlite_files == ["sub/data.sqlite3"]


def test_summarize_pipfile_parsed_as_toml(tmp_path: Path) -> None:
    """BUG-005：Pipfile 按 TOML 解析 [packages]，[[source]] 的键不当依赖。"""
    (tmp_path / "Pipfile").write_text(
        "[packages]\n"
        'flask = "*"\n\n'
        "[[source]]\n"
        'url = "https://pypi.org/simple"\n'
        "verify_ssl = true\n"
        'name = "pypi"\n'
    )
    summary = summarize(tmp_path)
    deps = {d.lower() for d in summary.python_deps}
    assert "flask" in deps
    # [[source]] 段的键不应被误当作依赖
    assert "name" not in deps
    assert "url" not in deps
    assert "verify_ssl" not in deps


def test_detect_python_pipfile_only_uses_pipenv_install(tmp_path: Path) -> None:
    """BUG-024：仅 Pipfile 的 Python Web 项目不应回退到 requirements.txt。"""
    (tmp_path / "Pipfile").write_text('[packages]\nfastapi = "*"\nuvicorn = "*"\n')
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.pending is False
    assert "fastapi" in result.stack
    assert result.entry.install == "pip install pipenv && pipenv install --system --skip-lock"


def test_detect_django_via_manage_py_without_dep(tmp_path: Path) -> None:
    """BUG-008：有 manage.py 但依赖里没列 django 时，也应识别为 Django。"""
    (tmp_path / "requirements.txt").write_text("requests\n")  # 无 django
    (tmp_path / "manage.py").write_text("#!/usr/bin/env python\n")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert "django" in result.stack
    assert result.pending is False
    assert result.confidence == "high"
    assert "manage.py" in (result.entry.start or "")


# ---- 回归测试：BUG-018 / BUG-019 -----------------------------------------
#
# BUG-018：Python 3.10 没有 tomllib 时 pyproject.toml 依赖被跳过，FastAPI 等
#          pyproject-only 项目被误判 pending。修复后 3.10 走 tomli 回退。
# BUG-019：package.json 只读 dependencies，vite/svelte 等放在 devDependencies
#          的前端模板识别失败。修复后合并 devDependencies。


def test_detect_python_fastapi_from_pyproject(tmp_path: Path) -> None:
    """BUG-018：仅 pyproject.toml 声明 fastapi 的项目应被识别（3.10 tomli 回退）。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi", "uvicorn"]\n'
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert "fastapi" in result.stack
    assert result.pending is False
    assert result.confidence == "high"
    assert result.runtime == Runtime.DOCKER_COMPOSE


def test_summarize_pyproject_deps_collected(tmp_path: Path) -> None:
    """BUG-018：summarize 应解析 pyproject.toml [project.dependencies]。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi>=0.100", "uvicorn[standard]"]\n'
    )
    summary = summarize(tmp_path)
    deps = {d.lower() for d in summary.python_deps}
    assert "fastapi" in deps
    assert "uvicorn" in deps


def test_detect_node_frontend_with_devdeps_only(tmp_path: Path) -> None:
    """BUG-019：vite 放在 devDependencies 的前端模板应识别为 frontend-static。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                # 典型 Vite 模板：运行时无 dependencies，构建工具链全在 devDependencies
                "devDependencies": {"vite": "^5.0.0", "react": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.NODE
    assert result.form == "frontend-static"
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.pending is False
    assert result.confidence == "high"


def test_summarize_merges_devdependencies(tmp_path: Path) -> None:
    """BUG-019：node_deps 应同时包含 dependencies 与 devDependencies。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"react": "^18.0.0"},
                "devDependencies": {"vite": "^5.0.0"},
            }
        )
    )
    summary = summarize(tmp_path)
    deps = {d.lower() for d in summary.node_deps}
    assert "react" in deps
    assert "vite" in deps


# ---- IMP-013：辅助 package.json 优先 Python --------------------------------


def test_detect_prefers_python_when_package_json_is_auxiliary(tmp_path: Path) -> None:
    """IMP-013：package.json 仅含辅助工具（非框架）+ requirements.txt → 识别为
    Python/docker-compose，而非误判 pending 或 static（prd-workflow 类）。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "prd-workflow",
                "devDependencies": {"concurrently": "^8.0.0", "husky": "^9.0.0"},
                "scripts": {"dev": "concurrently ..."},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.servingMode == ServingMode.CONTAINER
    assert "fastapi" in result.stack
    assert result.pending is False
    assert result.confidence == "high"


def test_detect_real_node_still_wins_over_python(tmp_path: Path) -> None:
    """IMP-013：真 Node（命中 NODE_BACKEND）即使同时有 Python 工程文件也优先 Node。"""
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"express": "^4.0.0"}, "scripts": {"start": "node ."}})
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.DOCKER_COMPOSE


# ---- IMP-018：重依赖自动升 medium -----------------------------------------


def test_detect_heavy_deps_upgrade_profile(tmp_path: Path) -> None:
    """IMP-018：命中 lancedb/pyarrow/torch/openai 等重运行时依赖 → 自动升 medium。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nlancedb\n")
    result = Scanner().detect(tmp_path)
    assert result.resourceProfile == ResourceProfile.MEDIUM
    assert result.pending is False
    assert any("lancedb" in n for n in result.notes)


def test_detect_heavy_deps_does_not_downgrade(tmp_path: Path) -> None:
    """IMP-018：已 medium（streamlit）不因重依赖判定而降级（仅向上提升）。"""
    (tmp_path / "requirements.txt").write_text("streamlit\nlancedb\n")
    result = Scanner().detect(tmp_path)
    assert result.resourceProfile == ResourceProfile.MEDIUM


# ---- BUG-082：仅 requirements-prod.txt 也应识别为 Python ------------------


def test_detect_requirements_prod_only_is_python(tmp_path: Path) -> None:
    """BUG-082：目录仅含 requirements-prod.txt（无 requirements.txt/pyproject/Pipfile）
    时应识别为 Python，而非误判 pending。"""
    (tmp_path / "requirements-prod.txt").write_text("fastapi\nuvicorn\n")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.servingMode == ServingMode.CONTAINER
    assert "fastapi" in result.stack
    assert result.pending is False
    # 安装命令优先 prod 清单
    assert result.entry.install == "pip install -r requirements-prod.txt"


def test_detect_requirements_prod_not_treated_as_static(tmp_path: Path) -> None:
    """BUG-082：requirements-prod.txt + index.html 不应判为纯静态（仍是 Python 信号）。"""
    (tmp_path / "requirements-prod.txt").write_text("flask\n")
    (tmp_path / "index.html").write_text("<html></html>")
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert result.pending is False


# ---- BUG-349 / BUG-350 / BUG-352 -------------------------------------------


def test_runtime_paths_not_false_positive_when_workspace_path_contains_app(
    tmp_path: Path,
) -> None:
    """BUG-349：工作区绝对路径含 app 段时，不得把任意 runtime_paths.py 判为 RUNTIME_ROOT。"""
    root = tmp_path / "app" / "workspace" / "proj"
    root.mkdir(parents=True)
    (root / "lib").mkdir()
    (root / "lib" / "runtime_paths.py").write_text("ROOT = '.'\n", encoding="utf-8")
    (root / "requirements.txt").write_text("fastapi\n", encoding="utf-8")

    summary = summarize(root)
    assert summary.has_runtime_paths is False


def test_runtime_paths_detects_explicit_layouts(tmp_path: Path) -> None:
    """BUG-349 / BUG-198：仅 src/app 或 app 下的 runtime_paths.py 才算命中。"""
    for rel in (("src", "app", "runtime_paths.py"), ("app", "runtime_paths.py")):
        root = tmp_path / "-".join(rel[:-1])
        target = root.joinpath(*rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x=1\n", encoding="utf-8")
        (root / "requirements.txt").write_text("fastapi\nsqlalchemy\n", encoding="utf-8")
        assert summarize(root).has_runtime_paths is True


def test_heavy_db_in_devdependencies_does_not_mark_pending(tmp_path: Path) -> None:
    """BUG-350：重型库只看 dependencies；devDependencies 里的 redis 不应让纯前端 pending。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "devDependencies": {
                    "vite": "^5.0.0",
                    "react": "^18.0.0",
                    "redis": "^4.6.0",
                },
                "scripts": {"build": "vite build"},
            }
        ),
        encoding="utf-8",
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "frontend-static"
    assert not any("重型数据库" in n or "redis" in n for n in result.notes)


def test_redis_in_dependencies_warning_not_pending(tmp_path: Path) -> None:
    """BUG-868（#99）：dependencies 仅命中 redis（可选内存缓存）不应 pending——
    uptime-kuma 声明 redis 但 SQLite 单实例即可运行；应继续识别并带 warning 提示。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.0.0", "redis": "^4.6.0"},
                "scripts": {"start": "node server.js"},
            }
        ),
        encoding="utf-8",
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "backend-container"
    assert any("redis" in n and "可选" in n for n in result.notes)
    # 仍应是重型数据库拦截口径，不得退化为重型提示文案
    assert not any("重型数据库" in n for n in result.notes)


def test_redis_with_real_heavy_db_still_pending(tmp_path: Path) -> None:
    """BUG-868（#99）对照：redis 与真正重型依赖（psycopg2）共存时仍随重型依赖 pending。"""
    (tmp_path / "requirements.txt").write_text("fastapi\npsycopg2\nredis\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert any("重型数据库" in n and "psycopg2" in n for n in result.notes)


def test_detect_tornado_infers_port_8888(tmp_path: Path) -> None:
    """BUG-352：tornado 惯例内部端口为 8888，不得误推 8000。"""
    (tmp_path / "requirements.txt").write_text("tornado\n", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.internalPort == 8888
    assert "tornado" in result.stack


# ---- IMP-058 Gate-A 回归测试 ------------------------------------------------
#
# A.10：现有项目类型经预检后不产生非预期修正或警告。


def test_preflight_static_project_no_issues(tmp_path: Path) -> None:
    """纯静态项目预检不修正、不警告。"""
    (tmp_path / "index.html").write_text("<html></html>")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    # 预检不应产生修正/警告 notes
    preflight_notes = [n for n in result.notes if n.startswith("[预检")]
    assert len(preflight_notes) == 0


def test_preflight_root_flask_no_issues(tmp_path: Path) -> None:
    """根目录 Flask 项目（可证明入口）预检不修正、不警告（IMP-066 生成 Gunicorn）。"""
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    preflight_notes = [n for n in result.notes if n.startswith("[预检")]
    assert len(preflight_notes) == 0
    assert result.entry.start.startswith("gunicorn")


def test_preflight_root_fastapi_no_issues(tmp_path: Path) -> None:
    """根目录 FastAPI 项目（无 alembic、无 Dockerfile）预检不修正、不警告。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    preflight_notes = [n for n in result.notes if n.startswith("[预检")]
    assert len(preflight_notes) == 0


def test_preflight_root_vite_no_issues(tmp_path: Path) -> None:
    """根目录 Vite 前端项目预检不修正、不警告。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    preflight_notes = [n for n in result.notes if n.startswith("[预检")]
    assert len(preflight_notes) == 0


def test_preflight_fastapi_alembic_autofix_note(tmp_path: Path) -> None:
    """FastAPI + alembic 项目：scanner 已包 sh -c，预检不重复修正。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\nalembic\n")
    (tmp_path / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    # scanner 已用 sh -c 包裹，预检不应重复包裹（无 CHK-V02 修正）
    v02_notes = [n for n in result.notes if "[预检修正] CHK-V02" in n]
    assert len(v02_notes) == 0


def test_preflight_sqlite_autofix_note(tmp_path: Path) -> None:
    """A.R01：SQLite 项目有 DATABASE_URL 消费证据时预检标记修正。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nsqlalchemy\n")
    (tmp_path / "app.db").write_bytes(b"")
    # A.R01：应用源码中读取 DATABASE_URL 环境变量
    (tmp_path / "config.py").write_text(
        "import os\nDATABASE_URL = os.environ.get('DATABASE_URL', 'sqlite:///./app.db')\n",
        encoding="utf-8",
    )
    result = Scanner().detect(tmp_path)
    assert result.hasDatabase is True
    # CHK-V03 应标记修正（A.R01 确认消费后注入）
    v03_notes = [n for n in result.notes if "[预检修正] CHK-V03" in n]
    assert len(v03_notes) == 1


def test_preflight_sqlite_no_consumption_warning(tmp_path: Path) -> None:
    """A.R01：SQLite 项目无 DATABASE_URL 消费证据时预检标记警告，不注入。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nsqlalchemy\n")
    (tmp_path / "app.db").write_bytes(b"")
    # 不写 config.py / 不读取 DATABASE_URL
    result = Scanner().detect(tmp_path)
    assert result.hasDatabase is True
    # CHK-V03 不应标记修正（A.R01 无消费证据）
    v03_notes = [n for n in result.notes if "[预检修正] CHK-V03" in n]
    assert len(v03_notes) == 0
    # 应标记警告
    v03_warnings = [n for n in result.notes if "[预检警告]" in n and "A.R01" in n]
    assert len(v03_warnings) == 1


def test_preflight_project_dockerfile_warning(tmp_path: Path) -> None:
    """项目自带 Dockerfile：预检标记警告。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n")
    result = Scanner().detect(tmp_path)
    warning_notes = [n for n in result.notes if "[预检警告]" in n]
    assert len(warning_notes) == 1
    assert "Dockerfile" in warning_notes[0]


# ---- IMP-057 Gate-1：Monorepo 包分类测试 -----------------------------------


def test_monorepo_npm_workspaces_web_server(tmp_path: Path) -> None:
    """npm workspaces monorepo：单 web_server -> 自动识别为主包。"""
    # 根 package.json with workspaces
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "monorepo-root",
                "private": True,
                "workspaces": ["packages/*"],
            }
        )
    )
    (tmp_path / "package-lock.json").write_text("{}")

    # webpage 包（web_server）
    webpage = tmp_path / "packages" / "webpage"
    webpage.mkdir(parents=True)
    (webpage / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/webpage",
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )

    # core 包（library）
    core = tmp_path / "packages" / "core"
    core.mkdir(parents=True)
    (core / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/core",
                "main": "index.js",
            }
        )
    )

    # desktop 包（electron_desktop）
    desktop = tmp_path / "packages" / "desktop"
    desktop.mkdir(parents=True)
    (desktop / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/desktop",
                "devDependencies": {"electron": "^30.0.0"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.primary_package == "packages/webpage"
    assert len(result.classifications) == 3
    # entry uses -w
    assert result.entry.start is not None
    assert "-w @app/webpage" in result.entry.start
    assert result.entry.install == "npm ci"  # root lockfile


def test_detect_workspaces_skips_parent_escape(tmp_path: Path) -> None:
    """BUG-508：workspaces 指向仓库外目录时不得进入分类结果。"""
    from local_webpage_access.package_classifier import detect_workspaces

    root = tmp_path / "repo"
    shared = tmp_path / "shared"
    root.mkdir()
    shared.mkdir()
    (shared / "package.json").write_text("{}", encoding="utf-8")
    (root / "package.json").write_text(
        json.dumps({"private": True, "workspaces": ["../shared"]}),
        encoding="utf-8",
    )
    assert detect_workspaces(root) == []


def test_monorepo_no_deployable_packages(tmp_path: Path) -> None:
    """monorepo 无可部署子包 -> pending。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "mono",
                "workspaces": ["packages/*"],
            }
        )
    )
    # 仅 library 和 electron
    core = tmp_path / "packages" / "core"
    core.mkdir(parents=True)
    (core / "package.json").write_text(json.dumps({"name": "@app/core", "main": "index.js"}))
    desktop = tmp_path / "packages" / "desktop"
    desktop.mkdir(parents=True)
    (desktop / "package.json").write_text(
        json.dumps({"name": "@app/desktop", "devDependencies": {"electron": "^30"}})
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.primary_package is None


def test_monorepo_two_web_servers_pending(tmp_path: Path) -> None:
    """两个 web_server -> pending。"""
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    for name in ("api1", "api2"):
        pkg = tmp_path / "packages" / name
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(
            json.dumps(
                {
                    "name": f"@app/{name}",
                    "dependencies": {"express": "^4.18.0"},
                    "scripts": {"start": "node server.js"},
                }
            )
        )

    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert any("2 个 web_server" in n for n in result.notes)


def test_monorepo_frontend_build_only(tmp_path: Path) -> None:
    """单 frontend_build（无 web_server）-> 选为 primary。"""
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    web = tmp_path / "packages" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/web",
                "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.primary_package == "packages/web"
    assert result.form == "frontend-static"
    assert result.entry.build is not None
    assert "-w @app/web" in result.entry.build
    assert result.entry.buildOutputDir == "packages/web/dist"


def test_monorepo_workspace_name_is_one_shell_argument(tmp_path: Path) -> None:
    """package.json name 不能逃逸 npm ``-w`` 参数并注入 shell 命令。"""
    malicious_name = "web; id > /tmp/lwa-workspace-injection"
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    web = tmp_path / "packages" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(
        json.dumps(
            {
                "name": malicious_name,
                "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )

    result = Scanner().detect(tmp_path)

    assert result.entry.build is not None
    assert shlex.split(result.entry.build) == ["npm", "run", "build", "-w", malicious_name]


def test_monorepo_vite_not_web_server(tmp_path: Path) -> None:
    """Vite 包不应因 scripts.dev 被误判为 web_server。"""
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    vite_pkg = tmp_path / "packages" / "frontend"
    vite_pkg.mkdir(parents=True)
    (vite_pkg / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/frontend",
                "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
                "devDependencies": {"vite": "^5.0.0"},
                "scripts": {"dev": "vite", "build": "vite build"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    # 应为 frontend_build，不是 web_server
    cls = next(c for c in result.classifications if c.path == "packages/frontend")
    assert cls.packageType == "frontend_build"


def test_monorepo_non_monorepo_no_change(tmp_path: Path) -> None:
    """非 monorepo 项目不受影响。"""
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.primary_package is None
    assert len(result.classifications) == 0
    assert result.entry.start == "npm run start"


def test_monorepo_pure_electron_pending(tmp_path: Path) -> None:
    """纯 electron monorepo -> pending（无可部署包）。"""
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    desktop = tmp_path / "packages" / "desktop"
    desktop.mkdir(parents=True)
    (desktop / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/desktop",
                "devDependencies": {"electron": "^30.0.0"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert any("未发现 Web 可部署" in n for n in result.notes)


def test_monorepo_web_server_and_frontend_selects_web_server(tmp_path: Path) -> None:
    """web_server + frontend_build 共存时选 web_server。"""
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "mono", "workspaces": ["packages/*"]})
    )
    # web_server 包
    api = tmp_path / "packages" / "api"
    api.mkdir(parents=True)
    (api / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/api",
                "dependencies": {"express": "^4.18.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    # frontend_build 包
    web = tmp_path / "packages" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(
        json.dumps(
            {
                "name": "@app/web",
                "dependencies": {"react": "^18.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.primary_package == "packages/api"
    assert result.runtime == Runtime.DOCKER_COMPOSE


# ---- IMP-058 Gate-B：子目录布局识别 + 多候选测试 ----------------------------


def test_subdir_backend_frontend_layout(tmp_path: Path) -> None:
    """backend/+frontend/ 布局自动识别为 python 候选（DEV-105 / home-bookshelf 场景）。"""
    # backend 子目录：FastAPI + SQLite + alembic
    backend = tmp_path / "backend"
    backend.mkdir(parents=True)
    (backend / "requirements.txt").write_text("fastapi\nuvicorn\nsqlalchemy\nalembic\n")
    (backend / "app").mkdir()
    (backend / "app" / "__init__.py").write_text("")
    (backend / "app" / "main.py").write_text("app = None  # FastAPI app")

    # frontend 子目录：Vue + Vite
    frontend = tmp_path / "frontend"
    frontend.mkdir(parents=True)
    (frontend / "package.json").write_text(
        json.dumps(
            {
                "name": "frontend",
                "dependencies": {"vue": "^3.0.0"},
                "devDependencies": {"vite": "^5.0.0"},
                "scripts": {"build": "vite build", "dev": "vite"},
            }
        )
    )

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.source_subdir == "backend"
    assert result.form == "fullstack-sqlite"
    assert result.hasDatabase is True
    # 预检应检测到子目录
    assert any("[子目录识别]" in n for n in result.notes)
    # 候选列表应有 python primary + frontend alternate + static fallback
    assert len(result.candidates) >= 2


def test_subdir_backend_only_python(tmp_path: Path) -> None:
    """仅 backend/ 子目录有 Python 项目 -> 识别为 python 候选。"""
    backend = tmp_path / "backend"
    backend.mkdir(parents=True)
    (backend / "requirements.txt").write_text("flask\n")
    (backend / "app.py").write_text("app = None")

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.source_subdir == "backend"


def test_subdir_server_python(tmp_path: Path) -> None:
    """server/ 子目录有 Python Web 框架 -> 识别为 python 候选。"""
    server = tmp_path / "server"
    server.mkdir(parents=True)
    (server / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (server / "app").mkdir()
    (server / "app" / "__init__.py").write_text("")
    (server / "app" / "main.py").write_text("app = None")

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.source_subdir == "server"


def test_subdir_non_web_python_not_selected(tmp_path: Path) -> None:
    """子目录有 Python 依赖但无 Web 框架 -> 不作为子目录候选，回退根目录。"""
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "requirements.txt").write_text("requests\nbeautifulsoup4\n")

    # 根目录有 index.html -> static
    (tmp_path / "index.html").write_text("<html></html>")

    result = Scanner().detect(tmp_path)
    # 无 Web 框架，不触发子目录识别 -> 回退 static
    assert result.kind == Kind.STATIC


def test_subdir_root_python_still_works(tmp_path: Path) -> None:
    """根目录有 requirements.txt + FastAPI -> 不触发子目录识别（根目录优先）。"""
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "main.py").write_text("app = None")

    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.source_subdir is None  # 根目录，无子目录


def test_subdir_evidence_collected(tmp_path: Path) -> None:
    """detect() 结果包含 ProjectEvidence。"""
    (tmp_path / "index.html").write_text("<html></html>")

    result = Scanner().detect(tmp_path)
    assert result.evidence is not None
    assert "index.html" in result.evidence.rootFiles


def test_subdir_candidates_generated(tmp_path: Path) -> None:
    """detect() 结果包含候选列表。"""
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "app.py").write_text("app = None")

    result = Scanner().detect(tmp_path)
    assert len(result.candidates) >= 1
    # top-1 候选应为 python primary
    top = result.candidates[0]
    assert top.kind == "python"
    assert top.confidenceTier == "primary"


def test_subdir_dockerfile_copy_prefix(tmp_path: Path, workspace: Workspace) -> None:
    """sourceSubdir 设置时 Dockerfile COPY 路径含子目录前缀。"""
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.dockerfile_templates import generate_dockerfile

    # 构造子目录检测结果
    detection = DetectionResult()
    detection.kind = Kind.PYTHON
    detection.runtime = Runtime.DOCKER_COMPOSE
    detection.servingMode = ServingMode.CONTAINER
    detection.form = "backend-container"
    detection.resourceProfile = ResourceProfile.SMALL
    detection.entry = EntryConfig(
        install="pip install -r requirements.txt",
        start="uvicorn app.main:app --host 0.0.0.0 --port 8000",
    )
    detection.internalPort = 8000
    detection.source_subdir = "backend"
    detection.confidence = "high"

    manifest = build_manifest_from_detection(
        instance_id="test-subdir",
        display_name="test-subdir",
        detection=detection,
        workspace=workspace,
    )

    # 创建源码目录
    src_dir = workspace.app_current("test-subdir")
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "backend").mkdir(exist_ok=True)
    (src_dir / "backend" / "requirements.txt").write_text("flask\n")
    (src_dir / "backend" / "app.py").write_text("app = None")

    path = generate_dockerfile(manifest, workspace)
    content = path.read_text("utf-8")

    # COPY 路径应含 backend/ 前缀
    assert "COPY current/backend/requirements.txt requirements.txt" in content
    assert "COPY current/backend/ ./" in content


def test_subdir_no_subdir_uses_root_copy(tmp_path: Path, workspace: Workspace) -> None:
    """sourceSubdir 为 None 时 COPY 路径不含子目录前缀。"""
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.dockerfile_templates import generate_dockerfile

    detection = DetectionResult()
    detection.kind = Kind.PYTHON
    detection.runtime = Runtime.DOCKER_COMPOSE
    detection.servingMode = ServingMode.CONTAINER
    detection.form = "backend-container"
    detection.resourceProfile = ResourceProfile.SMALL
    detection.entry = EntryConfig(
        install="pip install -r requirements.txt",
        start="uvicorn app.main:app --host 0.0.0.0 --port 8000",
    )
    detection.internalPort = 8000
    detection.confidence = "high"

    manifest = build_manifest_from_detection(
        instance_id="test-nosubdir",
        display_name="test-nosubdir",
        detection=detection,
        workspace=workspace,
    )

    src_dir = workspace.app_current("test-nosubdir")
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "requirements.txt").write_text("flask\n")
    (src_dir / "app.py").write_text("app = None")

    path = generate_dockerfile(manifest, workspace)
    content = path.read_text("utf-8")

    # COPY 路径不含子目录前缀
    assert "COPY current/requirements.txt requirements.txt" in content
    assert "COPY current/ ./" in content
    assert "current/backend/" not in content


# ---- IMP-058 五层流水线咬合回归（BUG-495/496/497/498/499/500/501/502）-------


def test_subdir_frontend_vite_recognized_as_frontend_static(tmp_path: Path) -> None:
    """BUG-495：仅 frontend/ 子目录的 Vite/Vue 不得误判为 static（此前缺 npm build）。"""
    frontend = tmp_path / "frontend"
    frontend.mkdir(parents=True)
    (frontend / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"vue": "^3.0.0"},
                "devDependencies": {"vite": "^5.0.0"},
                "scripts": {"build": "vite build"},
            }
        )
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.form == "frontend-static"
    assert result.source_subdir == "frontend"
    assert result.entry.build == "npm run build"
    assert result.entry.buildOutputDir == "frontend/dist"


def test_subdir_node_backend_recognized(tmp_path: Path) -> None:
    """BUG-496：server/ Express 子目录有 node primary 候选，detect() 不得判 pending。"""
    server = tmp_path / "server"
    server.mkdir(parents=True)
    (server / "package.json").write_text(
        json.dumps(
            {
                "dependencies": {"express": "^4.0.0"},
                "scripts": {"start": "node server.js"},
            }
        )
    )
    (server / "server.js").write_text("// Express app")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.form == "backend-container"
    assert result.source_subdir == "server"


def test_subdir_python_heavy_db_pending(tmp_path: Path) -> None:
    """BUG-497：子目录 Python 含重型数据库依赖（psycopg2）也要标记 pending。"""
    backend = tmp_path / "backend"
    backend.mkdir(parents=True)
    (backend / "requirements.txt").write_text("fastapi\nuvicorn\npsycopg2\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "medium"
    assert any("psycopg2" in n for n in result.notes)
    assert result.kind == Kind.PYTHON
    assert result.source_subdir == "backend"


def test_detect_python_poetry_dependencies(tmp_path: Path) -> None:
    """BUG-502：仅 [tool.poetry.dependencies] 声明 FastAPI 应识别（不 pending）。"""
    (tmp_path / "pyproject.toml").write_text(
        "[tool.poetry]\n"
        'name = "demo"\n'
        'version = "0.1.0"\n'
        "[tool.poetry.dependencies]\n"
        'python = "^3.11"\n'
        'fastapi = "^0.100"\n'
        'uvicorn = "^0.30"\n'
    )
    result = Scanner().detect(tmp_path)
    assert result.kind == Kind.PYTHON
    assert "fastapi" in result.stack
    assert result.pending is False
    assert result.confidence == "high"
    assert result.runtime == Runtime.DOCKER_COMPOSE


def test_preflight_rejected_marks_pending(tmp_path: Path, monkeypatch) -> None:
    """BUG-498：预检 REJECTED（如缺失 COPY 源）应置 pending 阻断导入，不得静默放行。"""
    from local_webpage_access import scanner as scanner_mod
    from local_webpage_access.preflight import REJECTED, PreflightResult

    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n")
    (tmp_path / "main.py").write_text("app = None")

    def fake_preflight(result, source_dir):
        return PreflightResult(
            status=REJECTED,
            rejections=["COPY 源路径 requirements.txt 不存在，build 将失败"],
        )

    monkeypatch.setattr(scanner_mod, "_preflight_check", fake_preflight)
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert any("[预检拒绝]" in n for n in result.notes)


# ---- merged from test_probe_semantics_batch2.py ----

def _manifest(
    *,
    probes: list[dict] | None = None,
    contract: dict | None = None,
    overrides: dict | None = None,
) -> InstanceManifest:
    if contract is None:
        contract = {
            "servesUi": True,
            "servesApi": False,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": probes or [],
        }
    m = InstanceManifest(
        id="batch2",
        name="batch2",
        version="1",
        kind=Kind.PYTHON,
        stack=[],
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.STOPPED,
        container=ContainerConfig(
            projectName="batch2",
            internalPort=8000,
            hostPort=19999,
            composePath="/tmp/batch2/compose.yaml",
            dockerfilePath="/tmp/batch2/Dockerfile",
        ),
    )
    m.capabilityContract = contract
    if overrides is not None:
        m.verificationOverrides = overrides
    return m


def _evaluate(
    manifest: InstanceManifest,
    *,
    probe_results: dict[str, tuple[bool, int | None]],
    liveness: bool = True,
) -> dict:
    """在 monkeypatch 掉网络探测后运行真实验证函数（用后恢复）。"""
    def _fake_probe_path(host_port, path, **kwargs):
        passed, code = probe_results.get(path, (True, 200))
        return (passed, code, None)

    orig_wait = hosting._wait_for_http
    orig_probe = hosting._probe_path
    hosting._wait_for_http = lambda *a, **k: liveness
    hosting._probe_path = _fake_probe_path
    try:
        return hosting._evaluate_container_verification(
            19999, manifest, MagicMock(), MagicMock(), manifest.id
        )
    finally:
        hosting._wait_for_http = orig_wait
        hosting._probe_path = orig_probe


class TestReachability:
    """可达性层：收到任意 HTTP 状态即存活。"""

    def test_http_ok_accepts_401(self, monkeypatch) -> None:
        def _raise(url, timeout=2.0):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

        monkeypatch.setattr(hosting, "urlopen_direct", _raise)
        assert hosting._http_ok(19999) is True

    def test_http_ok_accepts_404(self, monkeypatch) -> None:
        def _raise(url, timeout=2.0):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        monkeypatch.setattr(hosting, "urlopen_direct", _raise)
        assert hosting._http_ok(19999) is True

    def test_http_ok_rejects_connection_refused(self, monkeypatch) -> None:
        def _raise(url, timeout=2.0):
            raise OSError("connection refused")

        monkeypatch.setattr(hosting, "urlopen_direct", _raise)
        assert hosting._http_ok(19999) is False


class TestGuessedProbeSemantics:
    """guessed 探针仅诊断（BUG-499/BUG-781）：404 中性 / 401-403 受保护 /
    5xx 记 probe_notes，均不告警、不降级。"""

    def test_guessed_404_is_neutral(self) -> None:
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": False, "source": "guessed"}]
        )
        result = _evaluate(m, probe_results={"/health": (False, 404)})
        assert result["overall_status"] == "passed"
        assert not result["optional_warnings"]

    def test_guessed_401_is_protected_note_not_warning(self) -> None:
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": False, "source": "guessed"}]
        )
        result = _evaluate(m, probe_results={"/health": (False, 401)})
        assert result["overall_status"] == "passed"
        assert not result["optional_warnings"]
        assert any("受保护" in note for note in result["probe_notes"])

    def test_guessed_500_is_diagnostic_note_not_degraded(self) -> None:
        """BUG-781：guessed 探针仅诊断，5xx 失败记 probe_notes，不降级。"""
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": False, "source": "guessed"}]
        )
        result = _evaluate(m, probe_results={"/health": (False, 500)})
        assert result["overall_status"] == "passed"
        assert not result["optional_warnings"]
        assert any("/health" in note for note in result["probe_notes"])


class TestDiscoveredProbeOptional:
    """discovered 探针降为可选证据：失败只告警、不回滚。"""

    def test_discovered_mandatory_in_old_manifest_500_degrades_not_fails(self) -> None:
        # 旧实例 manifest 里 discovered 探针带 isMandatory=True——
        # effective_capability_contract 应降级为可选证据。
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": True, "source": "discovered"}]
        )
        result = _evaluate(m, probe_results={"/health": (False, 500)})
        assert result["overall_status"] == "degraded"
        assert result["mandatory_all_passed"] is True

    def test_discovered_401_note_not_failure(self) -> None:
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": True, "source": "discovered"}]
        )
        result = _evaluate(m, probe_results={"/health": (False, 401)})
        assert result["overall_status"] == "passed"
        assert any("受保护" in note for note in result["probe_notes"])


class TestUserDeclaredProbeGate:
    """就绪门槛：只有用户显式声明的探针失败才 failed。"""

    def test_user_probe_500_fails(self) -> None:
        m = _manifest(
            overrides={
                "probes": [{"path": "/public-health", "expectedStatus": 200}],
            }
        )
        result = _evaluate(m, probe_results={"/public-health": (False, 500)})
        assert result["overall_status"] == "failed"
        assert result["mandatory_all_passed"] is False

    def test_user_probe_expected_401_passes(self) -> None:
        m = _manifest(
            overrides={
                "probes": [{"path": "/health", "expectedStatus": 401}],
            }
        )
        # 真实 _probe_path 支持 expectedStatus 精确匹配：期望 401 且返回 401 → 通过。
        result = _evaluate(m, probe_results={"/health": (True, 401)})
        assert result["overall_status"] == "passed"

    def test_contract_declared_probe_still_gates(self) -> None:
        # 契约内 declared+mandatory 探针（项目显式声明）仍可作为门槛。
        m = _manifest(
            probes=[{"path": "/ready", "isMandatory": True, "source": "declared"}]
        )
        result = _evaluate(m, probe_results={"/ready": (False, 503)})
        assert result["overall_status"] == "failed"

    def test_disable_auto_probes_skips_contract_probes(self) -> None:
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": False, "source": "guessed"}],
            overrides={"probes": [], "disableAutoProbes": True},
        )
        result = _evaluate(m, probe_results={"/health": (False, 500)})
        assert result["overall_status"] == "passed"
        assert not result["optional_warnings"]


class TestCapabilityEvidenceNotFailure:
    """能力证据是证据不是门槛：未覆盖只告警。"""

    def test_missing_capabilities_warn_not_fail(self) -> None:
        m = _manifest(
            contract={
                "servesUi": True,
                "servesApi": True,
                "requiresDatabase": True,
                "requiresMigrations": False,
                "requiredProbes": [],
            }
        )
        result = _evaluate(m, probe_results={})
        assert result["overall_status"] == "degraded"
        assert any("能力证据未覆盖" in w for w in result["optional_warnings"])

    def test_api_probe_success_observes_api_capability(self) -> None:
        m = _manifest(
            contract={
                "servesUi": True,
                "servesApi": True,
                "requiresDatabase": False,
                "requiresMigrations": False,
                "requiredProbes": [
                    {"path": "/api/health", "isMandatory": False, "source": "discovered"}
                ],
            }
        )
        result = _evaluate(m, probe_results={"/api/health": (True, 200)})
        assert "api" in result["observed_capabilities"]


class TestStatusVerificationSeparation:
    """进程状态与验证结论分离：Status 不再写入 DEGRADED。"""

    def test_deploy_path_never_assigns_degraded(self) -> None:
        # 源码检查：hosting.py 中不再出现 Status.DEGRADED 赋值。
        import inspect

        source = inspect.getsource(hosting)
        assert "Status.DEGRADED" not in source


class TestDisableAutoProbesCoversDiscovered:
    """BUG-587：disableAutoProbes 同时关闭 guessed 与 discovered 自动探针。"""

    def test_effective_probes_keep_only_user_probes_when_auto_disabled(self) -> None:
        from local_webpage_access.verification_config import effective_capability_contract

        m = _manifest(
            probes=[
                {"path": "/health", "isMandatory": True, "source": "discovered"},
                {"path": "/api/", "isMandatory": False, "source": "guessed"},
            ],
            overrides={
                "probes": [{"path": "/ready", "expectedStatus": 200}],
                "disableAutoProbes": True,
            },
        )
        effective = effective_capability_contract(m)
        assert [p.path for p in effective.requiredProbes] == ["/ready"]

    def test_disable_auto_probes_also_skips_discovered_in_evaluation(self) -> None:
        m = _manifest(
            probes=[{"path": "/health", "isMandatory": True, "source": "discovered"}],
            overrides={"probes": [], "disableAutoProbes": True},
        )
        result = _evaluate(m, probe_results={"/health": (False, 500)})
        assert result["overall_status"] == "passed"
        assert not result["optional_warnings"]


# ---- merged from test_bug769_772_probes.py ----

class _RoutesHandler(http.server.BaseHTTPRequestHandler):
    routes = {
        "/": (200, "text/html", b"<html><body>Healthy UI</body></html>"),
        "/ok": (200, "application/json", b'{"ok":true}'),
        "/api/health": (200, "application/json", b'{"ok":true}'),
        "/unexpected": (204, "application/json", b""),
        "/private": (401, "text/html", b"<html>Sign in</html>"),
    }

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
            return
        code, ctype, body = self.routes.get(path, (404, "text/plain", b"Not found"))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        return


@pytest.fixture()
def probe_server() -> int:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RoutesHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _evaluate__bug769_772_probes(port: int, manifest) -> dict:
    """只隔离无关的等待阶段，业务探针走真实本机 HTTP。"""
    orig = hosting._wait_for_http
    hosting._wait_for_http = lambda *a, **k: True
    try:
        return hosting._evaluate_container_verification(
            port, manifest, MagicMock(), MagicMock(), manifest.id
        )
    finally:
        hosting._wait_for_http = orig


# ---- BUG-769：declared 严格匹配，自动探针保留宽松族 -------------------------------


def test_declared_expected_200_rejects_204(probe_server: int) -> None:
    m = _manifest(
        probes=[{"path": "/unexpected", "expectedStatus": 200, "isMandatory": True, "source": "declared"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/unexpected", "expectedStatus": 200, "isMandatory": True, "source": "declared"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "failed"
    assert result["mandatory_all_passed"] is False
    assert "api" not in result["observed_capabilities"]


def test_discovered_probe_keeps_lenient_2xx_family(probe_server: int) -> None:
    """BUG-506 兼容策略：自动发现探针期望 200 时 204 仍视为通过并计为证据。"""
    m = _manifest(
        probes=[{"path": "/unexpected", "isMandatory": False, "source": "discovered"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/unexpected", "isMandatory": False, "source": "discovered"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "passed"
    assert "api" in result["observed_capabilities"]


# ---- BUG-770：证据探针禁止自动重定向 ------------------------------------------


def test_probe_path_does_not_follow_redirect(probe_server: int) -> None:
    passed, code, _ = hosting._probe_path(probe_server, "/redirect", expected_status=200)
    assert (passed, code) == (False, 302)
    # 用户明确期望重定向状态时按原响应 302 判定
    passed, code, _ = hosting._probe_path(probe_server, "/redirect", expected_status=302)
    assert (passed, code) == (True, 302)


def test_redirected_json_is_not_api_evidence(probe_server: int) -> None:
    m = _manifest(
        probes=[{"path": "/redirect", "isMandatory": True, "source": "declared"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/redirect", "isMandatory": True, "source": "declared"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "failed"
    assert "api" not in result["observed_capabilities"]


# ---- BUG-771：错误响应保留 Content-Type ---------------------------------------


def test_probe_path_keeps_content_type_on_http_error(probe_server: int) -> None:
    passed, code, ctype = hosting._probe_path(probe_server, "/private", expected_status=401)
    assert (passed, code) == (True, 401)
    assert ctype is not None and ctype.startswith("text/html")


def test_html_error_page_is_not_api_evidence(probe_server: int) -> None:
    """BUG-771/779：状态门槛（401 精确匹配）与 API 证据分层——HTML 错误页
    满足就绪门槛但不得计入 API 证据，整体降级为 degraded（证据缺失告警）。"""
    m = _manifest(
        probes=[{"path": "/private", "expectedStatus": 401, "isMandatory": True, "source": "declared"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/private", "expectedStatus": 401, "isMandatory": True, "source": "declared"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "degraded"
    assert result["mandatory_all_passed"] is True
    assert "api" not in result["observed_capabilities"]
    assert any("/private 返回 HTML" in note for note in result["probe_notes"])


def test_probe_path_closes_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    err = urllib.error.HTTPError(
        "http://127.0.0.1:1/x", 401, "Unauthorized", Message(), None
    )
    err.hdrs["Content-Type"] = "text/html"
    err.close = MagicMock()

    def _raise(url, *, timeout=None):
        raise err

    monkeypatch.setattr(hosting, "urlopen_no_redirect", _raise)
    assert hosting._probe_path(1, "/x", expected_status=401) == (True, 401, "text/html")
    err.close.assert_called_once()


# ---- BUG-772：就绪门槛与 API 证据分层 ------------------------------------------


def test_ui_only_app_html_200_passes_readiness_gate(probe_server: int) -> None:
    """纯网页应用（servesUi=True/servesApi=False）：用户声明 / expected=200，
    真实返回 200 text/html 是正确就绪结果，不得触发 mandatory 失败回滚。"""
    m = _manifest(
        contract={
            "servesUi": True,
            "servesApi": False,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [],
        },
        overrides={"probes": [{"path": "/", "expectedStatus": 200}]},
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "passed"
    assert result["mandatory_all_passed"] is True


# ---- BUG-779：混合 UI/API 应用的 HTML 首页不误判 mandatory 失败 -------------


def _mixed_manifest(api_probe: dict):
    """混合应用：servesUi+servesApi，首页用户声明 mandatory 探针 + API 探针。"""
    return _manifest(
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [api_probe],
        },
        overrides={"probes": [{"path": "/", "expectedStatus": 200}]},
    )


@pytest.mark.parametrize(
    "api_probe",
    [
        {"path": "/api/health", "isMandatory": False, "source": "discovered"},
        {"path": "/api/health", "isMandatory": False, "source": "declared"},
        {"path": "/api/health", "isMandatory": True, "source": "declared"},
    ],
)
def test_mixed_app_homepage_html_readiness_passes(probe_server: int, api_probe: dict) -> None:
    """首页 200 HTML 满足用户声明的就绪门槛；API 探针 200 JSON 提供证据——
    三种 API 探针配置下整体都必须通过，不得因首页 HTML 判 failed。"""
    result = _evaluate__bug769_772_probes(probe_server, _mixed_manifest(api_probe))
    assert result["overall_status"] == "passed"
    assert result["mandatory_all_passed"] is True
    assert result["observed_capabilities"] == ["api", "ui"]


# ---- BUG-780：纯重定向指令不计入 API 证据 ------------------------------------


def test_empty_redirect_is_not_api_evidence(probe_server: int) -> None:
    """discovered 探针期望 200、端点仅返回 302 + Location：宽松族可达性兼容
    保留，但跳转指令无实质内容，不得计为已观测 API 能力。"""
    m = _manifest(
        probes=[{"path": "/redirect", "expectedStatus": 200, "isMandatory": False, "source": "discovered"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/redirect", "expectedStatus": 200, "isMandatory": False, "source": "discovered"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert "api" not in result["observed_capabilities"]
    assert result["observed_capabilities"] == ["ui"]
    assert result["overall_status"] == "degraded"


def test_declared_expected_302_satisfies_readiness_gate(probe_server: int) -> None:
    """显式期望 302 的用户就绪门槛仍按原响应满足；302 同样不提供 API 证据。"""
    m = _manifest(
        probes=[{"path": "/redirect", "expectedStatus": 302, "isMandatory": True, "source": "declared"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/redirect", "expectedStatus": 302, "isMandatory": True, "source": "declared"}
            ],
        },
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["mandatory_all_passed"] is True
    assert "api" not in result["observed_capabilities"]


# ---- guessed 探针通过不告警、不降级（复查发现的中等缺陷）--------------------


def test_guessed_probe_pass_does_not_warn_or_degrade(probe_server: int) -> None:
    """guessed 探针（自动 /health 诊断）本就不具备 API 证据资格，通过后不得
    报「未计入 API 证据」告警——否则默认配置下健康应用由 passed 误判 degraded。"""
    m = _manifest(
        contract={
            "servesUi": True,
            "servesApi": False,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [
                {"path": "/ok", "isMandatory": False, "source": "guessed"},
            ],
        },
        overrides={"probes": [{"path": "/", "expectedStatus": 200}]},
    )
    result = _evaluate__bug769_772_probes(probe_server, m)
    assert result["overall_status"] == "passed"
    assert result["optional_warnings"] == []


# ---- merged from test_bug843_access_probe_semantics.py ----

def _probe(status=None, length=None, ctype=None):
    p = UrlProbe(url="http://127.0.0.1/x")
    p.status_code = status
    p.content_length = length
    p.content_type = ctype
    p.ok = status is not None and 200 <= status < 300
    return p


def _run_check(
    monkeypatch,
    html,
    *,
    absolute,
    prefixed,
    alias="demo",
    openapi_methods: dict[str, frozenset[str]] | None = None,
):
    """以受控探测结果执行 _check_api_paths，返回 (rep, calls)。

    默认注入空 OpenAPI 表，避免单测打到本机网关端口。
    """
    calls: list[str] = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return prefixed if f"/{alias}/" in url else absolute

    monkeypatch.setattr(access, "_http_get", fake_get)
    rep = InstanceAccessReport(instance_id="demo", path_alias=alias)
    _check_api_paths(
        rep,
        Config(staticGateway="caddy", staticGatewayPort=8080),
        alias,
        html,
        openapi_methods={} if openapi_methods is None else openapi_methods,
    )
    return rep


def test_concat_context_literal_not_extracted() -> None:
    """`BASE + '/api/...'` 拼接形态的字面量不是绝对路径证据（patent 形态）。"""
    js = 'const API="/demo";fetch(API+"/api/status");'
    assert _extract_api_paths(js) == []
    # 压缩产物形如 af="/demo/"+e 同理；独立字面量仍应抽取
    assert _extract_api_paths('fetch("/api/v1/members")') == ["/api/v1/members"]
    assert _extract_api_paths('af="/demo/"+"/api/x"') == []


def test_template_literal_static_path_extracted() -> None:
    """无插值的模板字面量也是绝对路径证据；带插值则不是完整路径。"""
    assert _extract_api_paths("fetch(`/api/v1/members`)") == ["/api/v1/members"]
    assert _extract_api_paths("fetch(`/api/${id}`)") == []


def test_indirect_concat_variable_is_not_absolute_evidence() -> None:
    """BUG-1047：变量间接拼接（base + 路径变量）不得被当成死写绝对路径。"""
    js = 'const P = "/demo"; const EP = "/api/v1/members"; fetch(P + EP);'
    assert _extract_api_paths(js) == []
    # 直接使用变量、或绝对 base 在左侧拼接时仍是绝对证据。
    assert _extract_api_paths('const EP = "/api/v1/members"; fetch(EP);') == [
        "/api/v1/members"
    ]
    assert _extract_api_paths('const API = "/api"; fetch(API + "/v1/members");') == [
        "/api"
    ]


def test_extract_api_paths_keeps_root_trailing_slash() -> None:
    """`fetch("/api/")` 必须抽到带尾斜杠的根路径，不能漏成默认兜底。"""
    assert _extract_api_paths('fetch("/api/")') == ["/api/"]
    assert _extract_api_paths("fetch('/api/')") == ["/api/"]
    assert _extract_api_paths('fetch("/api")') == ["/api"]
    assert _extract_api_paths('fetch("/api/v1/")') == ["/api/v1/"]


def test_post_only_endpoints_are_uncertain_not_mismatch(monkeypatch) -> None:
    """两侧 404（prd-review 形态：POST-only 端点）→ 不确定，不计错位不升 WARN。"""
    rep = _run_check(
        monkeypatch,
        'axios.post("/api/auth/login")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
    )
    assert rep.api_findings and not any(f.mismatch for f in rep.api_findings)
    assert all(f.uncertain for f in rep.api_findings)
    assert rep.status != "warn"
    # #155：不确定说明走 notes（info），不进 findings
    assert not any("不确定" in f for f in rep.findings)
    assert any("不确定" in n for n in rep.notes)
    assert rep.findings == []


def test_old_probable_branch_removed(monkeypatch) -> None:
    """根 404 + 带前缀非空 JSON 404（旧「疑似」分支）不再判错位。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/v1/x")',
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=404, length=64, ctype="application/json"),
    )
    assert not any(f.mismatch for f in rep.api_findings)
    assert all("路径错位：" not in f for f in rep.findings)


def test_real_mismatch_still_detected(monkeypatch) -> None:
    """真错位（根 404、带前缀 200 有实体）仍要检出并升 WARN。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/v1/members")',
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=200, length=128, ctype="application/json"),
    )
    assert rep.api_findings[0].mismatch is True
    assert rep.api_findings[0].uncertain is False
    assert rep.status == "warn"
    assert any("路径错位" in f for f in rep.findings)


def test_mismatch_with_prefixed_auth_route(monkeypatch) -> None:
    """带前缀 401（路由存在、需鉴权）+ 根 404 也构成错位证据。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/v1/me")',
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=401, length=31, ctype="application/json"),
    )
    assert rep.api_findings[0].mismatch is True


def test_root_html_fallback_is_not_route_exists(monkeypatch) -> None:
    """BUG-1047：入口根返回 200 text/html 只是根站/SPA 回退，不能证明 API 存在。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=200, length=512, ctype="text/html"),
        prefixed=_probe(status=200, length=64, ctype="application/json"),
        openapi_methods={},
    )
    assert rep.api_findings[0].mismatch is True
    assert rep.status == "warn"
    assert any("HTML 回退" in f for f in rep.findings)
    assert not any("0 字节" in f for f in rep.findings)


def test_absolute_route_exists_is_not_mismatch(monkeypatch) -> None:
    """根 405/401（路由存在、方法/鉴权受限）不判错位也不算不确定。"""
    for status in (405, 401, 422):
        rep = _run_check(
            monkeypatch,
            'fetch("/api/auth/login")',
            absolute=_probe(status=status, length=12, ctype="application/json"),
            prefixed=_probe(status=status, length=12, ctype="application/json"),
        )
        assert not any(f.mismatch or f.uncertain for f in rep.api_findings), status


def test_default_paths_uncertain_not_reported(monkeypatch) -> None:
    """默认兜底路径的 404/404 保持静默（无 API 项目不产噪音）。"""
    rep = _run_check(
        monkeypatch,
        html=None,
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=404, length=0),
    )
    assert rep.api_findings and not any(f.mismatch for f in rep.api_findings)
    assert rep.findings == []


def test_empty_200_root_still_counts_missing(monkeypatch) -> None:
    """根空 200 的经典形态仍判错位（使用明确发现的端点，避免落回默认兜底）。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=200, length=0, ctype="text/html"),
        prefixed=_probe(status=200, length=256, ctype="application/json"),
    )
    assert rep.api_findings[0].mismatch is True


def test_default_fallback_empty_200_root_is_info_only(monkeypatch) -> None:
    """IMP-070：默认兜底路径即使根空 200、前缀 JSON 可达，也只记 ℹ。"""
    rep = _run_check(
        monkeypatch,
        html=None,
        absolute=_probe(status=200, length=0, ctype="text/html"),
        prefixed=_probe(status=200, length=256, ctype="application/json"),
    )
    assert not any(f.mismatch for f in rep.api_findings)
    assert rep.status != "warn"
    assert rep.findings == []
    assert any("默认兜底" in n for n in rep.notes)


def test_issue155_uncertain_only_instance_stays_ok_in_review_and_text(monkeypatch) -> None:
    """#155：只有不确定项时实例/总体为 OK，文本以 ℹ 标示，JSON 暴露 notes。"""
    from local_webpage_access.access import AccessReviewReport, format_review_report

    rep = _run_check(
        monkeypatch,
        'axios.get("/api/v1/")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
    )
    # 模拟 review_access 末尾的状态计算口径：只看 findings
    rep.status = "warn" if rep.findings else "ok"
    assert rep.status == "ok"
    assert rep.to_dict()["notes"] == rep.notes and rep.notes

    report = AccessReviewReport(lan_ip="127.0.0.1", backend="caddy", static_gateway_port=8080)
    report.instances.append(rep)
    text = format_review_report(report)
    assert "ℹ" in text
    assert "总体：OK" in text


def test_issue155_real_mismatch_still_warns_alongside_uncertain(monkeypatch) -> None:
    """#155：真实错位与不确定并存时仍因错位升 WARN，不确定不被吞掉。"""
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        prefixed = "/demo/" in url
        if "/api/a" in url:  # 真错位：根 404、前缀 200 有实体
            return _probe(404, 0) if not prefixed else _probe(200, 64, "application/json")
        return _probe(404, 22, "application/json")  # /api/b：两侧 404 → 不确定

    monkeypatch.setattr(access, "_http_get", fake_get)
    rep = InstanceAccessReport(instance_id="demo", path_alias="demo")
    _check_api_paths(
        rep,
        Config(staticGateway="caddy", staticGatewayPort=8080),
        "demo",
        'fetch("/api/a");fetch("/api/b");',
        openapi_methods={},
    )
    assert rep.status == "warn"
    assert any("路径错位" in f for f in rep.findings)
    assert any("/api/b" in n and "不确定" in n for n in rep.notes)


def test_parse_openapi_methods_extracts_verbs_and_skips_templates() -> None:
    """IMP-070 二期：只收具体 path 的 HTTP method，跳过 {id} 模板。"""
    methods = _parse_openapi_methods(
        {
            "openapi": "3.1.0",
            "paths": {
                "/api/auth/login": {
                    "post": {"responses": {"200": {}}},
                    "parameters": [],
                    "summary": "login",
                },
                "/api/chat/models": {
                    "get": {"responses": {"200": {}}},
                    "head": {"responses": {"200": {}}},
                },
                "/api/items/{item_id}": {"get": {"responses": {"200": {}}}},
            },
        }
    )
    assert methods["/api/auth/login"] == frozenset({"post"})
    assert methods["/api/chat/models"] == frozenset({"get", "head"})
    assert "/api/items/{item_id}" not in methods


def test_parse_openapi_methods_rejects_invalid_documents() -> None:
    assert _parse_openapi_methods({}) == {}
    assert _parse_openapi_methods({"paths": None}) == {}
    assert _parse_openapi_methods({"paths": "/api"}) == {}
    assert _parse_openapi_methods({"paths": {"not-a-path": {"get": {}}}}) == {}
    # 普通 JSON 即使含 paths + HTTP 动词键，也不是 OpenAPI。
    assert _parse_openapi_methods({"paths": {"/api/items": {"post": None}}}) == {}
    assert _parse_openapi_methods({"paths": {"/api/items": {"post": {}}}}) == {}
    assert (
        _parse_openapi_methods(
            {"openapi": "3.1.0", "paths": {"/api/items": {"post": None}}}
        )
        == {}
    )


@pytest.mark.parametrize(
    "version",
    ["disabled", "2.0", "4.0.0", "3", "3.1", "3.1.0.1", "3.x", "", None, 3],
)
def test_parse_openapi_methods_rejects_unsupported_openapi_versions(version) -> None:
    doc = {"openapi": version, "paths": {"/api/items": {"post": {}}}}
    assert _parse_openapi_methods(doc) == {}


@pytest.mark.parametrize("version", ["disabled", "1.2", "2.0.0", "", None, 2])
def test_parse_openapi_methods_rejects_unsupported_swagger_versions(version) -> None:
    doc = {"swagger": version, "paths": {"/api/items": {"post": {}}}}
    assert _parse_openapi_methods(doc) == {}


def test_parse_openapi_methods_rejects_ambiguous_invalid_openapi_version() -> None:
    doc = {
        "openapi": "disabled",
        "swagger": "2.0",
        "paths": {"/api/items": {"post": {}}},
    }
    assert _parse_openapi_methods(doc) == {}


def test_parse_openapi_methods_accepts_swagger_2() -> None:
    methods = _parse_openapi_methods(
        {"swagger": "2.0", "paths": {"/api/x": {"get": {"responses": {"200": {}}}}}}
    )
    assert methods["/api/x"] == frozenset({"get"})


def test_parse_swagger_2_methods_prepends_base_path() -> None:
    methods = _parse_openapi_methods(
        {
            "swagger": "2.0",
            "basePath": "/api/v1/",
            "paths": {"/items": {"post": {"responses": {"201": {}}}}},
        }
    )
    assert methods == {"/api/v1/items": frozenset({"post"})}


def test_swagger_base_path_explains_dual_404(monkeypatch) -> None:
    methods = _parse_openapi_methods(
        {
            "swagger": "2.0",
            "basePath": "/api/v1",
            "paths": {"/items": {"post": {"responses": {"201": {}}}}},
        }
    )
    rep = _run_check(
        monkeypatch,
        'axios.post("/api/v1/items")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
        openapi_methods=methods,
    )
    assert not any(f.uncertain for f in rep.api_findings)
    assert any("OpenAPI" in n and "/api/v1/items" in n for n in rep.notes)


@pytest.mark.parametrize("version", ["disabled", "3.1", "3.1.0.1"])
def test_invalid_openapi_version_keeps_dual_404_uncertain(monkeypatch, version) -> None:
    methods = _parse_openapi_methods(
        {"openapi": version, "paths": {"/api/items": {"post": {}}}}
    )
    rep = _run_check(
        monkeypatch,
        'axios.post("/api/items")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
        openapi_methods=methods,
    )
    assert all(f.uncertain for f in rep.api_findings)
    assert any("不确定" in n for n in rep.notes)
    assert not any("OpenAPI 标明" in n for n in rep.notes)


def test_post_only_openapi_explains_dual_404(monkeypatch) -> None:
    """IMP-070 二期：OpenAPI 标明仅 POST 时，双 GET 404 不再记不确定。"""
    rep = _run_check(
        monkeypatch,
        'axios.post("/api/auth/login")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
        openapi_methods={"/api/auth/login": frozenset({"post"})},
    )
    assert rep.api_findings and not any(f.mismatch or f.uncertain for f in rep.api_findings)
    assert rep.status != "warn"
    assert rep.findings == []
    assert not any("不确定" in n for n in rep.notes)
    assert any("OpenAPI" in n and "POST" in n and "/api/auth/login" in n for n in rep.notes)


def test_openapi_get_dual_404_stays_uncertain(monkeypatch) -> None:
    """OpenAPI 含 GET 时，双 404 仍证据不足。"""
    rep = _run_check(
        monkeypatch,
        'axios.get("/api/chat/models")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=404, length=22, ctype="application/json"),
        openapi_methods={"/api/chat/models": frozenset({"get"})},
    )
    assert all(f.uncertain for f in rep.api_findings)
    assert any("不确定" in n for n in rep.notes)
    assert not any("OpenAPI" in n for n in rep.notes)


def test_openapi_only_paths_do_not_create_mismatch(monkeypatch) -> None:
    """OpenAPI 独有路径不得并入 discovered，不能升 WARN（一期边界）。"""
    rep = _run_check(
        monkeypatch,
        html=None,
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=200, length=64, ctype="application/json"),
        openapi_methods={"/api/v1/members": frozenset({"get"})},
    )
    assert not any(f.mismatch for f in rep.api_findings)
    assert rep.status != "warn"
    assert not any("路径错位" in f for f in rep.findings)


def test_discovered_mismatch_still_warns_with_openapi(monkeypatch) -> None:
    """页面发现的绝对路径 + 前缀 401，即使 OpenAPI 在场仍判错位。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/auth/me")',
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=401, length=31, ctype="application/json"),
        openapi_methods={"/api/auth/me": frozenset({"get"})},
    )
    assert rep.api_findings[0].mismatch is True
    assert rep.status == "warn"


def test_discovered_api_root_slash_is_mismatch(monkeypatch) -> None:
    """页面明确引用 /api/ 时，根 404 + 前缀 200 JSON 必须升 WARN，不得当默认兜底。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/")',
        absolute=_probe(status=404, length=0),
        prefixed=_probe(status=200, length=64, ctype="application/json"),
    )
    assert _extract_api_paths('fetch("/api/")') == ["/api/"]
    assert rep.api_findings[0].path == "/api/"
    assert rep.api_findings[0].mismatch is True
    assert rep.status == "warn"
    assert any("路径错位" in f and "/api/" in f for f in rep.findings)
    assert not any("默认兜底" in n for n in rep.notes)


def test_openapi_does_not_explain_empty_200(monkeypatch) -> None:
    """空 200 不是 404，即使 OpenAPI 仅 POST 也不得解释成 GET 404 为预期。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=200, length=0, ctype="application/json"),
        openapi_methods={"/api/items": frozenset({"post"})},
    )
    assert not any(f.mismatch for f in rep.api_findings)
    assert all(f.uncertain for f in rep.api_findings)
    assert not any("GET 404 为预期" in n for n in rep.notes)
    assert any("不确定" in n for n in rep.notes)


def test_openapi_does_not_explain_prefixed_204(monkeypatch) -> None:
    """根 404、前缀 204 是一端成功，不得解释成 GET 404 为预期。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=204, length=0, ctype="application/json"),
        openapi_methods={"/api/items": frozenset({"post"})},
    )
    assert rep.api_findings[0].mismatch is True
    assert not rep.api_findings[0].uncertain
    assert rep.status == "warn"
    assert any("路径错位" in f for f in rep.findings)
    assert not any("GET 404 为预期" in n for n in rep.notes)


@pytest.mark.parametrize("status", [204, 205])
def test_prefixed_no_content_success_with_html_type_is_route_exists(
    monkeypatch, status: int
) -> None:
    """BUG-1047：204/205 无正文，即使 Content-Type 是 text/html 也证明路由到达。

    SPA 回退必须“带正文”；无正文成功码被当成 HTML 回退会漏报真实错位。
    """
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=404, length=22, ctype="application/json"),
        prefixed=_probe(status=status, length=0, ctype="text/html"),
        openapi_methods={},
    )
    assert rep.api_findings[0].mismatch is True
    assert rep.status == "warn"
    assert not any("HTML 回退" in n for n in rep.notes)


def test_uncertain_note_describes_empty_200_not_only_404(monkeypatch) -> None:
    """BUG-1047：两端都空 200 时提示不得说成“均 404”。"""
    rep = _run_check(
        monkeypatch,
        'fetch("/api/items")',
        absolute=_probe(status=200, length=0, ctype="application/json"),
        prefixed=_probe(status=200, length=0, ctype="application/json"),
        openapi_methods={},
    )
    assert rep.api_findings[0].uncertain is True
    assert any("空 200" in n for n in rep.notes)


def test_openapi_verbs_strip_query_and_keep_trailing_slash() -> None:
    """查规范时去掉 query，但 /api/items 与 /api/items/ 不得互相借用。"""
    table = {
        "/api/items": frozenset({"get"}),
        "/api/items/": frozenset({"post"}),
    }
    assert _openapi_verbs_for("/api/items?mode=short", table) == frozenset({"get"})
    assert _openapi_verbs_for("/api/items", table) == frozenset({"get"})
    assert _openapi_verbs_for("/api/items/", table) == frozenset({"post"})
    assert _openapi_verbs_for("/api/missing?x=1", table) is None


# ---- merged from test_health_probe_s1_04.py ----

# ---- 状态判定 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected", "lenient", "matched"),
    [
        (200, 200, False, True),
        (204, 200, False, False),  # BUG-769：用户显式声明 200 严格匹配
        (204, 200, True, True),  # BUG-506：自动探针保留 2xx/3xx 宽松族
        (302, 200, False, False),
        (302, 200, True, True),
        (500, 200, False, False),
        (200, 201, False, False),  # 声明 201 时 200 不再“一律通过”
        (201, 201, True, True),  # 非 200 声明值即使宽松族也精确匹配
        (200, 401, False, False),
        (401, 401, False, True),
        (401, None, False, False),
    ],
)
def test_status_matches_declared_strict_auto_lenient(
    code: int, expected, lenient: bool, matched: bool
) -> None:
    assert hosting._status_matches(code, expected, lenient_family=lenient) is matched


def test_is_html_content_type() -> None:
    assert hosting._is_html_content_type("text/html; charset=utf-8")
    assert hosting._is_html_content_type("application/xhtml+xml")
    assert not hosting._is_html_content_type("application/json")
    assert not hosting._is_html_content_type(None)


# ---- 真实 HTTP 服务上的 _probe_path ---------------------------------------------


class _RoutesHandler__health_probe_s1_04(http.server.BaseHTTPRequestHandler):
    routes = {
        "/app": (200, "text/html; charset=utf-8", b"<!doctype html><html></html>"),
        "/api/health": (200, "application/json", b'{"ok":true}'),
        "/api/private": (401, "application/json", b'{"detail":"auth"}'),
    }

    def do_GET(self) -> None:  # noqa: N802
        # mark_probe_url 会附加探测标记查询串，匹配前去掉
        path = self.path.split("?", 1)[0]
        code, ctype, body = self.routes.get(path, (404, "text/plain", b"nf"))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # noqa: D401
        return


@pytest.fixture()
def route_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RoutesHandler__health_probe_s1_04)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_probe_path_returns_content_type_for_html_and_json(route_server: int) -> None:
    assert hosting._probe_path(route_server, "/api/health") == (
        True,
        200,
        "application/json",
    )
    passed, code, ctype = hosting._probe_path(route_server, "/app")
    assert (passed, code) == (True, 200)
    assert hosting._is_html_content_type(ctype)


def test_probe_path_declared_401_is_exact_match(route_server: int) -> None:
    passed, code, _ = hosting._probe_path(route_server, "/api/private", expected_status=401)
    assert (passed, code) == (True, 401)
    passed, code, _ = hosting._probe_path(route_server, "/api/private")
    assert (passed, code) == (False, 401)


def test_probe_path_connection_refused_returns_none_triplet() -> None:
    assert hosting._probe_path(1, "/x", timeout=0.2) == (False, None, None)


# ---- N2：HTML 不计为 API 证据（完整验证流程）------------------------------------


def _evaluate__health_probe_s1_04(monkeypatch, manifest, *, passed: bool, code: int, ctype: str | None) -> dict:
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(hosting, "_probe_path", lambda *a, **k: (passed, code, ctype))
    return hosting._evaluate_container_verification(
        19999, manifest, MagicMock(), MagicMock(), manifest.id
    )


def test_discovered_probe_returning_html_is_not_api_evidence(monkeypatch) -> None:
    m = _manifest(
        probes=[{"path": "/api/v1/public-health", "isMandatory": False, "source": "discovered"}]
    )
    result = _evaluate__health_probe_s1_04(monkeypatch, m, passed=True, code=200, ctype="text/html; charset=utf-8")
    assert result["overall_status"] == "degraded"
    assert any("/api/v1/public-health 返回 HTML" in note for note in result["probe_notes"])


def test_discovered_probe_returning_json_still_counts(monkeypatch) -> None:
    m = _manifest(
        probes=[{"path": "/api/v1/public-health", "isMandatory": False, "source": "discovered"}]
    )
    result = _evaluate__health_probe_s1_04(monkeypatch, m, passed=True, code=200, ctype="application/json")
    assert result["overall_status"] == "passed"
    assert result["probe_notes"] == []


def test_declared_mandatory_probe_returning_html_keeps_readiness(monkeypatch) -> None:
    # BUG-772/779：servesApi 是全应用能力声明，不给单个探针制造非 HTML
    # 内容契约——mandatory 声明探针返回 HTML 时就绪结果保留，仅不计为
    # API 证据；无其他证据时整体降级为 degraded（证据缺失告警）。
    m = _manifest(
        probes=[{"path": "/ready", "isMandatory": True, "source": "declared"}],
        contract={
            "servesUi": True,
            "servesApi": True,
            "requiresDatabase": False,
            "requiresMigrations": False,
            "requiredProbes": [{"path": "/ready", "isMandatory": True, "source": "declared"}],
        },
    )
    result = _evaluate__health_probe_s1_04(monkeypatch, m, passed=True, code=200, ctype="text/html")
    assert result["overall_status"] == "degraded"
    assert result["mandatory_all_passed"] is True
    assert "api" not in result["observed_capabilities"]
    assert any("/ready 返回 HTML" in note for note in result["probe_notes"])


# ---- 源码发现：N2 / #50 前半 -----------------------------------------------------


def test_health_path_re_accepts_prefixed_health_names() -> None:
    for route in (
        "/health",
        "/healthz",
        "/api/v1/public-health",
        "/healthcheck",
        "/health-check",
        "/health_check",
        "/ping",
    ):
        assert _HEALTH_PATH_RE.search(route), route
    for route in ("/healthy-users", "/users", "/api/v1/members", "/unhealth-data"):
        assert not _HEALTH_PATH_RE.search(route), route


def _backend(kind: str = "python") -> DeploymentCandidate:
    return DeploymentCandidate(
        kind=kind,
        runtime="docker_compose",
        servingMode="container",
        form="backend-container",
    )


def test_discovery_reaches_routes_four_levels_deep(tmp_path: Path) -> None:
    deep = tmp_path / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "app.py").write_text(
        '@app.get("/api/v1/public-health")\ndef h():\n    return {}\n', encoding="utf-8"
    )
    probes = _discover_health_probes(ProjectEvidence(root=str(tmp_path)), _backend())
    assert [p.path for p in probes] == ["/api/v1/public-health"]
    assert probes[0].source == "discovered"
    assert probes[0].isMandatory is False


def _capture_warnings(fn) -> list[str]:
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Handler(level=logging.WARNING)
    cg_log.addHandler(handler)
    orig_level = cg_log.level
    cg_log.setLevel(logging.WARNING)
    try:
        fn()
    finally:
        cg_log.removeHandler(handler)
        cg_log.setLevel(orig_level)
    return [r.getMessage() for r in records if r.levelno == logging.WARNING]


def test_discovery_warns_when_no_route_declarations(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    messages = _capture_warnings(
        lambda: _discover_health_probes(ProjectEvidence(root=str(tmp_path)), _backend()),
    )
    assert any("解析到 0 条路由声明" in m and str(tmp_path) in m for m in messages)


def test_discovery_warns_when_file_cap_reached(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(candidate_generator, "_DISCOVERY_MAX_FILES", 2)
    for i in range(3):
        (tmp_path / f"m{i}.py").write_text(
            f'@app.get("/health{i}")\ndef h():\n    return {{}}\n', encoding="utf-8"
        )
    messages = _capture_warnings(
        lambda: _discover_health_probes(ProjectEvidence(root=str(tmp_path)), _backend()),
    )
    assert any("文件数上限 2" in m for m in messages)


def test_discovery_no_warning_when_routes_found(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text(
        '@app.get("/health")\ndef h():\n    return {}\n', encoding="utf-8"
    )
    messages = _capture_warnings(
        lambda: _discover_health_probes(ProjectEvidence(root=str(tmp_path)), _backend()),
    )
    assert messages == []


# ---- merged from test_health_probe_s2_06.py ----

def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _discover(tmp_path: Path, *, kind: str = "python", source_subdir: str | None = None):
    backend = DeploymentCandidate(
        kind=kind,
        runtime="docker_compose",
        servingMode="container",
        form="backend-container",
        sourceSubdir=source_subdir,
    )
    return _discover_health_probes(ProjectEvidence(root=str(tmp_path)), backend)


# ---- FastAPI：APIRouter 第 1 层（翻转 repro.py::test_50 的前缀合成断言）-------


def test_50_router_prefix_composed_and_deep_route_walked(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "backend/app/health.py",
        'router = APIRouter(prefix="/api/v1")\n@router.get("/health")\ndef f(): pass',
    )
    _write(
        tmp_path,
        "backend/app/api/v1/health.py",
        '@router.get("/ready")\ndef g(): pass',
    )
    probes = _discover(tmp_path, source_subdir="backend")
    by_path = {p.path: p for p in probes}
    # APIRouter(prefix=...) 第 1 层合成 /api/v1/health；但扫描到的文件中
    # 没有 include_router 挂载点，挂载前缀无法证实 → 低置信度 + 说明
    assert by_path["/api/v1/health"].confidence == "low"
    assert "include_router" in by_path["/api/v1/health"].description
    # 深度 6（S1-04）可达深层文件；router 未解析到挂载点 → 低置信度 + 说明
    assert by_path["/ready"].confidence == "low"
    assert "挂载前缀" in by_path["/ready"].description

    # 翻转原断言：public-health 命名（S1-04）即便前缀未知也不再被漏掉，
    # 以路由原文低置信度入探针。
    (tmp_path / "backend" / "app" / "health.py").write_text(
        '@router.get("/public-health")\ndef f(): pass', encoding="utf-8"
    )
    probes2 = _discover(tmp_path, source_subdir="backend")
    public_health = {p.path: p for p in probes2}["/public-health"]
    assert public_health.confidence == "low"
    assert public_health.source == "discovered"
    assert public_health.isMandatory is False


def test_api_router_prefix_with_local_include_router_stack(tmp_path: Path) -> None:
    """两层都在同一文件：include_router(router, prefix=...) 叠加 APIRouter 前缀。"""
    _write(
        tmp_path,
        "main.py",
        "from fastapi import FastAPI, APIRouter\n"
        "app = FastAPI()\n"
        'router = APIRouter(prefix="/v1")\n'
        'app.include_router(router, prefix="/api")\n'
        '@router.get("/health")\ndef h(): pass',
    )
    probes = _discover(tmp_path)
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/health", "high")]


# ---- FastAPI：include_router 模块跨文件（home-bookshelf 布局）-----------------


def test_include_router_cross_module_prefix_two_layers(tmp_path: Path) -> None:
    """home-bookshelf 验收形态：api/v1/health.py 的路由与入口前缀拼成
    /api/v1/public-health，不再依赖手工 ``lwa probe set``。"""
    _write(
        tmp_path,
        "backend/app/main.py",
        "from fastapi import FastAPI\n"
        "from app.api.v1 import health\n"
        "app = FastAPI()\n"
        'app.include_router(health.router, prefix="/api/v1")\n',
    )
    _write(
        tmp_path,
        "backend/app/api/v1/health.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("/public-health")\ndef h():\n    return {}\n',
    )
    _write(
        tmp_path,
        "backend/app/api/v1/books.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("/books")\ndef b():\n    return []\n',  # 非健康命名，不入探针
    )
    probes = _discover(tmp_path, source_subdir="backend")
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/public-health", "high")]


def test_include_router_module_prefix_combined_with_api_router_prefix(tmp_path: Path) -> None:
    """跨文件模块自身还带 APIRouter 前缀时两层相乘。"""
    _write(
        tmp_path,
        "main.py",
        "from fastapi import FastAPI\n"
        "from api import health\n"
        "app = FastAPI()\n"
        'app.include_router(health.router, prefix="/api")\n',
    )
    _write(
        tmp_path,
        "api/health.py",
        "from fastapi import APIRouter\n"
        'router = APIRouter(prefix="/v1")\n'
        '@router.get("/health")\ndef h(): pass',
    )
    probes = _discover(tmp_path)
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/health", "high")]


def test_include_router_chain_with_intermediate_api_router_constructor_prefix(
    tmp_path: Path,
) -> None:
    """BUG-786 回归（home-bookshelf 真实形态，39 条路由）：中间层
    ``api_router = APIRouter(prefix="/api/v1")`` 的构造器前缀要沿
    ``api_router.include_router(health.router)`` +
    ``app.include_router(api_router)`` 链累加，合成
    ``/api/v1/public-health``——此前漏掉中间层前缀，错标 high 的
    ``/public-health`` 实测返回 SPA 兜底 HTML。"""
    _write(
        tmp_path,
        "backend/app/main.py",
        "from fastapi import FastAPI\n"
        "from app.api.router import api_router\n"
        "app = FastAPI()\n"
        "app.include_router(api_router)\n",
    )
    _write(
        tmp_path,
        "backend/app/api/router.py",
        "from fastapi import APIRouter\n"
        "from app.api.v1 import health\n"
        'api_router = APIRouter(prefix="/api/v1")\n'
        "api_router.include_router(health.router)\n",
    )
    _write(
        tmp_path,
        "backend/app/api/v1/health.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("/public-health")\ndef h(): pass',
    )
    probes = _discover(tmp_path, source_subdir="backend")
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/public-health", "high")]


def test_apirouter_with_dependencies_kwarg_keeps_prefix(tmp_path: Path) -> None:
    """BUG-792：``APIRouter(dependencies=[Depends(...)], prefix="/api")`` 的嵌套
    括号不得在首个 ``)`` 截断参数——prefix 在其后时丢失会合成出缺前缀的错误
    路径并误标 high。include_router 同理（dependencies 在 prefix 前）。"""
    _write(
        tmp_path,
        "app/main.py",
        "from fastapi import FastAPI\n"
        "from app.api import api_router\n"
        "app = FastAPI()\n"
        "app.include_router(api_router)\n",
    )
    _write(
        tmp_path,
        "app/api.py",
        "from fastapi import APIRouter, Depends\n"
        "from app import health\n"
        "def _auth(): pass\n"
        'api_router = APIRouter(dependencies=[Depends(_auth)], prefix="/api")\n'
        "api_router.include_router(health.router, dependencies=[Depends(_auth)])\n",
    )
    _write(
        tmp_path,
        "app/health.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("/healthz")\ndef h(): pass',
    )
    probes = _discover(tmp_path)
    assert [(p.path, p.confidence) for p in probes] == [("/api/healthz", "high")]


# ---- Node：app.use 前缀 --------------------------------------------------------


def test_node_app_use_prefix_same_file(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "server.js",
        "const express = require('express');\n"
        "const app = express();\n"
        "const r = express.Router();\n"
        "app.use('/api/v1', r);\n"
        "r.get('/health', (req, res) => res.json({ok: true}));\n",
    )
    probes = _discover(tmp_path, kind="node")
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/health", "high")]


def test_node_app_use_prefix_cross_file_require(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "server.js",
        "const express = require('express');\n"
        "const app = express();\n"
        "const healthRouter = require('./routes/health');\n"
        "app.use('/api', healthRouter);\n",
    )
    _write(
        tmp_path,
        "routes/health.js",
        "const express = require('express');\n"
        "const router = express.Router();\n"
        "router.get('/public-health', (req, res) => res.json({ok: true}));\n"
        "module.exports = router;\n",
    )
    probes = _discover(tmp_path, kind="node")
    assert [(p.path, p.confidence) for p in probes] == [("/api/public-health", "high")]


def test_node_chained_use_prefix_two_layers(tmp_path: Path) -> None:
    """同文件链式挂载：app.use('/api', sub) + sub.use('/v1', r) → /api/v1/health。"""
    _write(
        tmp_path,
        "server.js",
        "const express = require('express');\n"
        "const app = express();\n"
        "const sub = express.Router();\n"
        "const r = express.Router();\n"
        "app.use('/api', sub);\n"
        "sub.use('/v1', r);\n"
        "r.get('/health', (req, res) => res.json({ok: true}));\n",
    )
    probes = _discover(tmp_path, kind="node")
    assert [(p.path, p.confidence) for p in probes] == [("/api/v1/health", "high")]


# ---- 合成失败：低置信度 + probeNotes 留痕（不造成假绿）-------------------------


def test_unresolvable_router_var_is_low_confidence(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "main.py",
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        '@router.get("/health")\ndef h(): pass',  # router 变量未定义、无处挂载
    )
    probes = _discover(tmp_path)
    assert [(p.path, p.confidence) for p in probes] == [("/health", "low")]
    assert "前缀" in probes[0].description


def test_node_unmounted_router_var_is_low_confidence(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "server.js",
        "const express = require('express');\n"
        "const router = express.Router();\n"
        "router.get('/health', (req, res) => res.json({ok: true}));\n",
    )
    probes = _discover(tmp_path, kind="node")
    assert [(p.path, p.confidence) for p in probes] == [("/health", "low")]


def test_low_confidence_probe_writes_probe_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    """低置信度探针：验证时写 probeNotes，但探针通过时整体仍 passed（只留痕不失败）。"""
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        hosting,
        "_probe_path",
        lambda *a, **k: (True, 200, "application/json"),
    )
    m = _manifest(
        probes=[
            {
                "path": "/health",
                "isMandatory": False,
                "source": "discovered",
                "confidence": "low",
            },
            {
                "path": "/api/v1/public-health",
                "isMandatory": False,
                "source": "discovered",
                "confidence": "high",
            },
        ]
    )
    result = hosting._evaluate_container_verification(
        19999, m, MagicMock(), MagicMock(), m.id
    )
    assert result["overall_status"] == "passed"
    low_notes = [n for n in result["probe_notes"] if "置信度低" in n]
    assert low_notes == ["/health 由静态路由扫描合成，置信度低（挂载前缀可能不完整）"]


# ---- merged from test_health_status.py ----

# ---- fixtures --------------------------------------------------------------


@pytest.fixture()
def workspace__health_status(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    return ws


@pytest.fixture()
def registry__health_status(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


@pytest.fixture()
def config__health_status(workspace_root: Path):
    from local_webpage_access.config import Config, PortPool

    return Config(portPool=PortPool(start=21000, end=21050))


def _seed_container(
    workspace__health_status: Workspace,
    registry__health_status: Registry,
    iid: str = "api",
    *,
    host_port: int | None = 21000,
    has_database: bool = False,
) -> InstanceManifest:
    workspace__health_status.ensure_app_dirs(iid)
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.PYTHON,
        stack=["fastapi"],
        hasDatabase=has_database,
        database=DatabaseConfig(type="sqlite", dataDir="data") if has_database else None,
        runtime=Runtime.DOCKER_COMPOSE,
        servingMode=ServingMode.CONTAINER,
        resourceProfile=ResourceProfile.SMALL,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName=f"lwa-{iid}",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            hostPort=host_port,
        ),
    )
    manifest.save(workspace__health_status.app_manifest_path(iid))
    registry__health_status.upsert_from_manifest(manifest)
    return manifest


def _seed_static(
    workspace__health_status: Workspace, registry__health_status: Registry, iid: str = "demo", *, host_port: int = 21100
) -> InstanceManifest:
    workspace__health_status.ensure_app_dirs(iid)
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
        static=StaticConfig(hostPort=host_port),
    )
    manifest.save(workspace__health_status.app_manifest_path(iid))
    registry__health_status.upsert_from_manifest(manifest)
    return manifest


# ---- http_ok ----------------------------------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):  # noqa: D401,N802
        pass


@pytest.fixture()
def http_server():
    port = _free_port()
    server = HTTPServer(("127.0.0.1", port), _OkHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield port
    server.shutdown()
    server.server_close()


def test_http_ok_true_on_200(http_server) -> None:
    ok, code = http_ok(http_server, timeout=2.0)
    assert ok is True
    assert code == 200


def test_run_probe_spec_treats_204_as_success_when_expected_200(monkeypatch) -> None:
    """BUG-506：discovered 探针默认 expectedStatus=200 时，真实 204 仍应按 2xx 通过。"""
    from types import SimpleNamespace

    from local_webpage_access.health import run_probe_spec
    from local_webpage_access.models import ProbeSpec

    def fake_urlopen(url, timeout=2.0):
        return SimpleNamespace(status=204, getcode=lambda: 204)

    monkeypatch.setattr("local_webpage_access.health.urlopen_direct", fake_urlopen)
    passed, code = run_probe_spec(
        18080,
        ProbeSpec(path="/health", expectedStatus=200, isMandatory=True, source="discovered"),
    )
    assert passed is True
    assert code == 204


def test_http_ok_false_on_closed_port() -> None:
    port = _free_port()  # 立刻关闭，没人监听
    ok, code = http_ok(port, timeout=1.0)
    assert ok is False
    assert code is None


def test_http_ok_ignores_env_http_proxy(http_server, monkeypatch) -> None:
    """BUG-380：无效 http_proxy 不得把本机健康服务误判为不可达。"""
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    ok, code = http_ok(http_server, timeout=2.0)
    assert ok is True
    assert code == 200


# ---- check_health ----------------------------------------------------------


def test_check_health_success_records_timestamp(workspace__health_status, registry__health_status, config__health_status, http_server) -> None:
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=http_server)
    result = check_health(workspace__health_status, config__health_status, registry__health_status, "api")
    assert isinstance(result, HealthResult)
    assert result.ok is True
    assert result.host_port == http_server
    row = registry__health_status.get_instance("api")
    assert row["last_health_check_at"] is not None


def test_check_health_failure_records_observation_message(workspace__health_status, registry__health_status, config__health_status) -> None:
    """M22：健康检查失败写观测错误/说明，不覆盖操作 last_error。"""
    port = _free_port()  # 无人监听
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=port)
    registry__health_status.update_last_error("api", "旧部署错误")
    result = check_health(workspace__health_status, config__health_status, registry__health_status, "api", timeout=1.0)
    assert result.ok is False
    row = registry__health_status.get_instance("api")
    assert row.get("observation_error") == "health_check_failed"
    assert "健康检查失败" in (row.get("observation_message") or "")
    assert row["last_error"] == "旧部署错误"
    events = registry__health_status.list_events("api")
    assert any(e["event_type"] == "health_check" for e in events)


def test_check_health_skips_when_no_port(workspace__health_status, registry__health_status, config__health_status) -> None:
    """无 hostPort 的实例（未部署）→ 跳过，不写 last_error。"""
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=None)
    result = check_health(workspace__health_status, config__health_status, registry__health_status, "api")
    assert result.ok is False
    assert result.host_port is None


def test_check_health_failure_keeps_registry_status_despite_stale_manifest(
    workspace__health_status, registry__health_status, config__health_status
) -> None:
    """BUG-521：探测失败不得用 manifest 陈旧 status 覆盖 registry，也不刷新 updated_at。"""
    port = _free_port()  # 无人监听 → 探测失败
    m = _seed_container(workspace__health_status, registry__health_status, "api", host_port=port)
    # 构造分叉：registry 为 running，manifest 陈旧为 stopped
    m.status = Status.STOPPED
    m.save(workspace__health_status.app_manifest_path("api"))
    old_updated_at = "2020-01-01T00:00:00"
    with registry__health_status.conn:
        registry__health_status.conn.execute(
            "UPDATE instances SET updated_at = ? WHERE id = ?",
            (old_updated_at, "api"),
        )

    result = check_health(workspace__health_status, config__health_status, registry__health_status, "api", timeout=1.0)

    assert result.ok is False
    row = registry__health_status.get_instance("api")
    assert row["status"] == "running"
    assert "健康检查失败" in (row.get("observation_message") or "")
    assert row["last_error"] is None
    assert row["updated_at"] == old_updated_at


def test_check_health_success_keeps_registry_status_despite_stale_manifest(
    workspace__health_status, registry__health_status, config__health_status, http_server
) -> None:
    """BUG-521：探测成功也不得用 manifest 陈旧 status 覆盖 registry。"""
    m = _seed_container(workspace__health_status, registry__health_status, "api", host_port=http_server)
    # 反向分叉：registry 为 failed，manifest 陈旧为 running
    m.status = Status.RUNNING
    m.save(workspace__health_status.app_manifest_path("api"))
    registry__health_status.update_status("api", Status.FAILED.value, last_error="旧错误")

    result = check_health(workspace__health_status, config__health_status, registry__health_status, "api")

    assert result.ok is True
    row = registry__health_status.get_instance("api")
    assert row["status"] == "failed"
    # M22：健康检查成功不得清空操作/部署失败原因
    assert row["last_error"] == "旧错误"


# ---- instance_status -------------------------------------------------------


def test_instance_status_container(workspace__health_status, registry__health_status, config__health_status) -> None:
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=21000)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "api")
    assert isinstance(st, InstanceStatus)
    assert st.id == "api"
    assert st.runtime == "docker-compose"
    assert st.status == "running"
    assert st.host_port == 21000
    assert st.internal_port == 8000


def test_instance_status_static(workspace__health_status, registry__health_status, config__health_status) -> None:
    _seed_static(workspace__health_status, registry__health_status, "demo", host_port=21100)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "demo")
    assert st.runtime == "shared-static"
    assert st.host_port == 21100


# ---- IMP-007：端口映射标签 ------------------------------------------------


def test_port_mapping_label_container(workspace__health_status, registry__health_status, config__health_status) -> None:
    """容器实例 internalPort≠hostPort 时生成 ``internalPort→hostPort`` 标签。"""
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=21000)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "api")
    assert st.port_mapping_label == "8000→21000"


def test_port_mapping_label_static_is_none(workspace__health_status, registry__health_status, config__health_status) -> None:
    """纯静态 HTML（manifest 无 internalPort）不展示误导性映射。"""
    _seed_static(workspace__health_status, registry__health_status, "demo", host_port=21100)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "demo")
    assert st.port_mapping_label is None


def test_port_mapping_label_static_from_manifest_internal_port(workspace__health_status, registry__health_status, config__health_status) -> None:
    """前端/静态项目：manifest.network.internalPort 与 hostPort 不同时展示映射。"""
    workspace__health_status.ensure_app_dirs("voiceprint")
    manifest = InstanceManifest(
        id="voiceprint",
        name="声纹演示",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(hostPort=18001, routeMode="name", routeHost="voiceprint"),
    )
    manifest.network.internalPort = 33001
    manifest.network.routeMode = "name"
    manifest.network.routeHost = "voiceprint"
    manifest.save(workspace__health_status.app_manifest_path("voiceprint"))
    registry__health_status.upsert_from_manifest(manifest)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "voiceprint")
    assert st.host_port == 18001
    assert st.internal_port == 33001
    assert st.port_mapping_label == "33001→18001"
    assert st.route_host == "voiceprint"


def test_port_mapping_label_same_port_is_none(workspace__health_status, registry__health_status, config__health_status) -> None:
    """internalPort==hostPort 时映射冗余，标签为 None。"""
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=8000)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "api")
    # internalPort=8000, hostPort=8000 → 无需展示映射
    assert st.port_mapping_label is None


def test_port_mapping_label_in_to_dict(workspace__health_status, registry__health_status, config__health_status) -> None:
    """to_dict() 暴露 portMappingLabel 字段供 API 使用。"""
    _seed_container(workspace__health_status, registry__health_status, "api", host_port=21000)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "api")
    d = st.to_dict()
    assert d["portMappingLabel"] == "8000→21000"
    assert d["internalPort"] == 8000
    assert d["hostPort"] == 21000
    # 核心身份字段序列化冒烟（原 test_status_to_dict 并入）
    assert d["id"] == "api"
    assert "desiredState" in d


def test_port_mapping_label_none_in_to_dict_for_static(workspace__health_status, registry__health_status, config__health_status) -> None:
    """静态实例 to_dict() 的 portMappingLabel 为 None。"""
    _seed_static(workspace__health_status, registry__health_status, "demo", host_port=21100)
    st = instance_status(workspace__health_status, config__health_status, registry__health_status, "demo")
    d = st.to_dict()
    assert d["portMappingLabel"] is None


def test_instance_status_missing_raises(workspace__health_status, registry__health_status, config__health_status) -> None:
    from local_webpage_access.errors import LifecycleError

    with pytest.raises(LifecycleError):
        instance_status(workspace__health_status, config__health_status, registry__health_status, "nope")


def test_all_statuses_returns_all(workspace__health_status, registry__health_status, config__health_status) -> None:
    _seed_container(workspace__health_status, registry__health_status, "api")
    _seed_static(workspace__health_status, registry__health_status, "demo")
    statuses = all_statuses(workspace__health_status, config__health_status, registry__health_status)
    assert {s.id for s in statuses} == {"api", "demo"}


def test_status_to_dict_includes_manager_list_fields(workspace__health_status, registry__health_status, config__health_status) -> None:
    """BUG-028：管理页列表需要 stack/database/servingMode/资源字段。"""
    _seed_container(workspace__health_status, registry__health_status, "api", has_database=True)
    registry__health_status.upsert_resources(
        "api",
        source_size_bytes=100,
        public_size_bytes=20,
        data_size_bytes=30,
        image_size_bytes=400,
        last_memory_bytes=123456,
        last_cpu_percent=7.5,
    )
    d = instance_status(workspace__health_status, config__health_status, registry__health_status, "api").to_dict()
    assert d["servingMode"] == "container"
    assert d["resourceProfile"] == "small"
    assert d["stack"] == ["fastapi"]
    assert d["database"] == "sqlite"
    assert d["sourceSizeBytes"] == 100
    assert d["publicSizeBytes"] == 20
    assert d["dataSizeBytes"] == 30
    assert d["imageSizeBytes"] == 400
    assert d["lastMemoryBytes"] == 123456
    assert d["lastCpuPercent"] == 7.5


# ---- sync_status -----------------------------------------------------------


def test_sync_status_observes_and_reports_change(workspace__health_status, registry__health_status, config__health_status, monkeypatch) -> None:
    """sync_status 调用 observe_status，状态变化时返回映射。"""
    _seed_container(workspace__health_status, registry__health_status, "api")

    # manifest 落 running，但容器实际没跑 → observe 改写 stopped
    class _FakeRT:
        def __init__(self, *a, **kw):
            pass

        def is_running(self, iid):
            return False

    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _FakeRT)
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRT)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "api")
    assert changed == {"api": "stopped"}
    assert registry__health_status.get_instance("api")["status"] == "stopped"


def test_sync_status_all_instances(workspace__health_status, registry__health_status, config__health_status, monkeypatch) -> None:
    _seed_container(workspace__health_status, registry__health_status, "api")
    _seed_static(workspace__health_status, registry__health_status, "demo")

    class _FakeRT:
        def __init__(self, *a, **kw):
            pass

        def is_running(self, iid):
            return False

    monkeypatch.setattr("local_webpage_access.hosting.DockerRuntime", _FakeRT)
    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRT)
    # 静态实例没在跑（无 pid 文件），也应被观测为 stopped
    changed = sync_status(workspace__health_status, config__health_status, registry__health_status)
    assert "api" in changed


def test_sync_status_converges_registry_manifest_divergence(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch
) -> None:
    """BUG-520：registry≠manifest 分叉时不得永远假报告变化、永不落库。"""
    m = _seed_static(workspace__health_status, registry__health_status, "demo")
    # 构造分叉：manifest 落 stopped，registry 落 failed（cancel/stale-building 只写 registry）
    m.status = Status.STOPPED
    m.save(workspace__health_status.app_manifest_path("demo"))
    registry__health_status.update_status("demo", Status.FAILED.value)

    # 观测固定返回 stopped
    monkeypatch.setattr(
        "local_webpage_access.lifecycle._observe_static_status",
        lambda *a, **k: Status.STOPPED,
    )

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "demo")
    assert changed == {"demo": "stopped"}
    assert registry__health_status.get_instance("demo")["status"] == "stopped"


def test_cli_status_syncs_before_display(workspace__health_status, registry__health_status, config__health_status, monkeypatch) -> None:
    """BUG-026：lwa status 输出前应先 observe/sync，避免显示陈旧 running。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    _seed_container(workspace__health_status, registry__health_status, "api")
    workspace__health_status.config_path.write_text(config__health_status.to_yaml(), encoding="utf-8")

    class _FakeRT:
        def __init__(self, *a, **kw):
            pass

        def is_running(self, iid):
            return False

    monkeypatch.setattr("local_webpage_access.docker_runtime.DockerRuntime", _FakeRT)
    monkeypatch.chdir(workspace__health_status.root)

    result = CliRunner().invoke(app, ["status", "api"])
    assert result.exit_code == 0, result.output
    assert "stopped" in result.output
    assert registry__health_status.get_instance("api")["status"] == "stopped"


# ---- 回归测试：BUG-048 ----------------------------------------------------
#
# BUG-048：构建进程崩溃后实例永久卡在 building，sync_status 又跳过 building 状态。
#          修复后 sync_status 对 building 状态做 stale 检测：超过阈值则回写 failed。


def test_sync_status_recovers_stale_building_with_build_row(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch
) -> None:
    """building 状态且有超时的 running builds 行 → sync_status 回收为 failed（BUG-048）。"""
    from local_webpage_access import status as status_mod

    _seed_container(workspace__health_status, registry__health_status, "api")
    registry__health_status.update_status("api", Status.BUILDING.value)
    # 写一条 started_at 远早于现在的 builds 行
    old_ts = "2020-01-01T00:00:00"
    registry__health_status.add_build("api", status="running", started_at=old_ts)
    # 压低阈值让测试快速触发
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 0.0)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "api")

    assert changed == {"api": "failed"}
    row = registry__health_status.get_instance("api")
    assert row["status"] == "failed"
    assert "stale building" in row["last_error"].lower()
    # 孤儿 builds 行应被收尾为 failed
    builds = registry__health_status.list_builds("api")
    assert builds[0]["status"] == "failed"
    # 回收事件
    events = registry__health_status.list_events("api")
    assert any(e["event_type"] == "build_recover" for e in events)


def test_sync_status_keeps_recent_building(workspace__health_status, registry__health_status, config__health_status, monkeypatch) -> None:
    """building 状态但 builds 行 started_at 未超时 → 不回收（BUG-048 边界）。"""
    from local_webpage_access import status as status_mod
    from local_webpage_access.logging import now_iso

    _seed_container(workspace__health_status, registry__health_status, "api")
    registry__health_status.update_status("api", Status.BUILDING.value)
    # 刚开始的构建
    registry__health_status.add_build("api", status="running", started_at=now_iso())
    # 阈值设大，确保不触发
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 999999.0)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "api")

    # building 状态保持不变，不触发 observe 也不回收
    assert changed == {}
    assert registry__health_status.get_instance("api")["status"] == "building"


def test_sync_status_observes_building_without_active_build(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch
) -> None:
    """BUG-166：无活跃 builds 的 building（如 host_static 被关机打断）应允许 observe 回写。"""
    from local_webpage_access import status as status_mod
    from local_webpage_access.models import Status as St

    _seed_static(workspace__health_status, registry__health_status, "demo", host_port=21177)
    registry__health_status.update_status("demo", Status.BUILDING.value)
    # 无 builds 行；updated_at 很新 → 未到 stale 阈值，旧逻辑会永久跳过 observe
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 999999.0)

    def _fake_observe(ws, cfg, reg, iid):
        reg.update_status(iid, St.RUNNING.value)
        return St.RUNNING

    monkeypatch.setattr("local_webpage_access.lifecycle.observe_status", _fake_observe)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "demo")

    assert changed == {"demo": "running"}
    assert registry__health_status.get_instance("demo")["status"] == "running"


def test_sync_status_recovers_stale_building_no_build_row(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch
) -> None:
    """building 状态但无 builds 行（如 host_static 路径）→ 用 updated_at 兜底（BUG-048）。"""
    from local_webpage_access import status as status_mod

    _seed_static(workspace__health_status, registry__health_status, "demo")
    registry__health_status.update_status("demo", Status.BUILDING.value)
    # 手动写入一个很久以前的 updated_at
    with registry__health_status.conn:
        registry__health_status.conn.execute(
            "UPDATE instances SET updated_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00", "demo"),
        )
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 0.0)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "demo")

    assert changed == {"demo": "failed"}
    assert registry__health_status.get_instance("demo")["status"] == "failed"


@pytest.mark.parametrize("build_status", ["success", "failed"])
def test_sync_status_recovers_building_with_old_finished_build(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch, build_status
) -> None:
    """BUG-129：最新构建已结束很久但实例仍 building 时也应自动回收。"""
    from local_webpage_access import status as status_mod

    _seed_container(workspace__health_status, registry__health_status, "api")
    registry__health_status.update_status("api", Status.BUILDING.value)
    build_id = registry__health_status.add_build("api", status=build_status, started_at="2020-01-01T00:00:00")
    with registry__health_status.conn:
        registry__health_status.conn.execute(
            "UPDATE builds SET finished_at = ? WHERE id = ?",
            ("2020-01-01T01:00:00", build_id),
        )
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 0.0)

    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "api")

    assert changed == {"api": "failed"}
    assert registry__health_status.get_instance("api")["status"] == "failed"


# ---- 回归测试：BUG-119 ----------------------------------------------------


def test_add_build_fails_prior_running_siblings(workspace__health_status, registry__health_status) -> None:
    """BUG-119：新 add_build 立刻关闭同实例其它 running 行。"""
    _seed_container(workspace__health_status, registry__health_status, "api")
    old_id = registry__health_status.add_build("api", status="running", started_at="2020-01-01T00:00:00")
    new_id = registry__health_status.add_build("api", status="running")
    builds = {b["id"]: b for b in registry__health_status.list_builds("api")}
    assert builds[old_id]["status"] == "failed"
    assert "被后续构建取代" in (builds[old_id].get("error_summary") or "")
    assert builds[new_id]["status"] == "running"


def test_sync_status_fails_shadowed_orphan_running_build(
    workspace__health_status, registry__health_status, config__health_status, monkeypatch
) -> None:
    """BUG-119：实例已 running 且最新构建成功时，仍回收被遮蔽的旧 running 行。"""
    from local_webpage_access import status as status_mod
    from local_webpage_access.logging import now_iso

    _seed_container(workspace__health_status, registry__health_status, "api")
    registry__health_status.update_status("api", Status.RUNNING.value)
    # 直接 SQL 插入历史孤儿（绕过 add_build 的兄弟关闭，模拟修复前数据）
    with registry__health_status.conn:
        registry__health_status.conn.execute(
            "INSERT INTO builds(instance_id, status, started_at, log_path) "
            "VALUES (?, 'running', ?, NULL)",
            ("api", "2020-01-01T00:00:00+08:00"),
        )
        orphan_id = int(registry__health_status.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    success_id = registry__health_status.add_build("api", status="running", started_at=now_iso())
    # add_build 会把孤儿标 failed；再手工改回 running 以模拟旧库状态
    with registry__health_status.conn:
        registry__health_status.conn.execute(
            "UPDATE builds SET status='running', finished_at=NULL, error_summary=NULL WHERE id=?",
            (orphan_id,),
        )
    registry__health_status.finish_build(success_id, status="success")
    monkeypatch.setattr(status_mod, "_STALE_BUILDING_SECONDS", 0.0)

    # observe 会改实例状态；桩掉避免依赖 docker
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.observe_status",
        lambda *a, **kw: Status.RUNNING,
    )
    changed = sync_status(workspace__health_status, config__health_status, registry__health_status, "api")

    assert changed == {}
    assert registry__health_status.get_instance("api")["status"] == "running"
    by_id = {b["id"]: b for b in registry__health_status.list_builds("api")}
    assert by_id[orphan_id]["status"] == "failed"
    assert by_id[success_id]["status"] == "success"


# ---- merged from test_bug773_774_resources_status.py ----

_BAD_REFS = [
    "//[invalid/lib.js",
    "http://cdn.example.com:99999/lib.js",
    "https://[::1/lib.js",
]


@pytest.mark.parametrize("src", _BAD_REFS)
def test_classify_resource_ref_invalid_is_skipped_not_raised(src: str) -> None:
    assert classify_resource_ref(src, base_url="/") == ("invalid", None)


def test_bad_external_ref_does_not_block_station_bundle_parsing() -> None:
    html = (
        '<script src="//[invalid/lib.js"></script>'
        '<script src="http://cdn.example.com:99999/lib.js"></script>'
        '<script src="/assets/app.js"></script>'
    )
    assert _extract_js_bundle_paths(html) == ["/assets/app.js"]

    fetched: list[str] = []

    def fake_fetch(url: str) -> str | None:
        fetched.append(url)
        return 'fetch("/api/v1/members")' if url.endswith("/assets/app.js") else None

    paths = _collect_api_paths(html, host_port=18000, fetch_text=fake_fetch)

    assert fetched == ["http://127.0.0.1:18000/assets/app.js"]
    assert "/api/v1/members" in paths


def test_bad_external_ref_does_not_break_alias_resolution_and_live_probe() -> None:
    html = '<script src="//[invalid/lib.js"></script><script src="assets/app.js"></script>'
    assert _resolve_alias_aware_script_urls("//[invalid/lib.js", path_alias="demo") == (
        None,
        None,
    )
    assert _collect_alias_live_probe_paths(html, "demo") == ["/demo/assets/app.js"]


def test_missing_manifest_is_reported_with_unknown_source(workspace, registry, config) -> None:
    _seed_static(workspace, registry, "demo", host_port=21100)
    workspace.app_manifest_path("demo").unlink()

    st = instance_status(workspace, config, registry, "demo")

    assert st.source_kind is None
    assert st.manifest_error
    assert "FileNotFoundError" in st.manifest_error
    payload = st.to_dict()
    assert payload["sourceKind"] is None
    assert payload["manifestError"] == st.manifest_error


def test_manifest_path_is_directory_is_reported_with_unknown_source(
    workspace, registry, config
) -> None:
    _seed_static(workspace, registry, "demo", host_port=21100)
    manifest_path = workspace.app_manifest_path("demo")
    manifest_path.unlink()
    manifest_path.mkdir()

    st = instance_status(workspace, config, registry, "demo")

    assert st.source_kind is None
    assert st.manifest_error
    assert "IsADirectoryError" in st.manifest_error
    assert st.to_dict()["sourceKind"] is None


# ---- merged from test_bug866_878.py ----

def _write_package_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


# ---- BUG-866（#97）：astro 前端识别 -------------------------------------------


def test_astro_project_detected_as_frontend_static(tmp_path: Path) -> None:
    """astro examples/portfolio 形态（astro 依赖 + build 脚本、无 SSR adapter）
    应识别为 frontend-static，而非 unknown/pending。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "name": "portfolio",
            "dependencies": {"astro": "^7.3.7"},
            "scripts": {"build": "astro build", "dev": "astro dev"},
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.servingMode == ServingMode.SHARED_STATIC
    assert result.form == "frontend-static"
    assert result.confidence == "high"
    assert result.entry.build == "npm run build"


def test_astro_with_node_ssr_adapter_is_backend(tmp_path: Path) -> None:
    """BUG-866（#97）：声明 @astrojs/node SSR adapter 的 astro 项目是后端容器形态。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "name": "astro-ssr",
            "dependencies": {"astro": "^7.3.7", "@astrojs/node": "^9.0.0"},
            "scripts": {"build": "astro build", "start": "node dist/server/entry.mjs"},
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "backend-container"
    assert result.runtime == Runtime.DOCKER_COMPOSE
    assert result.internalPort is not None


# ---- BUG-867（#98）：Flask 工厂包启动命令推断 ---------------------------------


def test_flask_factory_package_infers_gunicorn_factory(tmp_path: Path) -> None:
    """flask 教程式目录（pyproject 项目、无 app.py、flaskr/__init__.py 含
    create_app）应推断 gunicorn 工厂命令，而不是指向不存在模块的 flask run。"""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "flaskr"\ndependencies = ["flask"]\n'
    )
    pkg = tmp_path / "flaskr"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from flask import Flask\n\n\ndef create_app():\n    app = Flask(__name__)\n    return app\n"
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.confidence == "high"
    # CHK-V02：create_app() 的括号触发 sh -c 包裹（平台 CMD 安全惯例），
    # 内层命令应为 gunicorn 工厂形态而非 flask --app app dev server
    start = result.entry.start or ""
    assert 'gunicorn --workers 1 --threads 4 -b 0.0.0.0:8000 "flaskr:create_app()"' in start
    assert "flask --app app run" not in start
    # BUG-181 口径：internalPort 与启动命令绑定端口一致
    assert result.internalPort == 8000


def test_flask_factory_multiple_candidates_falls_back(tmp_path: Path) -> None:
    """多个包目录都声明 create_app 时不猜测，保持现状（flask --app app 兜底）。"""
    (tmp_path / "requirements.txt").write_text("flask\n")
    for name in ("flaskr", "api"):
        pkg = tmp_path / name
        pkg.mkdir()
        (pkg / "__init__.py").write_text("def create_app():\n    pass\n")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert "flask --app app run" in (result.entry.start or "")


def test_flask_no_factory_keeps_existing_fallback(tmp_path: Path) -> None:
    """BUG-867 对照：无工厂、无入口文件时保持 flask --app app 现状。"""
    (tmp_path / "requirements.txt").write_text("flask\n")
    result = Scanner().detect(tmp_path)
    assert "flask --app app run --host 0.0.0.0 --port 5000" == result.entry.start
    assert result.internalPort == 5000


# ---- BUG-871（#102）：包管理器包装解包后的 dev 判定 -----------------------------


def test_is_dev_node_script_unwraps_pm_dir_wrappers() -> None:
    """``yarn --cwd <dir> <script>`` / ``pnpm --dir`` / ``npm --prefix`` 解包后
    继续按目标脚本判定 dev 前缀（vite/tsx 等）。"""
    assert _is_dev_node_script("yarn --cwd ./excalidraw-app vite") is True
    assert _is_dev_node_script("pnpm --dir ./app tsx src/server.ts") is True
    assert _is_dev_node_script("npm --prefix ./app run nodemon server.js") is True
    # 解包后不是 dev 前缀的按生产处理
    assert _is_dev_node_script("yarn --cwd ./app node dist/server.js") is False
    assert _is_dev_node_script("yarn --cwd ./excalidraw-app start") is False
    # 未包装形态行为不变
    assert _is_dev_node_script("vite") is True
    assert _is_dev_node_script("tsx watch src/index.ts") is True
    assert _is_dev_node_script("node server.js") is False
    assert _is_dev_node_script(None) is False


def test_is_dev_node_script_unwraps_yarn_workspace() -> None:
    """``yarn workspace <name> run <script>`` 解包后按目标脚本判定。"""
    assert _is_dev_node_script("yarn workspace @app/web run vite") is True
    assert _is_dev_node_script("yarn workspace @app/web start") is False
    assert _is_dev_node_script("yarn workspace @app/api tsx src/server.ts") is True


def test_excalidraw_style_monorepo_is_frontend_static(tmp_path: Path) -> None:
    """excalidraw 式根 package.json（workspaces + 根 start 为
    ``yarn --cwd ./excalidraw-app start`` + 子包 vite）判为 frontend-static，
    而非 backend-container。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "name": "excalidraw-monorepo",
            "private": True,
            "workspaces": ["excalidraw-app"],
            "scripts": {"start": "yarn --cwd ./excalidraw-app start"},
        },
    )
    app = tmp_path / "excalidraw-app"
    app.mkdir()
    _write_package_json(
        app / "package.json",
        {
            "name": "excalidraw-app",
            "dependencies": {"react": "^19.0.0", "react-dom": "^19.0.0"},
            "devDependencies": {"vite": "^6.0.0"},
            "scripts": {"start": "vite", "build": "vite build"},
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "frontend-static"
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.kind == Kind.NODE


# ---- BUG-873（#104）：bun 锁文件安装命令 --------------------------------------


def test_bun_lock_infers_bun_install(tmp_path: Path) -> None:
    """现行文本锁 bun.lock 应识别为 bun install --frozen-lockfile。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "dependencies": {"react": "^18.0.0"},
            "scripts": {"build": "vite build"},
        },
    )
    (tmp_path / "bun.lock").write_text('{"lockfileVersion": 1}\n', encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "bun install --frozen-lockfile"


def test_bun_lockb_infers_bun_install(tmp_path: Path) -> None:
    """旧二进制锁 bun.lockb 不再错映射为 npm ci。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "dependencies": {"react": "^18.0.0"},
            "scripts": {"build": "vite build"},
        },
    )
    (tmp_path / "bun.lockb").write_bytes(b"\x8b\xb8...")
    result = Scanner().detect(tmp_path)
    assert result.entry.install == "bun install --frozen-lockfile"


def test_candidate_generator_bun_lock_infers_bun_install(tmp_path: Path) -> None:
    """candidate_generator 侧同步：根候选 install 同样识别 bun.lock。"""
    from local_webpage_access.evidence_collector import collect
    from local_webpage_access.candidate_generator import generate_candidates

    _write_package_json(
        tmp_path / "package.json",
        {
            "dependencies": {"react": "^18.0.0"},
            "scripts": {"build": "vite build"},
        },
    )
    (tmp_path / "bun.lock").write_text('{"lockfileVersion": 1}\n', encoding="utf-8")
    candidates = generate_candidates(collect(tmp_path))
    frontend = next(c for c in candidates if c.form == "frontend-static")
    assert frontend.entry.install == "bun install --frozen-lockfile"


# ---- BUG-878（#109）：Go 主服务拦截 ------------------------------------------


def _make_go_web_project(root: Path) -> None:
    """memos 式布局：根 go.mod + cmd/<name>/main.go + web/ React 前端。"""
    (root / "go.mod").write_text("module example.com/memos\n\ngo 1.26.2\n", encoding="utf-8")
    cmd = root / "cmd" / "memos"
    cmd.mkdir(parents=True)
    (cmd / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")
    web = root / "web"
    web.mkdir()
    _write_package_json(
        web / "package.json",
        {
            "name": "memos-web",
            "dependencies": {"react": "^19.0.0", "react-dom": "^19.0.0"},
            "devDependencies": {"vite": "^6.0.0"},
            "scripts": {"build": "vite build", "dev": "vite"},
        },
    )


def test_go_mod_with_web_frontend_pending(tmp_path: Path) -> None:
    """memos 实案：go.mod 主服务 + web/ 前端不得识别为 frontend-static 部署，
    应判 pending 且提示含 Go。"""
    _make_go_web_project(tmp_path)
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert result.confidence == "low"
    assert result.form == "unknown"
    assert any("Go" in n for n in result.notes)


def test_go_mod_only_project_pending_with_go_hint(tmp_path: Path) -> None:
    """仅 Go 主服务（无前端子目录候选）也应在兜底分支给出明确 Go 提示。"""
    (tmp_path / "go.mod").write_text("module example.com/svc\n\ngo 1.26.2\n", encoding="utf-8")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")
    result = Scanner().detect(tmp_path)
    assert result.pending is True
    assert any("Go" in n for n in result.notes)


def test_pure_vite_frontend_unaffected_by_go_rule(tmp_path: Path) -> None:
    """BUG-878 对照：无 go.mod 的纯 vite 前端不受影响。"""
    _write_package_json(
        tmp_path / "package.json",
        {
            "dependencies": {"react": "^18.0.0", "react-dom": "^18.0.0"},
            "devDependencies": {"vite": "^6.0.0"},
            "scripts": {"build": "vite build"},
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.form == "frontend-static"


def test_python_backend_subdir_unaffected_by_go_rule(tmp_path: Path) -> None:
    """BUG-878 对照：前后端分离且后端为 Python 的项目（fastapi-template 式）
    不受 Go 规则影响——backend/ 的 Python 候选仍是主服务。"""
    (tmp_path / "go.mod").write_text("module example.com/mixed\n\ngo 1.26.2\n", encoding="utf-8")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "requirements.txt").write_text("flask\n", encoding="utf-8")
    (backend / "app.py").write_text("app = None\n", encoding="utf-8")
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    _write_package_json(
        frontend / "package.json",
        {
            "name": "frontend",
            "dependencies": {"react": "^18.0.0"},
            "devDependencies": {"vite": "^6.0.0"},
            "scripts": {"build": "vite build"},
        },
    )
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.PYTHON
    assert result.source_subdir == "backend"
    assert not any("Go" in n for n in result.notes)


# ---- BUG-872（#103）：monorepo pending 提示引用真实 CLI 选项 --------------------


def test_classifier_pending_hint_uses_real_cli_option(tmp_path: Path) -> None:
    """多 web_server 子包的 pending 提示不得引用不存在的 --package，
    应引导真实可行的 --from-git <repo> --subdir <子包路径>。"""
    from local_webpage_access.package_classifier import classify_and_select

    _write_package_json(
        tmp_path / "package.json",
        {"name": "mono", "private": True, "workspaces": ["packages/*"]},
    )
    for name in ("api1", "api2"):
        pkg = tmp_path / "packages" / name
        pkg.mkdir(parents=True)
        _write_package_json(
            pkg / "package.json",
            {
                "name": f"@app/{name}",
                "dependencies": {"express": "^4.0.0"},
                "scripts": {"start": "node server.js"},
            },
        )
    result = classify_and_select(tmp_path)
    assert result.primary is None
    hint = next(n for n in result.notes if "pending" in n)
    assert "--package" not in hint
    assert "--subdir" in hint
    assert "--from-git" in hint


# ---- merged from test_bug880.py ----

def _write_package_json__bug880(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_excalidraw_style_repo(root: Path, *, root_start: str | None) -> None:
    """excalidraw 真实结构：绘图主应用（frontend_build）+ next 示例（唯一
    web_server）+ library 包。"""
    scripts = {"start": root_start} if root_start is not None else {}
    _write_package_json__bug880(
        root / "package.json",
        {
            "name": "excalidraw-monorepo",
            "private": True,
            "workspaces": ["excalidraw-app", "packages/*", "examples/*"],
            "scripts": scripts,
        },
    )
    _write_package_json__bug880(
        root / "excalidraw-app/package.json",
        {
            "name": "excalidraw-app",
            "dependencies": {"react": "^19.0.0", "vite": "^6.0.0"},
            "scripts": {"build": "vite build", "start": "vite preview"},
        },
    )
    _write_package_json__bug880(
        root / "examples/with-nextjs/package.json",
        {
            "name": "with-nextjs",
            "dependencies": {"next": "^15.0.0", "react": "^19.0.0"},
            "scripts": {"build": "next build", "start": "next start"},
        },
    )
    _write_package_json__bug880(
        root / "packages/excalidraw/package.json",
        {"name": "@excalidraw/excalidraw", "main": "dist/index.js"},
    )


def test_root_start_cwd_dir_overrides_single_web_server(tmp_path: Path) -> None:
    """BUG-880 主场景：根 start ``yarn --cwd ./excalidraw-app start`` 时
    选主不得被唯一 web_server 示例（examples/with-nextjs）劫持。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="yarn --cwd ./excalidraw-app start")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"
    assert any("根 start 脚本指定" in n for n in result.notes)


def test_root_start_override_end_to_end_scanner_shape(tmp_path: Path) -> None:
    """BUG-880：scanner 端到端——选主修正后整体形态为 frontend-static，
    build 锚定 excalidraw-app，不再是 backend-container + with-nextjs。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="yarn --cwd ./excalidraw-app start")
    result = Scanner().detect(tmp_path)
    assert result.pending is False
    assert result.kind == Kind.NODE
    assert result.runtime == Runtime.SHARED_STATIC
    assert result.form == "frontend-static"
    assert result.entry.build == "npm run build -w excalidraw-app"
    assert result.entry.buildOutputDir == "excalidraw-app/dist"
    assert "with-nextjs" not in (result.entry.build or "")


def test_root_start_yarn_workspace_name_form(tmp_path: Path) -> None:
    """``yarn workspace <name>`` 按包名匹配，同样优先于选主表。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="yarn workspace excalidraw-app start")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"


def test_root_start_flag_equals_form(tmp_path: Path) -> None:
    """``pnpm --dir=<dir>`` / ``npm --prefix=<dir>`` 等号写法同样识别。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="pnpm --dir=excalidraw-app start")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"


def test_no_root_start_keeps_decision_table(tmp_path: Path) -> None:
    """对照：根无 start 脚本时维持 §4.4 决策表（唯一 web_server 当选）。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start=None)
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_root_start_unrelated_script_keeps_decision_table(tmp_path: Path) -> None:
    """对照：根 start 未指向任何子包（普通脚本）时维持决策表。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="node server.js")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_root_start_target_not_deployable_falls_back(tmp_path: Path) -> None:
    """根 start 指向不可部署子包（library）时不强行选主，回落决策表。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="yarn --cwd ./packages/excalidraw start"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_root_start_points_outside_workspaces_keeps_table(tmp_path: Path) -> None:
    """根 start 指向 workspaces 之外（含越界 ..）时不得匹配，维持决策表。"""
    _make_excalidraw_style_repo(root=tmp_path, root_start="yarn --cwd ../evil start")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_root_start_pnpm_filter_name_form(tmp_path: Path) -> None:
    """BUG-892：``pnpm --filter <name>`` / ``-F`` 按包名定位主应用。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="pnpm --filter excalidraw-app start"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"

    _make_excalidraw_style_repo(root=tmp_path, root_start="pnpm -F excalidraw-app run start")
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"


def test_root_start_npm_workspace_forms(tmp_path: Path) -> None:
    """BUG-892：``npm -w <name>`` / ``--workspace=<name>`` 按包名定位主应用。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="npm run start -w excalidraw-app"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"

    _make_excalidraw_style_repo(
        root=tmp_path, root_start="npm --workspace=excalidraw-app run start"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"


def test_root_start_pnpm_filter_accepts_path_form(tmp_path: Path) -> None:
    """BUG-892：pnpm --filter 的值也接受子包相对路径（./excalidraw-app）。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="pnpm --filter ./excalidraw-app start"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"


def test_non_pm_command_dir_flag_keeps_decision_table(tmp_path: Path) -> None:
    """BUG-881：普通命令的 --dir/--prefix 参数不是包管理器定位选项——
    ``node server.js --dir excalidraw-app`` 不得劫持选主（复核反例）。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="node server.js --dir excalidraw-app"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_pm_command_with_other_pm_flag_keeps_decision_table(tmp_path: Path) -> None:
    """BUG-881：目录选项按包管理器归属——``yarn build --dir excalidraw-app``
    的 --dir 是 pnpm 选项（yarn 用 --cwd），不得作为定位提示。"""
    _make_excalidraw_style_repo(
        root=tmp_path, root_start="yarn build --dir excalidraw-app"
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "examples/with-nextjs"


def test_arg_forwarding_after_separator_keeps_decision_table(tmp_path: Path) -> None:
    """BUG-881 残留：``--`` 之后是转发给目标脚本的参数——
    ``npm run serve -- --prefix excalidraw-app`` 的 --prefix 属于应用
    （实测 npm 退出码 0、应用 argv 收到该参数），不得据此选主。"""
    for start in (
        "npm run serve -- --prefix excalidraw-app",
        "pnpm run serve -- --dir=excalidraw-app",
    ):
        _make_excalidraw_style_repo(root=tmp_path, root_start=start)
        result = classify_and_select(tmp_path)
        assert result.primary is not None
        assert result.primary.path == "examples/with-nextjs", start


def test_pm_dir_flag_before_separator_still_overrides(tmp_path: Path) -> None:
    """BUG-881 对照：定位选项在 ``--`` 之前仍是包管理器自身的——
    ``npm --prefix excalidraw-app run start -- --port 3000`` 照常选主。"""
    _make_excalidraw_style_repo(
        root=tmp_path,
        root_start="npm --prefix excalidraw-app run start -- --port 3000",
    )
    result = classify_and_select(tmp_path)
    assert result.primary is not None
    assert result.primary.path == "excalidraw-app"
