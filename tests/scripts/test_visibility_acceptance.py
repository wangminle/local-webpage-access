"""W12.01：32 个有效 A 场景与 X01–X15 的本地证据映射、缺口与文档一致性测试。

本测试不把缺少真实 LAN/Tailscale/公网/Windows/WSL/Docker/浏览器的环境标为通过：
每条场景分别记录本地自动化证据、本地状态与尚未验证的环境。后续实机复核应补充
独立证据文件后再更新对应条目的 missing_environment/overall_status。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "tests" / "scripts"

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
            "test_visibility_binding.py",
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
            "test_visibility_binding.py",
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
            "test_visibility_interfaces.py",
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
            "test_visibility_proxy_isolation.py",
            "test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access",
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
        ),
        "missing_environment": ["真实隔离 Caddy 外部请求证据"],
    },
    "A06": {
        "title": "工作区私有默认范围与 inbox 导入",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_changes.py",
            "test_import_sources_initial_private_default_ignores_package_public_claims",
            "test_daemon_inbox_uses_workspace_default_and_conflict_cannot_override",
        ) + _ev(
            "test_visibility_interfaces.py",
            "test_defaults_api_rejects_public_and_stale_digest",
        ),
        "missing_environment": [],
    },
    "A07": {
        "title": "出口激活时投递包声明 public 被忽略且不影响已有实例",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_changes.py",
            "test_import_sources_initial_private_default_ignores_package_public_claims",
        ) + _ev(
            "test_visibility_interfaces.py",
            "test_cli_import_visibility_private_and_rejects_public",
        ),
        "missing_environment": [],
    },
    "A08": {
        "title": "builtin/网关缺失/端口直接映射残留报告",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_binding.py",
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
            "test_visibility_changes.py",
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
            "test_visibility_interfaces.py",
            "test_management_api_preview_confirm_stale_and_recovery",
            "test_cli_manager_visibility_preview_confirm_and_reject_public",
        ) + _ev(
            "test_visibility_ui.py",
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
            "test_visibility_binding.py",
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
            "test_visibility_changes.py",
            "test_public_instance_source_change_requires_two_confirmations_and_update_preserves_auth",
        ) + _ev(
            "test_visibility_private.py",
            "test_drift_reconciliation_revokes_only_affected_scope",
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
            "test_visibility_proxy_isolation.py",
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
            "test_visibility_changes.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_alias_retraction_supports_multiple_aliases_and_change_hook",
        ),
        "missing_environment": ["真实公网/外部代理旧映射复核"],
    },
    "A23": {
        "title": "公开实例换源/克隆/跨机恢复不自动指向新内容",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_changes.py",
            "test_public_instance_source_change_requires_two_confirmations_and_update_preserves_auth",
            "test_restore_clone_and_host_change_never_revive_public_grants",
        ),
        "missing_environment": ["真实跨机恢复环境"],
    },
    "A24": {
        "title": "上层代理独立域名/路径映射",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public_modes.py",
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
            "test_visibility_public_modes.py",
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
            "test_visibility_changes.py",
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
            "test_visibility_changes.py",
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
            "test_visibility_public_modes.py",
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
            "test_visibility_public_modes.py",
            "test_loopback_mode_guide_is_loopback_only_and_kept_available_without_proxy",
        ),
        "missing_environment": ["真实隔离 Caddy 回环监听与重启前后复核"],
    },
    "A33": {
        "title": "同工作区混用并切换两种方式",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_public_modes.py",
            "test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds",
            "test_two_instances_mixed_modes_and_single_revoke_preserve_other",
        ) + _ev(
            "test_visibility_ui.py",
            "test_visibility_ui_state_machine_preview_confirm_no_implicit_write",
        ),
        "missing_environment": ["真实公网观察点与真实浏览器复核"],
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
            "test_visibility_changes.py",
            "test_concurrent_changes_one_winner_and_stale_async_callback_rejected",
        ),
        "missing_environment": [],
    },
    "X02": {
        "title": "撤回/自愈/删除/端口分配并发与边界中断",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_changes.py",
            "test_delete_retraction_reserves_public_port_and_alias_and_blocks_reuse",
            "test_two_workspaces_competing_for_same_public_port",
        ) + _ev(
            "test_visibility_policy.py",
            "test_operation_journal_idempotency_and_stage_updates",
            "test_resource_reservations_survive_delete_and_block_reuse_until_release",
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
        ),
        "missing_environment": ["真实旧工作区与跨机恢复"],
    },
    "X05": {
        "title": "CLI/管理页/API/Agent 同实例对照",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_interfaces.py",
            "test_outlet_and_instance_policy_public_publish_revoke_api",
            "test_concurrent_tab_stale_preview_conflict",
            "test_agent_visibility_redacted_preview_and_trusted_confirmation_gate",
        ) + _ev(
            "test_visibility_ui.py",
            "test_visibility_ui_state_machine_preview_confirm_no_implicit_write",
        ),
        "missing_environment": ["真实浏览器与真实 Agent/MCP 进程联调"],
    },
    "X06": {
        "title": "冷启动/断网恢复/自动更新后管理边界与清理",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_binding.py",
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
            "test_visibility_changes.py",
            "test_two_workspaces_competing_for_same_public_port",
        ) + _ev(
            "test_visibility_proxy_isolation.py",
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
            "test_visibility_private.py",
            "test_linux_candidates_include_trusted_prefix_and_exclude_virtual",
            "test_macos_candidate_parses_netmask_without_guessing",
        ),
        "missing_environment": ["Windows/WSL 实机平台报告"],
    },
    "X10": {
        "title": "正式 CLI 重放出口/预览/授权/查询/撤回/诊断",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_cli_preview.py",
            "test_cli_show_and_outlet_flow_with_missing_confirmation",
            "test_cli_set_public_preview_confirm_reject_and_revoke",
            "test_cli_query_is_readonly_and_public_outlet_command_cleanup",
        ),
        "missing_environment": ["正式 CLI 与真实隔离 Caddy 端到端重放"],
    },
    "X11": {
        "title": "隔离安装器/Caddy 安装选择/退出码/JSON",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_gateway_install.py",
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
            "test_visibility_proxy_isolation.py",
            "test_foreign_or_unknown_caddy_ownership_stops_operation",
            "test_g1_real_isolated_caddy_compares_plan_runtime_and_positive_negative_access",
        ),
        "missing_environment": ["真实外部 Caddy 实例与真实浏览器"],
    },
    "X13": {
        "title": "旧代理映射/删除后端口与别名保留/确认释放",
        "local_status": "local_pass",
        "evidence": _ev(
            "test_visibility_changes.py",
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
            "test_visibility_public_modes.py",
            "test_direct_mode_uses_non_loopback_protocol_http_without_proxy",
        ),
        "missing_environment": ["真实无代理隔离网关运行观察"],
    },
    "X15": {
        "title": "两种方向切换失败/重启/双栈/重放",
        "local_status": "partial",
        "evidence": _ev(
            "test_visibility_public_modes.py",
            "test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds",
        ) + _ev(
            "test_visibility_changes.py",
            "test_concurrent_changes_one_winner_and_stale_async_callback_rejected",
        ),
        "missing_environment": ["真实进程重启/双栈监听与失败注入观察"],
    },
}


def test_acceptance_matrix_covers_every_valid_scenario_without_false_pass() -> None:
    assert list(SCENARIOS)[: len(VALID_A_IDS)] == VALID_A_IDS
    assert [key for key in SCENARIOS if key.startswith("X")] == VALID_X_IDS
    assert len(VALID_A_IDS) == 32
    assert len(SCENARIOS) == 32 + 15
    for key, entry in SCENARIOS.items():
        assert entry["title"], key
        assert entry["local_status"] in {"local_pass", "partial"}, key
        assert entry["evidence"], key
        # 缺少真实环境证据时绝不标为整体通过；必须明列缺失环境
        if entry["missing_environment"]:
            assert entry.get("overall_status", "environment_unverified") != "passed", key
            assert entry["missing_environment"], key
        # 每条证据文件与测试节点必须真实存在，避免幽灵引用
        for ref in entry["evidence"]:
            rel, node = ref.split("::", 1)
            path = ROOT / rel
            assert path.is_file(), f"{key}: missing evidence file {rel}"
            text = path.read_text(encoding="utf-8")
            assert f"def {node}(" in text, f"{key}: missing test node {node} in {rel}"


def test_acceptance_does_not_claim_unverified_remote_environments() -> None:
    # 真实 LAN/Tailscale/公网/Windows/WSL/Docker/浏览器 等外部环境需另行留证；
    # 本仓当前没有实机证据的条目必须保留 missing_environment。
    for key in ("A12", "A13", "A14", "A15", "A17", "A24", "A25", "A30", "A31", "A32"):
        assert SCENARIOS[key]["missing_environment"], key
    assert SCENARIOS["A31"]["local_status"] != "local_pass"
    assert SCENARIOS["A32"]["local_status"] != "local_pass"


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


def test_expected_visibility_test_suites_exist() -> None:
    expected = [
        "test_visibility_baseline.py",
        "test_visibility_policy.py",
        "test_visibility_changes.py",
        "test_visibility_binding.py",
        "test_visibility_gateway_install.py",
        "test_visibility_gateway.py",
        "test_visibility_proxy_isolation.py",
        "test_visibility_manager.py",
        "test_visibility_private.py",
        "test_visibility_public.py",
        "test_visibility_public_modes.py",
        "test_visibility_cli_preview.py",
        "test_visibility_status.py",
        "test_visibility_migration.py",
        "test_visibility_interfaces.py",
        "test_visibility_ui.py",
        "test_visibility_acceptance.py",
    ]
    missing = [name for name in expected if not (SCRIPTS / name).is_file()]
    assert missing == []
