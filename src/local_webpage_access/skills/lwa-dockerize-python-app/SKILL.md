---
name: lwa-dockerize-python-app
description: >-
  Generate a minimal Dockerfile for a small FastAPI, Flask, Django, or other Python backend managed by lwa. Use when a Python instance is classified for docker-compose but has no Dockerfile, or when dependency files, interpreter version, application entrypoint, and container port need to be aligned.
---

# lwa-dockerize-python-app

> 为小型 Python 后端（FastAPI/Flask/Django）核对 manifest，交由 `lwa` 重新渲染 `Dockerfile`。
>
> **生成物不是真相。** `docker/Dockerfile` 会在 `lwa start` / `lwa rebuild` 时按 manifest **重新渲染**。不要手写或手改这份文件。持久字段是 `entry.install`、`entry.start`、`preStart`、`container.internalPort`、`systemDeps`、`buildHooks`。

## 何时触发

- 识别为 `kind: python`、`runtime: docker-compose`，但无 `Dockerfile`。
- daemon 或用户要把 Python 后端容器化（资源档位 small/medium）。

## 输入

1. 依赖清单：`pyproject.toml`（PEP 621）、`requirements.txt`、`Pipfile`、`poetry.lock`。
2. 入口线索：`main.py`/`app.py`、`pyproject.toml` 的 `[project.scripts]`、ASGI/WSGI 配置。
3. Python 版本：`pyproject.toml` 的 `requires-python`、`.python-version`、`runtime.txt`。
4. 初始 `local-web.json`（`container.internalPort`）。

## 输出

- 生成 `apps/<id>/docker/Dockerfile`（由 `dockerfile_templates.generate_dockerfile` 渲染）。
- 同步生成 `apps/<id>/.dockerignore`（排除 `node_modules` / `.git` / `__pycache__` / `.env` 等）。
- 修改 `local-web.json` 的 `container.internalPort` 与顶层 `entry.start`（`entry` 不在 `container` 里面）。

## 可修改文件

- `apps/<id>/local-web.json`。
- 不要手改 `apps/<id>/docker/Dockerfile` 或 `.dockerignore`；它们由 `lwa` 重新生成。

## 禁止事项

- 不使用 `privileged`、不挂载 Docker socket。
- 不以 root 运行（创建非 root user，如 `appuser`）。
- 不 `pip install` 到系统 site-packages（用虚拟环境或 `--user`）。
- 不用 `python:3` 这类浮动 tag（固定到 `python:3.13-slim` 等）。
- 不 `--reload` 生产启动（FastAPI/Flask 生产模式）。
- **禁止** `ADD https://...` 与 `RUN curl|sh` / `wget|sh`：经
  `dockerfile_templates.generate_dockerfile` 写出时会因 critical 审计失败被拒绝
  （见 [安全边界](../../../../docs/security-boundary.md)）。远程依赖改用 `COPY` + `pip install`。

## 处理流程

1. 确定 Python 版本：`requires-python` > `.python-version` > 默认 `3.13`。
2. 确定依赖安装方式：
   - `pyproject.toml` + `poetry.lock` → `poetry install --no-dev --no-root`
   - `pyproject.toml`（无 lock）→ `pip install .`
   - `requirements.txt` → `pip install -r requirements.txt`（模板使用 BuildKit
     `--mount=type=cache,target=/root/.cache/pip` 加速重复构建）
3. 推断启动命令（与 `scanner._python_start_command` 对齐）：
   - FastAPI / uvicorn / starlette：按布局选目标——`app/main.py` → `app.main:app`；
     `src/main.py` → `main:app`（Dockerfile 注 `PYTHONPATH=src`）；根 `main.py` →
     `main:app`；否则回退 `main:app`。
   - 顶层有 `alembic.ini` 时前置：`sh -c "alembic upgrade head && exec uvicorn …"`。
   - Flask / Django（IMP-066，V0.9.6+）：未显式声明 `entry.start` 且可唯一推断 WSGI 入口时，模板默认生成 **Gunicorn** 生产启动命令并按需补装依赖；无法唯一推断 WSGI 入口时才回退开发服务器（`flask --app app run --host 0.0.0.0 --port 5000` / `python manage.py runserver 0.0.0.0:8000`）并在 `lwa doctor` 与管理页详情输出开发服务器警告。
4. 生成 Dockerfile：依赖层（含可选 Node 工具链）在完整 `COPY current/` **之前**，
   避免源码改动打掉 pip/npm 缓存。
5. 写回 `local-web.json`。

## 示例

FastAPI + `requirements.txt`（根目录 `main.py`，回退 `main:app`）：

```dockerfile
FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m appuser && chown -R appuser /app
USER appuser
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

> 若项目布局为 `app/main.py`，CMD 目标应改为 `app.main:app`；`src/main.py` 则 `main:app`
> 并在 Dockerfile 注 `ENV PYTHONPATH=src`（与 `scanner._python_start_command` 推断一致）。
