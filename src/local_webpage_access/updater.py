"""``lwa update`` 工作区热重载（IMP-008）。

把"开发者 ``git pull`` / 改代码后刷新运行态"收敛成一条命令：

::

    识别上下文 → 预检（dry-run）→ pip install -e . → 同步 skills/templates
    → 配置缺省字段补齐 → 重启 manager/daemon/gateway → 可选重启实例 → lwa doctor

设计约束（内部设计记录 IMP-008；IMP-059 修订）：

* 每步**独立失败不中断后续**，最终退出码反映是否存在失败；
* pip 成功但 manager 重启失败**不回滚** Python 包；提示查 ``run/manager.json``；
* 重启 manager/daemon/gateway 按三态 reconcile（IMP-059）：运行中→重启；
  **enabled=true 且未运行→拉起**并标注「意外未运行，已恢复」；enabled=false→
  跳过（``--no-reconcile`` 回到纯观察态）；
* 实例默认**不动**；``--restart-instances`` 时跳过 building/queued/pending；
* ``--dry-run`` 不产生任何文件、进程、registry 变更；
* ``--sync-templates`` 默认关闭（避免覆盖用户改过的模板）。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, ScalarNode

from local_webpage_access.atomic_io import atomic_write_text
from local_webpage_access.config import Config
from local_webpage_access.config_edit import (
    apply_edits,
    compose_mapping,
    config_save_lock,
    flow_entry,
    flow_mapping_insert_edit,
    mapping_pair,
    replace_span_edit,
    uses_json_keys,
)
from local_webpage_access.errors import ConfigError
from local_webpage_access.import_activity import (
    DEFAULT_IDLE_WAIT,
    wait_until_import_idle,
)
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.version_info import _PACKAGE_NAME as _PROJECT_NAME
from local_webpage_access.version_info import _is_lwa_repo

log = get_logger("updater")

# 打包内置 skills / templates 目录（与 init_workspace 同源）
_BUNDLED_SKILLS = Path(__file__).parent / "skills"
_BUNDLED_TEMPLATES = Path(__file__).parent / "templates"

# 实例状态白名单：restart-instances 仅对这些状态的实例执行（跳过
# building/queued/pending，避免误中断长时构建或尚未就绪的实例）。
_RESTARTABLE_STATUSES = frozenset({"running", "stopped", "failed"})

# pip install 超时（大依赖网络慢，留足窗口）
_PIP_TIMEOUT = 300

# migrate_config_defaults 未写回时附在返回列表末尾的说明前缀（仅供报告展示）。
_MIGRATE_NOTE_PREFIX = "未写回："


# ---- 数据结构 --------------------------------------------------------------


@dataclass
class UpdateOptions:
    """``lwa update`` 的全部开关。"""

    dry_run: bool = False
    skip_pip: bool = False
    sync_skills: bool = True
    sync_templates: bool = False
    restart_manager: bool = True
    restart_daemon: bool = True
    restart_gateway: bool = True
    restart_instances: bool = False
    run_doctor: bool = True
    review_access: bool = True  # IMP-038：升级后默认轻量 access review
    repo: str | None = None  # 显式 --repo，覆盖自动识别
    # IMP-059：服务级期望态 reconcile——enabled 但未运行的自有服务在 update 时
    # 自动拉起并标注「意外未运行，已恢复」；--no-reconcile 回到纯观察态。
    reconcile_services: bool = True
    # IMP-063：源码阶段开关
    pull: bool = True  # --no-pull：不联网，仅用本地代码刷新 Runtime
    remote: str | None = None  # --remote：覆盖 upstream 解析的远端
    ref: str | None = None  # --ref：覆盖 upstream 解析的分支


@dataclass
class StepResult:
    """单步执行结果。"""

    name: str
    status: str  # ok | warning | failed | skipped | pending
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "message": self.message, **self.extra}


def _admin_master_pids(admin_port: int = 2019) -> list[str]:
    """CHK-280：列出 admin 端口上的**去重**监听 PID（best-effort lsof）。

    Caddy 的 SO_REUSEPORT 允许多个 master 同时绑 :2019——这正是双 master
    竞态能静默存活的土壤。lsof 不可用/无监听时返回空列表（调用方 SKIP）。
    """
    if shutil.which("lsof") is None:
        return []
    try:
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{admin_port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=4,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    pids: set[str] = set()
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            pids.add(parts[1])
    return sorted(pids)


def _check_single_caddy_master(workspace: Workspace, config: Config) -> StepResult:
    """CHK-280 纵深：update 重启后断言 admin 端口上只有一个 Caddy master。

    现场复盘：双 master 存活期间监督器探活 / waitReady / doctor 全部通过
    （两个 master 都健康分摊流量），故障延迟 11.5 分钟才显形——update 自检
    对重复 master 存在结构性盲区，本步骤补上。

    BUG-783：按本工作区分配端口计数（未分配回退 legacy :2019）——双 master
    竞态现在只会发生在同一工作区自己的端口上。
    """
    if config.staticGateway != "caddy":
        return StepResult(
            "caddyMasterCheck", "skipped", f"staticGateway={config.staticGateway}，跳过"
        )
    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    admin_port = read_admin_port(workspace) or LEGACY_ADMIN_PORT
    pids = _admin_master_pids(admin_port)
    if not pids:
        return StepResult(
            "caddyMasterCheck", "skipped", f":{admin_port} 无监听者或 lsof 不可用，无法判定"
        )
    if len(pids) == 1:
        return StepResult(
            "caddyMasterCheck", "ok", f":{admin_port} 单 master（pid={pids[0]}）"
        )
    return StepResult(
        "caddyMasterCheck",
        "failed",
        f":{admin_port} 存在 {len(pids)} 个 Caddy master（pid={', '.join(pids)}）——"
        "双 master 竞态残留（SO_REUSEPORT 双绑、共享 pidfile，CHK-280）；"
        "保留 run/caddy.pid 所指 master，kill 其余后重跑 lwa doctor",
        extra={"masterPids": pids},
    )


@dataclass
class UpdateReport:
    """``lwa update`` 整体报告。"""

    workspace: str
    repo: str | None
    version_before: str
    version_after: str
    steps: list[StepResult] = field(default_factory=list)
    manager_url: str | None = None
    doctor_status: str | None = None

    @property
    def has_failures(self) -> bool:
        return any(s.status == "failed" for s in self.steps)

    @property
    def has_warnings(self) -> bool:
        """IMP-063：warning 计入 hasWarnings 但不计入 hasFailures。"""
        return any(s.status == "warning" for s in self.steps)

    def step(self, name: str) -> StepResult | None:
        for s in self.steps:
            if s.name == name:
                return s
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "repo": self.repo,
            "versionBefore": self.version_before,
            "versionAfter": self.version_after,
            "steps": [s.to_dict() for s in self.steps],
            "managerUrl": self.manager_url,
            "doctorStatus": self.doctor_status,
            "hasFailures": self.has_failures,
            "hasWarnings": self.has_warnings,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UpdateReport":
        """从 continuation 子报告 JSON 重建（IMP-063 父进程合并用）。"""
        steps: list[StepResult] = []
        for s in data.get("steps") or []:
            extra = {k: v for k, v in s.items() if k not in ("name", "status", "message")}
            steps.append(
                StepResult(
                    name=str(s.get("name", "?")),
                    status=str(s.get("status", "skipped")),
                    message=str(s.get("message", "")),
                    extra=extra,
                )
            )
        return cls(
            workspace=str(data.get("workspace", "")),
            repo=data.get("repo"),
            version_before=str(data.get("versionBefore", "")),
            version_after=str(data.get("versionAfter", "")),
            steps=steps,
            manager_url=data.get("managerUrl"),
            doctor_status=data.get("doctorStatus"),
        )


# ---- 上下文识别 ------------------------------------------------------------


def locate_repo(explicit: str | None = None) -> Path | None:
    """识别 lwa 源码根（IMP-008.01）。

    优先级：``--repo`` 显式 > editable 安装路径（``src/local_webpage_access`` 上两级，
    存在 ``pyproject.toml``）> 当前 git 工作区根。三者都无法定位时返回 ``None``。
    """
    if explicit:
        p = Path(explicit).resolve()
        if p.is_dir() and _is_lwa_repo(p):
            return p
        # 给出明确错误而非静默降级，避免在错误目录跑 pip
        raise FileNotFoundError(
            f"--repo 指定的目录不是 {_PROJECT_NAME} 源码根"
            f"（缺少有效 pyproject.toml 或 project.name 不匹配）：{p}"
        )

    # editable 安装路径
    here = Path(__file__).resolve().parent
    candidate = here.parent.parent
    if _is_lwa_repo(candidate):
        return candidate

    # git 根兜底
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if result.returncode == 0:
            root = Path(result.stdout.strip())
            if root.is_dir() and _is_lwa_repo(root):
                return root
    except (OSError, subprocess.SubprocessError):
        pass
    return None


# ---- 单步动作 --------------------------------------------------------------


class PipMissingError(RuntimeError):
    """当前解释器缺少 pip 模块本身（``No module named pip``，issue #27）。

    与「pip 命令执行失败」区分：此根因下「重跑 lwa update / pip install -e .」
    都会再次失败（恢复动作依赖被缺失的东西本身），必须先 ``ensurepip``。
    继承 ``RuntimeError`` 以兼容既有 ``except Exception``/``RuntimeError`` 捕获点。
    """


#: ``python -m pip`` 在 pip 模块缺失时的固定报错签名
_PIP_MISSING_SIGNATURE = "No module named pip"

#: pip 可用性探测超时（秒）
_PIP_PROBE_TIMEOUT = 30


def _pip_probe(executable: str) -> tuple[bool, str]:
    """探测 ``<executable> -m pip --version``，返回 (是否成功, 合并输出)。

    探测自身无法执行（超时 / OSError）按「无法判定」放行（ok=True），
    交由真正的 pip install 输出分类，避免把环境异常误判成 pip 缺失。
    """
    try:
        result = subprocess.run(
            [executable, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            timeout=_PIP_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True, ""
    blob = f"{result.stdout or ''}\n{result.stderr or ''}"
    return result.returncode == 0, blob


def pip_module_missing(blob: str) -> bool:
    """输出是否带 ``No module named pip`` 签名（pip 模块本身缺失）。"""
    return _PIP_MISSING_SIGNATURE in (blob or "")


def _pip_missing_guidance(executable: str) -> str:
    return (
        "当前解释器缺少 pip 模块（No module named pip），pip install 无法执行。"
        f"先恢复 pip：`{executable} -m ensurepip --upgrade`，"
        "再重跑 `lwa update` 完成环境刷新。"
    )


def pip_missing_preflight(executable: str | None = None) -> str | None:
    """预检当前解释器是否缺 pip 模块；缺失返回恢复指引文案，否则 ``None``。

    供 ``lwa update`` 在**快进源码之前**调用（issue #27）：venv 缺 pip 时先阻断
    并给出 ensurepip 指引，避免「代码已快进、运行环境没跟上」的中间态。
    """
    exe = executable or sys_executable()
    ok, blob = _pip_probe(exe)
    if ok or not pip_module_missing(blob):
        return None
    return _pip_missing_guidance(exe)


def run_pip_install(repo: Path) -> str:
    """在源码根执行 ``pip install -e .``，返回 stdout 摘要。

    抛 ``RuntimeError`` 让上层捕获为 step failed；不吞掉 pip 的原始错误。
    pip 模块本身缺失时抛 :class:`PipMissingError`（先探测；安装输出带同样
    签名时也归类，兜住探测与安装之间的窗口）。
    """
    ok, blob = _pip_probe(sys_executable())
    if not ok and pip_module_missing(blob):
        raise PipMissingError(_pip_missing_guidance(sys_executable()))
    log.info("pip install -e . （cwd=%s）", repo)
    result = subprocess.run(
        [sys_executable(), "-m", "pip", "install", "-e", "."],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=_PIP_TIMEOUT,
        check=False,
    )
    if result.returncode != 0:
        out_blob = f"{result.stdout or ''}\n{result.stderr or ''}"
        if pip_module_missing(out_blob):
            raise PipMissingError(_pip_missing_guidance(sys_executable()))
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
        raise RuntimeError(
            f"pip install -e . 失败（exit {result.returncode}）：\n" + "\n".join(tail)
        )
    # 成功：取最后几行（含 Successfully installed ...）
    lines = (result.stdout or "").strip().splitlines()
    return lines[-1] if lines else "pip install 完成"


def sys_executable() -> str:
    """当前 Python 解释器（抽出便于测试 mock）。"""
    import sys

    return sys.executable


def _sync_bundled(
    bundled: Path, dst_root: Path, *, force: bool
) -> tuple[list[str], list[str], list[str]]:
    """同步打包目录到工作区，返回 (added, updated, skipped)。

    * 新文件（dst 不存在）→ added；
    * 内容变化 → updated（仅 force=True 时覆盖；force=False 跳过）；
    * 内容相同 → skipped；
    * **不删除**用户自建的自定义文件（不在 bundled 中的）。
    """
    added: list[str] = []
    updated: list[str] = []
    skipped: list[str] = []
    if not bundled.is_dir():
        return added, updated, skipped

    for src in bundled.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(bundled)
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        rel_str = str(rel).replace("\\", "/")
        if not dst.exists():
            shutil.copy2(src, dst)
            added.append(rel_str)
            continue
        try:
            same = dst.read_bytes() == src.read_bytes()
        except OSError:
            same = False
        if same:
            skipped.append(rel_str)
        elif force:
            shutil.copy2(src, dst)
            updated.append(rel_str)
        else:
            skipped.append(rel_str)
    return added, updated, skipped


def sync_skills(ws: Workspace) -> tuple[list[str], list[str], list[str]]:
    """同步包内 skills/ → 工作区 skills/（force=True 覆盖陈旧副本）。"""
    return _sync_bundled(_BUNDLED_SKILLS, ws.skills, force=True)


def sync_templates(ws: Workspace) -> tuple[list[str], list[str], list[str]]:
    """同步 templates/（force=True；默认调用方不启用以保护用户改过的模板）。"""
    return _sync_bundled(_BUNDLED_TEMPLATES, ws.templates, force=True)


def _nested_missing_defaults(defaults: dict, existing: dict) -> dict[str, dict]:
    """顶层字段里缺失的嵌套子键：``{字段: {子键: 默认值}}``。"""
    nested: dict[str, dict] = {}
    for key, default_value in defaults.items():
        current_value = existing.get(key)
        if isinstance(default_value, dict) and isinstance(current_value, dict):
            child_missing = {
                child: value
                for child, value in default_value.items()
                if child not in current_value
            }
            if child_missing:
                nested[key] = child_missing
    return nested


def _insert_block_children(updated_raw: str, key: str, nested_missing: dict) -> str | None:
    """把 ``nested_missing`` 子键插进块状 ``key:`` 段的末尾；找不到该段返回 ``None``。"""
    lines = updated_raw.splitlines(keepends=True)
    start = None
    key_prefix = f"{key}:"
    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if stripped == key_prefix:
            start = i
            break
        # 评审-组6：`portPool:  # 端口池` 行尾注释此前精确匹配失败 → 嵌套
        # 缺省子键静默不补；先剥行尾注释再匹配
        comment_stripped = stripped.split("#", 1)[0].rstrip()
        if comment_stripped == key_prefix:
            start = i
            break
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and (
        lines[end].startswith((" ", "\t")) or not lines[end].strip()
    ):
        end += 1
    fragment = yaml.safe_dump(nested_missing, allow_unicode=True, sort_keys=False)
    lines[end:end] = ["  " + line for line in fragment.splitlines(keepends=True)]
    return "".join(lines)


@dataclass
class _ConfigMigration:
    """配置迁移的改写计划（纯文本计算结果，尚未触盘）。"""

    updated: str
    #: 改写前加载到的配置数据（非映射时为空）
    existing: dict
    #: 补齐的顶层键
    missing: list[str]
    #: 实际并入的嵌套子键（块状段落定位失败时该键不在此列，保持原样）
    nested_done: dict[str, dict]
    #: 旧 ``staticGateway: nginx`` 是否已改写为 builtin
    legacy_nginx: bool


def _plan_config_migration(raw: str, defaults: dict) -> _ConfigMigration:
    """计算补齐缺省字段后的配置全文；无法安全改写时抛 :class:`ConfigError`。

    BUG-1054：顶层 flow 映射此前被写成两个文档（eval16 首轮 manager 起不来）。
    BUG-356：只把缺失键追加/嵌入原文，保留注释、键顺序与用户格式。
    CHK-115：flow-style（``portPool: {start: …}``）也须补齐嵌套缺省子键。
    BUG-1054：顶层为 flow 映射（含 JSON 写法）时，块状键只能并进 ``}`` 之内——
    追加在闭合括号之后会得到两个文档，manager 随即无法加载配置。
    """
    existing = yaml.safe_load(raw) or {}
    if not isinstance(existing, dict):
        return _ConfigMigration(raw, {}, [], {}, False)
    # W09-11：旧配置不自动追加 visibility: null（新模型由显式迁移写入）。
    defaults = {
        key: value
        for key, value in defaults.items()
        if not (key == "visibility" and value is None)
    }
    missing = [key for key in defaults if key not in existing]
    nested = _nested_missing_defaults(defaults, existing)
    nested_done: dict[str, dict] = {}
    legacy_nginx = False
    edits: list[tuple[int, int, str]] = []

    root = compose_mapping(raw)  # 空文档 → None，走末尾追加
    flow_root = root is not None and bool(root.flow_style)
    json_style = flow_root and uses_json_keys(root)

    # IMP-067：旧 nginx 值的持久迁移只改写值本身（保留行内注释与用户格式）。
    if root is not None and existing.get("staticGateway") == "nginx":
        pair = mapping_pair(root, "staticGateway")
        if pair is not None and isinstance(pair[1], ScalarNode) and pair[1].value == "nginx":
            edits.append(replace_span_edit(pair[1], "builtin"))
            legacy_nginx = True

    # flow 映射（顶层的，或块状文档里嵌套的）按节点位置并入，位置均相对原文。
    for key, child_missing in nested.items():
        pair = mapping_pair(root, key) if root is not None else None
        if pair is None or not isinstance(pair[1], MappingNode) or not pair[1].flow_style:
            continue
        edit = flow_mapping_insert_edit(
            raw,
            pair[1],
            (
                flow_entry(child, value, json_style=json_style)
                for child, value in child_missing.items()
            ),
        )
        if edit is None:
            raise ConfigError(f"配置项 {key} 的 flow 映射无法安全定位，已中止改写")
        edits.append(edit)
        nested_done[key] = child_missing
    if flow_root and missing:
        edit = flow_mapping_insert_edit(
            raw,
            root,
            (flow_entry(key, defaults[key], json_style=json_style) for key in missing),
        )
        if edit is None:
            raise ConfigError("配置顶层 flow 映射无法安全定位，已中止改写")
        edits.append(edit)
    updated = apply_edits(raw, edits)

    # 块状嵌套子键：行级插在节点编辑之后做，行号不受上面的偏移影响。
    for key, child_missing in nested.items():
        if key in nested_done:
            continue
        inserted = _insert_block_children(updated, key, child_missing)
        if inserted is not None:
            updated = inserted
            nested_done[key] = child_missing
    skipped = [key for key in nested if key not in nested_done]
    if skipped:
        log.warning("配置迁移：未能在原文定位 %s 段，嵌套缺省子键未写回", "、".join(skipped))
    if missing and not flow_root:
        addition = yaml.safe_dump(
            {key: defaults[key] for key in missing},
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        prefix = updated if updated.endswith("\n") else updated + "\n"
        updated = prefix + addition
    return _ConfigMigration(updated, existing, missing, nested_done, legacy_nginx)


def _expected_config_data(
    existing: dict, defaults: dict, missing: list[str], nested_done: dict[str, dict]
) -> dict:
    """改写后应得到的配置数据：用户已有的值原样保留，只多出补齐的键。"""
    expected = {**existing, **{key: defaults[key] for key in missing}}
    for key, child_missing in nested_done.items():
        expected[key] = {**child_missing, **existing[key]}
    # 与 load_config 的旧值兼容口径一致：nginx 视为 builtin（仅用于校验）。
    if expected.get("staticGateway") == "nginx":
        expected["staticGateway"] = "builtin"
    return expected


def _verify_migrated_config(text: str, expected: dict) -> str | None:
    """写盘前校验改写结果；通过返回 ``None``，否则返回原因（调用方不得写盘）。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return f"改写后的配置无法解析（{exc}）"
    if not isinstance(data, dict):
        return "改写后的配置顶层不是映射"
    if data.get("staticGateway") == "nginx":
        data["staticGateway"] = "builtin"
    if data != expected:
        return "改写结果与预期不一致（原文可能存在重复键）"
    try:
        Config.from_dict(data)
    except ConfigError as exc:
        return exc.message
    return None


RECOVERY_UPDATE_BLOCK_MESSAGE = (
    "工作区处于旧模型迁移/恢复未完成状态（recovery_required），"
    "拒绝执行 update 以避免改写迁移现场；请先完成 visibility-migrate-apply/restore 恢复流程"
)


def workspace_update_guard(workspace_root: Path | str) -> str | None:
    """W09-11：update 前只读检查工作区；迁移恢复态必须整段拒绝。"""
    from local_webpage_access.visibility_store import classify_workspace

    try:
        classification = classify_workspace(Path(workspace_root))
    except Exception as exc:  # noqa: BLE001
        return f"无法确认工作区迁移状态，拒绝 update：{exc}"
    if classification == "recovery_required":
        return RECOVERY_UPDATE_BLOCK_MESSAGE
    return None


def migration_journal_status(workspace_root: Path | str) -> tuple[str | None, bool]:
    """只读读取可见范围迁移日志状态，供 update/CLI 诊断提示使用。"""
    import json as _json

    path = Path(workspace_root) / "run" / "visibility-migration-journal.json"
    if not path.is_file():
        return None, False
    try:
        data = _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "corrupt", False
    if not isinstance(data, dict):
        return "corrupt", False
    return str(data.get("status") or "unknown"), bool(data.get("snapshotConsumed"))


def registry_busy_message(workspace_root: Path | str, exc: Exception) -> str | None:
    """W09-C11：库锁竞争时补充当前迁移状态与下一步命令，避免通用报错。"""
    text = str(exc)
    lowered = text.lower()
    if "locked" not in lowered and "busy" not in lowered:
        return None
    status, consumed = migration_journal_status(workspace_root)
    if status is None:
        state_text = "无迁移日志"
    elif status in ("restored", "completed"):
        state_text = f"迁移日志状态={status}" + ("（快照已消费）" if consumed else "")
    else:
        state_text = (
            f"迁移日志状态={status}；如迁移/恢复中断，请先执行 "
            "`lwa workspace visibility-migrate-preview --json` 后按提示 "
            "apply --confirm-recovery 或 restore --confirm-old-ports-reopen"
        )
    return (
        f"registry 数据库被占用（{text}）：{state_text}。"
        "请等待其它写事务结束或完成迁移/恢复后重试 update"
    )


def _config_migration_defaults() -> dict[str, Any]:
    """配置缺省补齐使用的默认值；旧工作区不得被写入 ``visibility: null``。"""
    defaults = Config().model_dump()
    if defaults.get("visibility") is None:
        defaults.pop("visibility", None)
    return defaults


def migrate_config_defaults(ws: Workspace, config: Config) -> tuple[list[str], bool]:
    """补齐 ``local-web.yml`` 缺失的顶层字段（IMP-008.02，非破坏性）。

    pydantic 加载时已用默认值填充缺失字段，但**文件本身**仍可能缺键——
    此函数把缺失的顶层键写回文件，使配置文件反映当前 schema。已有键**不改动**，
    原始文件先备份为 ``local-web.yml.bak``。

    写回在 :func:`config_save_lock` 内「锁内重读 → 改写 → 校验 → 备份 → 原子替换」
    全程完成；改写结果解析失败、与预期不一致或过不了 ``Config`` 校验时**不写盘**。
    顶层为 flow 映射（含 JSON 写法）的配置同样只并入 ``}`` 之内。

    返回 (补齐的键列表, 是否发生了写盘)。未写回时列表末尾附一条「未写回：原因」
    说明，仅供 update 报告展示。
    """
    config_path = ws.config_path
    if not config_path.is_file():
        return [], False
    defaults = _config_migration_defaults()
    try:
        existing = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("读取 %s 失败，跳过配置迁移：%s", config_path, exc)
        return [], False
    if not isinstance(existing, dict):
        return [], False
    missing = [key for key in defaults if key not in existing]
    if (
        not missing
        and not _nested_missing_defaults(defaults, existing)
        and existing.get("staticGateway") != "nginx"
    ):
        # 无需迁移：不建锁文件、不备份、不写盘。
        return [], False

    def skipped(reason: str) -> tuple[list[str], bool]:
        log.warning("配置迁移未写回，%s 保持不变：%s", config_path.name, reason)
        return [*missing, f"未写回：{reason}"], False

    try:
        with config_save_lock(config_path):
            # 锁内重读：与管理页保存代理 / LAN 策略共用一把锁，读-改-写不被插队。
            raw = config_path.read_text(encoding="utf-8")
            plan = _plan_config_migration(raw, defaults)
            missing = plan.missing
            # M24：顶层缺键、嵌套缺子键与实际改写（nginx 旧值迁移）共用同一变更判定；
            # 仅缺嵌套配置时也必须写回，不能让空 missing 走无变更返回。
            if (
                not plan.missing
                and not plan.nested_done
                and not plan.legacy_nginx
            ):
                return [], False
            problem = _verify_migrated_config(
                plan.updated,
                _expected_config_data(
                    plan.existing, defaults, plan.missing, plan.nested_done
                ),
            )
            if problem is not None:
                return skipped(problem)
            backup = config_path.with_suffix(".yml.bak")
            try:
                atomic_write_text(backup, raw, mode=0o600)
            except OSError as exc:
                return skipped(f"备份失败（{exc}）")
            atomic_write_text(config_path, plan.updated)
    except (OSError, ConfigError, yaml.YAMLError) as exc:
        # ConfigError 带错误码前缀（[CONFIG_ERROR] …），报告里只需要说明本身。
        reason = exc.message if isinstance(exc, ConfigError) else str(exc)
        return skipped(reason)
    if plan.legacy_nginx:
        # 返回列表中的标记仅用于 update 报告展示
        missing.append("staticGateway: nginx→builtin（IMP-067 持久迁移）")
        log.info("配置迁移：旧 staticGateway=nginx 已改写为 builtin（备份 → %s）", backup.name)
    log.info("配置迁移：补齐 %d 个缺失字段（备份 → %s）", len(missing), backup.name)
    return missing, True


def run_migrate_config_defaults(ws: Workspace) -> tuple[list[str], bool]:
    """在**新解释器进程**中执行 :func:`migrate_config_defaults`（BUG-357）。

    ``lwa update`` 的 pip 之后，当前进程仍持有升级前的 ``Config`` 类；同进程
    迁移会漏掉新版本新增的缺省字段。子进程重新 import 即可拿到新 schema。
    """
    import json
    import sys

    script = (
        "import json, sys\n"
        "from local_webpage_access.paths import Workspace\n"
        "from local_webpage_access.config import load_config\n"
        "from local_webpage_access.updater import migrate_config_defaults\n"
        "ws = Workspace(sys.argv[1])\n"
        "cfg = load_config(ws)\n"
        "missing, written = migrate_config_defaults(ws, cfg)\n"
        "print(json.dumps({'missing': missing, 'written': written}))\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(ws.root)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("配置迁移子进程启动失败：%s", exc)
        raise
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit={proc.returncode}"
        raise RuntimeError(f"配置迁移子进程失败：{detail}")
    line = (proc.stdout or "").strip().splitlines()
    if not line:
        return [], False
    try:
        payload = json.loads(line[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"配置迁移子进程输出无法解析：{(proc.stdout or '')[:200]}") from exc
    missing = payload.get("missing") or []
    if not isinstance(missing, list):
        missing = []
    return [str(x) for x in missing], bool(payload.get("written"))


def verify_manager_version(
    config: Config,
    *,
    expected: str | None = None,
    timeout: float = 15.0,
) -> tuple[bool, str | None]:
    """轮询 ``/api/health``，确认 ``version`` 与期望一致（BUG-451）。

    * health 不可达 / ``ok`` 不为真 → ``(False, None)``
    * 响应无 ``version`` 字段（旧版管理页）→ 视为通过，返回 ``(True, None)``
    * ``version`` 与期望不一致 → ``(False, actual)``
    * 一致 → ``(True, actual)``
    """
    import time

    from local_webpage_access.manager_service import (
        _effective_manager_host,
        _fetch_health,
    )
    from local_webpage_access.version_info import (
        display_version,
        normalize_version_label,
    )

    want = normalize_version_label(expected if expected is not None else display_version())
    deadline = time.monotonic() + timeout
    last_actual: str | None = None
    probe_host = _effective_manager_host(config)
    while time.monotonic() <= deadline:
        data = _fetch_health(probe_host, config.managerPort, timeout=0.5)
        if data and data.get("ok"):
            raw = data.get("version")
            if raw is None or str(raw).strip() == "":
                return True, None
            last_actual = str(raw).strip()
            if normalize_version_label(last_actual) == want:
                return True, last_actual
        time.sleep(0.1)
    return False, last_actual


def _down_since_fields(name: str, ws: Workspace) -> tuple[float | None, str]:
    """IMP-059.04：中断时长估算，返回 (epoch 秒 | None, 文案后缀)。"""
    from local_webpage_access.service_intent import (
        estimate_down_since,
        format_down_duration,
    )

    down_since = estimate_down_since(name, ws)
    return down_since, format_down_duration(down_since)


def _down_since_iso(down_since: float | None) -> str | None:
    if down_since is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(down_since, tz=timezone.utc).isoformat()


def _service_ready(name: str, ws: Workspace, config: Config) -> bool:
    """单个自有服务当前是否就绪（live 探测，issue #5）。"""
    try:
        if name == "daemon":
            from local_webpage_access import daemon as daemon_mod

            return bool(daemon_mod.is_running(ws))
        if name == "gateway":
            from local_webpage_access.gateway_service import is_gateway_running

            return bool(is_gateway_running(ws, config))
        if name == "manager":
            from local_webpage_access.manager_service import (
                _effective_manager_host,
                health_matches_workspace,
            )

            # issue #32 取舍：端口上的健康响应属于其他工作区时不算本工作区就绪
            return health_matches_workspace(
                _effective_manager_host(config), config.managerPort, ws.root, timeout=0.5
            )
    except Exception:  # noqa: BLE001 - 探测异常按未就绪处理，交给轮询
        return False
    return False


def _wait_services_ready(
    ws: Workspace,
    config: Config,
    *,
    names: list[str],
    timeout: float = 30.0,
    poll_interval: float = 0.5,
) -> tuple[bool, float, list[str]]:
    """重启后等待服务就绪（issue #5 / L3：禁止 stop->start 后立即探测一次定终身）。

    daemon（锁+心跳）与 gateway（admin :2019 绑定）在监督器重启后需要数百毫秒
    到数秒才真正就绪。manager 的 health 在 ``restart_manager`` 内已轮询校验过，
    调用方只在服务**本次实际被重启/拉起**时才把它纳入等待（issue #32 取舍），
    且就绪判定要求健康响应属于本工作区。轮询直至全部就绪或超时；
    返回 (是否就绪, 等待秒数, 未就绪列表)。
    """
    import time as time_mod

    deadline = time_mod.monotonic() + timeout
    pending = list(names)
    waited_start = time_mod.monotonic()
    while pending and time_mod.monotonic() <= deadline:
        pending = [n for n in pending if not _service_ready(n, ws, config)]
        if pending:
            time_mod.sleep(poll_interval)
    waited = time_mod.monotonic() - waited_start
    return (not pending), waited, pending


def _reconcile_circuit_blocked(service: str, ws: Workspace, read_state_fn: Any) -> str | None:
    """IMP-064.04：reconcile 自动拉起前的熔断判定。

    连续失败 ≥3 次且最近一次在 24h 内 → 跳过自动拉起并明示手动恢复命令；
    冷却过期（>24h）放行再试一次（计数保留）。只拦 update 的 reconcile 拉起，
    不挡手动 ``lwa <svc> on``、不约束监督器 KeepAlive / JobRestart。
    返回跳过文案；未熔断返回 ``None``。
    """
    from local_webpage_access.service_failures import (
        failure_note,
        start_failure_circuit_open,
    )

    try:
        state = read_state_fn(ws)
    except Exception:  # noqa: BLE001 — 状态读取失败按未熔断处理，交由后续 start 报错
        return None
    if state is None or not start_failure_circuit_open(state):
        return None
    note = failure_note(state) or "连续启动失败"
    return (
        f"{service} {note}，已暂停 update 自动拉起（熔断）；"
        f"请 `lwa {service} on` 手动恢复（手动启动不受熔断限制）"
    )


def _off_on_recovery_hint(service: str) -> str:
    """BUG-643/647：重启失败后的恢复指引。

    ``lwa X off`` 会先停用自启动单元，``lwa X on`` 不会恢复——旧文案推荐
    off/on 会让用户照做后丢失自启状态（重启机器后服务不再拉起）。改为：
    优先重试 ``lwa update``（经自启动单元协调重启，保留自启状态）；确需
    off/on 时明确说明其副作用。恢复自启必须**只恢复目标服务**（BUG-647）：
    全局 ``lwa autostart enable`` 会启用全部已安装单元，可能顺带开启原本
    停用的其他服务，故指引用带 ``--service`` 的范围恢复并先核对原状态。
    """
    return (
        "可优先重试 `lwa update`（经自启动单元协调重启，保留自启状态）；"
        f"若改用 `lwa {service} off` 后 `lwa {service} on`，注意 off 会停用自启动，"
        f"完成后请先用 `lwa autostart status` 核对原状态，仅恢复本服务用 "
        f"`lwa autostart enable --service {service}`"
        "（不带 --service 会启用全部已安装服务的自启动单元）"
    )


def restart_manager(ws: Workspace, config: Config, *, reconcile: bool = True) -> dict[str, Any]:
    """幂等重启管理页：仅当原本 running 时 stop→start（IMP-059 升级为三态）。

    三态语义（059.02）：

    * running → 重启（BUG-191 协调 + BUG-451 版本校验，行为不变）；
    * enabled=true 且未运行 → **拉起**，报告标注「意外未运行（中断约 X），已恢复」；
      IMP-064.04：拉起前做熔断判定，连续失败 ≥3 次/24h 内跳过并明示；
    * enabled=false → 跳过，文案不变（"原本未运行，跳过重启"）。

    ``reconcile=False``（``--no-reconcile``）时回到纯观察态：未运行一律跳过。
    IMP-064.03：stop 全部走内部原语 ``stop_manager_internal``（不写
    ``enabled=False``）；用户级 ``off`` 仍走 ``stop_manager``。
    """
    from local_webpage_access.cli._common import (
        coordinated_autostart_restart,
        coordinated_autostart_start,
    )
    from local_webpage_access.manager_service import (
        is_running,
        read_state as read_manager_state,
        start_manager,
        stop_manager_internal,
    )
    from local_webpage_access.service_intent import (
        INTENT_ENABLED,
        service_intent,
    )
    from local_webpage_access.version_info import display_version

    was_running = is_running(ws, config)
    if not was_running:
        if not reconcile or service_intent(ws, config).manager != INTENT_ENABLED:
            return {"wasRunning": False, "pid": None, "message": "管理页原本未运行，跳过重启"}
        # IMP-064.04：熔断判定——连续失败 ≥3 次且 24h 内则跳过自动拉起
        circuit = _reconcile_circuit_blocked("manager", ws, read_manager_state)
        if circuit is not None:
            return {"wasRunning": False, "reconciled": False, "circuitBlocked": True,
                    "pid": None, "message": circuit}
        # IMP-059：enabled 但意外未运行 → 拉起并标注（不掩盖事实）
        down_since, down_note = _down_since_fields("manager", ws)
        note, _ok, managed = coordinated_autostart_start(ws, "manager")
        if managed:
            ok, actual = verify_manager_version(config)
            if not ok:
                coordinated_autostart_start(ws, "manager")
                ok, actual = verify_manager_version(config)
            if not ok:
                raise RuntimeError(
                    f"管理页拉起后版本不一致：期望 {display_version()}，"
                    f"实际 {actual or '未知'}；{_off_on_recovery_hint('manager')}"
                )
            msg = f"管理页意外未运行{down_note}，已恢复（{note or '通过自启动单元拉起'}）"
            if actual:
                msg = f"{msg}（version={actual}）"
            return {
                "wasRunning": False,
                "reconciled": True,
                "unexpectedDown": True,
                "downSince": _down_since_iso(down_since),
                "pid": None,
                "version": actual,
                "message": msg,
            }
        pid = start_manager(ws, config, source="reconcile")
        ok, actual = verify_manager_version(config)
        if not ok:
            # IMP-064.03：版本不一致二次停止走内部原语，不写 enabled=False
            if not stop_manager_internal(ws):
                raise RuntimeError(
                    f"管理页版本不一致（实际 {actual or '未知'}）且二次停止失败；"
                    f"期望 {display_version()}"
                )
            pid = start_manager(ws, config, source="reconcile")
            ok, actual = verify_manager_version(config)
        if not ok:
            raise RuntimeError(
                f"管理页拉起后版本不一致：期望 {display_version()}，"
                f"实际 {actual or '未知'}；{_off_on_recovery_hint('manager')}"
            )
        return {
            "wasRunning": False,
            "reconciled": True,
            "unexpectedDown": True,
            "downSince": _down_since_iso(down_since),
            "pid": pid,
            "version": actual,
            "message": f"管理页意外未运行{down_note}，已恢复（pid={pid}）",
        }
    # BUG-191：自启动在管时交监督器重启（单一进程），否则 stop 杀掉后被
    # KeepAlive/Restart 立即拉回、再与 start_manager 的 detached spawn 抢状态。
    note, _ok, managed = coordinated_autostart_restart(ws, "manager")
    if managed:
        ok, actual = verify_manager_version(config)
        if not ok:
            # 监督器已拉起一次仍不对：再协调重启一次
            coordinated_autostart_restart(ws, "manager")
            ok, actual = verify_manager_version(config)
        if not ok:
            from local_webpage_access.autostart import manager_lock_holder_is_orphaned

            if manager_lock_holder_is_orphaned(ws):
                if not stop_manager_internal(ws):
                    raise RuntimeError(
                        "管理页旧进程已脱离 launchd 监管，但内部停止失败；"
                        + _off_on_recovery_hint("manager")
                    )
                note, _ok, managed = coordinated_autostart_start(ws, "manager")
                if not managed:
                    raise RuntimeError(
                        "已停止脱离 launchd 监管的旧管理页，但自启动单元未能接管拉起；"
                        + _off_on_recovery_hint("manager")
                    )
                ok, actual = verify_manager_version(config)
                if ok:
                    note = f"已清理脱离 launchd 监管的旧管理页；{note or '已通过自启动拉起'}"
        if not ok:
            raise RuntimeError(
                f"管理页自启动重启后版本不一致：期望 {display_version()}，"
                f"实际 {actual or '未知'}；{_off_on_recovery_hint('manager')}"
            )
        msg = note or "管理页已通过自启动重启"
        if actual:
            msg = f"{msg}（version={actual}）"
        return {
            "wasRunning": True,
            "pid": None,
            "version": actual,
            "message": msg,
        }
    # BUG-192：stop 失败不得报成重启成功（旧进程仍在跑）；抛错由 run_update 标 failed。
    # IMP-064.03：内部停止原语——不写 enabled=False，意图由 start 成败决定。
    if not stop_manager_internal(ws):
        raise RuntimeError(
            "管理页停止失败（旧进程可能仍在运行），已跳过重启；"
            + _off_on_recovery_hint("manager")
        )
    pid = start_manager(ws, config, source="update-restart")
    ok, actual = verify_manager_version(config)
    if not ok:
        # IMP-064.03：版本不一致二次停止走内部原语，不写 enabled=False
        if not stop_manager_internal(ws):
            raise RuntimeError(
                f"管理页版本不一致（实际 {actual or '未知'}）且二次停止失败；"
                f"期望 {display_version()}"
            )
        pid = start_manager(ws, config, source="update-restart")
        ok, actual = verify_manager_version(config)
    if not ok:
        raise RuntimeError(
            f"管理页重启后版本不一致：期望 {display_version()}，"
            f"实际 {actual or '未知'}；{_off_on_recovery_hint('manager')}"
        )
    ver_note = f", version={actual}" if actual else ""
    return {
        "wasRunning": True,
        "pid": pid,
        "version": actual,
        "message": f"管理页已重启（pid={pid}{ver_note}）",
    }


def restart_daemon(ws: Workspace, config: Config, *, reconcile: bool = True) -> dict[str, Any]:
    """幂等重启 daemon：running 才 stop→start；IMP-059 三态 reconcile。

    enabled=true 且未运行 → 拉起并标注「意外未运行（中断约 X），已恢复」
    （IMP-064.04：拉起前熔断判定，连续失败 ≥3 次/24h 内跳过并明示）；
    enabled=false / ``--no-reconcile`` → 跳过（文案不变）。
    IMP-064.03：stop 走内部原语 ``stop_daemon_internal``（SIGTERM，不写
    ``enabled=False``）。
    """
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access.cli._common import (
        coordinated_autostart_restart,
        coordinated_autostart_start,
    )
    from local_webpage_access.service_intent import INTENT_ENABLED, service_intent

    was_running = daemon_mod.is_running(ws)
    if not was_running:
        if not reconcile or service_intent(ws, config).daemon != INTENT_ENABLED:
            return {"wasRunning": False, "pid": None, "message": "daemon 原本未运行，跳过重启"}
        # IMP-064.04：熔断判定
        circuit = _reconcile_circuit_blocked("daemon", ws, daemon_mod.read_state)
        if circuit is not None:
            return {"wasRunning": False, "reconciled": False, "circuitBlocked": True,
                    "pid": None, "message": circuit}
        down_since, down_note = _down_since_fields("daemon", ws)
        note, _ok, managed = coordinated_autostart_start(ws, "daemon")
        if managed:
            return {
                "wasRunning": False,
                "reconciled": True,
                "unexpectedDown": True,
                "downSince": _down_since_iso(down_since),
                "pid": None,
                "message": f"daemon 意外未运行{down_note}，已恢复（{note or '通过自启动单元拉起'}）",
            }
        pid = daemon_mod.start_daemon(ws, config, source="reconcile")
        return {
            "wasRunning": False,
            "reconciled": True,
            "unexpectedDown": True,
            "downSince": _down_since_iso(down_since),
            "pid": pid,
            "message": f"daemon 意外未运行{down_note}，已恢复（pid={pid}）",
        }
    # BUG-191：自启动在管时交监督器重启，避免 KeepAlive/Restart 拉回 + detached 抢锁
    # 产生重复 watcher（叠加 BUG-173）。
    note, _ok, managed = coordinated_autostart_restart(ws, "daemon")
    if managed:
        return {
            "wasRunning": True,
            "pid": None,
            "message": note or "daemon 已通过自启动重启",
        }
    # BUG-192：stop 失败不得报成重启成功（旧进程/锁仍在，重复 watcher 风险）。
    # IMP-064.03：内部停止原语——SIGTERM 终止，不写 enabled=False。
    if not daemon_mod.stop_daemon_internal(ws):
        raise RuntimeError(
            "daemon 停止失败（pid 仍存活），已跳过重启；"
            + _off_on_recovery_hint("daemon")
        )
    pid = daemon_mod.start_daemon(ws, config, source="update-restart")
    return {"wasRunning": True, "pid": pid, "message": f"daemon 已重启（pid={pid}）"}


def restart_gateway(ws: Workspace, config: Config, *, reconcile: bool = True) -> dict[str, Any]:
    """幂等重启 Caddy Gateway：仅对已运行的 Caddy 执行重启；IMP-059 三态 reconcile。

    自启动监督器在管时由监督器重启/拉起 gateway_service，确保升级后的监督与能力缓存
    刷新逻辑生效；未托管时 stop→start / detached start。enabled=false（或
    ``staticGateway!=caddy``）跳过，文案不变。
    """
    from local_webpage_access.cli._common import (
        coordinated_autostart_restart,
        coordinated_autostart_start,
    )
    from local_webpage_access.gateway_service import (
        is_gateway_running,
        read_state as read_gateway_state,
        start_gateway,
        stop_gateway_internal,
    )
    from local_webpage_access.service_intent import INTENT_ENABLED, service_intent

    if config.staticGateway != "caddy":
        return {
            "wasRunning": False,
            "pid": None,
            "message": f"staticGateway={config.staticGateway}，无需重启 Caddy Gateway",
        }
    if not is_gateway_running(ws, config):
        if not reconcile or service_intent(ws, config).gateway != INTENT_ENABLED:
            return {
                "wasRunning": False,
                "pid": None,
                "message": "Gateway 原本未运行，跳过重启",
            }
        # IMP-064.04：熔断判定
        circuit = _reconcile_circuit_blocked("gateway", ws, read_gateway_state)
        if circuit is not None:
            return {"wasRunning": False, "reconciled": False, "circuitBlocked": True,
                    "pid": None, "message": circuit}
        down_since, down_note = _down_since_fields("gateway", ws)
        note, ok, managed = coordinated_autostart_start(ws, "gateway")
        if managed:
            if not ok:
                raise RuntimeError(note or "Gateway 自启动监督器拉起失败")
            return {
                "wasRunning": False,
                "reconciled": True,
                "unexpectedDown": True,
                "downSince": _down_since_iso(down_since),
                "pid": None,
                "message": f"Gateway 意外未运行{down_note}，已恢复（{note or '通过自启动单元拉起'}）",
            }
        pid = start_gateway(ws, config, source="reconcile")
        return {
            "wasRunning": False,
            "reconciled": True,
            "unexpectedDown": True,
            "downSince": _down_since_iso(down_since),
            "pid": pid,
            "message": f"Gateway 意外未运行{down_note}，已恢复（pid={pid}）",
        }

    note, ok, managed = coordinated_autostart_restart(ws, "gateway")
    if managed:
        if not ok:
            raise RuntimeError(note or "Gateway 自启动监督器重启失败")
        return {
            "wasRunning": True,
            "pid": None,
            "message": note or "Gateway 已通过自启动重启",
        }
    # IMP-064.03：内部停止原语——不写 enabled=False，意图由 start 成败决定。
    if not stop_gateway_internal(ws, config):
        raise RuntimeError(
            "Gateway 停止失败（Caddy master 可能仍在运行），已跳过重启；"
            + _off_on_recovery_hint("gateway")
        )
    pid = start_gateway(ws, config, source="update-restart")
    return {"wasRunning": True, "pid": pid, "message": f"Gateway 已重启（pid={pid}）"}


def restart_instances(ws: Workspace, config: Config, registry: Registry) -> dict[str, Any]:
    """逐个重启 running/stopped/failed 实例，跳过 building/queued/pending。

    每个实例独立失败不中断后续；返回 ``{"restarted": [...], "skipped": [...], "failed": {...}}``。
    """
    from local_webpage_access.lifecycle import restart_instance

    restarted: list[str] = []
    skipped: list[str] = []
    failed: dict[str, str] = {}
    for row in registry.list_instances():
        iid = row["id"]
        status = row.get("status") or ""
        if status not in _RESTARTABLE_STATUSES:
            skipped.append(f"{iid}（{status}）")
            continue
        try:
            restart_instance(ws, config, registry, iid)
            restarted.append(iid)
        except Exception as exc:  # noqa: BLE001 — 单实例失败不中断后续
            failed[iid] = str(exc)[:200]
            log.warning("重启实例 %s 失败：%s", iid, exc)
    return {"restarted": restarted, "skipped": skipped, "failed": failed}


def run_doctor_check(ws: Workspace, config: Config) -> str:
    """跑基础 doctor，并在 Full 档位核验合并后的能力缓存。

    Full 报告会合并 manager/daemon/gateway 的新鲜缓存且校验对应角色仍存活；
    任一能力未就绪都让 update 的 doctor 步骤失败，避免基础环境检查全绿但
    ``gatewayAccess=unknown`` 的假通过。
    """
    from local_webpage_access.capability import (
        collect_capability_report,
        resolve_profile_name,
    )
    from local_webpage_access.doctor import run_doctor

    report = run_doctor(ws, config)
    profile = resolve_profile_name(config.profile, ws.root)
    if profile == "full":
        capability = collect_capability_report(
            workspace_root=ws.root,
            profile="full",
            role="cli",
            include_backend_cached=True,
        )
        if capability.overall != "ready":
            raise RuntimeError(
                "Full 能力验收未就绪："
                f"overall={capability.overall}, "
                f"managerDockerAccess={capability.manager_docker_access}, "
                f"daemonDockerAccess={capability.daemon_docker_access}, "
                f"gatewayAccess={capability.gateway_access}"
                + (f"；建议：{capability.action}" if capability.action else "")
            )
    return report.overall


# ---- 主流程 ----------------------------------------------------------------


def run_update(
    workspace: Workspace,
    config: Config,
    registry: Registry | None,
    *,
    options: UpdateOptions,
) -> UpdateReport:
    """编排 ``lwa update`` 全流程（IMP-008.02）。

    ``registry`` 允许为 ``None``：仅 dry-run 调用方使用（BUG-530 零写入——
    dry-run 分支在触碰 registry 前即返回）；非 dry-run 传 ``None`` 直接报错。

    每步独立捕获异常写入 :class:`StepResult`，**不中断后续步骤**；
    ``options.dry_run`` 为真时只做识别与计划展示，不执行任何变更。
    """
    from local_webpage_access.version_info import resolve_version

    version_before = resolve_version()
    report = UpdateReport(
        workspace=str(workspace.root),
        repo=None,
        version_before=version_before,
        version_after=version_before,
    )

    # ---- 1. 识别 repo ----
    try:
        repo = locate_repo(options.repo)
        report.repo = str(repo) if repo else None
        if options.skip_pip:
            report.steps.append(StepResult("pip", "skipped", "已通过 --skip-pip 跳过"))
        elif repo is None:
            report.steps.append(
                StepResult(
                    "pip",
                    "skipped",
                    "未识别到 lwa 源码根（editable 安装 / git 根 / --repo）；"
                    "如已手动安装可用 --skip-pip",
                )
            )
        else:
            report.steps.append(StepResult("pip", "pending", str(repo)))
    except FileNotFoundError as exc:
        report.repo = options.repo
        report.steps.append(StepResult("pip", "failed", str(exc)))

    # dry-run：到此为止，只展示计划
    if options.dry_run:
        # 把 pending 的 pip 标记为 skipped（dry-run 不执行）
        for s in report.steps:
            if s.status == "pending":
                s.status = "skipped"
                s.message = f"[dry-run] 将执行：{s.message}"
        # issue #27：计划里预检 pip 缺失风险（只读探测，不违反零写入），
        # 让用户在真正升级前先 ensurepip，避免「快进了代码、环境没跟上」
        dry_pip = report.step("pip")
        if dry_pip is not None and "[dry-run] 将执行" in dry_pip.message:
            pip_issue = pip_missing_preflight()
            if pip_issue is not None:
                dry_pip.status = "warning"
                dry_pip.message = f"[dry-run] {pip_issue}"
        report.steps.append(StepResult("syncSkills", "skipped", "[dry-run] 计划同步 skills/"))
        if options.sync_templates:
            report.steps.append(
                StepResult("syncTemplates", "skipped", "[dry-run] 计划同步 templates/")
            )
        if options.restart_manager:
            report.steps.append(
                StepResult("restartManager", "skipped", "[dry-run] 计划重启管理页（若原本运行）")
            )
        if options.restart_daemon:
            report.steps.append(
                StepResult("restartDaemon", "skipped", "[dry-run] 计划重启 daemon（若原本运行）")
            )
        if options.restart_gateway:
            report.steps.append(
                StepResult("restartGateway", "skipped", "[dry-run] 计划重启 Gateway（若原本运行）")
            )
        if options.restart_instances:
            report.steps.append(
                StepResult("restartInstances", "skipped", "[dry-run] 计划重启可重启实例")
            )
        report.steps.append(StepResult("accessRefresh", "skipped", "[dry-run] 计划刷新访问地址"))
        if options.review_access:
            report.steps.append(StepResult("accessReview", "skipped", "[dry-run] 计划轻量访问复核"))
        if options.run_doctor:
            report.steps.append(StepResult("doctor", "skipped", "[dry-run] 计划运行 lwa doctor"))
        return report

    # ---- 2. pip install -e . ----
    pip_step = report.step("pip")
    if pip_step and pip_step.status == "pending":
        try:
            summary = run_pip_install(Path(pip_step.message))
            pip_step.status = "ok"
            pip_step.message = summary
            # 清版本缓存，让 version_after 反映新代码
            resolve_version.cache_clear()
        except Exception as exc:  # noqa: BLE001
            pip_step.status = "failed"
            pip_step.message = str(exc)

    if registry is None:
        raise ValueError("非 dry-run update 需要已打开的 registry")
    _run_runtime_phase(workspace, config, registry, options, report)
    return report


def _run_runtime_phase(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    options: UpdateOptions,
    report: UpdateReport,
) -> None:
    """Runtime 后半段：skills/templates → migrate → 重启 → access → doctor。

    IMP-063：旧进程改了自身源码（HEAD 变化）后**不得**继续执行本段——它依赖
    新 schema/新函数；必须由新解释器接力执行（continuation）。HEAD 未变化的
    内联路径与 continuation 共用本函数。
    """
    from local_webpage_access.version_info import resolve_version

    # W09-11：恢复态工作区禁止任何 update 运行时动作（技能/配置迁移/重启/路由重写/access）。
    blocked = workspace_update_guard(workspace.root)
    if blocked:
        report.steps.append(StepResult("workspaceState", "failed", blocked))
        report.version_after = resolve_version()
        return

    # 实际执行升级/刷新后立即失效旧的远端版本探测缓存，避免 doctor 短期命中升级前的滞后缓存。
    from local_webpage_access.doctor import invalidate_version_check_cache

    invalidate_version_check_cache(workspace)

    # ---- 3. 同步 skills ----
    if options.sync_skills:
        try:
            added, updated, skipped = sync_skills(workspace)
            report.steps.append(
                StepResult(
                    "syncSkills",
                    "ok",
                    f"新增 {len(added)}，更新 {len(updated)}，未变 {len(skipped)}",
                    extra={"added": len(added), "updated": len(updated)},
                )
            )
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("syncSkills", "failed", str(exc)))

    # ---- 4. 同步 templates（默认关）----
    if options.sync_templates:
        try:
            added, updated, skipped = sync_templates(workspace)
            report.steps.append(
                StepResult(
                    "syncTemplates",
                    "ok",
                    f"新增 {len(added)}，更新 {len(updated)}，未变 {len(skipped)}",
                    extra={"added": len(added), "updated": len(updated)},
                )
            )
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("syncTemplates", "failed", str(exc)))

    # ---- 5. 配置缺省字段补齐 ----
    try:
        # BUG-357：pip 后须在新进程迁移，否则旧 Config 类漏补新字段
        missing, written = run_migrate_config_defaults(workspace)
        if missing:
            # 未写回时列表末尾带「未写回：原因」说明，不能仍报成「已补齐」。
            notes = [item for item in missing if item.startswith(_MIGRATE_NOTE_PREFIX)]
            keys = [item for item in missing if not item.startswith(_MIGRATE_NOTE_PREFIX)]
            if written:
                message = f"补齐 {len(missing)} 个缺失字段：{', '.join(missing)}"
            else:
                message = "；".join(
                    [*notes, f"原文件保持不变；待补齐字段：{', '.join(keys)}"]
                )
            report.steps.append(
                StepResult(
                    "migrateConfig",
                    "ok" if written else "skipped",
                    message,
                    extra={"missing": missing, "written": written},
                )
            )
    except Exception as exc:  # noqa: BLE001
        report.steps.append(StepResult("migrateConfig", "failed", str(exc)))

    # ---- 6. 重启 manager（先等导入空闲，避免打断进行中的导入）----
    if options.restart_manager or options.restart_daemon:
        try:
            waited = wait_until_import_idle(workspace, timeout=DEFAULT_IDLE_WAIT)
            if waited >= 0.05:
                report.steps.append(
                    StepResult(
                        "waitImportIdle",
                        "ok",
                        f"等待导入完成 {waited:.1f}s",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            # 超时则跳过重启，避免强杀导入中的 manager/daemon
            msg = str(exc)
            if options.restart_manager:
                report.steps.append(
                    StepResult(
                        "restartManager",
                        "failed",
                        f"{msg}（已跳过重启管理页；pip 可能已更新）",
                    )
                )
            if options.restart_daemon:
                report.steps.append(
                    StepResult(
                        "restartDaemon",
                        "failed",
                        f"{msg}（已跳过重启 daemon；pip 可能已更新）",
                    )
                )
            import dataclasses

            options = dataclasses.replace(options, restart_manager=False, restart_daemon=False)

    manager_restarted = False
    if options.restart_manager:
        try:
            info = restart_manager(workspace, config, reconcile=options.reconcile_services)
            status = "ok" if (info.get("wasRunning") or info.get("reconciled")) else "skipped"
            manager_restarted = status == "ok"
            report.steps.append(StepResult("restartManager", status, info["message"], extra=info))
            if info["pid"]:
                report.manager_url = f"http://127.0.0.1:{config.managerPort}/"
        except Exception as exc:  # noqa: BLE001
            report.steps.append(
                StepResult(
                    "restartManager",
                    "failed",
                    f"{exc}（pip 已更新；排查 run/manager.json 与 logs/manager.log；{_off_on_recovery_hint('manager')}）",
                )
            )

    # ---- 7. 重启 daemon ----
    daemon_restarted = False
    if options.restart_daemon:
        try:
            info = restart_daemon(workspace, config, reconcile=options.reconcile_services)
            status = "ok" if (info.get("wasRunning") or info.get("reconciled")) else "skipped"
            daemon_restarted = status == "ok"
            report.steps.append(StepResult("restartDaemon", status, info["message"], extra=info))
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("restartDaemon", "failed", str(exc)))

    # ---- 7.9 S1-01：重写存量别名片段（旧 redir 首参被 Caddy 当匹配器，N1）----
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        # W09-11：新模型路由由可见范围编译器生成，禁止旧别名片段重写覆盖新路由。
        report.steps.append(
            StepResult(
                "rewriteAliasFragments",
                "skipped",
                "新可见范围模型工作区跳过旧别名片段重写",
            )
        )
    else:
        try:
            from local_webpage_access.gateway_switch import rewrite_alias_fragments

            rewritten = rewrite_alias_fragments(workspace, registry, config)
            report.steps.append(
                StepResult(
                    "rewriteAliasFragments",
                    "ok" if rewritten else "skipped",
                    f"重写 {len(rewritten)} 个别名片段" if rewritten else "别名片段已是最新",
                    extra={"instances": rewritten},
                )
            )
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("rewriteAliasFragments", "failed", str(exc)))

    # ---- 8. 重启 Gateway ----
    gateway_restarted = False
    if options.restart_gateway:
        try:
            info = restart_gateway(workspace, config, reconcile=options.reconcile_services)
            status = "ok" if (info.get("wasRunning") or info.get("reconciled")) else "skipped"
            gateway_restarted = status == "ok"
            report.steps.append(StepResult("restartGateway", status, info["message"], extra=info))
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("restartGateway", "failed", str(exc)))

    # ---- 9. 重启实例（默认关）----
    if options.restart_instances:
        try:
            info = restart_instances(workspace, config, registry)
            n_fail = len(info["failed"])
            report.steps.append(
                StepResult(
                    "restartInstances",
                    "failed" if n_fail else "ok",
                    f"重启 {len(info['restarted'])}，跳过 {len(info['skipped'])}"
                    + (f"，失败 {n_fail}" if n_fail else ""),
                    extra=info,
                )
            )
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("restartInstances", "failed", str(exc)))

    # ---- 9.2 issue #5：重启后等就绪再做 access/doctor 自检 ----
    # stop->start 后立即探测会把「服务还在绑端口/加载配置」的瞬态当成 FAIL；
    # 轮询等待（复用实例探针的思路），超时降级为 warning 并提示复检（L3/L7）。
    # BUG-1056：此前直接看重启开关，daemon/gateway 的 skipped 之后仍白等 30s。
    # 只等**本次实际重启/拉起**的服务：原本未运行、显式关闭、无需重启（如
    # staticGateway=builtin）或重启失败的服务不纳入——它们不会「即将就绪」，
    # 等满 30s 只会白等并误报 warning（失败已由各自的 restart 步骤报告）。
    wait_names: list[str] = []
    if daemon_restarted:
        wait_names.append("daemon")
    if gateway_restarted:
        wait_names.append("gateway")
    if manager_restarted:
        # issue #32 取舍：manager 实际被重启/拉起过才纳入就绪等待——显式关闭、
        # 熔断跳过或原本未运行的 manager 不阻塞 update；就绪判定区分本工作区。
        wait_names.append("manager")
    if wait_names:
        ready, waited, pending = _wait_services_ready(workspace, config, names=wait_names)
        if ready:
            report.steps.append(
                StepResult("waitReady", "ok", f"等待服务就绪 {waited:.1f}s（{', '.join(wait_names)}）")
            )
        else:
            report.steps.append(
                StepResult(
                    "waitReady",
                    "warning",
                    f"等待 {waited:.0f}s 后仍未就绪：{', '.join(pending)}；"
                    "后续 access/doctor 可能报瞬时失败，稍后请 lwa doctor 复核（issue #5）",
                )
            )

    # ---- 9.25 CHK-280 纵深：网关重启后断言 admin 端口单 master ----
    # 双 master 存活期间探活/waitReady/doctor 都通过（两 master 都健康），故障
    # 延迟 11.5 分钟才显形——update 自检必须显式数一遍监听 PID 才能当场发现。
    if options.restart_gateway:
        report.steps.append(_check_single_caddy_master(workspace, config))

    # ---- 9.5 IMP-038：后台重启后再 refresh；review 单独走防抖（DEV-114）----
    from local_webpage_access.access_workflow import (
        DEFAULT_ACCESS_LOCK_TIMEOUT,
        review_access_with_debounce,
        run_access_pass,
    )

    access = run_access_pass(
        workspace,
        config,
        registry,
        review=False,
        dry_run=False,
        refresh_lock_timeout=DEFAULT_ACCESS_LOCK_TIMEOUT,
    )
    if access.refresh_error:
        report.steps.append(StepResult("accessRefresh", "failed", access.refresh_error))
    elif access.refresh is not None:
        refreshed = access.refresh
        message = (
            f"LAN IP={refreshed.lan_ip or '(无)'}，"
            f"刷新 {len(refreshed.refreshed)}，漂移 {refreshed.drifted_count}"
        )
        if refreshed.lock_retries:
            message += f"，锁重试 {refreshed.lock_retries} 次/{refreshed.lock_waited:.1f}s"
        if refreshed.lock_skipped:
            reason = "LAN 策略已变化，待刷新" if refreshed.lan_reason == "policy_changed" else "仍被占用"
            message += (
                f"；部分完成，{reason}：" + ", ".join(refreshed.lock_skipped)
                + "；请在实例操作结束后运行 lwa access refresh"
            )
        report.steps.append(
            StepResult(
                "accessRefresh",
                "warning" if refreshed.lock_skipped else "ok",
                message,
                extra={"accessRefresh": refreshed.to_dict()},
            )
        )
    else:
        report.steps.append(StepResult("accessRefresh", "skipped", "未执行访问地址刷新"))

    # DEV-114：重启后实例有启动窗口，立即探活会把「还没就绪」误报 FAIL。
    # review 在 0.5/1/2/4s 防抖重试（ACCESS_REVIEW_DEBOUNCE_DELAYS），任一次
    # 通过即算通过；全部失败按原语义报 FAIL（不掩盖真故障）。
    debounced_review = None
    if options.review_access:
        debounced_review = review_access_with_debounce(workspace, config, registry)
        access.review = debounced_review.review
        access.review_error = debounced_review.review_error

    if options.review_access:
        if debounced_review is None or debounced_review.review_error:
            err = debounced_review.review_error if debounced_review else None
            report.steps.append(
                StepResult("accessReview", "failed", err or "未执行访问复核")
            )
        elif debounced_review.review is not None:
            overall = debounced_review.review.overall.upper()
            passed = debounced_review.passed_on_attempt
            if passed is not None and passed > 1:
                message = (
                    f"总体：{overall}"
                    f"（第 {passed} 次防抖重试后通过，启动窗口已吸收）"
                )
            elif passed is None:
                message = (
                    f"总体：{overall}"
                    f"（防抖重试 {debounced_review.attempts} 次后仍失败，"
                    f"请 lwa doctor 复核）"
                )
            else:
                message = f"总体：{overall}"
            report.steps.append(
                StepResult(
                    "accessReview",
                    "ok",
                    message,
                    extra={
                        "accessReview": debounced_review.review.to_dict(),
                        "accessReviewAttempts": debounced_review.attempts,
                        "accessReviewPassedOnAttempt": passed,
                    },
                )
            )
        else:
            report.steps.append(StepResult("accessReview", "skipped", "未执行访问复核"))
    else:
        report.steps.append(StepResult("accessReview", "skipped", "已通过 --no-review-access 跳过"))

    # ---- 10. doctor / Full 能力缓存验收 ----
    if options.run_doctor:
        try:
            report.doctor_status = run_doctor_check(workspace, config)
            report.steps.append(StepResult("doctor", "ok", f"总体：{report.doctor_status.upper()}"))
        except Exception as exc:  # noqa: BLE001
            report.steps.append(StepResult("doctor", "failed", str(exc)))

    # ---- 版本收尾 ----
    report.version_after = resolve_version()


def format_report(report: UpdateReport) -> str:
    """人可读的 ``lwa update`` 摘要（供 CLI 输出）。"""
    lines: list[str] = []
    lines.append("── lwa update ──")
    lines.append(f"  工作区     {report.workspace}")
    lines.append(f"  源码根     {report.repo or '（未识别）'}")
    if report.version_before != report.version_after:
        lines.append(f"  版本       {report.version_before} → {report.version_after}")
    else:
        lines.append(f"  版本       {report.version_after}")
    lines.append("")
    lines.append("── 步骤 ──")
    for s in report.steps:
        icon = {"ok": "✓", "failed": "✗", "warning": "!", "skipped": "·", "pending": "…"}.get(
            s.status, "?"
        )
        lines.append(f"  {icon} {s.name:<18} {s.message}")
    if report.manager_url:
        lines.append("")
        lines.append(f"  管理页     {report.manager_url}")
    if report.has_failures:
        lines.append("")
        lines.append("  存在失败步骤，详见上方 ✗ 行；退出码非零。")
    elif report.has_warnings:
        lines.append("")
        lines.append("  存在 warning 步骤（详见上方 ! 行）；整体仍视为成功。")
    return "\n".join(lines)


__all__ = [
    "UpdateOptions",
    "StepResult",
    "UpdateReport",
    "PipMissingError",
    "locate_repo",
    "run_pip_install",
    "pip_module_missing",
    "pip_missing_preflight",
    "sync_skills",
    "sync_templates",
    "migrate_config_defaults",
    "run_migrate_config_defaults",
    "restart_manager",
    "verify_manager_version",
    "restart_daemon",
    "restart_gateway",
    "restart_instances",
    "run_doctor_check",
    "run_update",
    "format_report",
    "wait_until_import_idle",
]
