# 混合可见范围验收样本（W00.04）

本目录保存隔离验收用的静态内容样本，与生产 `runtime/` 无关，不含真实地址、账号或私钥。
标记均以 `LWA-SAMPLE-` 开头，可在同一页返回 200 时辨别串站。

| 样本 | 标记 | 预期范围 | 说明 |
| --- | --- | --- | --- |
| `scratch/` | `LWA-SAMPLE-SCRATCH-7f3a9c1e` | `local` | 本机调试对照 |
| `album/` | `LWA-SAMPLE-ALBUM-2c8d4e6f` | `lan` | 家庭相册对照 |
| `ledger/` | `LWA-SAMPLE-LEDGER-5a1b7d9c` | `tailscale` | 个人账本对照 |
| `demo/` | `LWA-SAMPLE-DEMO-9e2f6a4b` | `local` → `public:direct` → 撤回 | 直接对外发布与撤回对照 |
| `blog/` | `LWA-SAMPLE-BLOG-4d7c1f8a` | `local` → `public:loopback` | 仅回环反代对照 |
| `root-alpha/` | `LWA-SAMPLE-ROOT-ALPHA-6b0e3d2f` | 私网独立受限端口 | 引用绝对 `/style.css`、`/app.js`，不能子路径部署 |
| `root-beta/` | `LWA-SAMPLE-ROOT-BETA-1f5a8c7d` | 私网独立受限端口 | 与 `root-alpha` 同时使用根路径，验证无串站 |

`manifest.json` 同时列出旧版对照变体（有别名 / 无别名 / Docker / builtin），供 W04、W06、W07、W09、W12 复用。

## 配套范围、平台与脱敏实机证据夹具

| 路径 | 用途 |
| --- | --- |
| `first-release-scope.json` | 首版支持范围与 15 条 / 18 项场景 `confirmed_deferred` 清单（含延期理由、重验条件及用户文档引用） |
| `tailscale-platforms.json` | W00.06 Tailscale 平台实采路径证据（macOS 14+ 与 Ubuntu 24.04 LTS） |
| `environment_evidence/` | 19 份受 SHA-256 指纹校验的脱敏实机/隔离环境证据（A01/A03/A04/A08/A10/A11/A14/A16/A18/A19/A20/A21/A22/A24/A30/A32/X12/X13/X14）及 1 份 `X09-platform-scope-consistency.json` 一致性复核记录（`X09` 归入 `confirmed_deferred`，不计入 `passed` 实机证据） |

可见范围验收见 `tests/scripts/test_visibility_acceptance.py`、`tests/scripts/test_visibility_w12_evidence.py`、`tests/scripts/test_w12_audit_fixes.py` 及 `tests/scripts/test_visibility_{policy,private,gateway,public,status,manager,migration}.py`。
