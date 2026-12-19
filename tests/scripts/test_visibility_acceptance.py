"""W12.01：32 个有效 A 场景与 X01–X15 的本地证据映射、缺口与文档一致性测试。

本测试不把缺少真实 LAN/Tailscale/公网/Windows/WSL/Docker/浏览器的环境标为通过：
每条场景分别记录本地自动化证据、本地状态与尚未验证的环境。后续实机复核应补充
独立证据文件后再更新对应条目的 missing_environment/overall_status。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform as platform_module
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "tests" / "scripts"
CHECKPOINT_DIR = ROOT / "design" / "5-checkpoints" / "2026-12-19-w12-unified"
CHECKPOINT_FILES = (
    "REPORT.md",
    "summary.json",
    "results.tsv",
    "acceptance-evidence.xml",
    "SHA256SUMS",
)
OPEN_BUG_STATUSES = frozenset({"待修复", "待办", "进行中"})
_CLOSED_BUG_STATUSES = frozenset({"已修复", "已完成", "已关闭"})
_W10_W12_RE = re.compile(r"(?<![A-Za-z0-9])W(?:10|11|12)(?![0-9])")
_BUG_LEDGER_ROW_RE = re.compile(
    r"^\|\s*(BUG-\d+)\s*\|\s*([^|]+?)\s*\|\s*(.*?)\s*\|"
    r"\s*(\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?|-)\s*\|"
    r"\s*(\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?|-)\s*\|"
    r"\s*([^|]+?)\s*\|\s*(.*)\|\s*$"
)

VALID_A_IDS = [
    *[f"A{i:02d}" for i in range(1, 28)],
    *[f"A{i:02d}" for i in range(29, 34)],
]
VALID_X_IDS = [f"X{i:02d}" for i in range(1, 16)]


def _ev(file: str, *nodes: str) -> list[str]:
    return [f"tests/scripts/{file}::{node}" for node in nodes]


# 本地证据映射；local_status:
# - local_pass: 本地自动化覆盖该场景核心可验证行为（不代表真实远端环境已验）
# - partial: 仅覆盖部分规则/服务层，仍有关键本地或实机路径未验证
SCENARIOS: dict[str, dict] = {
    "A01": {
        "title": "新工作区默认仅本机管理",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_new_workspace_config_defaults_loopback_and_legacy_example_unchanged",
            "test_run_manager_foreground_loopback_without_tls_and_rejects_override",
        ) + _ev(
            "test_visibility_manager.py",
            "test_local_scope_allows_direct_loopback_but_not_gateway_forwarded_or_wsl",
        ),
        "missing_environment": ["真实 LAN 设备", "独立 Tailscale 设备", "公网观察点"],
    },
    "A02": {
        "title": "新模型 --host 省略/回环/非法值校验",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_resolve_manager_bind_new_model_vs_legacy",
            "test_run_manager_foreground_loopback_without_tls_and_rejects_override",
            "test_background_manager_writes_loopback_host_before_spawn",
        ),
        "missing_environment": ["真实服务自启跨重启复核"],
    },
    "A03": {
        "title": "Host/Origin/来源与 Agent 边界",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_lan_scope_checks_cidr_host_origin_and_token",
            "test_manager_api_enforces_visibility_scope_for_health_and_assets",
        ) + _ev(
            "test_visibility_manager.py",
            "test_agent_visibility_redacted_preview_and_trusted_confirmation_gate",
        ),
        "missing_environment": ["真实浏览器跨源/键盘操作复核"],
    },
    "A04": {
        "title": "外部代理回环连接公网专用入口仅命中公开路由",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_gateway.py",
            "test_route_conflicts_and_scope_isolation_render",
            "test_workspace_plan_compiles_private_and_public_entries",
        ) + _ev(
            "test_visibility_private.py",
            "test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a04_a05_real_isolated_caddy_public_dedicated_port_only_public_host",
        ),
        "missing_environment": ["真实外部代理/公网观察点", "真实公网直连专用入口"],
    },
    "A05": {
        "title": "同机普通客户端连接公网专用端口不获得管理权限",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_gateway.py",
            "test_route_conflicts_and_scope_isolation_render",
        ) + _ev(
            "test_visibility_manager.py",
            "test_tailscale_scope_requires_tailnet_source_and_verified_path",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a04_a05_real_isolated_caddy_public_dedicated_port_only_public_host",
        ),
        "missing_environment": [],
    },
    "A06": {
        "title": "工作区私有默认范围与 inbox 导入",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_import_sources_initial_private_default_ignores_package_public_claims",
            "test_daemon_inbox_uses_workspace_default_and_conflict_cannot_override",
        ) + _ev(
            "test_visibility_manager.py",
            "test_defaults_api_rejects_public_and_stale_digest",
        ),
        "missing_environment": [],
    },
    "A07": {
        "title": "出口激活时投递包声明 public 被忽略且不影响已有实例",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_import_sources_initial_private_default_ignores_package_public_claims",
        ) + _ev(
            "test_visibility_manager.py",
            "test_cli_import_visibility_private_and_rejects_public",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a07_enabled_outlet_inbox_public_claim_keeps_existing_and_new_routes_private",
        ),
        "missing_environment": [],
    },
    "A08": {
        "title": "builtin/网关缺失/端口直接映射残留报告",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_static_bind_and_builtin_restrictions",
            "test_builtin_start_binds_loopback_only",
            "test_compose_new_model_publish_loopback_and_reject_wildcard",
        ) + _ev(
            "test_visibility_public.py",
            "test_outlet_default_off_requires_capability_and_activates_empty",
        ),
        "missing_environment": ["真实 Docker 映射残留注入验证"],
    },
    "A09": {
        "title": "公网专用端口禁用/冲突/改号校验",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_port_purpose_validation_covers_reserved_roles_and_changed_ports",
            "test_listen_target_validation_for_direct_and_loopback",
        ) + _ev(
            "test_visibility_policy.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
        ),
        "missing_environment": [],
    },
    "A10": {
        "title": "空出口/未激活出口不公开应用",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_outlet_default_off_requires_capability_and_activates_empty",
            "test_preview_and_publish_direct_requires_mode_listen_confirmation",
        ),
        "missing_environment": ["真实浏览器界面复核"],
    },
    "A11": {
        "title": "管理页变更管理面范围预览/确认/恢复",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_management_change_preview_confirm_rollback_and_local_recovery",
        ) + _ev(
            "test_visibility_manager.py",
            "test_management_api_preview_confirm_stale_and_recovery",
            "test_cli_manager_visibility_preview_confirm_and_reject_public",
        ) + _ev(
            "test_visibility_status.py",
            "test_visibility_ui_state_machine_preview_confirm_no_implicit_write",
        ),
        "missing_environment": ["真实浏览器 + 独立 LAN 客户端操作复核"],
    },
    "A12": {
        "title": "仅允许一个 LAN 子网",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_lan_scope_checks_cidr_host_origin_and_token",
        ),
        "missing_environment": ["两个独立 LAN 真实设备"],
    },
    "A13": {
        "title": "Tailscale 离线/地址变化/恢复",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_tailscale_path_evidence_positive_and_failure_branches",
            "test_drift_reconciliation_revokes_only_affected_scope",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a13_tailscale_address_change_offline_and_recovery_keep_lan_route",
        ),
        "missing_environment": ["独立真实 Tailscale 节点"],
    },
    "A14": {
        "title": "管理页仅授权 Tailscale 远程访问",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_tailscale_scope_requires_tailnet_source_and_verified_path",
            "test_management_tls_requirements_refuse_plaintext_fallback",
            "test_certificate_inspection_validation_names_and_trust",
        ),
        "missing_environment": ["真实 Tailscale 设备与不信任 CA 客户端"],
    },
    "A15": {
        "title": "LAN 网卡/非法 CIDR/来源转发不可核实",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_linux_candidates_include_trusted_prefix_and_exclude_virtual",
            "test_macos_candidate_parses_netmask_without_guessing",
            "test_lan_cidr_validation_normalization_and_multi_network",
        ) + _ev(
            "test_visibility_manager.py",
            "test_local_scope_allows_direct_loopback_but_not_gateway_forwarded_or_wsl",
        ),
        "missing_environment": ["Windows/WSL 实机"],
    },
    "A16": {
        "title": "管理网关未启动或证书异常",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_management_tls_requirements_refuse_plaintext_fallback",
            "test_certificate_inspection_validation_names_and_trust",
            "test_manager_api_enforces_visibility_scope_for_health_and_assets",
        ),
        "missing_environment": ["真实浏览器 + 停止隔离网关实机复核"],
    },
    "A17": {
        "title": "IPv4 LAN 授权与双栈主机",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_listen_target_validation_for_direct_and_loopback",
        ) + _ev(
            "test_visibility_policy.py",
            "test_caddy_site_config_bind_placeholder_and_wildcard_rejection",
            "test_compose_new_model_publish_loopback_and_reject_wildcard",
        ),
        "missing_environment": ["真实双栈 LAN 与 Docker 映射"],
    },
    "A18": {
        "title": "Tailscale 地址归属可查但入站路径不明",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_tailscale_path_evidence_positive_and_failure_branches",
        ),
        "missing_environment": ["真实 Tailscale 节点路径对照"],
    },
    "A19": {
        "title": "相册同时开放 LAN 与 Tailscale 逐条授权撤回",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_drift_reconciliation_revokes_only_affected_scope",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a19_revoke_single_private_grant_preserves_other_route",
        ),
        "missing_environment": ["真实 LAN + Tailscale 双路径设备"],
    },
    "A20": {
        "title": "纯 IP 私网多个根路径应用无别名",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_root_path_port_uses_restricted_pool_not_forbidden_ports",
        ) + _ev(
            "test_visibility_gateway.py",
            "test_workspace_plan_compiles_private_and_public_entries",
            "test_real_private_root_routes_enforce_allowed_and_denied_sources",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a20_real_isolated_caddy_two_root_path_apps_keep_content_and_loopback",
        ),
        "missing_environment": ["真实 LAN 双样本访问"],
    },
    "A21": {
        "title": "同机混合部署四种范围全矩阵",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_gateway.py",
            "test_route_conflicts_and_scope_isolation_render",
        ) + _ev(
            "test_visibility_private.py",
            "test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access",
        ) + _ev(
            "test_visibility_status.py",
            "test_snapshot_distinguishes_effective_saved_unknown_retracted",
        ),
        "missing_environment": ["真实 LAN 设备", "Tailscale 设备", "公网观察点"],
    },
    "A22": {
        "title": "撤回发布/删除实例/复用别名检查旧入口",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_alias_retraction_supports_multiple_aliases_and_change_hook",
        ),
        "missing_environment": ["真实公网/外部代理旧映射复核"],
    },
    "A23": {
        "title": "公开实例换源/克隆/跨机恢复不自动指向新内容",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_public_instance_source_change_requires_two_confirmations_and_update_preserves_auth",
            "test_restore_clone_and_host_change_never_revive_public_grants",
        ),
        "missing_environment": ["真实跨机恢复环境"],
    },
    "A24": {
        "title": "上层代理独立域名/路径映射",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_two_instances_mixed_modes_and_single_revoke_preserve_other",
        ) + _ev(
            "test_visibility_public.py",
            "test_revoke_single_instance_keeps_private_and_other_instance",
        ),
        "missing_environment": ["真实外部 Caddy 双域名/路径样本", "真实浏览器"],
    },
    "A25": {
        "title": "公网隧道分享演示",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_loopback_mode_works_without_proxy_and_guide",
        ) + _ev(
            "test_visibility_public.py",
            "test_loopback_mode_guide_is_loopback_only_and_kept_available_without_proxy",
        ),
        "missing_environment": ["真实隧道平台与公网观察点（逐一验证后才可宣称支持）"],
    },
    "A26": {
        "title": "策略保存成功但网关重载失败",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_gateway.py",
            "test_reload_failure_rolls_back_without_restoring_revoked_route",
            "test_rollback_failure_marks_unknown_and_blocks_reuse",
        ) + _ev(
            "test_visibility_policy.py",
            "test_gateway_failure_and_verify_failure_keep_old_policy",
        ) + _ev(
            "test_visibility_status.py",
            "test_snapshot_distinguishes_effective_saved_unknown_retracted",
        ),
        "missing_environment": ["真实浏览器状态提示复核"],
    },
    "A27": {
        "title": "撤回后重启/回滚/长连接与缓存",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_restore_clone_and_host_change_never_revive_public_grants",
        ) + _ev(
            "test_visibility_public.py",
            "test_disable_outlet_confirms_revokes_all_and_no_resurrection",
            "test_disable_outlet_gateway_failure_reports_possibly_public",
        ),
        "missing_environment": ["真实重启/长连接/外部缓存观察点"],
    },
    "A29": {
        "title": "旧工作区升级预览迁移",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_migration.py",
            "test_preview_is_read_only_and_maps_all_projects_and_links",
            "test_execute_blocks_without_backup_and_switches_with_callbacks",
            "test_interrupted_migration_blocks_start_and_restore_snapshot",
            "test_preview_rejects_active_wal_without_writing",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a29_x04_real_process_migration_stop_old_close_links_reentry_and_restore",
        ),
        "missing_environment": ["真实旧工作区含 Docker/外部代理项目整体演练"],
    },
    "A30": {
        "title": "VPS 本机正常、外部打不开诊断",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_status.py",
            "test_doctor_reports_unknown_without_tooling_and_never_modifies_network",
            "test_snapshot_distinguishes_effective_saved_unknown_retracted",
        ),
        "missing_environment": ["真实 VPS 公网观察点"],
    },
    "A31": {
        "title": "无上层代理直接对外",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_direct_mode_uses_non_loopback_protocol_http_without_proxy",
        ) + _ev(
            "test_visibility_gateway.py",
            "test_apply_verifies_runtime_listeners_and_targets_then_records_state",
        ),
        "missing_environment": ["真实公网外部客户端与专用网关监听复核"],
    },
    "A32": {
        "title": "无上层代理仅回环",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_loopback_mode_guide_is_loopback_only_and_kept_available_without_proxy",
        ),
        "missing_environment": ["真实隔离 Caddy 回环监听与重启前后复核"],
    },
    "A33": {
        "title": "同工作区混用并切换两种方式",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds",
            "test_two_instances_mixed_modes_and_single_revoke_preserve_other",
        ) + _ev(
            "test_visibility_status.py",
            "test_visibility_ui_state_machine_preview_confirm_no_implicit_write",
            "test_real_browser_visibility_non_restricted_preview_confirm_refresh",
        ),
        "missing_environment": ["真实公网观察点"],
    },
    # ---- X01–X15 ----
    "X01": {
        "title": "并发修改策略与修订保护",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_save_workspace_visibility_merges_preserving_comments_and_other_fields",
            "test_save_workspace_visibility_concurrent_with_lan_and_build_fields",
        ) + _ev(
            "test_visibility_policy.py",
            "test_concurrent_changes_one_winner_and_stale_async_callback_rejected",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_x01_two_process_interleaved_config_writes_and_stale_revision",
        ),
        "missing_environment": [],
    },
    "X02": {
        "title": "撤回/自愈/删除/端口分配并发与边界中断",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_two_workspaces_competing_for_same_public_port",
        ) + _ev(
            "test_visibility_policy.py",
            "test_operation_journal_idempotency_and_stage_updates",
            "test_resource_reservations_survive_delete_and_block_reuse_until_release",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_x02_interleaved_revoke_delete_allocation_and_interrupt_boundaries",
            "test_x02_rebuild_during_retraction_and_after_journal_interrupt",
        ),
        "missing_environment": [],
    },
    "X03": {
        "title": "出口停用列出依赖/取消/确认/重开不复活",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_disable_outlet_confirms_revokes_all_and_no_resurrection",
            "test_disable_outlet_gateway_failure_reports_possibly_public",
        ),
        "missing_environment": [],
    },
    "X04": {
        "title": "迁移执行/重建与迁移并存/失败重入/恢复",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_migration.py",
            "test_execute_blocks_without_backup_and_switches_with_callbacks",
            "test_interrupted_migration_blocks_start_and_restore_snapshot",
            "test_preview_is_read_only_and_maps_all_projects_and_links",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_a29_x04_real_process_migration_stop_old_close_links_reentry_and_restore",
        ),
        "missing_environment": ["真实旧工作区与跨机恢复"],
    },
    "X05": {
        "title": "CLI/管理页/API/Agent 同实例对照",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_outlet_and_instance_policy_public_publish_revoke_api",
            "test_concurrent_tab_stale_preview_conflict",
            "test_agent_visibility_redacted_preview_and_trusted_confirmation_gate",
            "test_w12_cli_private_edit_preserves_public_same_instance_as_api",
            "test_w10_cli_revision_alias_and_lan_network_only",
            "test_w10_missing_instance_has_consistent_not_found",
            "test_w10_missing_instance_api_has_consistent_not_found",
        ) + _ev(
            "test_agent_mcp_contracts.py",
            "test_visibility_agent_preview_and_apply_all_actions",
            "test_visibility_agent_confirmation_and_grant_lifecycle",
        ) + _ev(
            "test_visibility_status.py",
            "test_visibility_ui_state_machine_preview_confirm_no_implicit_write",
            "test_real_browser_visibility_non_restricted_preview_confirm_refresh",
        ) + _ev(
            "test_mcp_stdio.py",
            "test_stdio_visibility_read_and_preview_are_read_only",
        ),
        "missing_environment": [],
    },
    "X06": {
        "title": "冷启动/断网恢复/自动更新后管理边界与清理",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_workspace_recovery_required_blocks_start",
        ) + _ev(
            "test_visibility_manager.py",
            "test_manager_api_enforces_visibility_scope_for_health_and_assets",
        ),
        "missing_environment": ["真实冷启动、断网与自动更新实机"],
    },
    "X07": {
        "title": "两工作区共存/Caddy admin 归属/停止边界",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_two_workspaces_competing_for_same_public_port",
        ) + _ev(
            "test_visibility_private.py",
            "test_foreign_or_unknown_caddy_ownership_stops_operation",
            "test_pid_cmdline_must_match_workspace_root",
            "test_workspace_paths_admin_port_and_data_dir_are_isolated",
        ),
        "missing_environment": [],
    },
    "X08": {
        "title": "受控 HTTP 样本/限速/响应头/代理认证假设",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_preflight_sensitive_file_fails_and_unknowns_never_pass",
        ),
        "missing_environment": ["受控真实 HTTP 样本与响应头/限速观察"],
    },
    "X09": {
        "title": "平台支持范围与未验限制一致",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_w12_evidence.py",
            "test_x09_tailscale_platform_matrix_matches_w00_report_and_rejects_unverified",
        ),
        "missing_environment": [
            "Windows/WSL2 实机平台报告",
            "user-space/容器网络平台报告",
            "真实断网与地址漂移复核",
            "其他发行版与 IPv6 远端入口组合",
        ],
    },
    "X10": {
        "title": "正式 CLI 重放出口/预览/授权/查询/撤回/诊断",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_manager.py",
            "test_cli_show_and_outlet_flow_with_missing_confirmation",
            "test_cli_set_public_preview_confirm_reject_and_revoke",
            "test_cli_query_is_readonly_and_public_outlet_command_cleanup",
        ) + _ev(
            "test_visibility_w12_evidence.py",
            "test_x10_official_cli_replay_same_instance_failure_diagnostics_and_audit",
            "test_x10_official_cli_with_real_isolated_caddy_end_to_end",
        ),
        "missing_environment": [],
    },
    "X11": {
        "title": "隔离安装器/Caddy 安装选择/退出码/JSON",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_gateway.py",
            "test_caddy_ok_skips_install_and_reports_binary",
            "test_caddy_missing_noninteractive_default_no_prompt_no_install",
            "test_caddy_missing_interactive_prompt_defaults_yes_and_rechecks",
            "test_caddy_outdated_separate_confirmation_and_failures",
            "test_caddy_install_stops_when_system_service_exists_and_preserve_script_guard",
            "test_init_cli_caddy_flags_and_gateway_choice",
            "test_setup_cli_caddy_offer_json_and_failure",
        ),
        "missing_environment": ["受控干净环境真实安装器"],
    },
    "X12": {
        "title": "外部 Caddy 与工作区 Caddy 隔离",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_private.py",
            "test_foreign_or_unknown_caddy_ownership_stops_operation",
            "test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access",
        ),
        "missing_environment": ["真实外部 Caddy 实例与真实浏览器"],
    },
    "X13": {
        "title": "旧代理映射/删除后端口与别名保留/确认释放",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_policy.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_restore_clone_and_host_change_never_revive_public_grants",
        ) + _ev(
            "test_visibility_policy.py",
            "test_resource_reservations_survive_delete_and_block_reuse_until_release",
            "test_host_ledger_blocks_cross_workspace_reuse",
        ),
        "missing_environment": ["真实上层代理旧映射与缓存观察"],
    },
    "X14": {
        "title": "无代理/无域名隔离环境两种方式依赖调用",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_outlet_default_off_requires_capability_and_activates_empty",
            "test_loopback_mode_works_without_proxy_and_guide",
        ) + _ev(
            "test_visibility_public.py",
            "test_direct_mode_uses_non_loopback_protocol_http_without_proxy",
        ),
        "missing_environment": ["真实无代理隔离网关运行观察"],
    },
    "X15": {
        "title": "两种方向切换失败/重启/双栈/重放",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public.py",
            "test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds",
        ) + _ev(
            "test_visibility_policy.py",
            "test_concurrent_changes_one_winner_and_stale_async_callback_rejected",
        ),
        "missing_environment": ["真实进程重启/双栈监听与失败注入观察"],
    },
}


def _unique_evidence_refs(scenarios: dict[str, dict]) -> list[str]:
    refs: list[str] = []
    for entry in scenarios.values():
        for ref in entry["evidence"]:
            if ref not in refs:
                refs.append(ref)
    return refs


# 归档中的原始需求不能由调用者清空缺口来免除。
_REQUIRED_ENVIRONMENTS = {
    key: frozenset(entry["missing_environment"]) for key, entry in SCENARIOS.items()
}


def _validate_environment_evidence(key: str, entry: dict, root: Path) -> None:
    """整体通过必须关联结果 passed 且指纹匹配的独立环境证据。"""
    if entry.get("overall_status", "environment_unverified") != "passed":
        if not _REQUIRED_ENVIRONMENTS.get(key, set()).issubset(entry["missing_environment"]):
            raise AssertionError(f"{key}: 无环境证据不能删减 missing_environment")
        return
    if entry.get("missing_environment"):
        raise AssertionError(f"{key}: 仍有 missing_environment 时 overall_status 不能为 passed")
    env_evidence = entry.get("environment_evidence")
    if not isinstance(env_evidence, list) or not env_evidence:
        raise AssertionError(f"{key}: overall_status=passed 缺少 environment_evidence")
    covered = set()
    for item in env_evidence:
        if not isinstance(item, dict) or item.get("result") != "passed":
            raise AssertionError(f"{key}: environment_evidence 条目的 result 必须为 passed")
        rel = item.get("path")
        sha = item.get("sha256")
        if not isinstance(rel, str) or not rel:
            raise AssertionError(f"{key}: environment_evidence 缺少证据文件路径")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise AssertionError(f"{key}: environment_evidence 缺少有效 sha256 指纹")
        path = (root / rel).resolve()
        if not path.is_relative_to(root.resolve()) or Path(rel).is_absolute():
            raise AssertionError(f"{key}: 证据路径必须位于仓库内")
        if not path.is_file():
            raise AssertionError(f"{key}: environment_evidence 文件不存在: {rel}")
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != sha:
            raise AssertionError(
                f"{key}: environment_evidence 指纹不匹配: {rel} expected={sha} actual={actual}"
            )

        # 仅有文件摘要不能证明哪个场景通过，必须核对独立观测内容。
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise AssertionError(f"{key}: 缺少结构化环境观测") from exc
        if not isinstance(record, dict) or record.get("scenario") != key:
            raise AssertionError(f"{key}: 环境证据场景不匹配")
        if record.get("result") != "passed" or not all(
            isinstance(record.get(field), str) and record[field].strip()
            for field in ("environment", "observer", "expected", "actual", "version", "executedAt")
        ):
            raise AssertionError(f"{key}: 环境观测缺项或结果未通过")
        covered.add(record["environment"])
    if not _REQUIRED_ENVIRONMENTS.get(key, set()).issubset(covered):
        raise AssertionError(f"{key}: 环境证据未覆盖全部要求")


def validate_scenario_matrix(
    scenarios: dict[str, dict],
    *,
    collected_nodes: set[str] | frozenset[str] | None = None,
    evidence_results: dict[str, str] | None = None,
    root: Path | None = None,
) -> None:
    """校验 47 项映射、真实收集节点、本轮执行结果与整体通过条件。"""
    base = Path(root) if root is not None else ROOT
    expected_keys = [*VALID_A_IDS, *VALID_X_IDS]
    if list(scenarios) != expected_keys:
        raise AssertionError(
            f"验收矩阵必须恰好覆盖 47 项且顺序一致: expected={expected_keys} actual={list(scenarios)}"
        )
    for key, entry in scenarios.items():
        if not isinstance(entry, dict):
            raise AssertionError(f"{key}: 条目必须是映射")
        if not isinstance(entry.get("title"), str) or not entry["title"].strip():
            raise AssertionError(f"{key}: 缺少 title")
        if entry.get("local_status") not in {"local_pass", "partial"}:
            raise AssertionError(f"{key}: local_status 非法: {entry.get('local_status')!r}")
        missing_env = entry.get("missing_environment")
        if not isinstance(missing_env, list) or any(
            not isinstance(item, str) or not item.strip() for item in missing_env
        ):
            raise AssertionError(f"{key}: missing_environment 必须是字符串列表")
        if (
            entry.get("local_status") == "partial"
            and not missing_env
            and entry.get("overall_status") != "passed"
        ):
            raise AssertionError(f"{key}: partial 场景必须保留非空 missing_environment")
        evidence = entry.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise AssertionError(f"{key}: evidence 不能为空")
        for ref in evidence:
            if not isinstance(ref, str) or ref.count("::") != 1:
                raise AssertionError(f"{key}: 证据引用格式非法: {ref!r}")
            rel, node = ref.split("::", 1)
            if not node or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", node):
                raise AssertionError(f"{key}: 测试节点名非法: {ref}")
            if not (base / rel).is_file():
                raise AssertionError(f"{key}: 证据文件不存在: {rel}")
            if collected_nodes is not None and ref not in collected_nodes:
                raise AssertionError(f"{key}: 证据节点未被 pytest 收集 (not collected): {ref}")
            if evidence_results is not None:
                status = evidence_results.get(ref, "not_run")
                if status != "passed":
                    raise AssertionError(f"{key}: 证据未通过 ({status}): {ref}")
        _validate_environment_evidence(key, entry, base)


def _sha256_path(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_bytes(root: Path, *args: str) -> bytes | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def worktree_snapshot(root: Path = ROOT) -> dict:
    """记录当前版本、提交、脏工作树差异和未跟踪文件的稳定指纹。"""
    from local_webpage_access.version_info import resolve_version

    head = (_git_bytes(root, "rev-parse", "HEAD") or b"").decode("utf-8", "replace").strip()
    subject = (
        (_git_bytes(root, "log", "-1", "--format=%s") or b"")
        .decode("utf-8", "replace")
        .strip()
    )
    diff_bytes = _git_bytes(root, "diff", "--binary", "HEAD") or b""
    diff_sha = hashlib.sha256(diff_bytes).hexdigest()
    untracked_raw = _git_bytes(root, "ls-files", "-z", "--others", "--exclude-standard") or b""
    untracked: dict[str, str] = {}
    for rel in sorted(os.fsdecode(untracked_raw).split("\0")):
        path = root / rel
        if path.is_file() and not path.is_symlink():
            untracked[rel] = _sha256_path(path)
    payload = diff_sha + "\n" + "\n".join(
        f"{rel}\t{sha}" for rel, sha in sorted(untracked.items())
    )
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return {
        "display": f"V{resolve_version()}",
        "baseCommit": head,
        "baseCommitSubject": subject,
        "workingTreeDirty": bool(diff_bytes or untracked),
        "diffSha256": diff_sha,
        "untrackedFiles": untracked,
        "workingTreeFingerprint": fingerprint,
    }


def _caddy_version() -> str | None:
    binary = os.environ.get("LWA_TEST_CADDY") or shutil.which("caddy")
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, "version"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr) else None


def platform_snapshot() -> dict:
    info = {
        "os": platform_module.system(),
        "release": platform_module.release(),
        "machine": platform_module.machine(),
        "python": platform_module.python_version(),
    }
    caddy = _caddy_version()
    if caddy:
        info["caddy"] = caddy
    return info


def find_open_w10_w12_defects(ledger_text: str) -> list[str]:
    """从 task-list.md 提取仍为待修复/待办/进行中的 W10～W12 Bug。"""
    open_items: list[str] = []
    for raw in ledger_text.splitlines():
        if not raw.startswith("| BUG-"):
            continue
        match = _BUG_LEDGER_ROW_RE.match(raw)
        if match:
            bug_id, _action, title, _found, _done, status, _notes = match.groups()
        else:
            columns = [part.strip() for part in raw.strip("|").split("|")]
            if len(columns) < 3:
                continue
            bug_id, title = columns[0], columns[2]
            status = next(
                (
                    column
                    for column in columns[5:]
                    if column in OPEN_BUG_STATUSES or column in _CLOSED_BUG_STATUSES
                ),
                "",
            )
        if status in OPEN_BUG_STATUSES and _W10_W12_RE.search(title):
            open_items.append(f"{bug_id}: {title}")
    return open_items


def evaluate_scenario_results(
    scenarios: dict[str, dict],
    evidence_results: dict[str, str],
    *,
    root: Path | None = None,
) -> dict[str, dict]:
    """按本轮结果汇总每项，保留证据来源指纹与真实执行状态。

    ``overall_status`` 只在证据实际通过后给出 ``local_passed`` 或
    ``environment_unverified``；证据跳过/失败/未运行时明确标为
    ``evidence_incomplete``，不再统一回退成“环境未验”。
    """
    base = Path(root) if root is not None else ROOT
    source_cache: dict[str, dict] = {}
    report: dict[str, dict] = {}
    for key, entry in scenarios.items():
        statuses: dict[str, str] = {}
        records: dict[str, dict] = {}
        for ref in entry["evidence"]:
            status = evidence_results.get(ref, "not_run")
            statuses[ref] = status
            record = source_cache.get(ref)
            if record is None:
                rel, node = ref.split("::", 1)
                path = base / rel
                record = {
                    "ref": ref,
                    "file": rel,
                    "node": node,
                    "fileSha256": _sha256_path(path) if path.is_file() else None,
                }
                source_cache[ref] = record
            records[ref] = {**record, "result": status}
        _validate_environment_evidence(key, entry, base)
        all_passed = bool(statuses) and all(status == "passed" for status in statuses.values())
        values = list(statuses.values())
        if all_passed:
            execution_status = "passed"
        elif any(value == "failed" for value in values):
            execution_status = "failed"
        elif any(value == "skipped" for value in values):
            execution_status = "skipped"
        else:
            execution_status = "not_run"
        if all_passed and not entry["missing_environment"]:
            result = "local_passed"
            overall_status = "local_passed"
        elif all_passed:
            result = "local_passed_with_gaps"
            overall_status = "environment_unverified"
        else:
            result = "evidence_incomplete"
            overall_status = "evidence_incomplete"
        if (
            all_passed
            and entry.get("overall_status") == "passed"
            and not entry["missing_environment"]
            and entry.get("environment_evidence")
        ):
            result = "passed"
            overall_status = "passed"
        report[key] = {
            "title": entry["title"],
            "local_status": entry["local_status"],
            "execution_status": execution_status,
            "overall_status": overall_status,
            "missing_environment": list(entry["missing_environment"]),
            "evidence": statuses,
            "evidence_records": records,
            "evidence_all_passed": all_passed,
            "result": result,
        }
    return report


def _evidence_row(key, item, version, run):
    refs = item["evidence_records"]
    row = {
        "scope": key,
        "result": item["result"],
        "local_status": item["local_status"],
        "execution_status": item["execution_status"],
        "overall_status": item["overall_status"],
        "missing_environment": ";".join(item["missing_environment"]),
        "evidence_refs": ";".join(refs),
        "evidence_file_sha256": ";".join(f"{r['file']}={r['fileSha256']}" for r in refs.values()),
        "version": version["baseCommit"],
        "evidence_executed_at": run["executedAt"],
        "evidence_environment": run["environment"]["python"],
        "evidence_platform": "/".join(run["environment"][k] for k in ("os", "release", "machine")),
    }
    row["row_sha256"] = hashlib.sha256("\t".join(row.values()).encode()).hexdigest()
    return row


def execute_acceptance_checkpoint(
    directory: Path,
    *,
    gate_summary: list[dict[str, str]] | None = None,
) -> dict:
    """从本次受控执行生成新证据。只写空目录，不重写任何历史验收结论。"""
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError("需要新的空检查点目录")
    version = worktree_snapshot()
    platform = platform_snapshot()
    refs = _unique_evidence_refs(SCENARIOS)
    validate_scenario_matrix(SCENARIOS, collected_nodes=_current_collected_nodes())
    started = datetime.now(timezone.utc).isoformat()
    statuses = run_evidence_nodes(refs, directory)
    validate_scenario_matrix(SCENARIOS, evidence_results=statuses)
    if version != worktree_snapshot() or platform != platform_snapshot():
        raise AssertionError("运行期间版本、工作树或平台发生变化，需在稳定环境重跑")
    results = evaluate_scenario_results(SCENARIOS, statuses)
    gaps = {k: v["missing_environment"] for k, v in results.items() if v["missing_environment"]}
    ledger = (ROOT / "task-list.md").read_text(encoding="utf-8")
    closed = []
    for line in ledger.splitlines():
        match = _BUG_LEDGER_ROW_RE.match(line)
        if match and match[6] in _CLOSED_BUG_STATUSES and _W10_W12_RE.search(match[3]):
            closed.append(match[1])
    # 汇总只保留节点、耗时和状态，去掉客户端名称、绝对路径与捕获输出。
    xml = directory / "acceptance-evidence.xml"
    tree = ET.parse(xml)
    for suite in tree.iter("testsuite"):
        suite.attrib.pop("hostname", None)
        for case in suite.findall("testcase"):
            case.attrib.pop("file", None)
            for child in list(case):
                if child.tag in {"system-out", "system-err", "properties"}:
                    case.remove(child)
    tree.write(xml, encoding="utf-8", xml_declaration=True)
    run = {
        "version": version, "environment": platform, "executedAt": started,
        "junit": xml.name, "junitSha256": _sha256_path(xml),
        "referenced": len(refs), "collected": len(refs), "passed": len(refs),
        "failed": 0, "skipped": 0, "notRun": 0,
    }
    recommendation = "G5 暂不签收，跨设备、公网和恢复演练须单独核实。"
    summary = {
        "runId": directory.name, "generatedAt": datetime.now(timezone.utc).isoformat(),
        "platform": platform, "version": version, "evidenceRun": run,
        "expectedScenarios": len(VALID_A_IDS + VALID_X_IDS), "actualScenarios": len(results),
        "scenarioResults": results, "gapScenarioCount": len(gaps), "gaps": gaps,
        "overallStatus": "local_passed_with_environment_gaps" if gaps else "local_passed",
        "releaseRecommendation": recommendation, "openDefects": find_open_w10_w12_defects(ledger),
        "closedDefects": closed,
        **({"gates": list(gate_summary)} if gate_summary else {}),
    }
    (directory / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    rows = [_evidence_row(key, item, version, run) for key, item in results.items()]
    (directory / "results.tsv").write_text(
        "\t".join(rows[0]) + "\n" + "".join("\t".join(row.values()) + "\n" for row in rows),
        encoding="utf-8",
    )
    lines = [
        "# 网络可见范围本地验收", "",
        f"{version['display']}，基线 `{version['baseCommit']}`，工作树 `{version['workingTreeFingerprint']}`。",
        f"执行时间 {started}，平台 {rows[0]['evidence_platform']}，Python {platform['python']}。",
        f"{len(refs)} 个独立测试节点执行通过，覆盖 {len(results)} 项映射，{len(gaps)} 项仍有未验环境。",
        recommendation, "",
    ]
    if gate_summary:
        lines.extend(
            [
                "## 门禁与实测验证",
                "",
                "| 验证项 | 命令 / 环境 | 结果 |",
                "| --- | --- | --- |",
            ]
        )
        for item in gate_summary:
            lines.append(
                f"| {item.get('name', '')} | `{item.get('command', '')}` | {item.get('result', '')} |"
            )
        lines.append("")
    lines.extend(
        [
            "下表列出各场景本地断言及缺口。完整测试名、执行结果和源码指纹见 [逐项结果](results.tsv)。",
            "", "| 编号 | 场景 | 本地节点通过数 | 未验环境 |", "|---|---|---:|---|",
        ]
    )
    for key, item in results.items():
        missing = "、".join(item["missing_environment"]) or "无登记缺口"
        lines.append(f"| {key} | {item['title']} | {len(item['evidence'])} | {missing} |")
    (directory / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (directory / "SHA256SUMS").write_text("".join(
        f"{_sha256_path(directory / name)}  {name}\n"
        for name in CHECKPOINT_FILES if name != "SHA256SUMS"
    ), encoding="utf-8")
    return validate_acceptance_checkpoint(directory)


def validate_acceptance_checkpoint(
    checkpoint_dir: Path | str = CHECKPOINT_DIR,
    scenarios: dict[str, dict] | None = None,
    *,
    root: Path | None = None,
) -> dict:
    """校验当前版本统一检查点：版本/工作树、47 项、证据结果、指纹与 XML/TSV。"""
    base = Path(root) if root is not None else ROOT
    cp = Path(checkpoint_dir)
    matrix = scenarios if scenarios is not None else SCENARIOS
    validate_scenario_matrix(matrix, root=base)
    expected_keys = [*VALID_A_IDS, *VALID_X_IDS]
    for name in CHECKPOINT_FILES:
        path = cp / name
        if not path.is_file():
            raise AssertionError(f"W12 检查点缺少必要文件: {path}")
    sums: dict[str, str] = {}
    for line in (cp / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})\s+\*?(.+)", line.strip())
        if match:
            sums[Path(match.group(2)).name] = match.group(1)
    for name in CHECKPOINT_FILES:
        if name == "SHA256SUMS":
            continue
        if name not in sums:
            raise AssertionError(f"SHA256SUMS 缺少 {name}")
        actual = _sha256_path(cp / name)
        if actual != sums[name]:
            raise AssertionError(f"检查点指纹不匹配: {name} expected={sums[name]} actual={actual}")

    summary = json.loads((cp / "summary.json").read_text(encoding="utf-8"))
    snapshot = worktree_snapshot(base)
    version = summary.get("version") or {}
    for field in ("display", "baseCommit", "workingTreeFingerprint", "diffSha256"):
        if version.get(field) != snapshot[field]:
            raise AssertionError(
                f"检查点版本/工作树已过期: {field} expected={snapshot[field]} actual={version.get(field)}"
            )
    platform = summary.get("platform") or {}
    current_platform = platform_snapshot()
    for field in ("os", "release", "machine", "python"):
        if platform.get(field) != current_platform[field]:
            raise AssertionError(
                f"检查点平台已过期: {field} expected={current_platform[field]} actual={platform.get(field)}"
            )
    generated = summary.get("generatedAt")
    if not isinstance(generated, str):
        raise AssertionError("检查点缺少 generatedAt")
    try:
        parsed = datetime.fromisoformat(generated)
    except ValueError as exc:
        raise AssertionError(f"检查点 generatedAt 非 ISO 时间: {generated!r}") from exc
    if parsed.tzinfo is None:
        raise AssertionError(f"检查点 generatedAt 缺少时区: {generated!r}")
    if parsed.timestamp() > datetime.now(timezone.utc).timestamp() + 300:
        raise AssertionError(f"检查点 generatedAt 位于未来: {generated!r}")
    if summary.get("expectedScenarios") != len(expected_keys):
        raise AssertionError("检查点 expectedScenarios 不是 47")
    if summary.get("actualScenarios") != len(expected_keys):
        raise AssertionError("检查点 actualScenarios 不是 47")
    open_items = find_open_w10_w12_defects(
        (base / "task-list.md").read_text(encoding="utf-8")
    )
    if open_items:
        raise AssertionError("当前台账仍有开放 W10～W12 缺陷: " + "；".join(open_items))
    if summary.get("openDefects") != []:
        raise AssertionError(f"检查点仍记录开放缺陷: {summary.get('openDefects')!r}")
    closed_defects = set(summary.get("closedDefects") or [])
    missing_closed = {f"BUG-{i}" for i in (*range(1363, 1370), *range(1420, 1448))} - closed_defects
    if missing_closed:
        raise AssertionError(f"检查点未登记 W10/W12 收口项: {sorted(missing_closed)}")

    run = summary.get("evidenceRun") or {}
    run_version = run.get("version") or {}
    for field in ("display", "baseCommit", "workingTreeFingerprint"):
        if run_version.get(field) != snapshot[field]:
            raise AssertionError(f"evidenceRun 版本字段不匹配: {field}")
    if not isinstance(run.get("executedAt"), str):
        raise AssertionError("evidenceRun 缺少 executedAt")
    try:
        run_time = datetime.fromisoformat(run["executedAt"])
    except ValueError as exc:
        raise AssertionError(f"evidenceRun executedAt 非法: {run['executedAt']!r}") from exc
    if run_time.tzinfo is None:
        raise AssertionError("evidenceRun executedAt 缺少时区")
    run_env = run.get("environment") or {}
    for field in ("os", "release", "machine", "python"):
        if run_env.get(field) != current_platform[field]:
            raise AssertionError(f"evidenceRun 环境不匹配: {field}")
    xml_path = cp / "acceptance-evidence.xml"
    if run_time > parsed:
        raise AssertionError("证据执行时间晚于报告生成时间")
    if run.get("junitSha256") != _sha256_path(xml_path):
        raise AssertionError("evidenceRun.junitSha256 与 acceptance-evidence.xml 不一致")

    results = summary.get("scenarioResults")
    if not isinstance(results, dict) or list(results) != expected_keys:
        raise AssertionError("检查点 scenarioResults 未按 47 项顺序覆盖")
    gaps = {k: v["missing_environment"] for k, v in matrix.items() if v["missing_environment"]}
    expected_status = "local_passed_with_environment_gaps" if gaps else "local_passed"
    if (summary.get("gaps") != gaps or summary.get("gapScenarioCount") != len(gaps)
            or summary.get("overallStatus") != expected_status):
        raise AssertionError("检查点汇总与逐项环境缺口不符")
    unique_refs = set(_unique_evidence_refs(matrix))
    if (any(run.get(k) != len(unique_refs) for k in ("referenced", "collected", "passed"))
            or any(run.get(k) != 0 for k in ("failed", "skipped", "notRun"))):
        raise AssertionError("检查点证据计数不符")
    for key, entry in matrix.items():
        got = results.get(key)
        if not isinstance(got, dict):
            raise AssertionError(f"检查点缺少场景 {key}")
        if got.get("title") != entry["title"] or got.get("evidence_all_passed") is not True:
            raise AssertionError(f"{key}: 场景名称或证据结论不一致")
        if got.get("local_status") != entry["local_status"]:
            raise AssertionError(f"{key}: local_status 与矩阵不一致")
        if got.get("missing_environment") != entry["missing_environment"]:
            raise AssertionError(f"{key}: missing_environment 与矩阵不一致")
        if set(got.get("evidence") or {}) != set(entry["evidence"]):
            raise AssertionError(f"{key}: 证据引用与矩阵不一致")
        expected_overall = (
            "environment_unverified" if entry["missing_environment"] else "local_passed"
        )
        expected_result = (
            "local_passed_with_gaps" if entry["missing_environment"] else "local_passed"
        )
        if entry.get("overall_status") == "passed":
            expected_overall = expected_result = "passed"
        if got.get("execution_status") != "passed":
            raise AssertionError(f"{key}: 证据未实际执行通过: {got.get('execution_status')!r}")
        if got.get("overall_status") != expected_overall:
            raise AssertionError(
                f"{key}: overall_status expected={expected_overall} actual={got.get('overall_status')!r}"
            )
        if got.get("result") != expected_result:
            raise AssertionError(
                f"{key}: result expected={expected_result} actual={got.get('result')!r}"
            )
        records = got.get("evidence_records") or {}
        if set(records) != set(entry["evidence"]):
            raise AssertionError(f"{key}: evidence_records 与矩阵不一致")
        for ref in entry["evidence"]:
            rec = records.get(ref) or {}
            rel = ref.split("::", 1)[0]
            if (got["evidence"][ref] != "passed" or rec.get("ref") != ref
                    or rec.get("file") != rel or rec.get("node") != ref.split("::")[1]):
                raise AssertionError(f"{key}: 节点或结果不一致: {ref}")
            if rec.get("result") != "passed":
                raise AssertionError(f"{key}: 证据记录未通过: {ref}")
            current_sha = _sha256_path(base / rel)
            if rec.get("fileSha256") != current_sha:
                raise AssertionError(f"{key}: 证据源文件指纹过期: {ref}")

    xml_tree = ET.parse(xml_path)
    xml_passed: set[str] = set()
    xml_bad: list[str] = []
    for case in xml_tree.getroot().iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        rel = classname.replace(".", "/") + ".py"
        ref = f"{rel}::{name}"
        if ref not in unique_refs or ref in xml_passed:
            raise AssertionError(f"检查点出现重复或无关节点 {ref}")
        if case.find("failure") is not None or case.find("error") is not None:
            xml_bad.append(f"{ref}:failed")
        elif case.find("skipped") is not None:
            xml_bad.append(f"{ref}:skipped")
        else:
            xml_passed.add(ref)
    if xml_bad:
        raise AssertionError("acceptance-evidence.xml 含未通过节点: " + ", ".join(xml_bad))
    missing_xml = unique_refs - xml_passed
    if missing_xml:
        raise AssertionError(
            "acceptance-evidence.xml 未覆盖全部证据节点: " + ", ".join(sorted(missing_xml))
        )

    tsv_lines = [
        line for line in (cp / "results.tsv").read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    if not tsv_lines:
        raise AssertionError("检查点 results.tsv 为空")
    header = tsv_lines[0].split("\t")
    required = {
        "scope",
        "result",
        "local_status",
        "execution_status",
        "overall_status",
        "missing_environment",
        "evidence_refs",
        "evidence_file_sha256",
        "version",
        "evidence_executed_at",
        "evidence_environment",
        "row_sha256",
    }
    missing_cols = required - set(header)
    if missing_cols:
        raise AssertionError(f"results.tsv 缺少列: {sorted(missing_cols)}")
    if len(tsv_lines) != len(expected_keys) + 1:
        raise AssertionError("results.tsv 场景行数错误")
    for key, line in zip(expected_keys, tsv_lines[1:], strict=True):
        expected = _evidence_row(key, results[key], snapshot, run)
        if header != list(expected) or line.split("\t") != list(expected.values()):
            raise AssertionError(f"results.tsv {key} 字段或行指纹不一致")
    return summary


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_XDIST_TESTRUNUID", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def parse_collected_nodes(output: str) -> set[str]:
    nodes: set[str] = set()
    for raw in output.splitlines():
        line = raw.strip()
        if line.startswith("tests/") and "::" in line:
            nodes.add(line)
    return nodes


def collect_evidence_nodes(refs: list[str], *, timeout: int = 180) -> set[str]:
    files: list[str] = []
    for ref in refs:
        rel = ref.split("::", 1)[0]
        if rel not in files:
            files.append(rel)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-p",
        "no:cacheprovider",
        *files,
    ]
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=_subprocess_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode not in (0, 5):
        raise AssertionError(
            f"pytest --collect-only 失败 rc={proc.returncode}:\n"
            f"{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
        )
    return parse_collected_nodes(proc.stdout)


def run_evidence_nodes(refs: list[str], tmp_path: Path, *, timeout: int = 600) -> dict[str, str]:
    junit = tmp_path / "acceptance-evidence.xml"
    if junit.exists():
        junit.unlink()
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:xdist",
        "--tb=short",
        f"--junitxml={junit}",
        *refs,
    ]
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=_subprocess_env(),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode not in (0, 1) or not junit.is_file():
        raise AssertionError(
            f"证据执行未生成 junit XML rc={proc.returncode}:\n"
            f"{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}"
        )
    results = {ref: "not_run" for ref in refs}
    tree = ET.parse(junit)
    for case in tree.getroot().iter("testcase"):
        classname = case.get("classname") or ""
        name = case.get("name") or ""
        rel = classname.replace(".", "/") + ".py"
        ref = f"{rel}::{name}"
        if ref not in results:
            continue
        if (case.find("failure") is not None or case.find("error") is not None
                or results[ref] != "not_run"):
            results[ref] = "failed"
        elif case.find("skipped") is not None:
            results[ref] = "skipped"
        else:
            results[ref] = "passed"
    if proc.returncode and "failed" not in results.values():
        raise AssertionError(f"证据进程非零退出 rc={proc.returncode}: {proc.stdout[-1500:]}")
    return results


@lru_cache(maxsize=1)
def _current_collected_nodes() -> frozenset[str]:
    return frozenset(collect_evidence_nodes(_unique_evidence_refs(SCENARIOS)))


def test_acceptance_matrix_covers_every_valid_scenario_without_false_pass() -> None:
    assert len(VALID_A_IDS) == 32
    assert len(VALID_X_IDS) == 15
    assert len(SCENARIOS) == 32 + 15
    validate_scenario_matrix(SCENARIOS)
    # 不是源码字符串匹配：必须由 pytest 真实收集到每个证据节点。
    validate_scenario_matrix(SCENARIOS, collected_nodes=_current_collected_nodes())


@pytest.fixture(scope="module")
def current_checkpoint(tmp_path_factory):
    from tests.scripts._browser import require_playwright_sync

    if os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.skip("嵌套证据校验需串行执行（-p no:xdist 或通过 tests/gate.sh 串行阶段运行）")
    require_playwright_sync()
    # 常规回归从本轮实际执行生成临时证据，不依赖 gitignore 下的旧报告。
    directory = tmp_path_factory.mktemp("w12-evidence")
    return execute_acceptance_checkpoint(directory)


def test_acceptance_scenario_evidence_actually_passes_this_run(current_checkpoint) -> None:
    report = current_checkpoint["scenarioResults"]
    assert all(item["evidence_all_passed"] for item in report.values())


def test_acceptance_does_not_claim_unverified_remote_environments() -> None:
    # 已有本地真实证据的链路不得继续写成“未执行”。
    for key in ("X05", "X10"):
        assert SCENARIOS[key]["local_status"] == "local_pass"
        assert SCENARIOS[key]["missing_environment"] == []
    assert "真实浏览器" not in "；".join(SCENARIOS["A33"]["missing_environment"])
    x05_refs = set(SCENARIOS["X05"]["evidence"])
    assert "tests/scripts/test_mcp_stdio.py::test_stdio_visibility_read_and_preview_are_read_only" in x05_refs
    assert "tests/scripts/test_agent_mcp_contracts.py::test_visibility_agent_preview_and_apply_all_actions" in x05_refs
    assert "tests/scripts/test_visibility_manager.py::test_w12_cli_private_edit_preserves_public_same_instance_as_api" in x05_refs
    assert "tests/scripts/test_visibility_status.py::test_real_browser_visibility_non_restricted_preview_confirm_refresh" in x05_refs
    x10_refs = set(SCENARIOS["X10"]["evidence"])
    assert "tests/scripts/test_visibility_w12_evidence.py::test_x10_official_cli_with_real_isolated_caddy_end_to_end" in x10_refs
    a33_refs = set(SCENARIOS["A33"]["evidence"])
    assert "tests/scripts/test_visibility_status.py::test_real_browser_visibility_non_restricted_preview_confirm_refresh" in a33_refs
    # 真实 LAN/Tailscale/公网/Windows/WSL/Docker/浏览器 等外部环境需另行留证；
    # 本仓当前没有实机证据的条目必须保留 missing_environment。
    for key in ("A12", "A13", "A14", "A15", "A17", "A24", "A25", "A30", "A31", "A32"):
        assert SCENARIOS[key]["missing_environment"], key
    assert SCENARIOS["A31"]["local_status"] != "local_pass"
    assert SCENARIOS["A32"]["local_status"] != "local_pass"
    # A04/X12/X15 仍有未验环境，不得被内存修改成整体通过。
    for key in ("A04", "X12", "X15"):
        assert SCENARIOS[key]["missing_environment"], key
        assert SCENARIOS[key].get("overall_status", "environment_unverified") != "passed", key
        mutated = copy.deepcopy(SCENARIOS)
        mutated[key]["overall_status"] = "passed"
        mutated[key]["missing_environment"] = []
        with pytest.raises(AssertionError, match="environment_evidence|missing_environment"):
            validate_scenario_matrix(mutated)


def test_acceptance_validation_requires_fingerprinted_environment_evidence(tmp_path: Path) -> None:
    missing = copy.deepcopy(SCENARIOS)
    missing["A04"]["missing_environment"] = []
    with pytest.raises(AssertionError, match="missing_environment"):
        validate_scenario_matrix(missing)
    evidence_file = ROOT / "docs" / "manager-page.md"
    sha = hashlib.sha256(evidence_file.read_bytes()).hexdigest()
    mutated = copy.deepcopy(SCENARIOS)
    mutated["A04"]["overall_status"] = "passed"
    mutated["A04"]["missing_environment"] = []
    mutated["A04"]["environment_evidence"] = [
        {"path": "docs/manager-page.md", "sha256": sha, "result": "passed"}
    ]
    with pytest.raises(AssertionError, match="环境观测"):
        validate_scenario_matrix(mutated)
    with pytest.raises(AssertionError, match="环境观测"):
        evaluate_scenario_results(mutated, {})

    # 真正关联 A04 的两份独立观测可组合；其他场景或缺少任一观测均不接受。
    entry = copy.deepcopy(mutated["A04"])
    entry["environment_evidence"] = []
    for idx, env in enumerate(SCENARIOS["A04"]["missing_environment"]):
        path = tmp_path / f"{idx}.json"
        path.write_text(json.dumps({
            "scenario": "A04", "result": "passed", "environment": env, "observer": "client",
            "expected": "demo only", "actual": "demo only", "version": "test",
            "executedAt": datetime.now(timezone.utc).isoformat(),
        }), encoding="utf-8")
        entry["environment_evidence"].append(
            {"path": path.name, "sha256": _sha256_path(path), "result": "passed"}
        )
    _validate_environment_evidence("A04", entry, tmp_path)
    # 实机证据补齐后 partial 场景可提升为 passed（missing_environment 清空）。
    promoted = copy.deepcopy(SCENARIOS)
    promoted["A04"] = {**entry, "overall_status": "passed", "missing_environment": []}
    refs = _unique_evidence_refs(promoted)
    all_passed = {ref: "passed" for ref in refs}
    (tmp_path / "tests").symlink_to(ROOT / "tests", target_is_directory=True)
    (tmp_path / "docs").symlink_to(ROOT / "docs", target_is_directory=True)
    validate_scenario_matrix(promoted, evidence_results=all_passed, root=tmp_path)
    promoted_report = evaluate_scenario_results(promoted, all_passed, root=tmp_path)
    assert promoted_report["A04"]["result"] == "passed"
    assert promoted_report["A04"]["overall_status"] == "passed"
    with pytest.raises(AssertionError, match="场景不匹配"):
        _validate_environment_evidence("X12", entry, tmp_path)
    entry["environment_evidence"].pop()
    with pytest.raises(AssertionError, match="未覆盖|缺少"):
        _validate_environment_evidence("A04", entry, tmp_path)

    wrong = copy.deepcopy(mutated)
    wrong["A04"]["environment_evidence"][0]["sha256"] = "0" * 64
    with pytest.raises(AssertionError, match="指纹不匹配"):
        validate_scenario_matrix(wrong)

    not_passed = copy.deepcopy(mutated)
    not_passed["A04"]["environment_evidence"][0]["result"] = "failed"
    with pytest.raises(AssertionError, match="result"):
        validate_scenario_matrix(not_passed)

    missing_file = copy.deepcopy(mutated)
    missing_file["A04"]["environment_evidence"][0]["path"] = "docs/no-such-evidence-file.md"
    with pytest.raises(AssertionError, match="文件不存在"):
        validate_scenario_matrix(missing_file)


def test_acceptance_validation_rejects_skipped_failed_and_unrun_evidence() -> None:
    refs = _unique_evidence_refs(SCENARIOS)
    all_passed = {ref: "passed" for ref in refs}
    validate_scenario_matrix(SCENARIOS, evidence_results=all_passed)
    target_ref = SCENARIOS["A04"]["evidence"][-1]
    for status in ("skipped", "failed", "not_run"):
        results = dict(all_passed)
        if status == "not_run":
            results.pop(target_ref)
        else:
            results[target_ref] = status
        with pytest.raises(AssertionError, match=status):
            validate_scenario_matrix(SCENARIOS, evidence_results=results)
        report = evaluate_scenario_results(SCENARIOS, results)
        assert report["A04"]["result"] == "evidence_incomplete"
        assert report["A04"]["evidence"][target_ref] == status

    collected = _current_collected_nodes()
    bad_collected = copy.deepcopy(SCENARIOS)
    bad_collected["A04"]["evidence"].append(
        "tests/scripts/test_visibility_policy.py::test_not_collected_node_name"
    )
    with pytest.raises(AssertionError, match="not collected"):
        validate_scenario_matrix(bad_collected, collected_nodes=collected)
    # 按源码字符串即便改了也不会误报：真实收集集里没有伪造节点。
    assert "tests/scripts/test_visibility_policy.py::test_not_collected_node_name" not in collected


def test_acceptance_rejects_open_w10_w12_defects() -> None:
    ledger = (ROOT / "task-list.md").read_text(encoding="utf-8")
    open_items = find_open_w10_w12_defects(ledger)
    assert open_items == [], "W10～W12 仍有开放缺陷，不能签收本地验收矩阵：" + "；".join(open_items)
    # 解析器必须真正识别开放缺陷（旧实现因列数/下标错误恒为空集）。
    sample_open = (
        "| BUG-9998 | 修复 | W11-C99 [P1] 示例开放缺陷 | 2026-12-19 10:00 | - | 待修复 | 尚未修复 |\n"
        "| BUG-9997 | 修复 | W12-C98 [P2] 已完成对照 | 2026-12-19 10:00 | 2026-12-19 11:00 | 已修复 | 备注 |\n"
    )
    assert find_open_w10_w12_defects(sample_open) == [
        "BUG-9998: W11-C99 [P1] 示例开放缺陷"
    ]
    sample_w12_card = (
        "| BUG-9996 | 修复 | W12 统一验收示例待办 | 2026-12-19 10:00 | - | 待办 | 待办项 |\n"
    )
    assert find_open_w10_w12_defects(sample_w12_card) == [
        "BUG-9996: W12 统一验收示例待办"
    ]


def test_acceptance_evidence_records_carry_version_time_environment_result_and_checksum() -> None:
    snapshot = worktree_snapshot(ROOT)
    assert re.fullmatch(r"[0-9a-f]{40}", snapshot["baseCommit"])
    assert snapshot["baseCommitSubject"]
    assert re.fullmatch(r"[0-9a-f]{64}", snapshot["workingTreeFingerprint"])
    assert snapshot["display"].startswith("V")
    platform_info = platform_snapshot()
    assert platform_info["os"] and platform_info["python"]
    refs = _unique_evidence_refs(SCENARIOS)
    ref = SCENARIOS["X05"]["evidence"][0]
    assert ref in refs
    report = evaluate_scenario_results(SCENARIOS, {item: "passed" for item in refs})
    record = report["X05"]["evidence_records"][ref]
    assert record["result"] == "passed"
    assert record["ref"] == ref
    assert record["file"] == ref.split("::", 1)[0]
    assert record["fileSha256"] == _sha256_path(ROOT / record["file"])
    assert report["X05"]["execution_status"] == "passed"
    assert report["X05"]["overall_status"] == "local_passed"
    # 未运行/跳过/失败不能回退成 environment_unverified。
    incomplete = evaluate_scenario_results(
        SCENARIOS, {item: "passed" for item in refs if item != ref}
    )
    assert incomplete["X05"]["overall_status"] == "evidence_incomplete"
    assert incomplete["X05"]["execution_status"] == "not_run"
    assert incomplete["X05"]["result"] == "evidence_incomplete"
    skipped = evaluate_scenario_results(
        SCENARIOS, {**{item: "passed" for item in refs}, ref: "skipped"}
    )
    assert skipped["X05"]["execution_status"] == "skipped"
    assert skipped["X05"]["overall_status"] == "evidence_incomplete"
    assert report["A04"]["overall_status"] == "environment_unverified"


def test_acceptance_checkpoint_is_current_and_traceable(current_checkpoint) -> None:
    summary = current_checkpoint
    run = summary["evidenceRun"]
    assert run["version"]["baseCommit"] == summary["version"]["baseCommit"]
    assert run["version"]["workingTreeFingerprint"] == summary["version"]["workingTreeFingerprint"]
    assert len(summary["scenarioResults"]) == 47
    assert summary["openDefects"] == []
    assert summary["overallStatus"] == "local_passed_with_environment_gaps"
    assert "G5" in summary["releaseRecommendation"]


def test_archived_acceptance_checkpoint_is_current_and_traceable() -> None:
    """可单独验收指定归档，无需在验收机上重启浏览器。"""
    archived = os.environ.get("LWA_W12_CHECKPOINT") or str(CHECKPOINT_DIR)
    summary = validate_acceptance_checkpoint(archived)
    assert summary["openDefects"] == []
    assert summary["version"]["workingTreeFingerprint"]
    assert len(summary["scenarioResults"]) == 47


def test_user_docs_cover_delivery_surfaces_and_no_internal_plans_in_docs() -> None:
    assert not (ROOT / "docs" / "plans").exists()
    deliverables = [
        "README.md",
        "docs/runtime-workspace.md",
        "docs/autostart.md",
        "docs/cli-reference.md",
        "docs/manager-page.md",
        "docs/agent-guide.md",
        "docs/security-boundary.md",
        "docs/https.md",
        "docs/known-limitations.md",
        "docs/operations-playbook.md",
        "docs/faq.md",
        "docs/acceptance-checklist.md",
        "docs/release-checklist.md",
    ]
    for rel in deliverables:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "visibility" in text or "可见范围" in text, rel
        # 用户文档必须保留未验/不支持边界，不能写成全部实机已验证
        if rel.startswith("docs/"):
            assert "builtin" in text or "未验" in text or "受限" in text, rel


def test_docs_distinguish_management_plane_from_public_app_scope() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    boundary = (ROOT / "docs" / "security-boundary.md").read_text(encoding="utf-8")
    manager = (ROOT / "docs" / "manager-page.md").read_text(encoding="utf-8")
    https_doc = (ROOT / "docs" / "https.md").read_text(encoding="utf-8")
    # README 中英文都不得保留与公网应用发布/loopback 模式冲突的旧范围声明。
    for stale in (
        "public hosting and remote Agent access are outside the current scope",
        "公网托管与远程 Agent 接入不在当前范围内",
        "LWA 面向局域网使用，公网托管",
    ):
        assert stale not in readme, stale
    assert "loopback by default" in readme
    assert "The management plane has no `public` scope" in readme
    assert "public `direct` listener or a `loopback` origin entry" in readme
    assert "Agent/MCP channel is local loopback only" in readme
    assert "管理面不提供 `public` 范围" in readme
    assert "公网 `direct` 监听或 `loopback` 回源入口" in readme
    # 安全边界必须明确区分管理面、应用公网入口与两层 Caddy/职责/保留。
    for marker in (
        "禁止 `public`",
        "direct",
        "loopback",
        "两层 Caddy 隔离",
        "职责分工表",
        "入口用途表",
        "旧转发残留风险",
        "直开/同源风险",
    ):
        assert marker in boundary, marker
    # 管理页必须保留“先选方式再自检”的语义顺序，不得把自检放在选择方式之前。
    assert "先显式二选一" in manager
    assert "未选方式时自检会被拒绝" in manager
    assert "公网 `direct`/`loopback` 专用入口" in https_doc
    assert "不产生管理路由" in https_doc
    assert "启用 HTTPS 不会自动授予 LAN 或 Tailscale 访问权限" in https_doc
    assert "LAN 和 Tailscale 的端口可能不同" in manager
    assert "局域网：http://192.168.1.10:17800/" not in manager


def test_expected_visibility_test_suites_exist() -> None:
    expected = [
        "test_visibility_policy.py",
        "test_visibility_gateway.py",
        "test_visibility_manager.py",
        "test_visibility_private.py",
        "test_visibility_public.py",
        "test_visibility_status.py",
        "test_visibility_migration.py",
        "test_visibility_acceptance.py",
        "test_visibility_w12_evidence.py",
    ]
    missing = [name for name in expected if not (SCRIPTS / name).is_file()]
    assert missing == []


# ---- W12 文档一致性：隔离重放命令示例 + 校对模板与界面操作顺序 ----


def _extract_access_set_command_lines() -> list[str]:
    text = (ROOT / "docs" / "cli-reference.md").read_text(encoding="utf-8")
    match = re.search(
        r"^### 实例、出口与状态\s*$(.*?)(?=^### |\Z)", text, re.M | re.S
    )
    assert match, "docs/cli-reference.md 缺少实例、出口与状态小节"
    section = match.group(1)
    lines: list[str] = []
    for block in re.findall(r"```bash\n(.*?)```", section, re.S):
        for raw in block.replace("\\\n", " ").splitlines():
            line = raw.strip()
            if not line.startswith("lwa access set demo "):
                continue
            if "|" in line:  # 预设枚举占位行，不是可直接执行的单条命令
                continue
            lines.append(line)
    return lines


def _access_set_target_signature(tokens: list[str]) -> tuple[str, ...]:
    assert tokens and tokens[0] == "lwa", tokens
    args = tokens[1:]
    target: list[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        if token in {"--preview", "--confirm", "--json"}:
            i += 1
        elif token in {"--preview-digest", "--operation-id"}:
            i += 2
        else:
            target.append(token)
            i += 1
    return tuple(target)


def _assert_access_set_pairs(
    commands: list[list[str]],
) -> tuple[list[list[str]], list[list[str]]]:
    previews = [tokens for tokens in commands if "--preview" in tokens]
    confirms = [tokens for tokens in commands if "--preview-digest" in tokens]
    if not previews or not confirms:
        raise AssertionError("access set 示例缺少预览或确认命令")
    preview_by_sig = {_access_set_target_signature(tokens): tokens for tokens in previews}
    missing = [
        " ".join(tokens)
        for tokens in confirms
        if _access_set_target_signature(tokens) not in preview_by_sig
    ]
    if missing:
        raise AssertionError(
            "确认命令缺少目标参数一致的预览命令（会触发 stale_preview）: " + " | ".join(missing)
        )
    return previews, confirms


def test_cli_reference_access_set_examples_pair_and_replay_in_isolated_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1422/1428：按文档逐字重放预览→确认，两组均须成功且目标参数一致。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import access as access_cli
    from local_webpage_access.cli import app as cli_app
    from local_webpage_access.config import new_workspace_config_text
    from local_webpage_access.models import (
        DesiredState,
        InstanceManifest,
        Kind,
        ResourceProfile,
        Runtime,
        ServingMode,
        StaticConfig,
        Status,
    )
    from local_webpage_access.paths import Workspace
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import ensure_instance_identity
    from local_webpage_access.visibility_store import get_instance_state
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    commands = [shlex.split(line) for line in _extract_access_set_command_lines()]
    previews, confirms = _assert_access_set_pairs(commands)
    assert any("--lan-network" in tokens and "--private" in tokens for tokens in previews)
    assert any("public" in tokens and "--mode" in tokens for tokens in previews)
    assert any("public" in tokens and "--private" in tokens for tokens in confirms)
    # 旧文档的错配示例必须被识别，不能静默通过。
    with pytest.raises(AssertionError, match="stale_preview"):
        _assert_access_set_pairs(
            [
                shlex.split(
                    "lwa access set demo --private lan --lan-network 192.168.1.0/24 --preview --json"
                ),
                shlex.split(
                    "lwa access set demo --private lan --preview-digest <digest> --confirm --json"
                ),
            ]
        )

    def make_workspace(run_dir: Path, *, enable_outlet: bool):
        root = run_dir / "ws"
        ws = Workspace(root)
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        reg = Registry(ws.db_path)
        reg.open()
        reg.upsert_from_manifest(
            InstanceManifest(
                id="demo",
                name="Demo",
                version="1",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(hostPort=21001),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        )
        ensure_instance_identity(reg, "demo", default_private=[])
        reg.close()
        gateway = FakeVisibilityGateway()
        monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
        runner = CliRunner()
        base = ["--workspace", str(root), "access"]
        if enable_outlet:
            res = runner.invoke(cli_app, [*base, "outlet", "--enable", "--preview", "--json"])
            assert res.exit_code == 0, res.output
            payload = json.loads(res.stdout)
            preview = payload["preview"]
            digest = preview.get("confirmationDigest") or preview.get("confirmation_digest")
            assert digest, payload
            res = runner.invoke(
                cli_app,
                [*base, "outlet", "--enable", "--preview-digest", digest, "--json"],
            )
            assert res.exit_code == 0, res.output
        return runner, base, ws, cli_app

    def state(ws: Workspace) -> dict:
        reg = Registry(ws.db_path)
        reg.open()
        try:
            current = get_instance_state(reg, "demo")
        finally:
            reg.close()
        assert current is not None
        return current

    def replay(preview_tokens: list[str], run_dir: Path, *, enable_outlet: bool):
        sig = _access_set_target_signature(preview_tokens)
        confirm_tokens = next(
            tokens
            for tokens in confirms
            if _access_set_target_signature(tokens) == sig
        )
        runner, base, ws, app_obj = make_workspace(run_dir, enable_outlet=enable_outlet)
        before = state(ws)
        res = runner.invoke(app_obj, [*base, *preview_tokens[2:]])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload.get("ok") is True, payload
        preview = payload["preview"]
        digest = preview.get("confirmationDigest") or preview.get("confirmation_digest")
        assert digest, payload
        assert state(ws) == before, "预览不得写入状态"
        confirm_args = [
            digest if token == "<digest>" else token for token in confirm_tokens[2:]
        ]
        res = runner.invoke(app_obj, [*base, *confirm_args])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload.get("ok") is True, payload
        return ws, preview, state(ws)

    private_preview = next(
        tokens
        for tokens in previews
        if "--private" in tokens
        and "--lan-network" in tokens
        and "public" not in tokens
    )
    _ws, preview, after = replay(
        private_preview, tmp_path / "private-replay", enable_outlet=False
    )
    assert "lan" in preview["target_policy"]["private"]
    assert "lan" in after["private_scope"]

    public_preview = next(
        tokens
        for tokens in previews
        if "public" in tokens and "--mode" in tokens and "--listen-port" in tokens
    )
    _ws, preview, after = replay(
        public_preview, tmp_path / "public-replay", enable_outlet=True
    )
    assert preview["target_policy"]["public"]["mode"] == "loopback"
    assert after["public_mode"] == "loopback"
    assert "lan" in after["private_scope"]


def test_new_workspace_template_and_manager_ui_order_match_docs() -> None:
    from local_webpage_access.config import new_workspace_config_text

    template = new_workspace_config_text()
    assert re.search(r"^managerHost:\s*127\.0\.0\.1\s*$", template, re.M)
    assert re.search(r"^instanceBindHost:\s*127\.0\.0\.1\s*$", template, re.M)
    visibility_block = template.split("visibility:", 1)[1]
    assert "scope: local" in visibility_block
    assert "private: []" in visibility_block
    assert "enabled: false" in visibility_block

    manager_doc = (ROOT / "docs" / "manager-page.md").read_text(encoding="utf-8")
    runtime_doc = (ROOT / "docs" / "runtime-workspace.md").read_text(encoding="utf-8")
    assert "managerHost: 127.0.0.1" in manager_doc
    assert "0.0.0.0:17800" in manager_doc  # 旧模型说明仍明确区分
    assert "instanceBindHost: 127.0.0.1" in runtime_doc
    assert "应用默认私有范围为 `[]`" in runtime_doc

    step = re.search(r"^5\. \*\*实例公网发布\*\*：(.+)$", manager_doc, re.M)
    assert step, "docs/manager-page.md 缺少第 5 步实例公网发布说明"
    body = step.group(1)
    # 实际界面要求先选择接入方式，自检才被允许；切换后清空旧自检与旧预览。
    assert min(body.index("loopback"), body.index("direct")) < body.index("公开前自检") < body.index(
        "预览并确认"
    )
    assert "清空旧自检结果与旧预览" in body

    app_js = (
        ROOT / "src" / "local_webpage_access" / "manager_static" / "app.js"
    ).read_text(encoding="utf-8")
    preflight_start = app_js.index("visibilityPreflight: function")
    mode_error = app_js.index("公开前自检必须先选择", preflight_start)
    preflight_fetch = app_js.index('apiFetch(this, "/api/visibility/preflight"', preflight_start)
    assert preflight_start < mode_error < preflight_fetch
    between = app_js[preflight_start:preflight_fetch]
    assert "if (!mode)" in between
    assert between.index("if (!mode)") < between.index("公开前自检必须先选择")
    invalidate_start = app_js.index("visibilityInvalidateInstancePublic: function")
    invalidate_end = app_js.index("visibilityCancelInstancePublic: function", invalidate_start)
    invalidate_body = app_js[invalidate_start:invalidate_end]
    assert "mapSet(this.visibility.preflight, instanceId, null)" in invalidate_body
    assert "mapSet(this.visibility.instancePreview, instanceId, null)" in invalidate_body
