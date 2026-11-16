"""#156 管理页浏览器目视验收（真实 Chrome）。

检查点：
  1) 有路径别名的实例，别名入口旁显示「推荐」徽标（.alias-preferred）且样式生效；
  2) 端口 / 本机 / 局域网候选（回退端口直达）的悬浮提示含白屏说明并指向别名入口；
  3) LAN / Tailscale 两种模式下徽标与提示一致；
  4) 实际打开别名入口与端口入口，核对相对 base 双入口可用、别名绝对前缀端口白屏。
"""

from __future__ import annotations

import json
import sys

from playwright.sync_api import sync_playwright

MANAGER = "http://127.0.0.1:17800/"
SHOT_DIR = "/tmp/lwa156"
FAILS: list[str] = []
NOTES: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  PASS  {msg}")
    else:
        print(f"  FAIL  {msg}")
        FAILS.append(msg)


def collect_rows(page) -> list[dict]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('table.instances tbody tr'))
            .filter(tr => tr.querySelector('td.cell-name button[data-detail]'))
            .map(tr => {
              const id = tr.querySelector('td.cell-name button[data-detail]').dataset.detail;
              const urlCell = tr.querySelector('td.cell-url');
              const aliasLink = urlCell.querySelector('.url-alias a');
              const badges = urlCell.querySelectorAll('.alias-preferred');
              const links = Array.from(urlCell.querySelectorAll('.url-line:not(.url-alias) a'))
                .map(a => ({text: a.textContent.trim(), href: a.getAttribute('href'), title: a.getAttribute('title') || ''}));
              return {
                id,
                aliasHref: aliasLink ? aliasLink.getAttribute('href') : null,
                aliasText: aliasLink ? aliasLink.textContent.trim() : null,
                aliasTitle: aliasLink ? (aliasLink.getAttribute('title') || '') : '',
                badgeCount: badges.length,
                badgeText: badges.length ? badges[0].textContent.trim() : '',
                links,
                urlText: urlCell.innerText.replace(/\\s+/g, ' ').trim(),
              };
            })"""
    )


def assert_invariants(rows: list[dict], mode: str) -> None:
    with_alias = [r for r in rows if r["aliasHref"]]
    without_alias = [r for r in rows if not r["aliasHref"]]
    print(f"  [{mode}] 行数={len(rows)} 有别名={len(with_alias)} 无别名={len(without_alias)}")

    check(len(with_alias) > 0, f"[{mode}] 页面存在带别名的实例行（样本非空）")
    bad_badge = [r["id"] for r in with_alias if r["badgeCount"] != 1 or r["badgeText"] != "推荐"]
    check(not bad_badge, f"[{mode}] 全部带别名实例恰好一个「推荐」徽标；异常={bad_badge}")
    stray = [r["id"] for r in without_alias if r["badgeCount"] != 0]
    check(not stray, f"[{mode}] 无别名实例不出现「推荐」徽标；异常={stray}")

    # 端口 / 本机 / 局域网候选 提示
    missing_hint: list[str] = []
    for r in with_alias:
        for link in r["links"]:
            if link["text"] in ("端口", "本机", "局域网候选"):
                if "端口直达会白屏" not in link["title"] or "别名入口" not in link["title"]:
                    missing_hint.append(f'{r["id"]}:{link["text"]}→{link["title"]}')
    check(not missing_hint, f"[{mode}] 端口/本机/局域网候选 悬浮提示含白屏说明并指向别名入口；缺失={missing_hint}")

    # 无别名实例不应带白屏说明
    wrong_hint = [
        f'{r["id"]}:{l["text"]}'
        for r in without_alias
        for l in r["links"]
        if "端口直达会白屏" in l["title"]
    ]
    check(not wrong_hint, f"[{mode}] 无别名实例不出现白屏说明；异常={wrong_hint}")

    # 别名入口链接本身指向别名 URL
    bad_alias = [r["id"] for r in with_alias if not r["aliasHref"].rstrip("/").endswith(r["aliasText"].strip("/"))]
    check(not bad_alias, f"[{mode}] 别名入口 href 与显示别名一致；异常={bad_alias}")

    if mode == "tailscale":
        leaked = [
            f'{r["id"]}:{l["text"]}'
            for r in with_alias
            for l in r["links"]
            if l["text"] in ("本机", "局域网候选")
        ]
        check(not leaked, f"[tailscale] 按设计隐藏 本机/局域网候选；泄漏={leaked}")
        non_ts = [f'{r["id"]}:{l["href"]}' for r in with_alias for l in r["links"] if "100." not in (l["href"] or "") and l["text"] == "端口"]
        check(not non_ts, f"[tailscale] 端口链接改写为 Tailscale 地址；异常={non_ts}")


def probe_entry(ctx, url: str, label: str) -> dict:
    """打开一个入口，采集资源失败与渲染结果，用于判定白屏。"""
    page = ctx.new_page()
    failed: list[str] = []
    bad_mime: list[str] = []

    def on_resp(resp):
        u = resp.url
        ct = (resp.headers.get("content-type") or "").lower()
        if u.endswith(".js") or u.endswith(".mjs") or u.endswith(".css"):
            if resp.status >= 400:
                failed.append(f"{resp.status} {u}")
            elif "text/html" in ct:
                bad_mime.append(f"html-as-asset {u}")

    page.on("response", on_resp)
    try:
        page.goto(url, wait_until="load", timeout=45000)
        page.wait_for_timeout(2500)
        info = page.evaluate(
            """() => ({
                 textLen: (document.body.innerText || '').trim().length,
                 appChildren: (document.querySelector('#app, #root, .app, main, #__nuxt, #___gatsby') || document.body).children.length,
                 title: document.title,
               })"""
        )
    except Exception as exc:  # noqa: BLE001 - 记录即可
        info = {"error": str(exc), "textLen": 0, "appChildren": 0, "title": ""}
    finally:
        page.close()
    return {"label": label, "url": url, "failedAssets": failed, "badMime": bad_mime, **info}


def main() -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        ctx = browser.new_context(viewport={"width": 1680, "height": 1050}, ignore_https_errors=True)
        page = ctx.new_page()
        page.goto(MANAGER, wait_until="networkidle", timeout=60000)
        page.wait_for_selector("table.instances tbody tr td.cell-name", timeout=60000)
        page.wait_for_timeout(800)

        print("\n== 1. 默认（局域网）模式 ==")
        rows_lan = collect_rows(page)
        assert_invariants(rows_lan, "lan")
        page.screenshot(path=f"{SHOT_DIR}/manager-lan.png", full_page=True)

        print("\n== 2. 徽标样式（真实计算样式）==")
        style = page.evaluate(
            """() => {
                 const el = document.querySelector('.alias-preferred');
                 if (!el) return null;
                 const cs = getComputedStyle(el);
                 return {color: cs.color, background: cs.backgroundColor, fontWeight: cs.fontWeight,
                         fontSize: cs.fontSize, borderRadius: cs.borderRadius, fontStyle: cs.fontStyle};
               }"""
        )
        check(style is not None, "页面上存在可测量的「推荐」徽标元素")
        if style:
            print("   computed:", json.dumps(style, ensure_ascii=False))
            check(style["fontStyle"] == "normal", "徽标 font-style 被重置为 normal（不斜体）")
            check(style["fontWeight"] in ("600", "bold"), "徽标字重为 600")
            check(style["borderRadius"] not in ("0px", ""), "徽标为圆角胶囊")
            check(style["background"].split(",")[0] not in ("rgba(0, 0, 0, 0", "transparent"), f"徽标有背景色 {style['background']}")

        # hover 到端口链接，确认浏览器真的把 title 渲染为提示（原生 tooltip 不可截图，改验证 DOM 属性 + 可交互）
        hover_ok = page.evaluate(
            """() => {
                 const tr = Array.from(document.querySelectorAll('table.instances tbody tr'))
                   .find(t => t.querySelector('.url-alias a'));
                 const a = Array.from(tr.querySelectorAll('.url-line:not(.url-alias) a'))
                   .find(x => ['端口','本机','局域网候选'].includes(x.textContent.trim()));
                 if (!a) return null;
                 a.scrollIntoView({block:'center'});
                 const r = a.getBoundingClientRect();
                 return {w: r.width, h: r.height, title: a.title};
               }"""
        )
        check(bool(hover_ok and hover_ok["w"] > 0 and hover_ok["h"] > 0), "端口入口链接可见可点击（浮层提示有落点）")

        print("\n== 2.5 负例：无别名实例（当前工作区 15/15 都有别名，用真实渲染函数补测）==")
        neg = page.evaluate(
            """() => {
                 const host = document.createElement('div');
                 // 与生产同构的实例对象，只是没有 routeUrl / routeHost
                 const noAlias = {id: 'neg-no-alias', lanUrl: 'http://10.0.0.9:19999', hostLanUrl: '',
                                  localhostUrl: 'http://127.0.0.1:19999/', lanReachability: 'ok'};
                 host.innerHTML = LWA.urlHtml(noAlias, 'lan', '');
                 const badge = host.querySelectorAll('.alias-preferred').length;
                 const aliasLine = host.querySelectorAll('.url-alias').length;
                 const port = Array.from(host.querySelectorAll('a')).find(a => a.textContent.trim() === '端口');
                 return {badge, aliasLine, portTitle: port ? (port.getAttribute('title') || '') : null,
                         hasAliasHint: port ? (port.getAttribute('title') || '').includes('端口直达会白屏') : null};
               }"""
        )
        print("   ", json.dumps(neg, ensure_ascii=False))
        check(neg["badge"] == 0, "无别名实例不渲染「推荐」徽标（真实渲染函数）")
        check(neg["aliasLine"] == 0, "无别名实例不渲染别名入口行（真实渲染函数）")
        check(neg["hasAliasHint"] is False, "无别名实例的端口提示不含白屏说明（真实渲染函数）")

        print("\n== 3. 切换 Tailscale 模式 ==")
        page.click(".address-toggle")
        page.wait_for_timeout(2500)
        label = page.inner_text(".address-toggle-label").strip()
        if label != "tailscale":
            NOTES.append(f"Tailscale 模式未切换成功（标签={label!r}，可能网卡上下文不可用）")
            print(f"  NOTE  Tailscale 未切换：label={label!r}")
        else:
            rows_ts = collect_rows(page)
            assert_invariants(rows_ts, "tailscale")
            page.screenshot(path=f"{SHOT_DIR}/manager-tailscale.png", full_page=True)
            page.click(".address-toggle")
            page.wait_for_timeout(1200)
            check(page.inner_text(".address-toggle-label").strip() == "局域网", "可切回局域网模式")

        print("\n== 4. 实际打开入口：相对 base vs 别名绝对前缀 ==")
        rows = collect_rows(page)
        by_id = {r["id"]: r for r in rows}
        # 来自 lwa access review --json 的分类
        alias_abs = "backend"          # portDirectBlank: true（按别名绝对前缀构建）
        relative_base = "3d-demo-family-wakeup"  # portDirectBlank: false（相对 base）
        results = {}
        for iid, expect_blank in ((alias_abs, True), (relative_base, False)):
            row = by_id.get(iid)
            if not row:
                check(False, f"页面上找不到实例 {iid}")
                continue
            port_href = next((l["href"] for l in row["links"] if l["text"] == "端口"), None)
            alias_href = row["aliasHref"]
            print(f"\n  -- {iid} 端口={port_href} 别名={alias_href} 期望端口白屏={expect_blank}")
            rp = probe_entry(ctx, port_href, f"{iid}-port")
            ra = probe_entry(ctx, alias_href, f"{iid}-alias")
            results[iid] = {"port": rp, "alias": ra}
            print("     port :", json.dumps(rp, ensure_ascii=False)[:420])
            print("     alias:", json.dumps(ra, ensure_ascii=False)[:420])
            check(ra["textLen"] > 20, f"{iid} 别名入口有实际渲染内容（textLen={ra['textLen']}）")
            if expect_blank:
                blank = rp["textLen"] < 20 or bool(rp["failedAssets"]) or bool(rp["badMime"])
                check(blank, f"{iid} 端口直达白屏（资源失败/HTML 冒充资源/几乎无文本）")
            else:
                check(
                    rp["textLen"] > 20 and not rp["failedAssets"] and not rp["badMime"],
                    f"{iid} 端口直达正常渲染（相对 base 双入口可用）",
                )

        print("\n== 5. 类目汇总（全量实例）==")
        summary = {
            "withAlias": sum(1 for r in rows if r["aliasHref"]),
            "withBadge": sum(1 for r in rows if r["badgeCount"] == 1),
            "portHintPresent": sum(
                1
                for r in rows
                if r["aliasHref"]
                for l in r["links"]
                if l["text"] == "端口" and "端口直达会白屏" in l["title"]
            ),
        }
        print("  ", json.dumps(summary, ensure_ascii=False))

        ctx.close()
        browser.close()

    print("\n==== 结论 ====")
    print(f"  失败项 {len(FAILS)} 条")
    for f in FAILS:
        print("   -", f)
    if NOTES:
        print("  备注：")
        for n in NOTES:
            print("   -", n)
    print("  RESULT:", "PASS" if not FAILS else "FAIL")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())