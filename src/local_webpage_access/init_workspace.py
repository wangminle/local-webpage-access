"""``lwa init`` 工作区初始化逻辑（WBS-03）。

创建目录结构、默认配置、默认模板，并初始化 SQLite registry。
支持幂等重复执行：已存在的实例和 registry 不会被破坏。
"""

from __future__ import annotations

import shutil
from pathlib import Path

from local_webpage_access.config import new_workspace_config_text
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry

log = get_logger("init")

# 打包内置模板目录
_BUNDLED_TEMPLATES = Path(__file__).parent / "templates"

# 打包内置 skills 目录（WBS-24）
_BUNDLED_SKILLS = Path(__file__).parent / "skills"


def init_workspace(
    root: Path,
    *,
    force: bool = False,
    static_gateway: str | None = None,
    start_manager: bool = True,
    defer_manager_start: bool = False,
    management_scope: str | None = None,
    management_networks: list[str] | None = None,
    application_default_private: list[str] | None = None,
) -> str:
    """初始化工作区。

    Args:
        root: 工作区根目录。
        force: 为 True 时强制覆盖配置文件和模板。
        static_gateway: 若给出，写入 ``local-web.yml`` 的 ``staticGateway``（IMP-032）。

    Returns:
        初始化摘要文本（供 CLI 输出）。
    """
    # W10.01：初始化可见范围参数在任何目录/配置写入前校验，非法参数不创建工作区。
    from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
    from local_webpage_access.visibility_manager import parse_management_policy

    management_target = None
    default_target = None
    if management_scope is not None or management_networks:
        scope = management_scope or "lan"
        management_target = parse_management_policy(
            {"scope": scope, "networks": list(management_networks or [])}
        )
    if application_default_private is not None:
        default_target = ApplicationDefaultPolicy(private=list(application_default_private))
    if (
        management_target is not None
        and management_target.scope in ("lan", "tailscale")
        and (static_gateway or "").strip().lower() == "builtin"
    ):
        raise ValueError(
            f"staticGateway=builtin 仅支持本机回环静态预览，不能与管理范围 "
            f"{management_target.scope} 同时初始化；请改用 --management-scope local，"
            "或安装 Caddy 并使用 staticGateway=caddy"
        )
    if root.exists():
        from local_webpage_access.visibility_store import classify_workspace

        state = classify_workspace(root)
        db_path = root / "registry" / "local-web.db"
        config_exists = (root / "local-web.yml").is_file()
        if config_exists and (
            management_scope is not None
            or management_networks
            or application_default_private is not None
        ):
            raise ValueError(
                "已有工作区不能通过 init 修改可见范围参数（配置按默认保留，未写入）；"
                "管理范围请使用 `lwa manager visibility set ... --preview` 预览确认后应用，"
                "应用默认范围请使用 `lwa manager visibility default ... --preview`"
            )
        db_without_config = not config_exists and db_path.is_file() and (
            Registry._is_legacy_workspace_db(db_path)
        )
        if state == "recovery_required" or (
            state == "legacy" and (force or db_without_config)
        ):
            action = "init --force" if force else "init"
            raise ValueError(
                f"工作区状态为 {state}，禁止使用 {action} 覆盖配置并绕过迁移；"
                "旧工作区请使用迁移预览/切换流程，恢复状态请先完成恢复诊断"
            )

    if management_target is not None and management_target.scope in ("lan", "tailscale"):
        import yaml

        from local_webpage_access.config import Config
        from local_webpage_access.visibility_manager import management_tls_requirements

        candidate = Config.from_dict(
            yaml.safe_load(new_workspace_config_text(static_gateway=static_gateway))
        )
        candidate = candidate.model_copy(
            update={
                "visibility": candidate.visibility.model_copy(
                    update={"management": management_target}
                )
            }
        )
        requirements = management_tls_requirements(Workspace(root), candidate)
        if not requirements["ready"]:
            raise ValueError(
                "远程管理初始化前置条件未满足，未创建工作区："
                + "；".join(requirements["reasons"])
                + "；请先以 --management-scope local 初始化，再配置 TLS/CA 后通过 manager visibility set 切换"
            )

    root.mkdir(parents=True, exist_ok=True)
    ws = Workspace(root)

    # 1. 创建所有顶层目录
    ws.ensure_workspace_dirs()

    # 2. 写入默认配置
    from local_webpage_access.visibility_service import visibility_operation_lock

    # 与发布/撤回共用操作锁，避免检查通过后被并发发布抢先写入。
    with visibility_operation_lock(ws):
        if ws.config_path.exists() and (management_target is not None or default_target is not None):
            raise ValueError("已有工作区不能通过 init 修改可见范围参数，请使用 manager visibility")
        if force or not ws.config_path.exists():
            active_public = _active_public_publishing(root)
            if active_public:
                raise ValueError(
                    "工作区仍有公网发布或无法确认已清理（"
                    + "；".join(active_public)
                    + "），禁止使用 init 覆盖配置；请先撤回公网入口并核实监听关闭"
                )
        config_written = _write_default_config(ws, force=force, static_gateway=static_gateway)
        if config_written:
            # P01.01：前置校验与实际落盘共用新装模板，写入后立即核对生成结果。
            from local_webpage_access.config import (
                load_config as _load_new_cfg,
                validate_new_workspace_config,
            )

            new_errors = validate_new_workspace_config(_load_new_cfg(ws))
            if new_errors:
                raise ValueError("新装配置不符合目标默认值：" + "；".join(new_errors))
        if management_target is not None or default_target is not None:
            from local_webpage_access.config import load_config as _load_vis_cfg
            from local_webpage_access.config_edit import save_workspace_visibility

            current = _load_vis_cfg(ws).visibility
            if current is None:
                raise ValueError("工作区配置缺少 visibility 段，无法应用初始化可见范围")
            updates: dict[str, object] = {}
            if management_target is not None:
                updates["management"] = management_target
            if default_target is not None:
                updates["applicationDefault"] = default_target
            save_workspace_visibility(ws, current.model_copy(update=updates))

    # 3. 复制默认模板（用于用户编辑）
    templates_written = _copy_default_templates(ws, force=force)

    # 4. 复制内置 skills 到 skills/（WBS-24）
    skills_written = _copy_default_skills(ws, force=force)

    # 5. 初始化 SQLite registry（幂等：已存在则只跑迁移）
    reg = Registry(ws.db_path)
    reg.open()
    try:
        db_version = _schema_version_safe(reg)
        from local_webpage_access.config import load_config as _load_cfg

        _cfg = _load_cfg(ws)
        if getattr(_cfg, "visibility", None) is not None:
            from local_webpage_access.visibility_store import (
                bind_workspace_host,
                mark_workspace_model_ready,
            )

            mark_workspace_model_ready(reg)
            bind_workspace_host(reg)
    finally:
        reg.close()

    # 6. 默认后台启动管理页（managerEnabled，可配置关闭）
    manager_pid: int | None = None
    from local_webpage_access.config import load_config
    from local_webpage_access.manager_service import maybe_start_manager

    config = load_config(ws)
    if start_manager:
        manager_pid = maybe_start_manager(ws, config)

    log.info("工作区已初始化：%s", ws.root)
    return _format_summary(
        ws,
        config=config,
        config_written=config_written,
        templates_written=templates_written,
        skills_written=skills_written,
        db_version=db_version,
        manager_pid=manager_pid,
        manager_deferred=bool(defer_manager_start and start_manager is False),
    )


def _active_public_publishing(root: Path) -> list[str]:
    """汇总工作区仍在生效的公网授权/保留/路由，用于阻断 init --force 绕过撤回。"""
    import json
    import sqlite3

    reasons: list[str] = []
    db_path = root / "registry" / "local-web.db"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
            try:
                checks = {
                    "visibility_grants": "scope = 'public' AND status != 'revoked'",
                    "visibility_reservations": "state = 'reserved' AND purpose = 'public'",
                    "visibility_identities": "public_mode IS NOT NULL AND state != 'deleted'",
                }
                for table, predicate in checks.items():
                    count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}").fetchone()[0]
                    if count:
                        reasons.append(f"{table}={count}")
            finally:
                conn.close()
        except sqlite3.Error:
            reasons.append("registry_unreadable")
    manifest_path = root / "static-gateway" / "visibility-routes.json"
    if manifest_path.is_file():
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            routes = payload.get("routes") if isinstance(payload, dict) else None
            if not isinstance(routes, list) or not all(isinstance(r, dict) for r in routes):
                raise ValueError("路由清单格式异常")
            public_routes = [
                route for route in routes
                if route.get("scope") == "public"
                or route.get("access_mode", route.get("accessMode")) in ("direct", "loopback")
            ]
            if public_routes:
                reasons.append(f"public_routes={len(public_routes)}")
        except (OSError, ValueError):
            reasons.append("route_manifest_unreadable")
    return reasons


def _write_default_config(
    ws: Workspace,
    *,
    force: bool,
    static_gateway: str | None = None,
) -> bool:
    if ws.config_path.exists() and not force:
        log.debug("配置文件已存在，跳过：%s", ws.config_path)
        return False
    ws.config_path.write_text(
        new_workspace_config_text(static_gateway=static_gateway),
        encoding="utf-8",
    )
    log.info("已写入默认配置：%s", ws.config_path)
    return True


def _copy_default_templates(ws: Workspace, *, force: bool) -> list[str]:
    written: list[str] = []
    if not _BUNDLED_TEMPLATES.is_dir():
        log.debug("内置模板目录不存在，跳过复制")
        return written

    for src in _BUNDLED_TEMPLATES.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(_BUNDLED_TEMPLATES)
        dst = ws.templates / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and not force:
            continue
        shutil.copy2(src, dst)
        written.append(str(rel).replace("\\", "/"))
    return written


def _copy_default_skills(ws: Workspace, *, force: bool) -> list[str]:
    """复制内置 skills 到工作区 skills/（WBS-24）。"""
    written: list[str] = []
    if not _BUNDLED_SKILLS.is_dir():
        log.debug("内置 skills 目录不存在，跳过复制")
        return written

    for src in _BUNDLED_SKILLS.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(_BUNDLED_SKILLS)
        dst = ws.skills / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and not force:
            continue
        shutil.copy2(src, dst)
        written.append(str(rel).replace("\\", "/"))
    return written


def _schema_version_safe(reg: Registry) -> int:
    from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION

    try:
        from local_webpage_access.registry.connection import get_schema_version

        return get_schema_version(reg.conn)
    except Exception:
        return CURRENT_SCHEMA_VERSION


def _format_summary(
    ws: Workspace,
    *,
    config,
    config_written: bool,
    templates_written: list[str],
    skills_written: list[str],
    db_version: int,
    manager_pid: int | None = None,
    manager_deferred: bool = False,
) -> str:
    lines: list[str] = []
    lines.append("── 工作区目录 ──")
    lines.append(f"  根目录       {ws.root}")
    lines.append(f"  inbox/       {ws.inbox}")
    lines.append(f"  apps/        {ws.apps}")
    lines.append(f"  registry/    {ws.db_path}")
    lines.append(f"  static-gateway/  {ws.static_gateway}")
    lines.append(f"  skills/      {ws.skills}")
    lines.append("")
    lines.append("── 初始化结果 ──")
    lines.append(
        f"  配置文件     {'已写入' if config_written else '已存在（保留）'}  {ws.config_path}"
    )
    if getattr(config, "gatewayTls", "off") == "internal":
        lines.append(
            f"  HTTPS 入口   https://<已授权私网地址>:{config.gatewayTlsPort}/ "
            f"（管理面 :{config.managerTlsPort}，端口池 "
            f"{config.portPool.start}~{config.portPool.end}）"
        )
        lines.append("  根证书       lwa ca export --out lwa-root-ca.crt，在访问设备上信任后再访问")
        from local_webpage_access.visibility_runtime import caddy_available

        if not caddy_available():
            lines.append(
                "  网关依赖     未检测到 Caddy：内部 HTTPS 暂不可用；"
                "请安装 Caddy（lwa init --install-caddy 或 lwa setup --install-caddy），"
                "不会自动降级为明文"
            )
        else:
            lines.append("  网关依赖     Caddy 已就绪")
    elif getattr(config, "staticGateway", "caddy") == "builtin":
        lines.append("  网关         builtin 仅提供本机回环静态预览，无内部 HTTPS / 别名 / 私网分享")
    if templates_written:
        lines.append(f"  默认模板     已复制 {len(templates_written)} 个文件")
    else:
        lines.append("  默认模板     已存在（保留）")
    if skills_written:
        lines.append(f"  内置 skills  已复制 {len(skills_written)} 个文件")
    else:
        lines.append("  内置 skills  已存在（保留）")
    lines.append(f"  SQLite       schema_version={db_version}  {ws.db_path}")
    if config.managerEnabled:
        if manager_pid:
            lines.append(
                f"  管理页       已后台启动（pid={manager_pid}）"
                f"  http://127.0.0.1:{config.managerPort}/"
            )
            lines.append("               token 见 run/manager-token.json 或 lwa manager status")
        elif manager_deferred:
            lines.append(
                f"  管理页       将在本次安装步骤完成后自动启动（端口 {config.managerPort}）"
            )
        else:
            lines.append(
                f"  管理页       已启用但未启动；执行 lwa manager on（端口 {config.managerPort}）"
            )
    else:
        lines.append("  管理页       managerEnabled=false，未自动启动")
    return "\n".join(lines)


__all__ = ["init_workspace"]
