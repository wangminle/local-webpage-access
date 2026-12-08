"""BUG-843：access review 的 API 探测口径（GET 证据语义 + 拼接折叠 + 不确定分级）。

证据来自 CHK-401 E 项现网实测三例：POST-only 端点被 GET 404 误判错位
（prd-review-v035）、bundle 前缀拼接形态抽不出真实路径（funasr-workbench）、
const 拼接字面量被当绝对路径（patent-disclosure-workflow-v1）。
"""

from __future__ import annotations

import pytest

from local_webpage_access import access
from local_webpage_access.access import (
    InstanceAccessReport,
    UrlProbe,
    _check_api_paths,
    _extract_api_paths,
    _openapi_verbs_for,
    _parse_openapi_methods,
)
from local_webpage_access.config import Config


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
