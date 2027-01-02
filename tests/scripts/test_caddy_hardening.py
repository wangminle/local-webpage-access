"""Caddy 硬化的单元与隔离真实进程测试（脱敏日志、静态预压缩）。"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from local_webpage_access.caddy_logging import (
    has_redacted_global_log,
    has_unredacted_log_config,
    redact_legacy_format_json,
    render_access_log_block,
    render_global_log_options,
)
from local_webpage_access.hosting import sync_dir
from local_webpage_access.static_precompress import (
    StaticPrecompressError,
    inject_precompressed_directive,
    precompress_directory,
)
from tests.scripts._caddy import caddy_binary


def test_render_access_log_block_redacts_required_fields() -> None:
    text = render_access_log_block("`/tmp/access.log`")
    assert "log {" in text
    assert "roll_size 10mb" in text
    assert "roll_keep 3" in text
    assert "format filter {" in text
    assert "wrap json" in text
    assert "request>uri query {" in text
    assert "delete token" in text
    assert "request>headers>X-Lwa-Token delete" in text
    assert "request>headers>Referer delete" in text
    assert "resp_headers>Location delete" in text
    assert "format json" not in text


def test_render_global_log_options_redacts_error_logs() -> None:
    text = render_global_log_options()
    assert "log default {" in text
    assert "format filter {" in text
    assert "wrap json" in text
    assert "delete token" in text
    assert "request>headers>X-Lwa-Token delete" in text
    assert "request>headers>Referer delete" in text
    assert "resp_headers>Location delete" in text


def test_redact_legacy_format_json_preserves_indent_and_newline() -> None:
    legacy = "log {\n\t\tformat json\n}\n"
    converted = redact_legacy_format_json(legacy)
    assert "\t\tformat filter {" in converted
    assert "\t\t\twrap json" in converted
    assert "format json" not in converted
    assert converted.endswith("\n")


def test_redact_legacy_handles_block_json_and_log_without_format() -> None:
    block_json = (
        "site {\n"
        "\tlog {\n"
        "\t\toutput file `/tmp/a.log` {\n"
        "\t\t\troll_size 10mb\n"
        "\t\t}\n"
        "\t\tformat json {\n"
        "\t\t\tmessage_key msg\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    converted = redact_legacy_format_json(block_json)
    assert "format json" not in converted
    assert "message_key" not in converted
    assert converted.count("format filter {") == 1
    assert "resp_headers>Location delete" in converted
    assert "roll_size 10mb" in converted
    assert converted.endswith("}\n")
    assert redact_legacy_format_json(converted) == converted
    assert has_unredacted_log_config(converted) is False

    no_format = (
        "site {\n"
        "\tlog {\n"
        "\t\toutput file `/tmp/b.log` {\n"
        "\t\t\troll_size 10mb\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    repaired = redact_legacy_format_json(no_format)
    assert "format filter {" in repaired
    assert "delete token" in repaired
    assert "roll_size 10mb" in repaired
    assert has_unredacted_log_config(no_format) is True
    assert redact_legacy_format_json(repaired) == repaired


def test_render_plan_config_always_includes_redacted_global_default_log() -> None:
    from local_webpage_access.visibility_routes import RoutePlan, render_plan_config

    text = render_plan_config(RoutePlan(workspace_id="ws", routes=()))
    assert "log default {" in text
    assert "format filter {" in text
    assert "resp_headers>Location delete" in text
    assert has_redacted_global_log(text) is True


def test_precompress_directory_generates_valid_sidecars_and_preserves_assets(
    tmp_path: Path,
) -> None:
    """BUG-1598/1592：生成侧车但绝不删除构建产物中的独立压缩资产。"""
    (tmp_path / "index.html").write_text("<h1>你好</h1>" * 100, encoding="utf-8")
    (tmp_path / "app.js").write_text("console.log('x');" * 100, encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"PNG" * 20)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    assets = {
        "downloads/release.tar.gz": b"TAR-GZ-DOWNLOAD",
        "downloads/weights.bin.zst": b"BIN-ZST-DOWNLOAD",
        "downloads/model.bin.br": b"BIN-BR-DOWNLOAD",
        "downloads/payload.js.gz": gzip.compress(b"standalone-compressed-js"),
    }
    for name, payload in assets.items():
        (tmp_path / name).write_bytes(payload)

    report = precompress_directory(tmp_path, encoders=("gzip", "zstd"))

    assert report.files == 2
    assert report.gzip_files == 2
    assert report.zstd_files == 2
    assert report.removed == 0
    for name, payload in assets.items():
        assert (tmp_path / name).read_bytes() == payload, name
    assert not (tmp_path / "logo.png.gz").exists()
    for original in ("index.html", "app.js"):
        raw = (tmp_path / original).read_bytes()
        assert gzip.decompress((tmp_path / f"{original}.gz").read_bytes()) == raw
        from compression import zstd

        assert zstd.decompress((tmp_path / f"{original}.zst").read_bytes()) == raw


def test_precompress_directory_preserves_valid_existing_sidecar(tmp_path: Path) -> None:
    original = tmp_path / "app.js"
    original.write_text("export const x = 1;" * 100, encoding="utf-8")
    existing = tmp_path / "app.js.gz"
    existing_payload = gzip.compress(original.read_bytes(), mtime=123)
    existing.write_bytes(existing_payload)

    report = precompress_directory(tmp_path, encoders=("gzip",))

    assert report.files == 1
    assert report.gzip_files == 0
    assert existing.read_bytes() == existing_payload


def test_precompress_directory_conflicting_sidecar_aborts_without_touching_files(
    tmp_path: Path,
) -> None:
    original = tmp_path / "app.js"
    original.write_bytes(b"new content" * 100)
    existing = tmp_path / "app.js.gz"
    existing.write_bytes(gzip.compress(b"old stale content"))
    (tmp_path / "index.html").write_text("hello" * 100, encoding="utf-8")

    with pytest.raises(StaticPrecompressError, match="内容与原文件不一致"):
        precompress_directory(tmp_path, encoders=("gzip", "zstd"))

    assert original.read_bytes() == b"new content" * 100
    assert existing.read_bytes() == gzip.compress(b"old stale content")
    assert not (tmp_path / "index.html.gz").exists()
    assert not (tmp_path / "index.html.zst").exists()


def test_precompress_directory_rejects_unverified_sidecar_of_unselected_encoder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1605：未入选本轮编码或宿主缺工具时，构建产物自带的旧/无效侧车不得放行给 Caddy。"""
    import local_webpage_access.static_precompress as sp

    # 1) 即使 encoders 仅指定 gzip/zstd，无效的 app.js.br 也必须被拦截且不生成半套侧车
    dir1 = tmp_path / "invalid_br"
    dir1.mkdir()
    (dir1 / "app.js").write_bytes(b"console.log('new');" * 50)
    (dir1 / "app.js.br").write_bytes(b"corrupt-brotli-sidecar")
    (dir1 / "index.html").write_text("hello" * 50, encoding="utf-8")
    with pytest.raises(StaticPrecompressError):
        precompress_directory(dir1, encoders=("gzip", "zstd"))
    assert not (dir1 / "index.html.gz").exists()
    assert not (dir1 / "index.html.zst").exists()

    # 2) 宿主缺少 brotli CLI 时，构建产物自带的 .br 侧车无法校验，同样必须中止
    dir2 = tmp_path / "missing_brotli"
    dir2.mkdir()
    (dir2 / "app.js").write_bytes(b"console.log('new');" * 50)
    (dir2 / "app.js.br").write_bytes(b"unverifiable-br")
    monkeypatch.setattr(sp, "_brotli_binary", lambda: None)
    with pytest.raises(StaticPrecompressError, match="brotli"):
        precompress_directory(dir2)
    assert not (dir2 / "app.js.gz").exists()


@pytest.mark.skipif(shutil.which("brotli") is None, reason="brotli CLI unavailable")
def test_precompress_directory_brotli_verified(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_text("export const x = 1;" * 100, encoding="utf-8")
    report = precompress_directory(tmp_path, encoders=("gzip", "zstd", "br"))
    assert report.brotli_files == 1
    proc = subprocess.run(
        [shutil.which("brotli") or "brotli", "-d", "-c", str(tmp_path / "app.js.br")],
        stdout=subprocess.PIPE,
        check=True,
    )
    assert proc.stdout == (tmp_path / "app.js").read_bytes()


def test_precompress_verification_failure_aborts_before_write(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / "index.html"
    target.write_text("hello" * 50, encoding="utf-8")
    import local_webpage_access.static_precompress as sp

    monkeypatch.setattr(sp, "_decompress", lambda kind, data: b"tampered")
    with pytest.raises(StaticPrecompressError, match="不一致"):
        precompress_directory(tmp_path, encoders=("gzip",))
    assert not (tmp_path / "index.html.gz").exists()


def test_sync_dir_precompress_failure_preserves_old_public(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "index.html").write_text("new" * 100, encoding="utf-8")
    (dst / "old.txt").write_text("old", encoding="utf-8")

    def boom(_root):
        raise StaticPrecompressError("boom")

    monkeypatch.setattr("local_webpage_access.static_precompress.precompress_directory", boom)
    with pytest.raises(StaticPrecompressError):
        sync_dir(src, dst, precompress=True)
    assert (dst / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (dst / "index.html").exists()
    assert not list(tmp_path.glob(".dst.new-*"))


def test_sync_dir_default_off_does_not_generate_sidecars(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    (src / "index.html").write_text("hello" * 100, encoding="utf-8")
    sync_dir(src, dst)
    assert (dst / "index.html").is_file()
    assert not list(dst.glob("*.gz"))
    assert not list(dst.glob("*.zst"))
    assert not list(dst.glob("*.br"))


def test_inject_precompressed_directive_into_plain_file_server() -> None:
    text = ":8080 {\n\tfile_server\n}\n"
    injected = inject_precompressed_directive(text)
    assert "file_server {\n\t\tprecompressed br zstd gzip\n\t}" in injected
    # 已有 precompressed 不重复注入
    assert inject_precompressed_directive(injected) == injected


def test_route_render_precompressed_directive() -> None:
    from local_webpage_access.visibility_routes import (
        RouteEntry,
        compile_route_plan,
        render_scope_routes,
    )

    base = dict(
        entry_id="local:demo",
        workspace_id="ws",
        scope="local",
        access_mode="local",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=18001,
        instance_id="demo",
        instance_identity="identity-demo",
        source="instance.local.static",
        serve="static",
        root="/tmp/public",
    )
    plan = compile_route_plan(
        "ws",
        [RouteEntry(**base, precompressed=True)],
    )
    text = "\n".join(render_scope_routes(plan, "local"))
    assert "file_server {" in text
    assert "precompressed br zstd gzip" in text
    assert "encode gzip" in text

    plan_off = compile_route_plan("ws", [RouteEntry(**base, precompressed=False)])
    text_off = "\n".join(render_scope_routes(plan_off, "local"))
    assert "precompressed" not in text_off
    assert "\tfile_server\n" in text_off


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_http(port: int) -> None:
    last: Exception | None = None
    for _ in range(150):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.2) as resp:
                resp.read()
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.05)
    raise AssertionError(f"Caddy 未就绪: {last}")


@pytest.mark.skipif(caddy_binary() is None, reason="本机无 caddy 可执行文件")
def test_real_caddy_redacts_filter_log_and_serves_precompressed(tmp_path: Path) -> None:
    binary = caddy_binary()
    assert binary is not None
    root = tmp_path / "public"
    root.mkdir()
    (root / "index.html").write_text("<h1>hello</h1>" * 200, encoding="utf-8")
    precompress_directory(root)
    port = _free_port()
    access_log = tmp_path / "access.log"
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(
        "{\n\tadmin off\n}\n"
        f":{port} {{\n"
        f"\troot * `{root}`\n"
        "\ttry_files {path} {path}/ /index.html\n"
        "\tfile_server {\n\t\tprecompressed br zstd gzip\n\t}\n"
        "\tencode gzip\n"
        f"{render_access_log_block('`' + str(access_log) + '`')}\n"
        "}\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [binary, "run", "--config", str(cfg)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_http(port)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/?token=SECRET_QUERY&lang=zh",
            headers={
                "X-Lwa-Token": "SECRET_HEADER",
                "Referer": "http://example.test/?token=SECRET_REF",
                "Accept-Encoding": "br, zstd, gzip",
            },
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            encoding = resp.headers.get("Content-Encoding")
            body = resp.read()
        assert encoding in ("br", "zstd", "gzip")
        if encoding == "br":
            proc_br = subprocess.run(
                [shutil.which("brotli") or "brotli", "-d", "-c"],
                input=body,
                stdout=subprocess.PIPE,
                check=True,
            )
            assert proc_br.stdout == (root / "index.html").read_bytes()
        elif encoding == "zstd":
            from compression import zstd

            assert zstd.decompress(body) == (root / "index.html").read_bytes()
        else:
            assert gzip.decompress(body) == (root / "index.html").read_bytes()

        head = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            method="HEAD",
            headers={"Accept-Encoding": "br, zstd, gzip"},
        )
        with urllib.request.urlopen(head, timeout=3) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Encoding") in ("br", "zstd", "gzip")

        time.sleep(0.2)
        assert access_log.is_file()
        lines = [json.loads(line) for line in access_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert lines
        for entry in lines:
            request = entry.get("request", {})
            assert "token=" not in str(request.get("uri", ""))
            headers = request.get("headers", {})
            assert "X-Lwa-Token" not in headers
            assert "Referer" not in headers
            assert "SECRET" not in json.dumps(entry)
        assert any("lang=zh" in str(e.get("request", {}).get("uri", "")) for e in lines)
        assert any(e.get("status") == 200 for e in lines)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _wait_port(port: int) -> None:
    last: Exception | None = None
    for _ in range(150):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError as exc:
            last = exc
            time.sleep(0.05)
    raise AssertionError(f"Caddy 端口未就绪: {last}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return None


@pytest.mark.skipif(caddy_binary() is None, reason="本机无 caddy 可执行文件")
def test_real_caddy_redacts_error_log_and_redirect_location(tmp_path: Path) -> None:
    """BUG-1593/1594：502 错误日志与 308 Location 均不泄露凭据。"""
    binary = caddy_binary()
    assert binary is not None
    root = tmp_path / "public"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "index.html").write_text("ok", encoding="utf-8")
    static_port = _free_port()
    dead_port = _free_port()
    access_log = tmp_path / "access.log"
    runtime_log = tmp_path / "caddy-runtime.log"
    cfg = tmp_path / "Caddyfile"
    cfg.write_text(
        "{\n"
        "\tadmin off\n"
        f"{render_global_log_options(indent='\t')}\n"
        "}\n"
        f":{static_port} {{\n"
        f"\troot * `{root}`\n"
        "\tfile_server\n"
        f"{render_access_log_block('`' + str(access_log) + '`')}\n"
        "}\n"
        f":{dead_port} {{\n"
        f"\treverse_proxy 127.0.0.1:{_free_port()}\n"
        f"{render_access_log_block('`' + str(access_log) + '`')}\n"
        "}\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        }
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    with runtime_log.open("wb") as err_fh:
        proc = subprocess.Popen(
            [binary, "run", "--config", str(cfg)],
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            env=env,
        )
        try:
            _wait_port(static_port)
            _wait_port(dead_port)
            redirect_req = urllib.request.Request(
                f"http://127.0.0.1:{static_port}/sub?token=SECRET_LOCATION"
            )
            with pytest.raises(urllib.error.HTTPError) as redirect_exc:
                opener.open(redirect_req, timeout=3)
            assert redirect_exc.value.code == 308
            assert "SECRET_LOCATION" in redirect_exc.value.headers.get("Location", "")

            error_req = urllib.request.Request(
                f"http://127.0.0.1:{dead_port}/api?token=SECRET_ERROR_QUERY",
                headers={
                    "X-Lwa-Token": "SECRET_ERROR_HEADER",
                    "Referer": "http://example.test/?token=SECRET_ERROR_REFERER",
                    "Authorization": "Bearer SECRET_ERROR_BEARER",
                    "Cookie": "s=SECRET_ERROR_COOKIE",
                },
            )
            with pytest.raises(urllib.error.HTTPError) as error_exc:
                opener.open(error_req, timeout=3)
            assert error_exc.value.code == 502
            time.sleep(0.3)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    access_text = access_log.read_text(encoding="utf-8")
    error_text = runtime_log.read_text(encoding="utf-8", errors="replace")
    secrets = (
        "SECRET_LOCATION",
        "SECRET_ERROR_QUERY",
        "SECRET_ERROR_HEADER",
        "SECRET_ERROR_REFERER",
        "SECRET_ERROR_BEARER",
        "SECRET_ERROR_COOKIE",
    )
    for secret in secrets:
        assert secret not in access_text
        assert secret not in error_text
    entries = [
        json.loads(line)
        for line in access_text.splitlines()
        if line.strip()
    ]
    assert any(entry.get("status") == 308 for entry in entries)
    for entry in entries:
        assert "Location" not in (entry.get("resp_headers") or {})
    assert "502" in error_text


@pytest.mark.parametrize("name", ["app.js", "image.png"])
def test_unavailable_brotli_cannot_publish_unverified_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """BUG-1605：Caddy 对所有扩展名尝试协商，缺少校验器不得发布旧副本。"""
    from local_webpage_access import static_precompress as sp

    monkeypatch.setattr(sp, "_brotli_binary", lambda: None)
    src, dst = tmp_path / "dist", tmp_path / "public"
    src.mkdir()
    dst.mkdir()
    (dst / name).write_bytes(b"live")
    (src / name).write_bytes(b"new")
    stale = src / (name + ".br")
    stale.write_bytes(b"stale-not-br")
    with pytest.raises(StaticPrecompressError, match="brotli"):
        sync_dir(src, dst, precompress=True)
    assert (dst / name).read_bytes() == b"live"
    assert not (dst / (name + ".br")).exists()
    assert stale.read_bytes() == b"stale-not-br"
    assert not list(tmp_path.glob(".public.new-*"))


def test_unselected_existing_gzip_must_match_even_without_generation(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_bytes(b"new")
    compressed = tmp_path / "app.js.gz"
    compressed.write_bytes(gzip.compress(b"old"))
    with pytest.raises(StaticPrecompressError, match="不一致"):
        precompress_directory(tmp_path, encoders=())
    payload = gzip.compress(b"new")
    compressed.write_bytes(payload)
    report = precompress_directory(tmp_path, encoders=())
    assert report.gzip_files == 0 and compressed.read_bytes() == payload


@pytest.mark.parametrize("directive", ["log", "log demo # access"])
def test_bare_access_log_is_redacted_and_idempotent(directive: str) -> None:
    text = f":18000 {{\n\t{directive}\n\trespond ok\n}}\n"
    assert has_unredacted_log_config(text)
    normalized = redact_legacy_format_json(text)
    assert "resp_headers>Location delete" in normalized
    assert "respond ok" in normalized
    if "demo" in directive:
        assert "log demo {" in normalized and "# access" in normalized
    assert not has_unredacted_log_config(normalized)


@pytest.mark.parametrize("before,after", [
    ("delete token", "# delete token"),
    ("delete token", "delete token_backup"),
    ("request>uri query", "request>other query"),
])
def test_incomplete_redaction_rule_is_detected(before: str, after: str) -> None:
    old = render_global_log_options().replace(before, after)
    assert not has_redacted_global_log("{\n" + old + "\n}")
    assert has_unredacted_log_config(old)


def test_mixed_case_sidecar_follows_filesystem_lookup(tmp_path: Path) -> None:
    """大小写不敏感卷上，Caddy 按 .br 查找时也会命中 .BR。"""
    (tmp_path / "app.js").write_bytes(b"current")
    asset = tmp_path / "app.js.BR"
    asset.write_bytes(b"invalid-brotli")
    if (tmp_path / "app.js.br").is_file():
        with pytest.raises(StaticPrecompressError):
            precompress_directory(tmp_path, encoders=())
    else:
        precompress_directory(tmp_path, encoders=())
    assert asset.read_bytes() == b"invalid-brotli"


# ---- W03/H3 预压缩副本受限校验、输出预算与正常压缩对照 -------------------------


def test_w03_3_h3_existing_sidecar_symlink_rejected_without_reading_outside(
    tmp_path: Path,
) -> None:
    root = tmp_path / "public"
    root.mkdir()
    (root / "app.js").write_text("console.log('safe')", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_compressed = outside / "secret.js.gz"
    outside_compressed.write_bytes(gzip.compress(b"OUTSIDE-MARKER-H3-GZ"))
    (root / "app.js.gz").symlink_to(outside_compressed)
    with pytest.raises(StaticPrecompressError, match="链接|非普通"):
        precompress_directory(root, encoders=("gzip",))
    # 根外侧车未被改写，原件仍保留
    assert gzip.decompress(outside_compressed.read_bytes()) == b"OUTSIDE-MARKER-H3-GZ"
    assert (root / "app.js").read_text(encoding="utf-8") == "console.log('safe')"


def test_w03_3_h3_existing_sidecar_for_symlink_original_rejected(
    tmp_path: Path,
) -> None:
    root = tmp_path / "public"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "secret.js"
    marker.write_text("OUTSIDE-MARKER-H3-ORIG", encoding="utf-8")
    (root / "secret.js").symlink_to(marker)
    (root / "secret.js.gz").write_bytes(
        gzip.compress(b"OUTSIDE-MARKER-H3-ORIG")
    )
    with pytest.raises(StaticPrecompressError, match="链接|非普通原件"):
        precompress_directory(root, encoders=("gzip",))
    assert not any(
        "OUTSIDE-MARKER-H3-ORIG" in p.read_bytes().decode("utf-8", "ignore")
        for p in root.rglob("*")
        if p.is_file() and not p.is_symlink() and p.suffix != ".gz"
    )


def test_w03_3_h3_sidecar_over_output_budget_aborts_validation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "public"
    root.mkdir()
    original = root / "data.txt"
    original.write_text("TINY", encoding="utf-8")
    # 压缩数据解压后远大于原件长度（5 字节），超过流式校验输出预算
    bomb = root / "data.txt.gz"
    bomb.write_bytes(gzip.compress(b"A" * 200_000))
    with pytest.raises(StaticPrecompressError, match="预算|不一致|超出"):
        precompress_directory(root, encoders=("gzip",))
    assert original.read_text(encoding="utf-8") == "TINY"
    assert bomb.read_bytes() == gzip.compress(b"A" * 200_000)


def test_w03_3_h3_normal_compressed_site_still_matches(tmp_path: Path) -> None:
    root = tmp_path / "public"
    root.mkdir()
    (root / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    (root / "app.js").write_text("console.log('match')", encoding="utf-8")
    report = precompress_directory(root, encoders=("gzip",))
    assert report.gzip_files == 2
    for name in ("index.html", "app.js"):
        original = (root / name).read_bytes()
        assert gzip.decompress((root / (name + ".gz")).read_bytes()) == original
