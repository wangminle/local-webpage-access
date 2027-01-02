"""zip 导入与实例目录管理（WBS-07）。

职责：
1. 校验 zip 文件存在且格式合法。
2. 计算 zip 的 SHA256 摘要。
3. 由文件名生成 instance id（slug），处理同名冲突。
4. 创建 ``apps/<id>/`` 完整目录结构。
5. 保存 ``source/original.zip``，安全解压到 ``current/``。
6. 防御 zip slip（路径穿越）。
7. 处理 zip 内单层根目录（自动拍平）。
8. 调用扫描器识别运行形态，写入初始 ``local-web.json``。
9. 在 registry 登记实例与导入事件。
10. 失败时清理半成品目录，或把实例标记为 failed。

对应 V1 设计说明第 9 节。
"""

from __future__ import annotations

import contextlib
import copy
import html as html_lib
import os
import re
import shutil
import tempfile
from typing import Any
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from local_webpage_access.config import Config
from local_webpage_access.errors import GitSourceError, LwaError, RecognitionError, ZipImportError
from local_webpage_access.import_activity import import_activity_lock
from local_webpage_access.logging import get_logger
from local_webpage_access.security import ZipSanitizeResult
from local_webpage_access.models import (
    ContainerConfig,
    DesiredState,
    EntryConfig,
    InstanceManifest,
    Kind,
    ResourceProfile,
    RouteMode,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace, validate_path_alias
from local_webpage_access.registry import Registry
from local_webpage_access.scanner import DetectionResult, Scanner
from local_webpage_access.zip_processor import (
    compute_zip_hash,
    safe_extract,
    validate_zip,
)

log = get_logger("importer")

_MAX_SLUG_LEN = 40


def _coerce_host_port(value: object) -> int:
    """把 registry 行里的 host_port（object）收窄为 int，满足 mypy（CHK-115）。"""
    if isinstance(value, bool):
        raise TypeError(f"host_port 不能是 bool：{value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return int(value.strip())
    raise TypeError(f"无法将 host_port 转为 int：{type(value).__name__}")


@dataclass
class ImportResult:
    """导入结果。"""

    instance_id: str
    manifest: InstanceManifest
    detection: DetectionResult
    app_dir: Path
    zip_hash: str
    # IMP-001：剥离摘要。None 表示未经过剥离阶段（如 update_zip 内部复用解压）；
    # 否则为 :class:`~local_webpage_access.security.ZipSanitizeResult`。
    sanitized: ZipSanitizeResult | None = None
    visibility: dict | None = None
    visibility_warnings: list[str] = dataclass_field(default_factory=list)
    # M6：创建完成时的实例 revision（Agent create 启动/写回绑定用）。
    revision: int | None = None


@dataclass
class UpdateResult:
    """``update_zip`` 结果（IMP-009）。

    ``skipped`` 与 ``rebuilt`` 互斥：hash 未变化时 ``skipped=True``；
    ``dry_run=True`` 时不落盘，但会按 runtime 预填 ``needs_rebuild`` /
    ``needs_restart``，供 CLI 预告实际更新后的动作。

    ``needs_restart`` 表示调用方（CLI / 管理页）应在更新后调用
    :func:`local_webpage_access.lifecycle.restart_instance`：当且仅当
    ``restart=True``、更新前 ``desiredState=running``、实际发生了替换，
    **且不是容器实例**（静态 / 前端同步 public 即可）。

    ``needs_rebuild``（DEV-067 / BUG-112）：容器实例源码已换，旧镜像失效。
    当且仅当 ``restart=True``、更新前 running、runtime=docker-compose。
    调用方须走 :func:`~local_webpage_access.lifecycle.rebuild_instance`
    （``compose build``），**禁止**轻量 ``restart``（那不会重建镜像，
    会造成「源码已新、镜像仍旧」假绿）。

    update_zip 本身不启动 / 重启 / 重建进程（保持纯数据层、便于测试）。

    BUG-787：容器身份（``containerId``/``imageId``）、hostPort 端口登记与
    ``deploymentFingerprints``/``lastOperation`` 等运维态随 manifest 一并保留，
    只有扫描派生字段（entry/capabilityContract/deploymentPlans 等）被刷新。
    设计取舍：S2-03 先建后换依赖 ``manifest.container.containerId`` 非空判定
    ``operation_kind="rebuild"``；更新时清空身份会让随后 rebuild 退化为
    「首次部署」路径（旧容器被 compose down、无 ``docker/.prev`` 快照与
    ``:prev`` 标签可回退，构建失败无任何补偿 → 在用服务中断）。「源码已换、
    镜像仍旧」的假绿改由 S2-04 指纹决策兜底：保留的旧指纹基线对比按新
    manifest 重渲染的生成物，sourceHash/planHash 必然变化 → full_rebuild。
    端口复用由 hosting 在 rebuild/start 时完成。
    """

    instance_id: str
    manifest: InstanceManifest
    detection: DetectionResult | None
    app_dir: Path
    zip_hash: str
    prev_hash: str | None
    skipped: bool = False
    rebuilt: bool = False
    dry_run: bool = False
    was_running: bool = False
    needs_restart: bool = False
    needs_rebuild: bool = False
    kind_changed: bool = False
    # BUG-876：重扫形态与既有形态不一致，但实例形态此前已确认/部署过
    # （status != pending）——更新未采纳重扫形态、保留既有形态（仅刷新
    # stack/entry 检测参考），调用方据此输出「保留既有形态」警告。
    shape_disagreement: bool = False
    sanitized: ZipSanitizeResult | None = None
    # issue #45：folder → folder 更换了关联目录（含 dry-run 计划）。
    source_dir_changed: bool = False
    prev_source_dir: str | None = None
    new_source_dir: str | None = None
    visibility_public: bool = False


def _container_rebuild_pending(workspace: Workspace, manifest: InstanceManifest) -> bool:
    """已导入源码是否尚未进入最后一次成功部署的容器镜像。"""
    if manifest.runtime != Runtime.DOCKER_COMPOSE or manifest.container is None:
        return False
    if not manifest.container.containerId:
        return False
    deployed = (manifest.deploymentFingerprints or {}).get("sourceHash")
    if not deployed:
        return False
    from local_webpage_access.lifecycle import _compute_source_fingerprint

    return deployed != _compute_source_fingerprint(manifest.appPath)


def _visibility_update_guard(
    registry: Any,
    instance_id: str,
    new_source_identity: str | None,
    *,
    source_change_confirmed: bool,
    continue_public_confirmed: bool,
    workspace: Any = None,
    config: Any = None,
) -> dict[str, Any]:
    from local_webpage_access.visibility_policy import VisibilityPolicyError
    from local_webpage_access.visibility_service import precheck_update_visibility

    try:
        return precheck_update_visibility(
            registry,
            instance_id,
            new_source_identity,
            source_change_confirmed=source_change_confirmed,
            continue_public_confirmed=continue_public_confirmed,
            workspace=workspace,
            config=config,
        )
    except VisibilityPolicyError as exc:
        code = getattr(exc, "code", None) or "visibility_blocked"
        raise ZipImportError(str(exc), instance_id=instance_id, code=code) from exc


# ---- slug 工具 --------------------------------------------------------------


def slugify(text: str) -> str:
    """把任意文本转成合法的 instance id slug。

    规则：小写 → 非字母数字替换为连字符 → 折叠连续连字符 → 去首尾连字符。
    结果为空时返回 ``"instance"``。
    """
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    s = re.sub(r"-{2,}", "-", s)
    if len(s) > _MAX_SLUG_LEN:
        s = s[:_MAX_SLUG_LEN].rstrip("-")
    return s or "instance"


def slug_basis_for_id(*, name: str | None, path_stem: str) -> str:
    """选择用于生成 instance id 的原始文本。

    显示名可以是纯中文，但 id 必须是 ASCII slug。若 ``name`` 不含任何
    ``[a-zA-Z0-9]``（slugify 会落到万能回退 ``instance``），改用路径 stem
    （zip 文件名 / 文件夹名），避免多次中文导入全部撞在 ``instance`` 上。
    """
    if name and re.search(r"[a-zA-Z0-9]", name):
        return name
    stem = (path_stem or "").strip()
    if stem:
        return stem
    return name or "instance"


def titleize(slug: str) -> str:
    """把 slug 转成人类可读名称：``my-demo`` → ``My Demo``。"""
    return " ".join(part.capitalize() for part in slug.split("-") if part) or "Instance"


def _resolve_git_pack_root(staging_root: Path, subdir: str) -> Path:
    """把 git 源子目录解析为 staging 内的安全绝对路径（IMP-065 / BUG-557）。

    先过 :func:`local_webpage_access.paths.validate_source_subdir`（拒绝绝对
    路径 / 盘符 / ``..``，与 BUG-507 同规），再 ``resolve()`` 后断言仍在
    staging 内（挡 symlink 逃逸到仓库外）。返回路径不保证存在，由调用方
    给出「子目录不存在」的业务错误。
    """
    from local_webpage_access.paths import validate_source_subdir

    try:
        normalized = validate_source_subdir(subdir)
    except LwaError as exc:
        raise ZipImportError(
            f"子目录必须是仓库相对路径（不接受绝对路径或 ``..``）：{subdir}",
        ) from exc
    if normalized is None:  # pragma: no cover - 空白输入在调用方已归一为 None
        return staging_root
    root = (staging_root / normalized).resolve()
    staging_resolved = staging_root.resolve()
    if root != staging_resolved and staging_resolved not in root.parents:
        raise ZipImportError(
            f"子目录越出仓库范围：{subdir}",
        )
    return root


_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_MAX_DISPLAY_NAME_LEN = 200


def extract_html_title(html: str) -> str | None:
    """从 HTML 文本提取 ``<title>`` 纯文本；缺失/空白返回 ``None``。

    ``<title>`` 为 RCDATA：须先去掉源码中的真实标签，再 ``html.unescape``，
    否则 ``&lt;Admin&gt;`` 会先变成 ``<Admin>`` 再被当标签删掉（BUG-436）。
    """
    match = _TITLE_RE.search(html)
    if match is None:
        return None
    raw = match.group(1)
    text = re.sub(r"<[^>]+>", "", raw)
    text = html_lib.unescape(text)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > _MAX_DISPLAY_NAME_LEN:
        return text[:_MAX_DISPLAY_NAME_LEN].rstrip()
    return text


def find_homepage_index(project_dir: Path, *, max_depth: int = 3) -> Path | None:
    """定位主页 ``index.html``：优先根目录，否则取最浅一层。

    跳过 ``node_modules`` / ``.git`` / ``venv`` 等噪音目录，避免大仓扫描。
    受 hosting 支持的构建产物目录（``dist`` / ``build`` / ``out`` 等）会扫描
    （BUG-435），与 :func:`hosting.find_build_output` 对齐。
    """
    from local_webpage_access.hosting import find_build_output

    root = Path(project_dir)
    direct = root / "index.html"
    if direct.is_file():
        return direct
    # 预构建静态包常见只有 dist/index.html，优先按托管入口解析标题
    build_dir = find_build_output(root)
    if build_dir is not None:
        build_index = build_dir / "index.html"
        if build_index.is_file():
            return build_index
    skip = {
        "node_modules",
        ".git",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
    }
    found: list[tuple[int, Path]] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in skip or name.startswith("."):
                continue
            if entry.is_file() and name.lower() == "index.html":
                found.append((depth + 1, entry))
            elif entry.is_dir():
                stack.append((entry, depth + 1))
    if not found:
        return None
    found.sort(key=lambda item: (item[0], str(item[1])))
    return found[0][1]


def resolve_auto_display_name(project_dir: Path, *, slug: str) -> str:
    """自动显示名：主页 ``<title>`` 优先，否则 ``titleize(slug)``。"""
    index = find_homepage_index(project_dir)
    if index is not None:
        try:
            title = extract_html_title(index.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            title = None
        if title:
            return title
    return titleize(slug)


def is_auto_titleized_name(
    name: str,
    instance_id: str,
    *,
    name_source: str | None = None,
) -> bool:
    """是否允许用主页 ``<title>`` 覆盖当前显示名。

    - ``nameSource=user``：永不覆盖
    - ``nameSource=html_title``：已是 title，无需再当「slug 美化」处理
    - ``nameSource=slug`` 或旧数据 ``None``：仅当 name 等于 ``titleize(id)`` 时允许
    """
    if name_source == "user":
        return False
    if name_source == "html_title":
        return False
    return bool(name) and name == titleize(instance_id)


def refresh_display_name_from_homepage(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
) -> str | None:
    """若当前名仍是可覆盖的自动美化名，且主页有 ``<title>``，则回写 manifest+registry。

    返回新名称；无需更新或无法解析时返回 ``None``。

    写回在 :func:`instance_lock` 内重新加载 manifest 后只改名称字段，避免与
    start/stop/update 并发时用陈旧整份对象覆盖 desiredState/状态/端口（BUG-434）。
    """
    from local_webpage_access.lifecycle import instance_lock

    row = registry.get_instance(instance_id)
    if row is None:
        return None
    current_name = str(row.get("name") or "")
    manifest_path = workspace.app_manifest_path(instance_id)
    name_source: str | None = None
    if manifest_path.is_file():
        try:
            preview = InstanceManifest.load(manifest_path)
            name_source = getattr(preview, "nameSource", None)
        except Exception:  # noqa: BLE001 — 回填失败不阻断列表
            log.warning("实例 %s 回填显示名时读取 manifest 失败", instance_id)
            return None
    else:
        return None
    if not is_auto_titleized_name(current_name, instance_id, name_source=name_source):
        return None
    current_dir = workspace.app_current(instance_id)
    if not current_dir.is_dir():
        return None
    new_name = resolve_auto_display_name(current_dir, slug=instance_id)
    if new_name == current_name:
        return None

    with instance_lock(workspace, instance_id):
        try:
            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001
            log.warning("实例 %s 回填显示名时锁内重读 manifest 失败", instance_id)
            return None
        fresh_source = getattr(manifest, "nameSource", None)
        if not is_auto_titleized_name(manifest.name, instance_id, name_source=fresh_source):
            return None
        if manifest.name == new_name:
            return None
        manifest.name = new_name
        manifest.nameSource = "html_title"
        manifest.touch()
        manifest.save(manifest_path)
        # BUG-410：只改 instances.name；勿 upsert_from_manifest（manifest.hostPort
        # 常为空时会把 static_sites/containers 已登记端口清成 NULL）。
        registry.update_name(instance_id, new_name)
    return new_name


# ---- Importer ---------------------------------------------------------------


class Importer:
    """zip 导入器。"""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        registry: Registry,
        *,
        scanner: Scanner | None = None,
    ) -> None:
        self.ws = workspace
        self.config = config
        self.registry = registry
        self.scanner = scanner or Scanner()

    def _precheck_import_visibility(self, visibility: Any) -> None:
        """导入任何磁盘/网络副作用前校验显式/默认可见范围（旧工作区拒绝显式）。"""
        if visibility is not None or getattr(self.config, "visibility", None) is not None:
            from local_webpage_access.visibility_service import resolve_initial_visibility

            resolve_initial_visibility(self.config, explicit=visibility)

    # ---- 主入口 ------------------------------------------------------------

    def import_zip(
        self,
        zip_path: str | Path,
        *,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "rename",
        id_basis: str | None = None,
        visibility: Any = None,
        source_identity: str | None = None,
    ) -> ImportResult:
        """导入一个 zip 包，返回 :class:`ImportResult`。

        Args:
            zip_path: zip 文件路径。
            name: 可选的显示名称；不提供时从 zip 文件名推导。
            path_alias: 可选的路径别名 slug（IMP-006 / IMP-014）。提供时校验格式、
                保留字与全局唯一性；对 ``shared-static`` 与 ``docker-compose``
                实例生效（容器在 import 预写 ``routeHost``，首次 start 生成别名
                片段）。其它 runtime 会拒绝。未提供时默认行为与 V1 完全一致。
            on_conflict: slug 冲突策略。``"rename"``（默认，daemon 友好）按
                ``-2`` / ``-3`` 自动改名新建；``"error"``（IMP-009 CLI）直接报错
                并建议改用 ``--update``，避免无脑新建历史误导入实例。
            id_basis: 可选的 instance id 候选原文（文件夹导入传真实目录名）。
                未提供时用 zip stem。纯中文 ``name`` 会回退到此字段，避免
                全部撞成 ``instance``。

        Raises:
            ZipImportError: zip 不存在、格式非法、路径穿越、解压失败、
                或 ``on_conflict="error"`` 时 slug 已被占用。
            PathError: 路径别名格式非法、命中保留字或已被占用。
        """
        self._precheck_import_visibility(visibility)
        with import_activity_lock(self.ws):
            return self._import_zip_locked(
                zip_path,
                name=name,
                path_alias=path_alias,
                on_conflict=on_conflict,
                id_basis=id_basis,
                visibility=visibility,
                _source_identity=source_identity,
            )

    def _import_zip_locked(
        self,
        zip_path: str | Path,
        *,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "rename",
        id_basis: str | None = None,
        visibility: Any = None,
        _source_identity: str | None = None,
    ) -> ImportResult:
        src = Path(zip_path).resolve()
        validate_zip(src)
        zip_hash = compute_zip_hash(src)
        initial_policy = None
        if getattr(self.config, "visibility", None) is not None or visibility is not None:
            from local_webpage_access.visibility_service import resolve_initial_visibility

            initial_policy = resolve_initial_visibility(self.config, explicit=visibility)

        base = slug_basis_for_id(name=name, path_stem=id_basis or src.stem)
        slug = slugify(base)
        # display_name：显式 --name 优先；否则解压后取主页 <title>（见下方）

        # IMP-006：路径别名在写盘前校验，避免半成品写入后才发现冲突。
        if path_alias is not None:
            from local_webpage_access.visibility_store import reserved_aliases

            existing = set(self.registry.list_route_hosts().keys()) | set(
                reserved_aliases(self.registry).keys()
            )
            validate_path_alias(path_alias, existing_aliases=existing)
            # CHK-178/P2：别名统一入口仅在 Caddy 后端可用；builtin 多端口模式
            # 无 :staticGatewayPort 入口，导入了也访问不到。与 set_instance_path_alias
            # 的 builtin 拦截（path_alias.py）保持一致，导入期直接拒绝，避免写出
            # routeMode=name/routeHost 但实际不可用的入口（CLI 还会展示假 URL）。
            self._assert_alias_backend_supported(path_alias)
            log.info("路径别名 %s 已校验通过", path_alias)

        # BUG-127 / BUG-313：冲突检查与认领合并为 mkdir 原子 claim。
        # on_conflict=error 时不得在 TOCTOU 窗口里 silent 改名到 -2。
        instance_id = self._claim_unique_id(slug, on_conflict=on_conflict)
        if path_alias is not None:
            log.info("路径别名 %s 将写入实例 %s", path_alias, instance_id)

        log.info("开始导入 %s → 实例 %s（sha256=%s）", src, instance_id, zip_hash[:12])

        app_dir = self.ws.app_dir(instance_id)

        try:
            # 保存原始 zip
            shutil.copy2(src, self.ws.app_original_zip(instance_id))

            # 安全解压到 current/（IMP-001：先剥离冗余成员，再审计与解压）
            current_dir = self.ws.app_current(instance_id)
            sanitized = safe_extract(src, current_dir)

            # 扫描识别
            detection = self.scanner.detect(current_dir)

            # 显示名：CLI --name > 主页 <title> > titleize(slug)
            if name:
                display_name = name
                name_source = "user"
            else:
                index = find_homepage_index(current_dir)
                page_title = None
                if index is not None:
                    with contextlib.suppress(OSError):
                        page_title = extract_html_title(
                            index.read_text(encoding="utf-8", errors="replace")
                        )
                if page_title:
                    display_name = page_title
                    name_source = "html_title"
                else:
                    display_name = titleize(slug)
                    name_source = "slug"

            # IMP-006 / IMP-014：路径别名支持 shared-static 与 docker-compose。
            # 其它 runtime（若将来出现）仍明确拒绝，避免静默忽略。
            # 容器侧在 import 预写 container.routeHost，首次 start 时生成别名片段。
            if path_alias is not None and detection.runtime not in (
                Runtime.SHARED_STATIC,
                Runtime.DOCKER_COMPOSE,
            ):
                raise ZipImportError(
                    f"路径别名仅支持静态站点或 docker-compose 容器实例，"
                    f"该实例被识别为 {detection.form}（{detection.runtime}）；"
                    f"请去掉 --path-alias",
                    instance_id=instance_id,
                )

            # 构建 manifest 后再跑导入期别名守卫：构建型前端需要 entry.build /
            # buildBaseFromAlias 才能复用 BUG-862 豁免（issue #142）。
            manifest = self._build_manifest(
                instance_id,
                display_name,
                zip_hash,
                detection,
                path_alias=path_alias,
                name_source=name_source,
            )
            # BUG-469：导入期别名与运行时 set_instance_path_alias 必须过同一道
            # IMP-023 / IMP-055 硬守卫。BUG-952：构建型前端源码入口（/src/main.*）
            # 在导入期产物尚未生成，不得当预构建 SPA 误拦。
            import_alias_exempt: str | None = None
            if path_alias is not None and not detection.pending:
                import_alias_exempt = self._guard_import_path_alias(
                    current_dir,
                    alias=path_alias,
                    instance_id=instance_id,
                    manifest=manifest,
                )
            # IMP-056 Gate-2：兼容性预检（CHK-P03/P04），不阻断导入
            try:
                from local_webpage_access.compatibility_checker import (
                    check_compatibility,
                )

                findings = check_compatibility(
                    current_dir,
                    primary_subdir=detection.source_subdir,
                )
                if findings:
                    manifest.compatibilityFindings = findings
                    log.info(
                        "实例 %s 兼容性预检发现 %d 项（不阻断）",
                        instance_id,
                        len(findings),
                    )
            except Exception:  # noqa: BLE001 - 预检失败不阻断导入
                log.warning("实例 %s 兼容性预检执行失败，跳过", instance_id)
            manifest.save(self.ws.app_manifest_path(instance_id))

            # 登记 registry
            self.registry.upsert_from_manifest(
                manifest,
                app_path=str(current_dir),
                source_zip_path=str(self.ws.app_original_zip(instance_id)),
            )
            source_size = _dir_size(current_dir)
            # data/ 在导入时尚为空；data_size_bytes 记录 data/ 目录真实大小，
            # 不要把 zip 体积写进这一列（列语义为 data/ 目录，WBS-19.08）
            data_size = _dir_size(self.ws.app_data(instance_id))
            self.registry.upsert_resources(
                instance_id,
                source_size_bytes=source_size,
                data_size_bytes=data_size,
            )
            visibility_state = None
            visibility_warnings: list[str] = []
            if initial_policy is not None:
                from local_webpage_access.visibility_service import (
                    initialize_import_visibility,
                )
                from local_webpage_access.visibility_store import source_identity_for

                source_ident = _source_identity or source_identity_for(
                    "zip", path=str(src.resolve())
                )
                visibility_state, visibility_warnings = initialize_import_visibility(
                    self.ws,
                    self.config,
                    self.registry,
                    instance_id,
                    explicit=initial_policy.model_dump(mode="json"),
                    source_identity=source_ident,
                    package_root=current_dir,
                )
            event_msg = (
                f"导入完成，sha256={zip_hash[:12]}，识别为 {detection.form}"
                if not detection.pending
                else f"导入完成，sha256={zip_hash[:12]}，未识别（pending）"
            )
            self.registry.add_event(instance_id, "import", event_msg)
            if import_alias_exempt is not None and path_alias is not None:
                self.registry.add_event(
                    instance_id,
                    "path-alias",
                    f"导入期别名守卫豁免（{import_alias_exempt} 指向别名 "
                    f"/{path_alias}/，构建型前端）",
                )
            # IMP-058 Gate-A：预检修正/警告记为 registry 事件（A.08）。
            for note in detection.notes:
                if note.startswith("[预检修正]"):
                    self.registry.add_event(
                        instance_id,
                        "preflight",
                        note,
                    )
                elif note.startswith("[预检警告]"):
                    self.registry.add_event(
                        instance_id,
                        "preflight",
                        note,
                    )
            # IMP-056 Gate-2：兼容性预检发现登记为 registry 事件（B.04）。
            for f in manifest.compatibilityFindings:
                sev = f.severity
                loc = f" ({f.file}:{f.line})" if f.file else ""
                self.registry.add_event(
                    instance_id,
                    "compatibility",
                    f"[{f.checkId}/{sev}] {f.title}{loc}",
                )
            # IMP-015：检测到业务 .env.example 时登记事件，提示用户在部署后填写密钥。
            if (current_dir / ".env.example").is_file():
                self.registry.add_event(
                    instance_id,
                    "env_example_detected",
                    "检测到 .env.example：部署后复制为 docker/.env.example，"
                    "业务密钥请填入 docker/.env.local（compose 自动注入）",
                )
            # issue #12：源目录存在 .env（构建上下文里被 .dockerignore 排除、
            # 运行时也不会注入容器），明确登记事件--绝不静默吞掉，也绝不自动
            # 复制进镜像（密钥可能入 layer）。指引迁移路径 docker/.env.local。
            # BUG-591：.dockerignore 用 **/.env 排除所有层级，检测也要覆盖
            # resolve_source_workdir 之后的实际项目根（sourceSubdir/monorepo
            # 场景，如 current/backend/.env），消息展示相对 current/ 的路径。
            env_candidates: list[tuple[Path, str]] = [(current_dir, ".env")]
            source_subdir = getattr(manifest, "sourceSubdir", None)
            if source_subdir:
                from local_webpage_access.paths import resolve_source_workdir

                workdir = resolve_source_workdir(current_dir, source_subdir)
                if workdir != current_dir.resolve():
                    env_candidates.append((workdir, f"{source_subdir}/.env"))
            for env_dir, env_rel in env_candidates:
                if (env_dir / ".env").is_file():
                    self.registry.add_event(
                        instance_id,
                        "env_detected",
                        f"检测到源目录 {env_rel}：被 .dockerignore 排除、不会进入镜像或容器；"
                        "业务键请手动迁移到 docker/.env.local（compose 自动注入）",
                    )
            # IMP-001：剥离摘要登记为可审计事件（仅当实际剥离了成员时）
            if sanitized is not None and sanitized.stripped_names:
                parts = ", ".join(
                    f"{rule}×{n}"
                    for rule, n in sorted(sanitized.categories.items(), key=lambda kv: -kv[1])
                )
                self.registry.add_event(
                    instance_id,
                    "security",
                    (
                        f"剥离冗余成员 {len(sanitized.stripped_names)} 项"
                        f"（含 symlink {sanitized.stripped_symlink_count}）：{parts}"
                    ),
                )
            # WBS-25.09：未知 zip 来源风险提示（仅 pending 时）
            if detection.pending:
                from local_webpage_access.security import unknown_zip_risk_hint

                self.registry.add_event(instance_id, "security", unknown_zip_risk_hint())

            log.info("导入成功：%s（%s）", instance_id, detection.form)
            return ImportResult(
                instance_id=instance_id,
                manifest=manifest,
                detection=detection,
                app_dir=app_dir,
                zip_hash=zip_hash,
                sanitized=sanitized,
                visibility=visibility_state,
                visibility_warnings=visibility_warnings,
                revision=self.registry.get_revision(instance_id),
            )
        except Exception as exc:
            log.error("导入 %s 失败，清理半成品：%s", instance_id, exc)
            self._cleanup_failed(instance_id)
            if isinstance(exc, (ZipImportError, RecognitionError)):
                raise
            # BUG-187：瞬时失败（IO/SQLite locked/扫描异常）不得携带 instance_id——
            # daemon process_zip 据 instance_id 是否存在区分"slug 冲突（归档）"与
            # "失败（下轮重试）"。携带 instance_id 会让瞬时失败被误判为冲突、永久归档
            # 并给已清理的实例记孤儿事件。这里只保留错误信息，由 daemon 走重试分支。
            raise ZipImportError(f"导入失败：{exc}") from exc
        except BaseException:
            # BUG-299：KeyboardInterrupt/SystemExit 等不走 Exception 分支；
            # 仍须清理已 claim 的实例目录，避免 slug 永久占用。
            log.error("导入 %s 被中断，清理半成品", instance_id)
            self._cleanup_failed(instance_id)
            raise

    # ---- 原地更新（IMP-009）-------------------------------------------------

    def update_zip(
        self,
        zip_path: str | Path,
        instance_id: str,
        *,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,  # noqa: ARG002 — 交互确认由 CLI 层处理；数据层非交互
        dry_run: bool = False,
        force_kind_change: bool = False,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        allow_source_change: bool = False,
        confirm_continue_public: bool = False,
        source_identity: str | None = None,
        expected_identity: str | None = None,
    ) -> UpdateResult:
        """用新 zip 原地更新已存在的实例（IMP-009）。

        在保留 ``instance_id`` / ``hostPort``（端口登记不动）/ ``data/`` /
        ``desiredState`` / IMP-006 路径别名的前提下，覆盖 ``current/`` 业务源码、
        刷新 ``sourceZipHash`` 与扫描结果，让用户感知为「同一网页更新了」。

        流程：
        1. 校验 zip 与目标实例存在；
        2. 计算新 hash 与 ``sourceZipHash`` 比较 —— 相同则跳过（``skipped=True``；
           BUG-787 例外：status=pending 的实例不跳过——内容虽未变，重扫可能因
           扫描器/计划生成器升级而识别成功，可借 update 重获扫描结果）；
        3. ``dry_run`` 时仅解压到系统临时目录、扫描、报告差异，不触碰工作区；
        4. 持 :func:`~local_webpage_access.lifecycle.instance_lock` 期间：
           - BUG-704：调用方锁定的 ``expected_revision``（如 Agent 计划）在锁内
             复核，不符即拒绝——锁外预检与本方法读取之间，CLI/daemon 的更新
             可能已落地，不复核会让旧计划静默覆盖较新内容（设计 §6.3）；
           - 解压到 ``current.new/`` 暂存区（current/ 原封不动）；
           - 重新扫描；kind/runtime 变化时拒绝（除非 ``force_kind_change``）；
           - ``data/`` 位于 ``current/`` 外，默认保留；``keep_data=False`` 时清空；
           - 备份 ``original.zip`` → ``original.zip.bak``；
           - 原子换入（rename current → current.old、staging → current、删 old），
             失败回滚；
           - 重建 manifest（保留 id/createdAt/desiredState/status/路径别名），
             刷 ``sourceZipHash`` / ``updatedAt``，registry 同步 + 事件。

        ``expected_revision`` 提供时，收尾 CAS 也以该值为基准（锁内已复核）；
        缺省 None 保持既有行为——以进入时读到的当前 revision 为基准。

        本方法不启动 / 重启 / 重建进程；``needs_rebuild=True`` 时由调用方执行
        :func:`lifecycle.rebuild_instance`，``needs_restart=True`` 时执行
        :func:`lifecycle.restart_instance`。hostPort 由 hosting 在重启时复用。

        S2-05 / D3（BUG-744）：实例已有路径别名而更新未显式传 ``--path-alias``
        时（更新路径恒不传），换入前对**新内容**执行同一道别名守卫，未通过即
        拒绝（current/ 零副作用）；``ignore_alias_guard=True``（CLI
        ``--ignore-alias-guard``）可越过并记审计事件。

        Raises:
            ZipImportError: zip 非法 / 实例不存在 / 形态变化被拒绝 / 解压失败 /
                git 源实例用 zip 更新（IMP-065 065.18）/ ``expected_revision``
                锁内复核不符（``code="revision_conflict"``）。
        """
        with import_activity_lock(self.ws):
            # IMP-065（065.18）：git 源实例禁止用 zip 覆盖更新——否则内容来自
            # 本地 zip 而身份仍指向远端，下次 update-from-git 的无变更探测会
            # 与磁盘内容脱节。folder 源不受影响（update_from_dir 走
            # _update_zip_locked）。
            guard_manifest_path = self.ws.app_manifest_path(instance_id)
            if guard_manifest_path.is_file():
                existing = InstanceManifest.load(guard_manifest_path)
                if getattr(existing, "sourceKind", "zip") == "git":
                    raise ZipImportError(
                        f"实例 {instance_id} 是 GitHub 源实例（sourceKind='git'），"
                        f"请用 lwa import --from-git --update {instance_id} 从远端更新",
                        instance_id=instance_id,
                    )
            from local_webpage_access.visibility_store import source_identity_for

            # W02.03：zip 原地更新必须以本次传入的规范化 zip 来源路径计算身份；
            # 旧的内部 original.zip 路径对同一实例恒定不变，会让换源守卫永不触发。
            # W10：调用方（如 AgentWorker 临时打包）已知真实源身份时优先采用。
            new_source_identity = source_identity or source_identity_for(
                "zip", path=str(Path(zip_path).resolve())
            )
            guard = _visibility_update_guard(
                self.registry,
                instance_id,
                new_source_identity,
                source_change_confirmed=allow_source_change,
                continue_public_confirmed=confirm_continue_public,
                workspace=self.ws,
                config=self.config,
            )
            result = self._update_zip_locked(
                zip_path,
                instance_id,
                restart=restart,
                keep_data=keep_data,
                yes=yes,
                dry_run=dry_run,
                force_kind_change=force_kind_change,
                expected_revision=expected_revision,
                ignore_alias_guard=ignore_alias_guard,
                expected_identity=expected_identity,
            )
            result.visibility_public = bool(guard.get("public"))
            if not result.dry_run and not result.skipped:
                from local_webpage_access.visibility_service import (
                    record_update_source_identity,
                )

                record_update_source_identity(self.registry, instance_id, new_source_identity)
            return result

    def _update_zip_locked(
        self,
        zip_path: str | Path,
        instance_id: str,
        *,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,
        dry_run: bool = False,
        force_kind_change: bool = False,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        expected_identity: str | None = None,
    ) -> UpdateResult:
        src = Path(zip_path).resolve()
        validate_zip(src)
        new_hash = compute_zip_hash(src)
        expected_created_at: str | None = None
        if expected_identity is not None:
            expected_created_at = str(expected_identity).strip()
            if not expected_created_at:
                raise ZipImportError(
                    f"实例 {instance_id} 缺少期望创建身份，拒绝更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                )

        def _verify_instance_identity(manifest: InstanceManifest) -> None:
            """B09/M6：锁内统一核对 manifest.createdAt（不混用 registry.created_at）。"""
            if expected_created_at is None:
                return
            if str(manifest.id) != str(instance_id):
                raise ZipImportError(
                    f"实例 {instance_id} 身份不一致，拒绝更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                )
            if str(manifest.createdAt) != expected_created_at:
                raise ZipImportError(
                    "目标实例创建身份已变化（实例可能已被删除并重建），"
                    "旧计划不能继续更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                )

        if not self.registry.instance_exists(instance_id):
            raise ZipImportError(
                f"实例 {instance_id} 不存在，无法更新；如需新建请去掉 --update",
                instance_id=instance_id,
            )

        manifest_path = self.ws.app_manifest_path(instance_id)
        if not manifest_path.is_file():
            raise ZipImportError(
                f"实例 {instance_id} 缺少 local-web.json，无法更新",
                instance_id=instance_id,
            )
        app_dir = self.ws.app_dir(instance_id)
        # CHK-353：hash 未变跳过路径同样受期望 revision 约束——过期计划拿到
        # revision_conflict 而不是"skipped"（锁外预检，与锁内复核之间存在
        # 极窄 TOCTOU；跳过路径无任何写副作用，残余风险仅为罕见的晚到冲突）。
        if expected_revision is not None:
            pre_revision = self.registry.get_revision(instance_id)
            if pre_revision is not None and int(pre_revision) != int(expected_revision):
                raise ZipImportError(
                    f"实例 {instance_id} revision 与期望不符"
                    f"（期望 {expected_revision}，当前 {pre_revision}），"
                    "更新被拒绝；请重新读取实例状态后再更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                    expected=int(expected_revision),
                    actual=pre_revision,
                )

        # 同包跳过也必须在实例锁内判断：另一路更新可能已换入源码，仍在构建镜像。
        # 锁内重读成功部署指纹，只有当前源码确实已进入镜像才允许短路。
        from local_webpage_access.lifecycle import instance_lock

        with instance_lock(self.ws, instance_id):
            old_manifest = InstanceManifest.load(manifest_path)
            _verify_instance_identity(old_manifest)
            old_hash = getattr(old_manifest, "sourceZipHash", None)
            was_running = old_manifest.desiredState == DesiredState.RUNNING
            if expected_revision is not None:
                locked_revision = self.registry.get_revision(instance_id)
                if locked_revision is None or int(locked_revision) != int(expected_revision):
                    raise ZipImportError(
                        f"实例 {instance_id} revision 与期望不符"
                        f"（期望 {expected_revision}，当前 {locked_revision}），"
                        "更新被拒绝；请重新读取实例状态后再更新",
                        code="revision_conflict",
                        instance_id=instance_id,
                        expected=expected_revision,
                        actual=locked_revision,
                    )
            if (
                new_hash == old_hash
                and old_manifest.status != Status.PENDING
                and not old_manifest.hostBuildPending
                and not _container_rebuild_pending(self.ws, old_manifest)
            ):
                log.info("实例 %s 的 zip 未变化（sha256=%s），跳过更新", instance_id, new_hash[:12])
                if not dry_run:
                    self.registry.add_event(
                        instance_id,
                        "update",
                        f"zip 未变化（sha256={new_hash[:12]}），跳过更新",
                    )
                return UpdateResult(
                    instance_id=instance_id,
                    manifest=old_manifest,
                    detection=None,
                    app_dir=app_dir,
                    zip_hash=new_hash,
                    prev_hash=old_hash,
                    skipped=True,
                    dry_run=dry_run,
                    was_running=was_running,
                    needs_restart=False,
                )

        observed_revision = self.registry.get_revision(instance_id)
        # BUG-704：调用方锁定期望 revision 时，CAS 基准跟随该值（锁内已复核）；
        # 缺省沿用既有语义——以进入时读到的当前 revision 为基准。
        cas_base = expected_revision if expected_revision is not None else observed_revision

        # 3. dry-run：解压到系统临时目录、扫描、报告，不写工作区
        if dry_run:
            detection = None
            sanitized: ZipSanitizeResult | None = None
            kind_changed = False
            shape_disagreement = False
            with tempfile.TemporaryDirectory(prefix="lwa-update-dryrun-") as tmp:
                staging_tmp = Path(tmp)
                sanitized = safe_extract(src, staging_tmp)
                detection = self.scanner.detect(staging_tmp)
                kind_changed = self._kind_changed(old_manifest, detection)
                shape_disagreement = self._shape_disagreement(old_manifest, detection)
                if shape_disagreement and self._keep_confirmed_shape(
                    old_manifest, detection, force_kind_change=force_kind_change
                ):
                    # 与落盘路径同判定：已确认形态保留既有形态，不算「将变化」
                    kind_changed = False
                else:
                    # 未保留（采纳重扫形态或 pending 守卫拒绝）时不报「保留既有形态」
                    shape_disagreement = False
            # 预告实际更新后的动作（与落盘路径一致：容器 rebuild，静态/前端 restart）
            is_container = old_manifest.runtime.value == "docker-compose"
            dry_needs_rebuild = bool(restart and was_running and is_container)
            dry_needs_restart = bool(restart and was_running and not is_container)
            log.info(
                "实例 %s dry-run：sha256 %s → %s，形态变化=%s，needs_rebuild=%s",
                instance_id,
                (old_hash[:12] if old_hash else "∅"),
                new_hash[:12],
                kind_changed,
                dry_needs_rebuild,
            )
            return UpdateResult(
                instance_id=instance_id,
                manifest=old_manifest,
                detection=detection,
                app_dir=app_dir,
                zip_hash=new_hash,
                prev_hash=old_hash,
                skipped=False,
                rebuilt=False,
                dry_run=True,
                was_running=was_running,
                needs_restart=dry_needs_restart,
                needs_rebuild=dry_needs_rebuild,
                kind_changed=kind_changed,
                shape_disagreement=shape_disagreement,
                sanitized=sanitized,
            )

        # 4. 持锁执行原子换入
        from local_webpage_access.lifecycle import instance_lock

        with instance_lock(self.ws, instance_id):
            # BUG-704（设计 §6.3）：实例 mutation 在锁内检查 expectedRevision。
            # 调用方（Agent 计划）锁定的期望值若已被 CLI/daemon 等通道递增，
            # 必须在任何换入/写registry副作用之前拒绝，而不是事后 CAS 才发现。
            if expected_revision is not None:
                locked_revision = self.registry.get_revision(instance_id)
                if locked_revision is None or int(locked_revision) != int(expected_revision):
                    raise ZipImportError(
                        f"实例 {instance_id} revision 与期望不符"
                        f"（期望 {expected_revision}，当前 {locked_revision}），"
                        "更新被拒绝；请重新读取实例状态后再更新",
                        code="revision_conflict",
                        instance_id=instance_id,
                        expected=expected_revision,
                        actual=locked_revision,
                    )
            # B09：锁内重读 manifest 并复核 createdAt，防止锁间删除重建同 ID 同 revision。
            old_manifest = InstanceManifest.load(manifest_path)
            _verify_instance_identity(old_manifest)
            current_dir = self.ws.app_current(instance_id)
            parent = current_dir.parent
            staging = parent / f"{current_dir.name}.new"
            old_current = parent / f"{current_dir.name}.old"
            manifest_snapshot = manifest_path.read_bytes()
            old_resources = self.registry.get_resources(instance_id)
            old_port_rows = (
                self.registry.get_static_site(instance_id),
                self.registry.get_container(instance_id),
            )
            old_host_port = next(
                (int(row["host_port"]) for row in old_port_rows if row and row.get("host_port")),
                None,
            )
            current_swapped = False
            preserve_old_current = False
            data_backup = None
            update_committed = False

            # 上次回滚失败可能只留下 current.old。重试先恢复它，绝不能把唯一旧源码
            # 当普通暂存残留删除。
            if not current_dir.exists() and old_current.exists():
                os.replace(old_current, current_dir)
                log.warning("检测到上次回滚残留，已先恢复 current/ 后继续更新：%s", instance_id)

            # 清理可能残留的暂存区
            for stale in (staging, old_current):
                if stale.exists():
                    shutil.rmtree(stale, ignore_errors=True)

            try:
                # 解压到暂存区 + 重扫
                sanitized = safe_extract(src, staging)
                detection = self.scanner.detect(staging)
                kind_changed = self._kind_changed(old_manifest, detection)
                shape_disagreement = self._shape_disagreement(old_manifest, detection)
                # BUG-876：既有形态已被人工确认/部署（status != pending）时，重扫
                # 与既有形态不一致视为检测参考噪声而非形态变化：保留既有形态
                # （人工适配是权威值），更新继续并告警。pending 实例尚无确认
                # 形态，维持既有拒绝语义；--force-kind-change 且重扫给出确定
                # 形态时才真正采纳新形态（跨形态停机/换表见下方 BUG-124 分支）。
                keep_confirmed_shape = shape_disagreement and self._keep_confirmed_shape(
                    old_manifest, detection, force_kind_change=force_kind_change
                )
                # 报告口径：只有「保留既有形态」时才报 shape_disagreement
                # （采纳重扫形态或 pending 守卫拒绝时该字段为 False）。
                shape_disagreement = shape_disagreement and keep_confirmed_shape

                # kind/runtime 变化拒绝（仅 pending 实例）
                if not force_kind_change and kind_changed and not keep_confirmed_shape:
                    raise ZipImportError(
                        f"新 zip 的形态发生变化（"
                        f"{old_manifest.kind.value}/{old_manifest.runtime.value}"
                        f" → {detection.kind}/{detection.runtime}），"
                        f"首版不支持跨形态原地更新；请改用普通 import 新建实例，"
                        f"或加 --force-kind-change 确认强制迁移",
                        instance_id=instance_id,
                    )
                if keep_confirmed_shape:
                    log.warning(
                        "实例 %s：重扫形态（%s）与既有形态（%s/%s）不一致；"
                        "实例形态此前已确认/部署过，保留既有形态及其 entry/stack 等检测派生字段",
                        instance_id,
                        detection.form,
                        old_manifest.kind.value,
                        old_manifest.runtime.value,
                    )

                # S2-05 / D3（BUG-744）：--update 未显式传 --path-alias（更新路径
                # 恒不传）、但实例已有别名时，对**新源码**在换入前跑同一道
                # IMP-023 / IMP-055 别名守卫——避免更新后别名白屏才发现。
                # 探不到入口 HTML 时不拦截（无法证明会白屏，与导入期一致）。
                existing_alias = None
                if (
                    old_manifest.static is not None
                    and old_manifest.static.routeMode == RouteMode.NAME.value
                ):
                    existing_alias = old_manifest.static.routeHost
                elif (
                    old_manifest.container is not None
                    and old_manifest.container.routeMode == RouteMode.NAME.value
                ):
                    existing_alias = old_manifest.container.routeHost
                if existing_alias:
                    if ignore_alias_guard:
                        log.warning(
                            "实例 %s 更新前的别名守卫被 --ignore-alias-guard 越过"
                            "（别名 /%s/，新内容未做绝对资源检测）",
                            instance_id,
                            existing_alias,
                        )
                        self.registry.add_event(
                            instance_id,
                            "path-alias",
                            f"更新前别名守卫被 --ignore-alias-guard 越过"
                            f"（别名 /{existing_alias}/）",
                        )
                    else:
                        exempt = _alias_guard_build_env_exemption(
                            old_manifest, existing_alias, source_dir=staging
                        )
                        if exempt is not None:
                            # BUG-862：构建型前端已注入 base 构建变量指向别名——守卫
                            # 扫的是源码 index.html（恒含 /src/main.*），扫它必然误拦。
                            log.warning(
                                "实例 %s 更新前别名守卫豁免：buildEnv %s 已指向别名 /%s/"
                                "（构建型前端，源码 index.html 扫描不适用）",
                                instance_id,
                                exempt,
                                existing_alias,
                            )
                            self.registry.add_event(
                                instance_id,
                                "path-alias",
                                f"更新前别名守卫豁免（buildEnv {exempt} 指向别名 "
                                f"/{existing_alias}/，构建型前端）",
                            )
                        else:
                            try:
                                self._assert_alias_no_absolute_spa_assets(
                                    staging, alias=existing_alias, instance_id=instance_id
                                )
                            except RecognitionError as exc:
                                raise ZipImportError(
                                    f"实例 {instance_id} 已设置路径别名 /{existing_alias}/，"
                                    f"新内容未通过别名守卫（换入前拒绝，current/ 未被修改）：\n"
                                    f"{exc.message}\n"
                                    f"补救（任选其一）：\n"
                                    f"  1. 按上述方案改造产物（构建 --base=/{existing_alias}/）"
                                    f"后重新执行更新；\n"
                                    f"  2. 确认风险后加 --ignore-alias-guard 越过本守卫"
                                    f"（会记录审计事件）。",
                                    instance_id=instance_id,
                                ) from exc

                # issue #19：manifest 重建必须在原子换入**前**、staging 仍在原位时
                # 完成。build_manifest_from_detection → generate_plans 会沿
                # detection.evidence.root 扫描后端源码发现健康探针（BUG-504），
                # 换入后该路径已随 os.replace 消失，发现静默返回空、探针降级为
                # guessed /health（实测 FastAPI 的 /api/health 更新后即丢失）。
                # 提前还有 fail-fast 收益：计划生成的问题在旧 current/ 被替换
                # 前暴露，current/ 原封未动、finally 只需清暂存区。
                prepared_manifest = apply_detection_to_manifest(
                    old_manifest,
                    detection,
                    self.ws,
                    keep_confirmed_shape=keep_confirmed_shape,
                )

                # BUG-787：容器已部署（containerId 非空）但缺 S2-04 指纹基线
                # （指纹机制启用前部署的旧实例）时，趁 current/ 尚未换入、docker/
                # 仍是上次部署产物，从 old_manifest 补记上次成功部署的真实基线。
                # 否则身份保留后 restart/start 的指纹决策拿到空基线会误判「未变」，
                # 对旧镜像走轻量 compose start（源码已换、镜像仍旧的假绿——
                # 正是 DEV-067/BUG-112 当初用清空 containerId 防的场景）。
                if (
                    prepared_manifest.container is not None
                    and prepared_manifest.container.containerId
                    and not getattr(prepared_manifest, "deploymentFingerprints", None)
                ):
                    from local_webpage_access.lifecycle import (
                        _compute_deployment_fingerprints,
                    )

                    prepared_manifest.deploymentFingerprints = _compute_deployment_fingerprints(
                        self.ws, old_manifest
                    )

                # BUG-124：跨形态 upsert 会删除旧 static_sites/containers 子表，
                # 必须在换表前按旧 manifest 停掉 runtime。即使 desired=stopped 也尝试，
                # 以清理历史遗留的存活进程；业务停止失败只警告，不阻断从未托管实例更新。
                # BUG-876：保留既有形态（keep_confirmed_shape）时形态未变，无需停机。
                if kind_changed and not keep_confirmed_shape:
                    try:
                        from local_webpage_access.hosting import stop_instance

                        stop_instance(self.ws, self.config, self.registry, instance_id)
                    except LwaError as exc:
                        log.warning(
                            "实例 %s 跨形态更新前停止旧 runtime 失败（继续更新）：%s",
                            instance_id,
                            exc,
                        )

                # 备份 original.zip
                orig_zip = self.ws.app_original_zip(instance_id)
                if orig_zip.exists():
                    shutil.copy2(orig_zip, orig_zip.with_suffix(".zip.bak"))

                # 原子换入：current → old、staging → current；失败回滚
                os.replace(str(current_dir), str(old_current))
                try:
                    os.replace(str(staging), str(current_dir))
                except OSError:
                    # 回滚 current/
                    shutil.rmtree(current_dir, ignore_errors=True)
                    os.replace(str(old_current), str(current_dir))
                    raise
                current_swapped = True

                # 重建 manifest：保留 id/createdAt/路径别名。
                # status/desiredState 由 apply_detection_to_manifest 决定
                # （pending→识别成功 → stopped；已在跑/已停则保留），
                # 勿再强制写回 old status（BUG-444）。
                # issue #19：重建已在换入前基于 staging 完成（见上方 prepared_manifest），
                # 此处只接管结果；名称刷新等仍读换入后的 current/（新版本内容）。
                manifest = prepared_manifest
                # 若旧名仍是 slug 美化名，且新包主页有 <title>，顺带刷新显示名
                if is_auto_titleized_name(
                    old_manifest.name,
                    instance_id,
                    name_source=getattr(old_manifest, "nameSource", None),
                ):
                    refreshed = resolve_auto_display_name(current_dir, slug=instance_id)
                    if refreshed != old_manifest.name:
                        manifest.name = refreshed
                        manifest.nameSource = "html_title"
                manifest.sourceZipHash = new_hash  # type: ignore[attr-defined]
                manifest.lastStartedAt = old_manifest.lastStartedAt
                manifest.lastHealthCheckAt = old_manifest.lastHealthCheckAt
                if old_manifest.static is not None and manifest.static is not None:
                    # BUG-321：更新源码不等于重新启用用户已停止的静态实例。
                    manifest.static.enabled = old_manifest.static.enabled
                # IMP-006：路径别名是用户/CLI 选择，不从 zip 推导，必须保留。
                # 注意 apply_detection_to_manifest 已在重建时保留别名（CHK-178/P2），
                # 此处为幂等兜底——若上游实现变动也不至于丢失别名。
                if (
                    old_manifest.static is not None
                    and old_manifest.static.routeMode == "name"
                    and old_manifest.static.routeHost
                    and manifest.static is not None
                ):
                    manifest.static.routeMode = "name"
                    manifest.static.routeHost = old_manifest.static.routeHost
                # BUG-385 / IMP-014：容器实例路径别名同理必须保留（与上方 static 对称）。
                # 否则容器实例 ``import --update`` 重建 manifest 时
                # ``container.routeHost`` 被清空，管理页别名消失；而网关 Caddy
                # 别名片段仍残留，造成 manifest/registry 与网关层不一致。
                # （apply_detection_to_manifest 已保留，此处为幂等兜底——CHK-178/P2）
                if (
                    old_manifest.container is not None
                    and old_manifest.container.routeMode == "name"
                    and old_manifest.container.routeHost
                    and manifest.container is not None
                ):
                    manifest.container.routeMode = "name"
                    manifest.container.routeHost = old_manifest.container.routeHost
                # issue #23：钩子与别名同性质（用户显式配置）。apply_detection
                # 已透传；此处幂等兜底覆盖 zip / folder / git（update_from_git
                # 汇入本函数）三条更新路径。
                manifest.buildHooks = list(getattr(old_manifest, "buildHooks", None) or [])
                manifest.preStart = getattr(old_manifest, "preStart", None)
                # DEV-170：宿主预构建命令与 buildHooks 同族（用户显式配置）。
                # 仅容器实例允许；跨形态切换时清空，避免留下无法执行的命令。
                if manifest.runtime.value == "docker-compose":
                    manifest.hostBuild = getattr(old_manifest, "hostBuild", None)
                    manifest.preSync = getattr(old_manifest, "preSync", None)
                    # BUG-1003：新源码哈希与待预构建标记必须一并提交；否则导入
                    # 成功、进入 rebuild 前进程中断，同包更新仍会被新哈希短路。
                    # 数据层不执行命令，只记录已配置命令需要在后续显式重建执行。
                    manifest.hostBuildPending = bool(
                        getattr(old_manifest, "hostBuildPending", False)
                        or manifest.hostBuild
                        or manifest.preSync
                    )
                else:
                    manifest.hostBuild = None
                    manifest.preSync = None
                    manifest.hostBuildPending = False
                # 保留端口登记：从旧 registry 行读 hostPort 写回 manifest，
                # 避免 upsert_from_manifest 用 manifest 的空 hostPort 清零登记
                # （hosting 重启时靠 static_sites/containers 表复用端口）
                self._preserve_hostport(manifest, instance_id)
                # BUG-124：stop_instance 会按旧 manifest 回写 registry；当端口只存在
                # 于 registry、尚未同步到 manifest 时会被清空，因此用停止前快照兜底。
                if old_host_port is not None:
                    if manifest.static is not None:
                        manifest.static.hostPort = old_host_port
                    elif manifest.container is not None:
                        manifest.container.hostPort = old_host_port
                # BUG-787：不再作废旧部署标记。containerId/imageId 由
                # apply_detection_to_manifest 保留（见 UpdateResult docstring 的
                # 设计取舍）；S2-04 指纹决策负责识别「源码已换、镜像仍旧」。
                manifest.touch()
                manifest.save(manifest_path)

                # issue #15：manifest 已替换，旧 entry.start 里烤死的
                # ``export DATABASE_URL=…`` 随之消失；趁旧 manifest 还在内存，
                # 把该值迁入旧 docker/.env，让 generate_env 的 BUG-491 保留
                # 逻辑接管（不迁移则可能注入默认空库，升级后表现为数据全丢）。
                _migrate_start_db_url_to_env(old_manifest, self.ws)

                # 覆盖 original.zip（备份已在上面完成）
                shutil.copy2(src, orig_zip)

                # registry 同步
                self.registry.upsert_from_manifest(
                    manifest,
                    app_path=str(current_dir),
                    source_zip_path=str(orig_zip),
                )
                # BUG-348：registry 主同步成功后才执行不可逆数据清空；此前异常可完整回滚。
                if not keep_data:
                    from uuid import uuid4

                    persistent_data = self.ws.app_data(instance_id)
                    if persistent_data.exists():
                        # 先登记备份路径，rename 完成后立即中断也能找回旧数据。
                        data_backup = persistent_data.with_name(
                            f"{persistent_data.name}.bak-{uuid4().hex}"
                        )
                        os.replace(persistent_data, data_backup)
                    persistent_data.mkdir(parents=True, exist_ok=True)
                self.registry.upsert_resources(
                    instance_id,
                    source_size_bytes=_dir_size(current_dir),
                    data_size_bytes=_dir_size(self.ws.app_data(instance_id)),
                )
                event_msg = (
                    f"zip 已更新（sha256 "
                    f"{(old_hash[:12] if old_hash else '∅')} → {new_hash[:12]}"
                    f"），识别为 {detection.form}"
                )
                self.registry.add_event(instance_id, "update", event_msg)
                if sanitized is not None and sanitized.stripped_names:
                    parts = ", ".join(
                        f"{rule}×{n}"
                        for rule, n in sorted(sanitized.categories.items(), key=lambda kv: -kv[1])
                    )
                    self.registry.add_event(
                        instance_id,
                        "security",
                        f"更新剥离冗余成员 {len(sanitized.stripped_names)} 项"
                        f"（含 symlink {sanitized.stripped_symlink_count}）：{parts}",
                    )
                update_committed = True
            except BaseException as exc:
                # Ctrl-C/SystemExit 也必须恢复；先救数据，避免其他回滚失败阻断恢复。
                # 未提交的备份默认保留，只有恢复成功才清除引用。
                if data_backup is not None and data_backup.exists():
                    try:
                        shutil.rmtree(persistent_data, ignore_errors=True)
                        os.replace(data_backup, persistent_data)
                        data_backup = None
                    except BaseException as data_exc:
                        log.error("恢复实例 %s 的数据备份失败：%s", instance_id, data_exc)
                if current_swapped:
                    preserve_old_current = True
                    try:
                        preserve_old_current = not self._rollback_swapped_current(
                            instance_id=instance_id,
                            current_dir=current_dir,
                            old_current=old_current,
                            manifest_path=manifest_path,
                            manifest_snapshot=manifest_snapshot,
                            old_manifest=old_manifest,
                            old_host_port=old_host_port,
                            old_port_rows=old_port_rows,
                            orig_zip=orig_zip,
                            orig_zip_bak=orig_zip.with_suffix(".zip.bak"),
                            old_resources=old_resources,
                        )
                    except BaseException as rollback_exc:
                        # 回滚再次中断也保留旧副本，并继续抛出最初的异常。
                        log.error("回滚实例 %s 失败：%s", instance_id, rollback_exc)
                # 失败时清理暂存区；current/ 已通过原子换入保护未被破坏
                # （换入前异常 current/ 原封未动；换入后异常也已回滚）
                log.error("更新实例 %s 失败：%s", instance_id, exc)
                if not isinstance(exc, Exception) or isinstance(exc, ZipImportError):
                    raise
                raise ZipImportError(f"更新失败：{exc}", instance_id=instance_id) from exc
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                if old_current.exists() and not preserve_old_current:
                    shutil.rmtree(old_current, ignore_errors=True)
                if data_backup is not None and update_committed:
                    shutil.rmtree(data_backup, ignore_errors=True)

        # 容器必须 rebuild 镜像；静态/前端只需 restart 同步 public。
        is_container = manifest is not None and manifest.runtime.value == "docker-compose"
        needs_rebuild = bool(restart and was_running and is_container)
        needs_restart = bool(restart and was_running and not is_container)
        log.info(
            "实例 %s 更新成功（sha256 %s → %s，needs_rebuild=%s，needs_restart=%s）",
            instance_id,
            (old_hash[:12] if old_hash else "∅"),
            new_hash[:12],
            needs_rebuild,
            needs_restart,
        )
        if not dry_run and cas_base is not None:
            from local_webpage_access.errors import RegistryError

            try:
                self.registry.cas_increment_revision(instance_id, cas_base)
            except RegistryError as exc:
                if exc.code == "revision_conflict":
                    raise ZipImportError(
                        f"实例 {instance_id} 已被其他通道更新（revision 冲突）",
                        code="revision_conflict",
                        instance_id=instance_id,
                    ) from exc
                raise
        return UpdateResult(
            instance_id=instance_id,
            manifest=manifest,
            detection=detection,
            app_dir=app_dir,
            zip_hash=new_hash,
            prev_hash=old_hash,
            skipped=False,
            rebuilt=True,
            was_running=was_running,
            needs_restart=needs_restart,
            needs_rebuild=needs_rebuild,
            kind_changed=kind_changed,
            shape_disagreement=shape_disagreement,
            sanitized=sanitized,
        )

    # ---- 文件夹源导入与更新（IMP-047）---------------------------------------

    def import_from_dir(
        self,
        source_dir: str | Path,
        *,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "rename",
        visibility: Any = None,
    ) -> ImportResult:
        """从本机文件夹源导入实例（IMP-047）。

        红线流程：
        1. :func:`~folder_source.validate_source_dir` 校验源目录。
        2. :func:`~folder_source.pack_source_dir` 把源目录**只读复制**为临时 zip。
        3. 复用 :meth:`import_zip` 完成解压、扫描、manifest、registry 登记。
        4. 写回 ``sourceKind="folder"`` + ``sourceDirPath`` + ``sourceSyncHash``。

        关联目录只是复制来源；运行根永远在 ``apps/<id>/current/``。
        """
        self._precheck_import_visibility(visibility)
        with import_activity_lock(self.ws):
            return self._import_from_dir_locked(
                source_dir,
                name=name,
                path_alias=path_alias,
                on_conflict=on_conflict,
                visibility=visibility,
            )

    def _import_from_dir_locked(
        self,
        source_dir: str | Path,
        *,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "rename",
        visibility: Any = None,
    ) -> ImportResult:
        from local_webpage_access.folder_source import (
            compute_source_hash,
            pack_source_dir,
            validate_source_dir,
        )

        resolved_dir = validate_source_dir(source_dir, workspace_root=self.ws.root)
        sync_hash = compute_source_hash(resolved_dir)
        log.info("文件夹源导入：%s（指纹 %s）", resolved_dir, sync_hash[:12])

        # 打包为临时 zip 后复用 import_zip（已持锁，走 _locked）
        fd, tmp_zip_path = tempfile.mkstemp(suffix=".zip", prefix="lwa-folder-import-")
        os.close(fd)
        tmp_zip = Path(tmp_zip_path)
        try:
            pack_source_dir(resolved_dir, dest_zip=tmp_zip)
            from local_webpage_access.visibility_store import source_identity_for

            result = self._import_zip_locked(
                tmp_zip,
                name=name or resolved_dir.name,
                path_alias=path_alias,
                on_conflict=on_conflict,
                id_basis=resolved_dir.name,
                visibility=visibility,
                _source_identity=source_identity_for("folder", path=str(resolved_dir)),
            )
        finally:
            with contextlib.suppress(OSError):
                tmp_zip.unlink(missing_ok=True)

        # 写回文件夹源元数据
        manifest_path = self.ws.app_manifest_path(result.instance_id)
        manifest = InstanceManifest.load(manifest_path)
        manifest.sourceKind = "folder"
        manifest.sourceDirPath = str(resolved_dir)
        manifest.sourceSyncHash = sync_hash
        manifest.touch()
        manifest.save(manifest_path)

        self.registry.add_event(
            result.instance_id,
            "import",
            f"文件夹源导入：{resolved_dir}（指纹 {sync_hash[:12]}）",
        )

        log.info("文件夹源导入成功：%s（源 %s）", result.instance_id, resolved_dir)
        return result

    def update_from_dir(
        self,
        instance_id: str,
        *,
        source_dir: str | Path | None = None,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,  # noqa: ARG002 - 交互确认由 CLI 层处理
        dry_run: bool = False,
        force_kind_change: bool = False,
        allow_source_dir_change: bool = False,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        confirm_continue_public: bool = False,
    ) -> UpdateResult:
        """从关联文件夹源更新实例（IMP-047）。

        流程：
        1. 读 manifest 的 ``sourceDirPath``；缺失或非 folder 源 -> 报错。
           例外（issue #28）：非 folder 源（zip/git）实例显式传 ``source_dir``
           时，原地切换为文件夹源——「换源不换实例」，保留 id/hostPort/
           路径别名/data/，仅覆盖 current/ 并登记新源身份。
           例外（issue #45）：folder 源传入的目录与 ``sourceDirPath`` 不一致时，
           仅当 ``allow_source_dir_change=True`` 才更换关联目录（同样保留身份）；
           否则拒绝，避免把「手滑传错目录」当成换源。
        2. 校验源目录仍存在/可读；缺失 -> 明确错误（禁止挂载回退）。
        3. 计算当前源目录指纹，与 ``sourceSyncHash`` 比较：
           - 相同 -> ``skipped=True``（无需更新），不 rebuild / 不重启。
             BUG-787 例外：status=pending 的实例不短路（与 ``update_zip`` 的
             zip 级跳过例外同语义，借 update 重获扫描结果）。
           - 不同 -> 打包为临时 zip，调用 :meth:`update_zip`。
           - 换目录时不走指纹短路（旧指纹属于旧目录）。
        4. 更新成功后写回新的 ``sourceSyncHash``。

        ``expected_revision``（S2-09 / BUG-751）：可选乐观并发 revision。锁外
        预检（含指纹未变的 skipped 路径，同 CHK-353 约定），实际换入在
        ``_update_zip_locked`` 锁内复核并以该值为收尾 CAS 基准；不符抛
        ``ZipImportError(code="revision_conflict")``。

        Raises:
            ZipImportError: 实例不存在、非 folder 源且未传 ``source_dir``、
                源目录缺失、未允许的换目录、更新失败、revision 冲突。
        """
        # S2-09 / BUG-751：锁外预检（与 update_zip 的 CHK-353 预检同语义）
        if expected_revision is not None:
            pre_revision = self.registry.get_revision(instance_id)
            if pre_revision is not None and int(pre_revision) != int(expected_revision):
                raise ZipImportError(
                    f"实例 {instance_id} revision 与期望不符"
                    f"（期望 {expected_revision}，当前 {pre_revision}），"
                    "更新被拒绝；请重新读取实例状态后再更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                    expected=int(expected_revision),
                    actual=pre_revision,
                )
        with import_activity_lock(self.ws):
            return self._update_from_dir_locked(
                instance_id,
                source_dir=source_dir,
                restart=restart,
                keep_data=keep_data,
                yes=yes,
                dry_run=dry_run,
                force_kind_change=force_kind_change,
                allow_source_dir_change=allow_source_dir_change,
                expected_revision=expected_revision,
                ignore_alias_guard=ignore_alias_guard,
                confirm_continue_public=confirm_continue_public,
            )

    def _update_from_dir_locked(
        self,
        instance_id: str,
        *,
        source_dir: str | Path | None = None,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,
        dry_run: bool = False,
        force_kind_change: bool = False,
        allow_source_dir_change: bool = False,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        confirm_continue_public: bool = False,
    ) -> UpdateResult:
        from local_webpage_access.folder_source import (
            compute_source_hash,
            pack_source_dir,
            validate_source_dir,
        )

        if not self.registry.instance_exists(instance_id):
            raise ZipImportError(
                f"实例 {instance_id} 不存在，无法更新",
                instance_id=instance_id,
            )

        manifest_path = self.ws.app_manifest_path(instance_id)
        if not manifest_path.is_file():
            raise ZipImportError(
                f"实例 {instance_id} 缺少 local-web.json，无法更新",
                instance_id=instance_id,
            )
        old_manifest = InstanceManifest.load(manifest_path)

        source_kind = getattr(old_manifest, "sourceKind", "zip")
        source_dir_str = getattr(old_manifest, "sourceDirPath", None)
        switching_to_folder = False
        changing_source_dir = False
        prev_source_dir: str | None = None
        if source_kind != "folder" or not source_dir_str:
            if source_dir is None:
                if source_kind == "git":
                    hint = (
                        "请用 lwa import --from-git <url> --update 从远端更新；"
                        "如需改为文件夹源，用 lwa import --from-dir <目录> --update 原地切换"
                    )
                else:
                    hint = (
                        "可用 lwa import --from-dir <目录> --update 原地切换为文件夹源，"
                        "或用 lwa import --update 加 zip"
                    )
                raise ZipImportError(
                    f"实例 {instance_id} 不是文件夹源实例（sourceKind={source_kind!r}），"
                    f"无法用 update-from-dir 更新；{hint}。",
                    instance_id=instance_id,
                )
            # issue #28：zip/git 实例带新目录原地切换为 folder 源（换源不换实例：
            # 保留 id/hostPort/路径别名/data/，仅覆盖 current/ 并登记新源身份）。
            resolved_dir = validate_source_dir(source_dir, workspace_root=self.ws.root)
            source_dir_str = str(resolved_dir)
            switching_to_folder = True
            log.info(
                "实例 %s 源类型切换：%s -> folder（源目录 %s）",
                instance_id,
                source_kind,
                source_dir_str,
            )
        elif source_dir is not None:
            # issue #45 / BUG-736：先按 resolve 后的绝对路径比较。相对路径若指回
            # 已记录目录，沿用 manifest 里的绝对路径，不把相对字符串送进
            # validate_source_dir（该函数拒绝相对路径）。确要换目录时，再校验
            # resolve 后的绝对路径。
            raw_source = str(source_dir).strip()
            if not raw_source:
                raise ZipImportError(
                    "源目录路径为空",
                    instance_id=instance_id,
                )
            try:
                candidate_resolved = Path(raw_source).resolve()
            except OSError as exc:
                raise ZipImportError(
                    f"源目录路径无法解析：{raw_source}",
                    instance_id=instance_id,
                ) from exc
            recorded_resolved = str(Path(source_dir_str).resolve())
            if str(candidate_resolved) != recorded_resolved:
                resolved_new = validate_source_dir(candidate_resolved, workspace_root=self.ws.root)
                if not allow_source_dir_change:
                    raise ZipImportError(
                        f"传入的目录 {resolved_new} 与实例 {instance_id} 关联的源目录 "
                        f"{source_dir_str} 不一致。如需更换并保留实例身份，"
                        "请加上 --allow-source-change。",
                        instance_id=instance_id,
                    )
                prev_source_dir = source_dir_str
                source_dir_str = str(resolved_new)
                changing_source_dir = True
                log.info(
                    "实例 %s 关联源目录更换：%s -> %s",
                    instance_id,
                    prev_source_dir,
                    source_dir_str,
                )

        source_dir = Path(source_dir_str)
        try:
            validate_source_dir(source_dir, workspace_root=self.ws.root)
        except Exception as exc:
            # 源目录缺失/不可读 -> 明确错误，禁止挂载回退
            raise ZipImportError(
                f"关联源目录不可用：{exc}",
                instance_id=instance_id,
            ) from exc

        new_sync_hash = compute_source_hash(source_dir)
        from local_webpage_access.visibility_store import source_identity_for

        new_source_identity = source_identity_for("folder", path=str(source_dir))
        guard = _visibility_update_guard(
            self.registry,
            instance_id,
            new_source_identity,
            source_change_confirmed=allow_source_dir_change,
            continue_public_confirmed=confirm_continue_public,
            workspace=self.ws,
            config=self.config,
        )

        from local_webpage_access.lifecycle import instance_lock

        with instance_lock(self.ws, instance_id):
            old_manifest = InstanceManifest.load(manifest_path)
            old_sync_hash = getattr(old_manifest, "sourceSyncHash", None)
            # 切源恒走全量更新；同内容只有在预构建与镜像部署均已收口时才跳过。
            if (
                new_sync_hash == old_sync_hash
                and not switching_to_folder
                and not changing_source_dir
                and old_manifest.status != Status.PENDING
                and not old_manifest.hostBuildPending
                and not _container_rebuild_pending(self.ws, old_manifest)
            ):
                log.info(
                    "实例 %s 的文件夹源内容未变化（指纹 %s），跳过更新",
                    instance_id,
                    new_sync_hash[:12],
                )
                if not dry_run:
                    self.registry.add_event(
                        instance_id,
                        "update",
                        f"文件夹源内容未变化（指纹 {new_sync_hash[:12]}），跳过更新",
                    )
                return UpdateResult(
                    instance_id=instance_id,
                    manifest=old_manifest,
                    detection=None,
                    app_dir=self.ws.app_dir(instance_id),
                    zip_hash=new_sync_hash,
                    prev_hash=old_sync_hash,
                    skipped=True,
                    dry_run=dry_run,
                    was_running=old_manifest.desiredState == DesiredState.RUNNING,
                    needs_restart=False,
                )

        log.info(
            "实例 %s 文件夹源有变更（指纹 %s -> %s）",
            instance_id,
            (old_sync_hash[:12] if old_sync_hash else "∅"),
            new_sync_hash[:12],
        )

        # 打包为临时 zip 后复用 update_zip（已持锁，走 _locked）
        fd, tmp_zip_path = tempfile.mkstemp(suffix=".zip", prefix="lwa-folder-update-")
        os.close(fd)
        tmp_zip = Path(tmp_zip_path)
        try:
            pack_source_dir(source_dir, dest_zip=tmp_zip)
            result = self._update_zip_locked(
                tmp_zip,
                instance_id,
                restart=restart,
                keep_data=keep_data,
                yes=yes,
                dry_run=dry_run,
                force_kind_change=force_kind_change,
                expected_revision=expected_revision,
                ignore_alias_guard=ignore_alias_guard,
            )
        finally:
            with contextlib.suppress(OSError):
                tmp_zip.unlink(missing_ok=True)

        # 写回文件夹源元数据（非 dry_run 且非 skipped 时）。
        # update_zip 重建 manifest 后 sourceKind 会回到默认 "zip"，
        # 必须同时恢复 sourceKind/sourceDirPath/sourceSyncHash，否则下一次
        # update_from_dir 会被判为非 folder 源而拒绝（P0 回归）。
        # 例外：切源场景 skipped 时也必须写回——目录内容与原 zip 完全一致时
        # _update_zip_locked 按 zip 指纹判 skipped，若随之跳过身份写回，
        # 「换源不换实例」会静默失败（issue #28 典型场景：原 zip 解压成目录
        # 再切换）。与 git 切换路径「skipped 仍刷新身份」的约定对齐。
        if not result.dry_run and (
            not result.skipped or switching_to_folder or changing_source_dir
        ):
            updated_manifest = InstanceManifest.load(manifest_path)
            updated_manifest.sourceKind = "folder"
            updated_manifest.sourceDirPath = str(source_dir)
            updated_manifest.sourceSyncHash = new_sync_hash
            if switching_to_folder:
                # issue #28 切源：清除旧 git 身份残留，避免误导后续
                # update-from-git 的身份校验
                updated_manifest.sourceGitUrl = None
                updated_manifest.sourceGitRef = None
                updated_manifest.sourceGitRefKind = None
                updated_manifest.sourceGitCommit = None
                updated_manifest.sourceGitSubdir = None
                switch_note = f"源类型切换：{source_kind} → folder（源目录 {source_dir}）"
                if result.skipped:
                    switch_note += "；内容与当前版本一致，仅切换源身份"
                self.registry.add_event(instance_id, "update", switch_note)
            if changing_source_dir and prev_source_dir:
                self.registry.add_event(
                    instance_id,
                    "update",
                    f"关联源目录更换：{prev_source_dir} → {source_dir}",
                )
            updated_manifest.touch()
            updated_manifest.save(manifest_path)
            from local_webpage_access.visibility_service import record_update_source_identity

            record_update_source_identity(self.registry, instance_id, new_source_identity)
            if switching_to_folder or changing_source_dir:
                # 返回值与磁盘身份保持一致（skipped 分支的 result.manifest
                # 仍是旧身份，调用方按其展示会误导）
                result.manifest = updated_manifest

        # BUG-859：folder 源「有更新」与「无更新跳过」两条路径的消息指纹单位
        # 必须一致，且以落库值为准。有更新时 _update_zip_locked 返回的是打包
        # zip 的 sha256，与跳过路径的 sourceSyncHash（compute_source_hash）
        # 单位不同——同一目录两个值不等，用户无法对照前后更新。这里统一按
        # 落库口径（sourceSyncHash）回填 UpdateResult 的报告字段。
        result.prev_hash = old_sync_hash
        result.zip_hash = new_sync_hash

        if changing_source_dir:
            result.source_dir_changed = True
            result.prev_source_dir = prev_source_dir
            result.new_source_dir = str(source_dir)
        result.visibility_public = bool(guard.get("public"))
        return result

    # ---- GitHub 源导入与更新（IMP-065）---------------------------------------

    def import_from_git(
        self,
        url: str,
        *,
        ref: str | None = None,
        subdir: str | None = None,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "error",
        clone_url: str | None = None,
        visibility: Any = None,
    ) -> ImportResult:
        """从 GitHub 仓库一键导入实例（IMP-065 §17.2）。

        红线流程：
        1. :func:`git_source.parse_github_url` 校验并规范化 URL（闭集 errorKind）。
        2. :func:`git_source.stage_git_clone` 一次性浅克隆到**工作区外**临时
           目录（成功/失败后均删除）。
        3. 只用 :func:`folder_source.pack_source_dir` 打包（跳过 ``.git`` 与
           symlink），复用 ``_import_zip_locked`` 完成解压、扫描、registry 登记。
        4. 写回 §17.2.1 git 身份（``sourceKind="git"``、``sourceDirPath=None``、
           规范化 url / 真实 ref / 完整 OID / 打包子目录）。

        禁止：调用 ``import_from_dir``；把 staging 写成 ``sourceDirPath``；
        对 staging 调 ``validate_source_dir``（该校验拒绝工作区内目录，
        staging 语义与之无关，065.i）。

        ``clone_url`` 仅供零外网测试注入本地 bare remote（065.05）；生产
        调用方不得传。

        Raises:
            GitSourceError: URL / git / 克隆类闭集 errorKind。
            ZipImportError: 子目录不存在等导入管线错误。
        """
        self._precheck_import_visibility(visibility)
        with import_activity_lock(self.ws):
            return self._import_from_git_locked(
                url,
                ref=ref,
                subdir=subdir,
                name=name,
                path_alias=path_alias,
                on_conflict=on_conflict,
                clone_url=clone_url,
                visibility=visibility,
            )

    def _import_from_git_locked(
        self,
        url: str,
        *,
        ref: str | None = None,
        subdir: str | None = None,
        name: str | None = None,
        path_alias: str | None = None,
        on_conflict: str = "error",
        clone_url: str | None = None,
        visibility: Any = None,
    ) -> ImportResult:
        from local_webpage_access import git_source
        from local_webpage_access.folder_source import pack_source_dir
        from local_webpage_access.paths import validate_source_subdir

        target = git_source.parse_github_url(url)
        subdir = (subdir or "").strip() or None
        if subdir:
            try:
                validate_source_subdir(subdir)
            except LwaError as exc:
                raise ZipImportError(
                    f"--subdir 必须是仓库相对子目录（不接受绝对路径或 ``..``）：{subdir}",
                ) from exc
        log.info(
            "GitHub 源导入：%s（ref=%s，subdir=%s）",
            target.url,
            ref or "默认分支",
            subdir or "仓库根",
        )

        fd, tmp_zip_path = tempfile.mkstemp(suffix=".zip", prefix="lwa-git-import-")
        os.close(fd)
        tmp_zip = Path(tmp_zip_path)
        clone_timeout = git_source.resolve_clone_timeout(
            getattr(getattr(self, "config", None), "gitCloneTimeout", None)
        )
        try:
            with git_source.stage_git_clone(
                target, ref=ref, clone_url=clone_url, timeout=clone_timeout
            ) as clone:
                pack_root = clone.directory
                if subdir:
                    pack_root = _resolve_git_pack_root(clone.directory, subdir)
                    if not pack_root.is_dir():
                        raise ZipImportError(
                            f"仓库 {target.url} 中不存在子目录 {subdir!r}；请核对 --subdir",
                        )
                pack_source_dir(pack_root, dest_zip=tmp_zip)
                from local_webpage_access.visibility_store import source_identity_for

                result = self._import_zip_locked(
                    tmp_zip,
                    name=name or target.repo,
                    path_alias=path_alias,
                    on_conflict=on_conflict,
                    id_basis=target.repo,
                    visibility=visibility,
                    _source_identity=source_identity_for("git", repo=target.url, subdir=subdir),
                )

                # 写回 git 身份（§17.2.1：staging 恒不落 sourceDirPath）。
                # zip 导入此时已落盘；写回失败必须补偿删除，否则留下
                # sourceKind=zip 的半成品，违反 §17.6（CHK-240 / BUG-572）。
                try:
                    manifest_path = self.ws.app_manifest_path(result.instance_id)
                    manifest = InstanceManifest.load(manifest_path)
                    manifest.sourceKind = "git"
                    manifest.sourceDirPath = None
                    manifest.sourceGitUrl = target.url
                    manifest.sourceGitRef = clone.ref
                    manifest.sourceGitRefKind = clone.ref_kind
                    manifest.sourceGitCommit = clone.commit
                    manifest.sourceGitSubdir = subdir
                    manifest.touch()
                    manifest.save(manifest_path)
                    # 内存结果与磁盘身份保持一致（folder 路径的历史行为是留旧的
                    # in-memory manifest；git 路径消费方更多，不留陈旧对象）
                    result.manifest = manifest
                    identity = f"{target.url}（{clone.ref_kind} {clone.ref} @ {clone.commit[:12]}）"
                except Exception as exc:
                    log.error("写回 git 身份失败，回滚实例 %s：%s", result.instance_id, exc)
                    self._cleanup_failed(result.instance_id)
                    raise ZipImportError(f"GitHub 源身份写回失败，已清理半成品：{exc}") from exc
                except BaseException:
                    log.error("写回 git 身份被中断，回滚实例 %s", result.instance_id)
                    self._cleanup_failed(result.instance_id)
                    raise
        finally:
            with contextlib.suppress(OSError):
                tmp_zip.unlink(missing_ok=True)

        self.registry.add_event(result.instance_id, "import", f"GitHub 源导入：{identity}")
        log.info("GitHub 源导入成功：%s（%s）", result.instance_id, identity)
        return result

    def update_from_git(
        self,
        instance_id: str,
        *,
        url: str | None = None,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,  # noqa: ARG002 - 交互确认由 CLI 层处理
        dry_run: bool = False,
        force_kind_change: bool = False,
        clone_url: str | None = None,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        ref: str | None = None,
        subdir: str | None = None,
        allow_source_change: bool = False,
        confirm_continue_public: bool = False,
    ) -> UpdateResult:
        """从 GitHub 远端更新 git 源实例（IMP-065 §17.2.3 / 065.15–18）。

        流程：
        1. 实例存在且 ``sourceKind=="git"``；传入 ``url`` 时规范化后必须与
           ``sourceGitUrl`` 一致，否则 ``source_mismatch``（065.l）。
           例外（issue #28）：非 git 源（zip/folder）实例显式传 ``url`` 时，
           原地切换为 git 源——「换源不换实例」，无既有 git 身份可校验，
           直接按传入 url 克隆并登记新身份（保留 id/hostPort/别名/data/）。
        2. ``git ls-remote`` 对**已存储** ref+kind 探测远端 OID（不落盘，
           缺省分支不得每次再猜 HEAD）。
        3. OID 未变 → ``skipped=True``「无需更新」，零 clone / 零 rebuild。
        4. 有新提交 → 重新浅克隆 → pack（同一打包子目录）→ 既有
           ``_update_zip_locked`` 原地升级（保留 id/端口/data/别名）→ 写回
           新 ref/OID。克隆失败不影响现 ``current/``。

        ``clone_url`` 仅供零外网测试注入（同 :meth:`import_from_git`）。

        ``expected_revision``（S2-09 / BUG-751）：可选乐观并发 revision。锁外
        预检（含 OID 未变的 skipped 路径），实际换入在 ``_update_zip_locked``
        锁内复核并以该值为收尾 CAS 基准；不符抛
        ``ZipImportError(code="revision_conflict")``。

        Raises:
            ZipImportError: 实例不存在 / 非 git 源 / 子目录缺失 / 升级失败 /
                revision 冲突。
            GitSourceError: ``source_mismatch`` 及 URL / git / 网络类 errorKind。
        """
        # S2-09 / BUG-751：锁外预检（与 update_zip 的 CHK-353 预检同语义）
        if expected_revision is not None:
            pre_revision = self.registry.get_revision(instance_id)
            if pre_revision is not None and int(pre_revision) != int(expected_revision):
                raise ZipImportError(
                    f"实例 {instance_id} revision 与期望不符"
                    f"（期望 {expected_revision}，当前 {pre_revision}），"
                    "更新被拒绝；请重新读取实例状态后再更新",
                    code="revision_conflict",
                    instance_id=instance_id,
                    expected=int(expected_revision),
                    actual=pre_revision,
                )
        with import_activity_lock(self.ws):
            return self._update_from_git_locked(
                instance_id,
                url=url,
                restart=restart,
                keep_data=keep_data,
                yes=yes,
                dry_run=dry_run,
                force_kind_change=force_kind_change,
                clone_url=clone_url,
                expected_revision=expected_revision,
                ignore_alias_guard=ignore_alias_guard,
                ref=ref,
                subdir=subdir,
                allow_source_change=allow_source_change,
                confirm_continue_public=confirm_continue_public,
            )

    def _update_from_git_locked(
        self,
        instance_id: str,
        *,
        url: str | None = None,
        restart: bool = True,
        keep_data: bool = True,
        yes: bool = False,
        dry_run: bool = False,
        force_kind_change: bool = False,
        clone_url: str | None = None,
        expected_revision: int | None = None,
        ignore_alias_guard: bool = False,
        ref: str | None = None,
        subdir: str | None = None,
        allow_source_change: bool = False,
        confirm_continue_public: bool = False,
    ) -> UpdateResult:
        from local_webpage_access import git_source
        from local_webpage_access.folder_source import pack_source_dir

        if not self.registry.instance_exists(instance_id):
            raise ZipImportError(
                f"实例 {instance_id} 不存在，无法更新",
                instance_id=instance_id,
            )
        manifest_path = self.ws.app_manifest_path(instance_id)
        if not manifest_path.is_file():
            raise ZipImportError(
                f"实例 {instance_id} 缺少 local-web.json，无法更新",
                instance_id=instance_id,
            )
        old_manifest = InstanceManifest.load(manifest_path)

        source_kind = getattr(old_manifest, "sourceKind", "zip")
        stored_url = getattr(old_manifest, "sourceGitUrl", None)
        stored_ref = getattr(old_manifest, "sourceGitRef", None)
        stored_kind = getattr(old_manifest, "sourceGitRefKind", None)
        stored_commit = getattr(old_manifest, "sourceGitCommit", None)
        stored_subdir = getattr(old_manifest, "sourceGitSubdir", None)
        switching_to_git = False
        if source_kind != "git" or not (
            stored_url and stored_ref and stored_kind and stored_commit
        ):
            if url is None:
                raise ZipImportError(
                    f"实例 {instance_id} 不是 git 源实例（sourceKind={source_kind!r}）"
                    f"或 git 身份字段缺失，无法用 update-from-git 更新；"
                    f"zip 源请用 lwa import --update，文件夹源请用 --from-dir --update；"
                    f"如需改为 git 源，用 lwa import --from-git <url> --update 原地切换。",
                    instance_id=instance_id,
                )
            # issue #28：zip/folder 实例带新仓库原地切换为 git 源（换源不换实例）。
            # 无既有 git 身份：source_mismatch 校验与 OID 探测短路均不适用，
            # 直接按传入 url 克隆并登记新身份（ref 缺省 = 远端默认分支）。
            switching_to_git = True
            stored_url = stored_ref = stored_kind = stored_commit = stored_subdir = None
            log.info(
                "实例 %s 源类型切换：%s -> git（仓库 %s）",
                instance_id,
                source_kind,
                url,
            )

        if switching_to_git:
            stored_ref = ref
            stored_subdir = subdir
            if ref and git_source.looks_like_commit_ref(ref):
                stored_kind = "commit"
            elif ref:
                stored_kind = None
        elif ref is not None or subdir is not None:
            changing_ref = ref is not None and ref != stored_ref
            changing_subdir = subdir is not None and subdir != stored_subdir
            if (changing_ref or changing_subdir) and not allow_source_change:
                raise ZipImportError(
                    f"实例 {instance_id} 已关联 git {stored_ref or ''}；"
                    "更换版本或子目录请加 --allow-source-change，避免静默改写已记录的 ref",
                    instance_id=instance_id,
                    code="ref_change_requires_allow",
                )
            if ref is not None:
                stored_ref = ref
                stored_kind = "commit" if git_source.looks_like_commit_ref(ref) else stored_kind
            if subdir is not None:
                stored_subdir = subdir

        target = git_source.parse_github_url(url) if url is not None else None
        guard: dict[str, Any] = {"public": False}
        if switching_to_git:
            assert target is not None  # 切源路径 url 必传（上方已校验）
            from local_webpage_access.visibility_store import source_identity_for

            guard = _visibility_update_guard(
                self.registry,
                instance_id,
                source_identity_for("git", repo=target.url, subdir=stored_subdir),
                source_change_confirmed=allow_source_change,
                continue_public_confirmed=confirm_continue_public,
                workspace=self.ws,
                config=self.config,
            )
        else:
            # 非切源路径：上方校验已保证 git 身份字段齐全（否则已 raise 或转入切源）
            assert stored_url and stored_ref and stored_kind and stored_commit
            if target is not None and target.url != stored_url:
                raise GitSourceError(
                    f"传入的仓库 {target.url} 与实例 {instance_id} 关联的 {stored_url} 不一致；"
                    f"如需更换来源，请先删除实例再重新导入",
                    kind="source_mismatch",
                    instance_id=instance_id,
                )
            if target is None:
                target = git_source.parse_github_url(stored_url)
            from local_webpage_access.visibility_store import source_identity_for

            guard = _visibility_update_guard(
                self.registry,
                instance_id,
                source_identity_for("git", repo=target.url, subdir=stored_subdir),
                source_change_confirmed=allow_source_change,
                continue_public_confirmed=confirm_continue_public,
                workspace=self.ws,
                config=self.config,
            )

            # 显式重复传入同一 ref/subdir 不是换源；仍应探测远端 OID 并走同提交短路。
            retargeted = bool(
                (ref is not None and ref != getattr(old_manifest, "sourceGitRef", None))
                or (subdir is not None and subdir != getattr(old_manifest, "sourceGitSubdir", None))
            )
            if stored_kind == "commit" and not retargeted:
                remote_oid = stored_commit
            elif not retargeted:
                remote_oid = git_source.probe_remote_commit(
                    clone_url or stored_url,
                    ref=stored_ref,
                    ref_kind=stored_kind,
                )
            else:
                remote_oid = None

            from local_webpage_access.lifecycle import instance_lock

            with instance_lock(self.ws, instance_id):
                old_manifest = InstanceManifest.load(manifest_path)
                current_commit = getattr(old_manifest, "sourceGitCommit", None)
                # OID 相同且当前源码已部署才跳过；构建中的另一路更新会先释放实例锁。
                if (
                    remote_oid is not None
                    and remote_oid == current_commit
                    and not old_manifest.hostBuildPending
                    and not _container_rebuild_pending(self.ws, old_manifest)
                ):
                    log.info(
                        "实例 %s 的 git 源无变更（%s %s @ %s），跳过更新",
                        instance_id,
                        stored_kind,
                        stored_ref,
                        current_commit[:12],
                    )
                    if not dry_run:
                        self.registry.add_event(
                            instance_id,
                            "update",
                            f"git 源无变更（{stored_kind} {stored_ref} @ {current_commit[:12]}），跳过更新",
                        )
                    return UpdateResult(
                        instance_id=instance_id,
                        manifest=old_manifest,
                        detection=None,
                        app_dir=self.ws.app_dir(instance_id),
                        zip_hash=current_commit,
                        prev_hash=current_commit,
                        skipped=True,
                        dry_run=dry_run,
                        was_running=old_manifest.desiredState == DesiredState.RUNNING,
                        needs_restart=False,
                    )

            log.info(
                "实例 %s 的 git 源有新提交（%s %s：%s -> %s）",
                instance_id,
                stored_kind,
                stored_ref,
                stored_commit[:12],
                (remote_oid or "retarget")[:12],
            )

        fd, tmp_zip_path = tempfile.mkstemp(suffix=".zip", prefix="lwa-git-update-")
        os.close(fd)
        tmp_zip = Path(tmp_zip_path)
        clone_timeout = git_source.resolve_clone_timeout(
            getattr(getattr(self, "config", None), "gitCloneTimeout", None)
        )
        try:
            with git_source.stage_git_clone(
                target, ref=stored_ref, clone_url=clone_url, timeout=clone_timeout
            ) as clone:
                pack_root = clone.directory
                if stored_subdir:
                    # BUG-557：存量 manifest 可能被手改，join 前过安全解析
                    pack_root = _resolve_git_pack_root(clone.directory, stored_subdir)
                    if not pack_root.is_dir():
                        raise ZipImportError(
                            f"仓库 {target.url} 中已不存在子目录 {stored_subdir!r}，"
                            f"无法按原打包范围更新",
                            instance_id=instance_id,
                        )
                pack_source_dir(pack_root, dest_zip=tmp_zip)
                result = self._update_zip_locked(
                    tmp_zip,
                    instance_id,
                    restart=restart,
                    keep_data=keep_data,
                    yes=yes,
                    dry_run=dry_run,
                    force_kind_change=force_kind_change,
                    expected_revision=expected_revision,
                    ignore_alias_guard=ignore_alias_guard,
                )
                new_ref, new_kind, new_commit = clone.ref, clone.ref_kind, clone.commit
        finally:
            with contextlib.suppress(OSError):
                tmp_zip.unlink(missing_ok=True)

        # 写回 git 身份。按本函数 dry_run 形参判定（不得用 result.dry_run：
        # 历史缺口是 hash 相同跳过分支曾恒为 False）。非 dry-run 一律执行
        # （含 packed zip hash 未变的 skipped：远端 commit 已前进，刷新 OID
        # 让下次探测短路）；_update_zip_locked 重建 manifest 时
        # apply_detection_to_manifest 已透传旧身份，但 commit 仍是旧值，
        # 必须在此刷新（065.17）。
        if not dry_run:
            updated = InstanceManifest.load(manifest_path)
            updated.sourceKind = "git"
            updated.sourceDirPath = None
            updated.sourceGitUrl = target.url
            updated.sourceGitRef = new_ref
            updated.sourceGitRefKind = new_kind
            updated.sourceGitCommit = new_commit
            updated.sourceGitSubdir = stored_subdir
            if switching_to_git:
                # issue #28 切源：清除 folder 源残留指纹（folder→git）
                updated.sourceSyncHash = None
            updated.touch()
            updated.save(manifest_path)
            from local_webpage_access.visibility_service import record_update_source_identity

            record_update_source_identity(
                self.registry,
                instance_id,
                source_identity_for("git", repo=target.url, subdir=stored_subdir),
            )
            # 内存结果与磁盘身份保持一致（与 import_from_git 同约定：git 路径
            # 消费方多，不留陈旧 commit/ref 的 in-memory manifest）。_update_zip_locked
            # 返回的 manifest 在 apply_detection_to_manifest 透传的仍是旧 commit。
            result.manifest = updated
            # dry-run 不落盘，不得记「已更新」事件；zip 内容未变的 skipped 已由
            # _update_zip_locked 记「zip 未变化…跳过更新」，不再叠加双事件。
            if switching_to_git:
                self.registry.add_event(
                    instance_id,
                    "update",
                    f"源类型切换：{source_kind} → git（{target.url}，"
                    f"{new_kind} {new_ref} @ {new_commit[:12]}）",
                )
            elif not result.skipped:
                self.registry.add_event(
                    instance_id,
                    "update",
                    f"git 源更新：{stored_url}（{new_kind} {new_ref} @ {new_commit[:12]}）",
                )
        result.visibility_public = bool(guard.get("public"))
        return result

    @staticmethod
    def _kind_changed(old: InstanceManifest, detection: DetectionResult) -> bool:
        """新扫描结果与旧 manifest 的 kind/runtime 是否不一致。

        pending（未识别）视为可更新（沿用 static 草稿），不算形态变化；
        但旧实例为容器（docker-compose）时例外——pending 会把运行中容器改写成
        static 草稿、删 containers 登记却不停容器，造成孤儿（BUG-180）。此时判为
        形态变化，交由 force_kind_change 的拒绝/停机流程处理，避免静默孤儿化。
        """
        old_rt = old.runtime.value if hasattr(old.runtime, "value") else old.runtime
        if detection.pending or detection.kind is None:
            # 容器实例被 pending zip 改写为 static 草稿 = 跨形态（BUG-180）
            return old_rt == "docker-compose"
        old_kind = old.kind.value if hasattr(old.kind, "value") else old.kind
        if detection.runtime is None:
            return detection.kind != old_kind
        new_rt = (
            detection.runtime.value if hasattr(detection.runtime, "value") else detection.runtime
        )
        return detection.kind != old_kind or new_rt != old_rt

    @staticmethod
    def _shape_disagreement(old: InstanceManifest, detection: DetectionResult) -> bool:
        """重扫与既有形态不一致、且既有形态已被确认/部署（BUG-876）。

        与 :meth:`_kind_changed` 的口径差异：后者兼容旧语义（pending 检测只在
        旧实例为容器时算形态变化）；本判定以 :func:`detection_shape_differs`
        为准——任何不确定（pending）或不一致的重扫，对已确认实例都只作检测
        参考，不构成形态变化。
        """
        return old.status != Status.PENDING and detection_shape_differs(old, detection)

    @staticmethod
    def _keep_confirmed_shape(
        old: InstanceManifest, detection: DetectionResult, *, force_kind_change: bool
    ) -> bool:
        """BUG-876：已确认/部署过的实例是否保留既有形态（不采纳重扫形态）。

        仅当用户显式 ``--force-kind-change`` 且重扫给出**确定**形态
        （非 pending）时才采纳新形态（真正的跨形态迁移）；force 撞上 pending
        检测时无形态可采纳，仍保留既有形态，避免整体覆盖清空 container/
        network（hostPort 登记）。
        """
        if not force_kind_change:
            return True
        return bool(detection.pending or detection.kind is None)

    def _preserve_hostport(self, manifest: InstanceManifest, instance_id: str) -> None:
        """把 registry 中已登记的 hostPort 回填到 manifest（IMP-009）。

        ``apply_detection_to_manifest`` 重建出的 manifest 其 static/container
        的 hostPort 为空（hosting 尚未跑），若直接 upsert_from_manifest 会用空值
        清零 registry 的端口登记，破坏重启时的端口复用。这里从旧 registry 行读
        回 hostPort 写入 manifest，使 upsert 保持登记不变。``force_kind_change``
        跨形态迁移时，旧端口可能在另一张子表中，因此先查新形态对应表，再回退
        到旧形态表。
        """
        if manifest.static is not None:
            rows = (
                self.registry.get_static_site(instance_id),
                self.registry.get_container(instance_id),
            )
            for row in rows:
                if row and row.get("host_port"):
                    manifest.static.hostPort = int(row["host_port"])
                    return
        elif manifest.container is not None:
            rows = (
                self.registry.get_container(instance_id),
                self.registry.get_static_site(instance_id),
            )
            for row in rows:
                if row and row.get("host_port"):
                    manifest.container.hostPort = int(row["host_port"])
                    return

    def _rollback_swapped_current(
        self,
        *,
        instance_id: str,
        current_dir: Path,
        old_current: Path,
        manifest_path: Path,
        manifest_snapshot: bytes,
        old_manifest: InstanceManifest,
        old_host_port: int | None,
        old_port_rows: tuple[dict[str, object] | None, dict[str, object] | None],
        orig_zip: Path,
        orig_zip_bak: Path,
        old_resources: dict[str, object] | None,
    ) -> bool:
        """恢复旧源码与关键元数据；任一恢复失败时返回 False 并保留旧副本。"""
        succeeded = True
        try:
            shutil.rmtree(current_dir, ignore_errors=True)
            if old_current.exists():
                os.replace(str(old_current), str(current_dir))
        except OSError as rollback_exc:
            succeeded = False
            log.error("回滚实例 %s 的 current/ 失败：%s", instance_id, rollback_exc)

        try:
            manifest_path.write_bytes(manifest_snapshot)
        except OSError as rollback_exc:
            succeeded = False
            log.error("回滚实例 %s 的 manifest 失败：%s", instance_id, rollback_exc)

        try:
            if orig_zip_bak.is_file():
                shutil.copy2(orig_zip_bak, orig_zip)
        except OSError as rollback_exc:
            succeeded = False
            log.error("回滚实例 %s 的 original.zip 失败：%s", instance_id, rollback_exc)

        try:
            if old_host_port is not None:
                if old_manifest.static is not None:
                    old_manifest.static.hostPort = old_host_port
                elif old_manifest.container is not None:
                    old_manifest.container.hostPort = old_host_port
            self.registry.upsert_from_manifest(
                old_manifest,
                app_path=str(current_dir),
                source_zip_path=str(orig_zip),
            )
            # BUG-323：upsert 后显式回写停止前的端口子表快照，避免 host_port 被清空。
            old_static, old_container = old_port_rows
            if old_static and old_static.get("host_port") is not None:
                self.registry.upsert_static_site(
                    instance_id,
                    {
                        "root": old_static.get("root_path", "public"),
                        "gateway": old_static.get("gateway", "caddy"),
                        "routeMode": old_static.get("route_mode", "port"),
                        "hostPort": _coerce_host_port(old_static["host_port"]),
                        "routeHost": old_static.get("route_host"),
                        "gatewayConfigPath": old_static.get("gateway_config_path"),
                        "enabled": bool(old_static.get("enabled", 1)),
                    },
                )
            if old_container and old_container.get("host_port") is not None:
                self.registry.upsert_container(
                    instance_id,
                    {
                        "projectName": old_container.get("compose_project") or f"lwa-{instance_id}",
                        "serviceName": old_container.get("service_name", "app"),
                        "image": old_container.get("image"),
                        "imageId": old_container.get("image_id"),
                        "containerId": old_container.get("container_id"),
                        "internalPort": old_container.get("internal_port"),
                        "hostPort": _coerce_host_port(old_container["host_port"]),
                        "routeMode": old_container.get("route_mode", "port"),
                        "routeHost": old_container.get("route_host"),
                        "composePath": old_container.get("compose_path"),
                        "dockerfilePath": old_container.get("dockerfile_path"),
                        "resourceLimits": {
                            "memory": old_container.get("memory_limit"),
                            "cpus": old_container.get("cpu_limit"),
                        },
                    },
                )
            if old_resources is not None:
                self.registry.upsert_resources(
                    instance_id,
                    source_size_bytes=old_resources.get("source_size_bytes"),  # type: ignore[arg-type]
                    public_size_bytes=old_resources.get("public_size_bytes"),  # type: ignore[arg-type]
                    data_size_bytes=old_resources.get("data_size_bytes"),  # type: ignore[arg-type]
                    image_size_bytes=old_resources.get("image_size_bytes"),  # type: ignore[arg-type]
                    last_memory_bytes=old_resources.get("last_memory_bytes"),  # type: ignore[arg-type]
                    last_cpu_percent=old_resources.get("last_cpu_percent"),  # type: ignore[arg-type]
                )
        except Exception as rollback_exc:  # noqa: BLE001 — 回滚失败应记录原始错误继续抛出
            succeeded = False
            log.error("回滚实例 %s 的 registry 失败：%s", instance_id, rollback_exc)
        return succeeded

    # ---- id 冲突处理 --------------------------------------------------------

    def _claim_unique_id(self, base_slug: str, *, on_conflict: str = "rename") -> str:
        """原子占用实例目录，避免并发导入同一 slug（BUG-127 / BUG-313）。"""
        candidate = base_slug
        n = 2

        def _conflict_error(*, concurrent: bool = False) -> ZipImportError:
            prefix = f"实例 {base_slug} 已被并发创建" if concurrent else f"实例 {base_slug} 已存在"
            return ZipImportError(
                f"{prefix}。请换一个含英文/数字的名称，或先删除该实例后再导入；"
                f"若要覆盖更新已有实例，可用「从源更新」或 "
                f"`lwa import --update {base_slug}`。",
                instance_id=base_slug,
            )

        while True:
            if self.registry.instance_exists(candidate):
                if on_conflict == "error":
                    raise _conflict_error()
                candidate = f"{base_slug}-{n}"
                n += 1
                continue
            try:
                self.ws.app_dir(candidate).mkdir(parents=True, exist_ok=False)
            except FileExistsError:
                if on_conflict == "error":
                    raise _conflict_error(concurrent=True) from None
                candidate = f"{base_slug}-{n}"
                n += 1
                continue
            try:
                self.ws.ensure_app_dirs(candidate)
            except Exception:
                # ensure_app_dirs 失败时清理已占用的实例根目录，避免孤儿目录
                with contextlib.suppress(OSError):
                    shutil.rmtree(self.ws.app_dir(candidate), ignore_errors=True)
                raise
            return candidate

    def _resolve_unique_id(self, base_slug: str) -> str:
        """兼容旧调用：仅解析可用 ID，不占用目录。"""
        candidate = base_slug
        n = 2
        while self._id_taken(candidate):
            candidate = f"{base_slug}-{n}"
            n += 1
        return candidate

    def _id_taken(self, instance_id: str) -> bool:
        if self.registry.instance_exists(instance_id):
            return True
        return self.ws.app_dir(instance_id).exists()

    def _assert_alias_backend_supported(self, path_alias: str) -> None:
        """CHK-178/P2：路径别名需要 Caddy 统一入口。

        builtin 多端口模式无 :staticGatewayPort 别名入口，导入期就应拒绝，
        避免写出 routeMode=name/routeHost 但实际访问不到的入口。与运行时
        ``set_instance_path_alias``（path_alias.py）的 builtin 拦截保持一致。
        """
        from local_webpage_access.static_gateway import StaticGateway

        backend = StaticGateway(self.ws, self.config).detect_backend()
        if backend != "caddy":
            raise RecognitionError(
                f"路径别名 {path_alias!r} 需要 Caddy 网关统一入口，"
                f"当前静态后端为 {backend}（无 :{self.config.staticGatewayPort} "
                f"别名入口）。请先 `lwa gateway on` 启用 Caddy"
                f"（或安装 caddy 可执行文件），或去掉 --path-alias 改用端口直达。",
            )

    def _guard_import_path_alias(
        self,
        current_dir: Path,
        *,
        alias: str,
        instance_id: str,
        manifest: InstanceManifest,
    ) -> str | None:
        """导入期别名硬守卫，并对构建型前端源码入口复用 BUG-862 豁免。

        用户显式 ``--path-alias`` 且入口是尚未构建的 Vite 源码时，开启
        ``buildBaseFromAlias``，使首次镜像构建注入 ``VITE_BASE=/{alias}/``。
        预构建产物里的绝对 ``/assets/`` 仍拒绝。
        不得仅凭 ``entry.build`` 自动设跟随别名并豁免——普通 Vite 配置
        不会读取 ``VITE_BASE``，注入变量不能证明产物路径正确。
        豁免时返回依据字符串，事件须在 registry 落盘后再记。
        """
        if _is_vite_source_entry(current_dir, alias=alias):
            manifest.buildBaseFromAlias = True
            index = find_homepage_index(current_dir)
            if index is None:
                exempt = "vite-source-entry"
            else:
                try:
                    rel = index.relative_to(current_dir).as_posix()
                except ValueError:
                    rel = index.name
                exempt = f"source-index={rel}"
        else:
            exempt = None
        if exempt is not None:
            log.warning(
                "实例 %s 导入期别名守卫豁免：%s 指向别名 /%s/"
                "（构建型前端，源码 index.html 扫描不适用）",
                instance_id,
                exempt,
                alias,
            )
            return exempt
        self._assert_alias_no_absolute_spa_assets(current_dir, alias=alias, instance_id=instance_id)
        return None

    def _assert_alias_no_absolute_spa_assets(
        self, current_dir: Path, *, alias: str, instance_id: str
    ) -> None:
        """BUG-469：导入期别名落盘前执行 IMP-023 / IMP-055 硬守卫。

        与运行时 :func:`set_instance_path_alias` 走同一道守卫，避免用户在
        import 阶段带 ``--path-alias`` 绕过门禁、首次启动后生成不可用别名路由。
        此时实例尚未运行，直接从解压后的 ``current/`` 读入口 HTML 做绝对路径
        资源检测；读不到入口 HTML（如纯后端无前端）时不拦截——无法证明会白屏。
        """
        from local_webpage_access.path_alias import (
            reject_alias_if_absolute_spa_assets,
        )

        index = find_homepage_index(current_dir)
        html: str | None = None
        if index is not None:
            with contextlib.suppress(OSError):
                html = index.read_text(encoding="utf-8", errors="replace")
        # html 为 None 时守卫函数内部不拦截（与 set_instance_path_alias 一致）
        reject_alias_if_absolute_spa_assets(html=html, alias=alias, instance_id=instance_id)

    # ---- manifest 构建 ------------------------------------------------------

    def _build_manifest(
        self,
        instance_id: str,
        display_name: str,
        zip_hash: str,
        detection: DetectionResult,
        *,
        path_alias: str | None = None,
        name_source: str | None = None,
    ) -> InstanceManifest:
        return build_manifest_from_detection(
            instance_id=instance_id,
            display_name=display_name,
            detection=detection,
            workspace=self.ws,
            zip_hash=zip_hash,
            path_alias=path_alias,
            name_source=name_source,
        )

    # ---- 失败清理 -----------------------------------------------------------

    def _cleanup_failed(self, instance_id: str) -> None:
        app_dir = self.ws.app_dir(instance_id)
        if app_dir.exists():
            shutil.rmtree(app_dir, ignore_errors=True)
        try:
            if self.registry.instance_exists(instance_id):
                self.registry.delete_instance(instance_id)
        except Exception:  # noqa: BLE001 — 清理时不应再抛
            log.warning("清理 registry 记录 %s 失败", instance_id)


# ---- 辅助 -------------------------------------------------------------------


class _ModuleScriptCollector(HTMLParser):
    """仅收集真正的模块脚本标签，忽略注释、正文和内联 JS 中的路径。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if tag == "script" and (attr.get("type") or "").strip().lower() == "module":
            if src := attr.get("src"):
                self.sources.append(src)


def _is_vite_source_entry(current_dir: Path, *, alias: str | None = None) -> bool:
    """源码豁免只覆盖存在的模块入口；其他绝对加载资源继续硬拦截。"""
    from local_webpage_access.access import scan_absolute_spa_resources

    index = find_homepage_index(current_dir)
    if index is None:
        return False
    try:
        html = index.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    collector = _ModuleScriptCollector()
    collector.feed(html)
    collector.close()
    source_urls: set[str] = set()
    for src in collector.sources:
        try:
            parsed = urlsplit(src)
        except ValueError:
            continue
        if (
            parsed.scheme
            or parsed.netloc
            or not re.fullmatch(r"/src/main\.[cm]?[jt]sx?", parsed.path)
        ):
            continue
        if (index.parent / parsed.path.lstrip("/")).is_file():
            source_urls.add(src)
    if not source_urls:
        return False
    scan = scan_absolute_spa_resources(html, alias=alias)
    if any(path not in source_urls for path in scan.load_paths):
        return False
    parent = index.parent
    if (parent / "package.json").is_file():
        return True
    return any(
        (parent / name).is_file()
        for name in ("vite.config.ts", "vite.config.js", "vite.config.mts", "vite.config.mjs")
    )


def _alias_guard_build_env_exemption(
    manifest: InstanceManifest, alias: str, *, source_dir: Path | None = None
) -> str | None:
    """BUG-862：构建型前端已注入指向别名的 base 构建变量时，豁免更新路径别名守卫。

    更新路径守卫扫描的是**源码** index.html——构建型项目源码恒引用
    ``/src/main.*`` 绝对路径，对已按 ``--base=/{alias}/`` 注入构建变量完成改造
    的实例必然误拦（每次更新都被拒）。豁免条件：``entry.build`` 非空（构建型
    前端）且**实际生效的构建环境**存在值恰好为 ``/{alias}`` 或 ``/{alias}/``
    的变量（BASE_URL / VITE_BASE / PUBLIC_URL 等键名不限，以值为准）。
    生效环境以 :func:`instance_settings.effective_build_env` 为准——正式配置
    通道 ``lwa configure --build-env`` 写入顶层 ``manifest.buildEnv``，
    ``buildBaseFromAlias=True`` 时按当前别名自动派生 ``VITE_BASE=/{alias}/``；
    不读 ``entry.buildEnv``（扩展字段，构建流程不消费）。
    BUG-1013：Python 后端的 entry.build 为空，但可通过 hostBuild/preSync
    构建前端。此路径还须验证待换入的源码是 Vite 源入口，不能仅凭配置了
    宿主命令就放行含绝对 /assets/ 的预构建产物；重建后仍做别名活验证。
    返回命中依据（``KEY=value``），不豁免返回 None。
    """
    entry = getattr(manifest, "entry", None)
    evidence = ""
    if entry is None or not getattr(entry, "build", None):
        from local_webpage_access.host_build import configured_host_build

        if (
            manifest.runtime != Runtime.DOCKER_COMPOSE
            or not configured_host_build(manifest)
            or source_dir is None
            or not _is_vite_source_entry(source_dir, alias=alias)
        ):
            return None
        evidence = "hostBuild/preSync + Vite 源入口，"
    from local_webpage_access.instance_settings import effective_build_env

    for key, value in effective_build_env(manifest).items():
        if value.strip() in {f"/{alias}", f"/{alias}/"}:
            return f"{evidence}{key}={value}"
    return None


# issue #15：旧式 start 命令里烤死的 DATABASE_URL（export 形式，值可带引号）。
_START_EXPORT_DB_URL_RE = re.compile(
    r"export\s+DATABASE_URL\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s&;\"']+))"
)


def _migrate_start_db_url_to_env(old_manifest: InstanceManifest, ws: Workspace) -> None:
    """issue #15：把旧式 ``entry.start`` 的 ``export DATABASE_URL=…`` 迁入 docker/.env。

    旧管线把环境变量烤在容器 CMD 的 export 里（早期文档推荐的"改 start 加
    alembic"写法）。更新管线重建 manifest 后新 start 不再 export；若旧 ``.env``
    也从未记录该键，随后 :func:`compose.generate_env` 会注入默认空库——升级后
    表现为数据全丢。在 manifest 替换时刻把值落进旧 .env，BUG-491 的保留逻辑
    即接管（与 issue #11 业务键迁移同思路）。

    仅在 .env 缺少 DATABASE_URL 时写入（已有值以 .env 为准），幂等；失败仅
    告警不阻断（generate_env 侧的 data/ 扫描仍兜底）。
    """
    if getattr(old_manifest, "runtime", None) is None:
        return
    if old_manifest.runtime.value != "docker-compose":
        return  # docker/.env 只对容器实例存在
    entry = getattr(old_manifest, "entry", None)
    start = getattr(entry, "start", None) if entry is not None else None
    if not start or "DATABASE_URL" not in start:
        return
    match = _START_EXPORT_DB_URL_RE.search(start)
    if match is None:
        return
    value = next(g for g in match.groups() if g)
    env_path = ws.app_env_path(old_manifest.id)
    try:
        existing_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    except OSError as exc:
        # 读不出时无从判断是否已有键，跳过迁移；generate_env 侧 BUG-585 会对
        # 同一读取失败 fail-closed，data/ 扫描兜底也仍在。
        log.warning(
            "实例 %s：读取旧 docker/.env 失败，跳过 entry.start 的 DATABASE_URL 迁移：%s",
            old_manifest.id,
            exc,
        )
        return
    if re.search(r"(?m)^\s*(?:export\s+)?DATABASE_URL\s*=", existing_text):
        return  # .env 已有值（更近的事实来源），不覆盖
    from local_webpage_access.compose import _atomic_write_env

    sep = "" if not existing_text or existing_text.endswith("\n") else "\n"
    new_text = (
        f"{existing_text}{sep}"
        "# issue #15：自旧 entry.start 的 export 迁移（可手改）\n"
        f"DATABASE_URL={value}\n"
    )
    try:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_env(env_path, new_text)
    except OSError as exc:
        log.warning(
            "实例 %s：迁入旧 start 的 DATABASE_URL 失败（忽略，data/ 扫描兜底）：%s",
            old_manifest.id,
            exc,
        )
        return
    log.info(
        "实例 %s：已把旧 entry.start 的 DATABASE_URL 迁入 docker/.env（issue #15）",
        old_manifest.id,
    )


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                continue
    return total


def build_manifest_from_detection(
    *,
    instance_id: str,
    display_name: str,
    detection: DetectionResult,
    workspace: Workspace,
    zip_hash: str | None = None,
    path_alias: str | None = None,
    name_source: str | None = None,
) -> InstanceManifest:
    """根据扫描结果构造一个完整且 schema 一致的 :class:`InstanceManifest`。

    被 :class:`Importer` 导入流程与 ``lwa scan`` 重扫流程共用，
    确保 static ↔ container 配置始终与 runtime 匹配。

    ``path_alias`` 非 ``None`` 时（IMP-006 / IMP-014）写入对应配置的
    ``routeMode="name"`` + ``routeHost=<alias>``：静态进 ``static``，
    docker-compose 进 ``container``；其它 runtime 忽略该参数。
    """
    # Gate-C C.01/C.06：先生成部署计划与能力契约。
    # BUG-501/BUG-505：计划生成失败或为空时，容器后端按失败封闭处理——
    # 标记 pending，避免 capabilityContract 缺失时回退 servesUi-only 假绿。
    plans: list = []
    plan_error: Exception | None = None
    if detection.evidence is not None:
        try:
            from local_webpage_access.candidate_generator import generate_plans

            plans = generate_plans(detection.evidence)
        except Exception as exc:  # noqa: BLE001
            plan_error = exc
            log.exception("实例 %s 部署计划生成失败", instance_id)

    if (
        not detection.pending
        and detection.kind is not None
        and detection.runtime == Runtime.DOCKER_COMPOSE
        and detection.evidence is not None
        and (plan_error is not None or not plans)
    ):
        detection.pending = True
        detection.confidence = "low"
        if plan_error is not None:
            detection.notes.append(f"部署计划生成失败，标记 pending：{plan_error}")
        else:
            detection.notes.append("部署计划为空（候选层与识别结果不一致），标记 pending")

    if detection.pending or detection.kind is None:
        # 未识别：以 static 草稿落盘，标记 pending
        kind = Kind.STATIC
        runtime = Runtime.SHARED_STATIC
        serving_mode = ServingMode.SHARED_STATIC
        resource_profile = ResourceProfile.TINY
        last_error = "; ".join(detection.notes) if detection.notes else "未识别项目类型"
        initial_status = Status.PENDING
    else:
        kind = detection.kind
        runtime = detection.runtime  # type: ignore[assignment]
        serving_mode = detection.servingMode  # type: ignore[assignment]
        resource_profile = detection.resourceProfile
        last_error = None
        # 识别成功：stopped（可启动）。勿再用 pending——管理页会把 pending
        # 当成「待识别」并禁用启动按钮，造成文件夹导入死胡同。
        initial_status = Status.STOPPED

    kwargs: dict = dict(
        id=instance_id,
        name=display_name,
        nameSource=name_source,
        version="1",
        kind=kind,
        runtime=runtime,
        servingMode=serving_mode,
        resourceProfile=resource_profile,
        stack=detection.stack,
        hasDatabase=detection.hasDatabase,
        database=detection.database,
        desiredState=DesiredState.STOPPED,
        status=initial_status,
        entry=detection.entry,
        sourceZipPath=str(workspace.app_original_zip(instance_id)),
        appPath=str(workspace.app_current(instance_id)),
        lastError=last_error,
    )

    if runtime == Runtime.SHARED_STATIC:
        static_kwargs: dict = {}
        if path_alias is not None:
            # IMP-006：路径别名写入 static.routeMode/routeHost。
            static_kwargs["routeMode"] = "name"
            static_kwargs["routeHost"] = path_alias
        kwargs["static"] = StaticConfig(**static_kwargs)
    elif runtime == Runtime.DOCKER_COMPOSE:
        # IMP-018（WBS-20260708 阶段2.4）：resourceProfile → mem/cpus 映射注入
        # container.resourceLimits，compose 的 ${MEMORY_LIMIT}/${CPU_LIMIT} 据此生效，
        # 不再恒为默认 512m（runtime §4.2-P8）。
        from local_webpage_access.resource_profiles import profile_to_limits

        container_kwargs: dict = {
            "projectName": f"lwa-{instance_id}",
            # BUG-509：非法端口已在 scanner 置 pending，不会走进本分支。
            # 此处 None 只可能是未声明端口；容器字段需要 int，沿用 8000 兜底。
            "internalPort": (
                detection.internalPort if detection.internalPort is not None else 8000
            ),
            "composePath": str(workspace.app_compose_path(instance_id)),
            "dockerfilePath": str(workspace.app_dockerfile_path(instance_id)),
            "resourceLimits": profile_to_limits(resource_profile),
            # issue #20：新导入容器实例显式非 root（宿主 data/ UID/GID 对齐）。
            # 旧实例 manifest 缺该字段为 None（legacy root + 告警），经
            # lwa migrate-user 显式迁移，不在重建时静默切换运行身份。
            "runAsNonRoot": True,
        }
        if path_alias is not None:
            # IMP-014：导入期预写容器别名；首次 start 时生成 Caddy 片段。
            container_kwargs["routeMode"] = "name"
            container_kwargs["routeHost"] = path_alias
        kwargs["container"] = ContainerConfig(**container_kwargs)

    if path_alias is not None:
        kwargs["desiredAlias"] = path_alias
    manifest = InstanceManifest(**kwargs)
    # BUG-863 修订：记录本次自动检测 entry 快照，供重扫合并区分人工覆盖。
    manifest.entry.detected = _entry_detection_snapshot(manifest.entry)
    if zip_hash:
        manifest.sourceZipHash = zip_hash  # type: ignore[attr-defined]
    manifest.network.internalPort = detection.internalPort
    # Gate-B：存储子目录与候选列表
    if detection.source_subdir:
        manifest.sourceSubdir = detection.source_subdir
    if detection.candidates and len(detection.candidates) > 1:
        manifest.deploymentCandidates = [c.model_dump() for c in detection.candidates[1:]]
    preflight_notes = [
        n for n in detection.notes if n.startswith("[预检修正]") or n.startswith("[预检警告]")
    ]
    if preflight_notes:
        manifest.preflightSummary = "; ".join(preflight_notes)
    # Gate-C C.01/C.06：附加已生成的部署计划与能力契约。
    if plans:
        manifest.deploymentPlans = [p.model_dump() for p in plans]
        # 选中 top-1 计划
        top_plan = plans[0]
        manifest.selectedPlanId = top_plan.planId
        manifest.capabilityContract = top_plan.capabilityContract.model_dump()
        # BUG-921：启动命令内嵌迁移前置（Alembic / Django manage.py migrate）
        # 时契约必须声明 requiresMigrations——候选证据只认 alembic.ini，
        # Django 自动迁移会被漏标，迁移后探针失败仍可能被判可安全自动降级。
        from local_webpage_access.scanner import start_command_wraps_migration

        entry_start = manifest.entry.start if manifest.entry is not None else None
        if start_command_wraps_migration(entry_start):
            manifest.capabilityContract["requiresMigrations"] = True
    if detection.evidence is not None:
        # A.R01：传递数据库配置消费信号给 manifest，供 compose.generate_env 使用
        if detection.evidence.databaseConfig is not None:
            manifest.databaseConfig = detection.evidence.databaseConfig.model_dump()
    manifest.touch()
    return manifest


def detection_shape_differs(manifest: InstanceManifest, detection: DetectionResult) -> bool:
    """重扫形态与 manifest 既有 kind/runtime 是否不一致（BUG-876）。

    pending / kind=None 一律视为不一致（重扫未给出确定形态，不得覆盖已确认
    形态）；runtime=None 但 kind 相同时不算不一致（该形态无 runtime 细分）。
    """
    if detection.pending or detection.kind is None:
        return True
    if detection.kind != manifest.kind:
        return True
    if detection.runtime is not None and detection.runtime != manifest.runtime:
        return True
    return False


# BUG-863：entry 中可能被用户手工适配的字段（buildEnv/buildHooks/systemDeps
# 等同族配置已有保留透传；entry 此前是唯一的清零缺口）。
_ENTRY_USER_FIELDS = ("install", "build", "start", "buildOutputDir")

# issue #15：旧管线把 DATABASE_URL 烤在 entry.start 的 export 里；更新管线
# 会把该值迁入 docker/.env 并由新检测 start 接管——这类旧式 start 不属于
# 「用户手工适配」，BUG-863 的保留规则须让位于迁移（否则迁移后仍残留双写）。
_LEGACY_DB_URL_START_RE = re.compile(r"export\s+DATABASE_URL\s*=")


def _entry_detection_snapshot(entry: EntryConfig) -> dict[str, str | None]:
    """记录本次自动检测产出的 entry 字段快照（BUG-863 修订）。"""
    return {field: getattr(entry, field, None) for field in _ENTRY_USER_FIELDS}


def _preserve_user_entry_fields(
    old_entry: EntryConfig, new_entry: EntryConfig, *, instance_id: str
) -> None:
    """BUG-863（修订）：仅保留有依据的人工覆盖，旧自动生成值随新检测更新。

    判定依据 ``old_entry.detected``（上次自动检测快照）：
    - 现值非空且 **不同于快照值** → 用户手工改过，保留；
    - 现值与快照值一致（含快照缺失字段的保守情形除外的纯自动生成值）→
      不是人工适配，采纳本次新检测值（如源码入口 server.js 改名 app.js 后，
      旧 ``node server.js`` 必须让位，否则指向已不存在文件导致启动失败）；
    - 存量 manifest 无快照（``detected is None``）→ 保守保留（现行为），
      已适配实例不退化；本次合并写入快照后，后续重扫即可区分。

    首次 import 不经本函数（build_manifest_from_detection 直接用检测值）；
    仅作用于 scan / import --update 等重扫重建路径。被保留字段记 info 日志，
    CLI 可据更新输出的「保留既有 entry.<field>」提示用户核对。
    """
    snapshot = old_entry.detected
    for field in _ENTRY_USER_FIELDS:
        old_value = getattr(old_entry, field, None)
        new_value = getattr(new_entry, field, None)
        if not old_value or old_value == new_value:
            continue
        if field == "start" and _LEGACY_DB_URL_START_RE.search(old_value):
            # issue #15 迁移优先：旧式 export DATABASE_URL 的 start 会被迁入
            # docker/.env，值不丢失，交给新检测 start 接管。
            continue
        if snapshot is not None and old_value == snapshot.get(field):
            # 现值 == 上次自动检测值：纯自动生成，随新检测值更新。
            continue
        setattr(new_entry, field, old_value)
        log.info("实例 %s：保留既有 entry.%s（人工覆盖，与检测值不同）", instance_id, field)


def apply_detection_to_manifest(
    manifest: InstanceManifest,
    detection: DetectionResult,
    workspace: Workspace,
    *,
    keep_confirmed_shape: bool = False,
) -> InstanceManifest:
    """把新的扫描结果应用到已存在的 manifest（用于 ``lwa scan`` 重扫）。

    会正确处理 static ↔ container 配置的切换，保持 schema 一致性。
    保留 id/name/version/sourceZipPath/appPath 等既有字段。
    亦保留 IMP-047 文件夹源字段（``sourceKind`` / ``sourceDirPath`` /
    ``sourceSyncHash``）：``build_manifest_from_detection`` 默认
    ``sourceKind="zip"``，若不透传则 ``lwa scan`` 会静默抹掉文件夹源身份。
    CHK-178/P2：亦保留路径别名（``routeMode=name`` + ``routeHost``）。别名是
    用户/CLI 选择，不从 zip 推导；``build_manifest_from_detection`` 默认
    ``path_alias=None``，不在此回填会把别名静默清空。
    BUG-584：亦保留 ``verificationOverrides``（lwa probe / 管理页配置的
    稳定探针覆盖层）：重建默认 None，不透传会在 ``lwa scan`` /
    ``import --update`` 后把用户配置静默清空。
    issue #20：亦保留 ``container.runAsNonRoot``——重建默认 True，不透传
    会把 legacy root 旧实例在普通 rebuild 中静默切换运行身份（未确认的
    破坏性变更）；三态语义见 ContainerConfig。
    issue #23：亦保留 ``buildHooks`` / ``preStart``（用户显式钩子，不从 zip
    推导）；重建默认 [] / None，不透传会在 scan / import --update /
    rebuild --sync / git 更新后静默清空。
    DEV-132：亦保留 ``buildEnv``（实例级构建环境变量，如
    ``{"VITE_BASE": "/<alias>/"}``）；重建默认 None，不透传会与 entry.build
    烤入值同途被静默清空（别名实例 --update 后白屏的根因之一）。
    亦保留 ``network.externalLanObservation``。该记录不从源码推导；
    不透传会在 scan / import --update / rebuild --sync 后变成 None，
    读取时才根据网络指纹判断它是否失效。
    BUG-787：亦保留容器运维态（``containerId``/``imageId``/``image``/
    ``hostPort``/``projectName``/``serviceName``/``extraVolumes``/
    ``rebuildStrategy``）与 ``lastOperation`` / ``deploymentFingerprints``。
    设计取舍：重建只刷新扫描派生字段；身份被清空会让随后 rebuild 在
    hosting.host_container 退化为首次部署路径（S2-03 先建后换失效，构建失败
    无补偿），而 deploymentFingerprints 正是 S2-04 收敛决策判定「源码已换」
    的基线，两者都必须活过 scan / import --update 重建。
    BUG-863（修订）：entry 的 install/build/start/buildOutputDir 按
    ``entry.detected`` 快照区分——现值与上次自动检测值不同的人工覆盖予以
    保留；现值等于旧快照的纯自动生成值采纳新检测值（源码入口改名等场景
    不留守旧命令）；存量无快照 manifest 保守保留（仅 issue #15 的旧式
    ``export DATABASE_URL`` start 例外，迁移优先）；首次 import 不经此合并。
    BUG-876：``keep_confirmed_shape=True`` 且实例形态已确认/部署
    （status != pending）且重扫与既有形态不一致时，kind/runtime/servingMode
    与 static/container/network 等形态配置整体保留（人工适配是权威值），
    entry/stack/database 等检测派生字段一并保留（BUG-895：fresh 的这些字段
    描述的是另一形态或空检测，照搬会冲空已确认配置）——待重扫与既有形态
    一致时才正常刷新。避免误判 pending / 误检把人工适配的形态整体覆盖清空
    （container/network/hostPort 登记）。pending 实例不受影响：重扫识别成功
    即采纳新形态（status 升 stopped）。
    """
    fresh = build_manifest_from_detection(
        instance_id=manifest.id,
        display_name=manifest.name,
        detection=detection,
        workspace=workspace,
        zip_hash=getattr(manifest, "sourceZipHash", None),
        name_source=getattr(manifest, "nameSource", None),
    )
    # 保留版本号与原始 zip 路径（重扫不应改变这些）
    fresh.version = manifest.version
    fresh.sourceZipPath = manifest.sourceZipPath
    fresh.appPath = manifest.appPath
    fresh.createdAt = manifest.createdAt
    # 生命周期：真·未识别 → pending；从 pending 识别成功 → stopped；
    # 已在跑/已停的实例重扫不得把 status 打回 pending。
    if detection.pending or detection.kind is None:
        fresh.status = Status.PENDING
        fresh.desiredState = DesiredState.STOPPED
    elif manifest.status == Status.PENDING:
        fresh.status = Status.STOPPED
        fresh.desiredState = DesiredState.STOPPED
    else:
        fresh.status = manifest.status
        fresh.desiredState = manifest.desiredState
    fresh.lastStartedAt = manifest.lastStartedAt
    fresh.lastHealthCheckAt = manifest.lastHealthCheckAt
    # IMP-047：文件夹源身份与同步指纹不得因 scan / update_zip 重建而丢失
    fresh.sourceKind = getattr(manifest, "sourceKind", "zip") or "zip"
    fresh.sourceDirPath = getattr(manifest, "sourceDirPath", None)
    fresh.sourceSyncHash = getattr(manifest, "sourceSyncHash", None)
    # IMP-065（065.12）：git 源身份同位置透传——否则 ``lwa scan`` /
    # ``update_zip`` 重建会把 git 实例静默退回 zip 身份（与 folder 透传
    # 同源的 BUG-441 类缺陷）。update_from_git 在此之后另行刷新新 commit。
    fresh.sourceGitUrl = getattr(manifest, "sourceGitUrl", None)
    fresh.sourceGitRef = getattr(manifest, "sourceGitRef", None)
    fresh.sourceGitRefKind = getattr(manifest, "sourceGitRefKind", None)
    fresh.sourceGitCommit = getattr(manifest, "sourceGitCommit", None)
    fresh.sourceGitSubdir = getattr(manifest, "sourceGitSubdir", None)
    # BUG-584 / CHK-252：verificationOverrides 是用户显式配置（lwa probe /
    # 管理页），不从 zip 推导，scan / update 重建不得清空。深拷贝避免与
    # 旧 manifest 共享可变结构。
    fresh.verificationOverrides = copy.deepcopy(getattr(manifest, "verificationOverrides", None))
    # CHK-178/P2：路径别名是用户/CLI 选择，不从 zip 推导，重扫不得清空。
    # ``build_manifest_from_detection`` 默认 ``path_alias=None``，不透传会把
    # static/container 的 routeMode=name、routeHost 重置为 port/None，导致
    # ``lwa scan`` 后管理页 routeUrl 变空、注册表别名丢失、后续启动无法还原。
    # 仅当重扫仍落在同一 runtime 时复制（跨形态切换时旧别名无对应子表，丢弃）。
    if (
        manifest.static is not None
        and manifest.static.routeMode == "name"
        and manifest.static.routeHost
        and fresh.static is not None
    ):
        fresh.static.routeMode = "name"
        fresh.static.routeHost = manifest.static.routeHost
    if (
        manifest.container is not None
        and manifest.container.routeMode == "name"
        and manifest.container.routeHost
        and fresh.container is not None
    ):
        fresh.container.routeMode = "name"
        fresh.container.routeHost = manifest.container.routeHost
    # issue #20：运行身份三态（True/None/False）是导入时刻或用户显式选择，
    # scan / update 重建不得静默切换（fresh 默认 True；None 旧实例保持
    # legacy root，待 lwa migrate-user 显式迁移）。跨形态切换时旧 manifest
    # 无 container 子表，fresh 维持新导入默认 True。
    if manifest.container is not None and fresh.container is not None:
        fresh.container.runAsNonRoot = manifest.container.runAsNonRoot
    # BUG-787：容器身份（containerId/imageId/image）、hostPort 与
    # projectName/serviceName/extraVolumes/rebuildStrategy 是运维态/用户显式
    # 配置，不从扫描推导；重建只应刷新扫描派生字段（entry/internalPort/
    # capabilityContract/deploymentPlans 等）。containerId/imageId 被清空会让
    # 随后 rebuild 在 hosting.host_container 退化为 operation_kind="deploy"
    # （首次部署：先 compose down 旧容器、无 .prev 快照与 :prev 标签可回退，
    # 构建失败无补偿 → 在用服务中断，S2-03 先建后换被整体绕过）。
    # extraVolumes / rebuildStrategy 与 buildHooks 同族（用户显式配置），
    # 不透传会在 update 后静默清空。list() 拷贝避免共享可变列表。
    if manifest.container is not None and fresh.container is not None:
        fresh.container.containerId = manifest.container.containerId
        fresh.container.imageId = manifest.container.imageId
        fresh.container.image = manifest.container.image
        fresh.container.hostPort = manifest.container.hostPort
        fresh.container.projectName = manifest.container.projectName
        fresh.container.serviceName = manifest.container.serviceName
        fresh.container.extraVolumes = list(manifest.container.extraVolumes)
        fresh.container.rebuildStrategy = manifest.container.rebuildStrategy
        # BUG-788：扫描只观测到 process.env.PORT（无字面回退）时 internalPort
        # 是兜底推断——保留既有端口，不要让猜测值覆盖运维确认的端口。
        if getattr(detection, "internalPortGuessed", False) and manifest.container.internalPort:
            fresh.container.internalPort = manifest.container.internalPort
    # BUG-787：lastOperation / deploymentFingerprints 是运维态。指纹基线是
    # S2-04 收敛决策的「上次成功部署」参照——透传后 update 的 restart/start
    # 以旧基线对比新渲染生成物（sourceHash/planHash 必变 → full_rebuild），
    # 身份保留才不会把「源码已换、镜像仍旧」误判为「未变」而走轻量 start。
    # 深拷贝避免与旧 manifest 共享可变结构。
    fresh.lastOperation = copy.deepcopy(getattr(manifest, "lastOperation", None))
    fresh.deploymentFingerprints = copy.deepcopy(getattr(manifest, "deploymentFingerprints", None))
    # issue #23：buildHooks / preStart 是用户在 manifest 的显式配置，不从
    # zip 推导；build_manifest_from_detection 默认 [] / None，不透传会让
    # scan / import --update / rebuild --sync / update_from_git（汇入
    # _update_zip_locked）静默清空。list() 拷贝避免与旧 manifest 共享可变列表。
    fresh.buildHooks = list(getattr(manifest, "buildHooks", None) or [])
    fresh.preStart = getattr(manifest, "preStart", None)
    # DEV-170：宿主预构建命令同样是用户显式配置；重扫/更新静默清空会让
    # rebuild --sync 不再生前端产物。仅容器形态保留（跨形态切换时命令无意义）。
    if fresh.runtime.value == "docker-compose":
        fresh.hostBuild = getattr(manifest, "hostBuild", None)
        fresh.preSync = getattr(manifest, "preSync", None)
        fresh.hostBuildPending = bool(getattr(manifest, "hostBuildPending", False))
    fresh.systemDeps = list(getattr(manifest, "systemDeps", None) or [])
    fresh.desiredAlias = getattr(manifest, "desiredAlias", None)
    fresh.aliasLiveVerifiedAt = getattr(manifest, "aliasLiveVerifiedAt", None)
    fresh.aliasLiveVerifiedFor = getattr(manifest, "aliasLiveVerifiedFor", None)
    fresh.aliasGuardCheckedAt = getattr(manifest, "aliasGuardCheckedAt", None)
    fresh.aliasGuardResult = getattr(manifest, "aliasGuardResult", None)
    fresh.aliasGuardError = getattr(manifest, "aliasGuardError", None)
    fresh.aliasProbeCoverage = getattr(manifest, "aliasProbeCoverage", None)
    fresh.consecutiveReconcileFailures = int(
        getattr(manifest, "consecutiveReconcileFailures", 0) or 0
    )
    fresh.reconcileNextRetryAt = getattr(manifest, "reconcileNextRetryAt", None)
    fresh.reconcileCircuitManual = bool(getattr(manifest, "reconcileCircuitManual", False))
    # DEV-132：buildEnv（实例级构建环境变量，如 {"VITE_BASE": "/<alias>/"}）是
    # 用户显式配置，不从源码推导；重建默认 None，不透传会让 scan / import
    # --update / update_from_git（汇入 _update_zip_locked）静默清空——与 entry.build
    # 烤入值被抹是同族缺口。深拷贝避免与旧 manifest 共享可变结构。
    fresh.buildEnv = copy.deepcopy(getattr(manifest, "buildEnv", None))
    fresh.buildBaseFromAlias = manifest.buildBaseFromAlias
    # 外部局域网观测不从源码推导。重建 manifest 时丢掉后，merge_network_entry
    # 无法把 URL、时间和指纹找回来。记录是否失效留给读取时的网络指纹判断。
    if manifest.network is not None and fresh.network is not None:
        fresh.network.externalLanObservation = copy.deepcopy(
            manifest.network.externalLanObservation
        )
    fresh.redundancyAcknowledged = manifest.redundancyAcknowledged
    # BUG-863（修订）：entry 的 install/build/start/buildOutputDir 按
    # entry.detected 快照区分人工覆盖（保留）与旧自动生成值（随新检测更新）；
    # 无快照的存量 manifest 保守保留；issue #15 旧式 DATABASE_URL start 例外，
    # 迁移优先。快照由 build_manifest_from_detection 写入 fresh.entry。
    # BUG-901：显式跨形态迁移（kind/runtime 实际变化且未走 BUG-876 保留分支）
    # 不继承旧形态入口——旧 ``npm ci``/``npm run build`` 等命令随静态/前端
    # 形态残留会让 hosting._infer_form 按 entry.build 分派到前端构建流程，
    # 在新源码无 package.json 时部署必败；跨形态采用目标形态的检测入口。
    shape_adopted = not keep_confirmed_shape and detection_shape_differs(manifest, detection)
    if not shape_adopted:
        _preserve_user_entry_fields(manifest.entry, fresh.entry, instance_id=manifest.id)
    # BUG-876：已确认/部署过的实例（status != pending），重扫与既有形态不一致时
    # 形态整体保留——以旧 manifest 为底（kind/runtime/servingMode、static/
    # container/network、status/desiredState、身份/别名/钩子等天然不动）。
    # BUG-895：fresh 的 entry/stack/database 等检测派生字段描述的是**另一形态**
    # （或 pending 的空检测），对本分支保留的形态毫无参考价值——此前照搬会把
    # 已确认实例的 entry.install/start 冲成 None（detected 快照同为 None）、
    # stack 冲成空/unknown，下次启动必败。既然形态以旧 manifest 为权威，其
    # 派生参考字段一并保留；待重扫与既有形态一致时才正常刷新这些字段。
    if (
        keep_confirmed_shape
        and manifest.status != Status.PENDING
        and detection_shape_differs(manifest, detection)
    ):
        kept = manifest.model_copy(deep=True)
        log.warning(
            "实例 %s：重扫结果（%s）与既有形态（%s/%s）不一致；形态已确认/部署过，"
            "保留既有形态及其 entry/stack 等检测派生字段",
            manifest.id,
            detection.form,
            manifest.kind.value,
            manifest.runtime.value,
        )
        return kept
    return fresh


__all__ = [
    "Importer",
    "ImportResult",
    "UpdateResult",
    "slugify",
    "slug_basis_for_id",
    "titleize",
    "extract_html_title",
    "find_homepage_index",
    "resolve_auto_display_name",
    "is_auto_titleized_name",
    "refresh_display_name_from_homepage",
    "build_manifest_from_detection",
    "apply_detection_to_manifest",
    "detection_shape_differs",
]
