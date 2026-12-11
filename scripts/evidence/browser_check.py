# -*- coding: utf-8 -*-
"""真实浏览器（Playwright + Chromium）双路径 UI 取证。

在修复版服务（13040，干净台账）与 Vite dev（8040 → /api 代理 13040）上，
用真实点击走完甲乙两路径的关键节点，抓取 DOM 五面（弦床轮廓/闸列灯态/摘要文本/
演练台账/班次统计）并与同轮 /api/rounds、/api/export 返回逐项比对，
截图与一致性账本导出到 evidence/browser/ 并镜像 data-run/evidence/browser。

运行：python3 scripts/evidence/browser_check.py
（需用户站点的 playwright 包，故不用 python3 -I；脚本目录与工作区均非下载归档目录。）
前置：scripts/evidence 下 e2e_lib；frontend 已 npm install；
      Chromium 运行库与浏览器已由 /tmp/pw_setup4.sh 准备到 ~/pw-root3 与
      ~/.cache/ms-playwright（setup_env 会把 pw-root3 库前置给浏览器进程）。
注意：后端 uvicorn 与 vite 子进程使用与 run_green 一致的 toolchain-native 运行库
      （extra_env / 子进程 env 单独覆盖 LD_LIBRARY_PATH），避免 pw-root3 的
      解包库影响被测 C++ 二进制的同轮判定。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_lib import (  # noqa: E402
    DATA_EVIDENCE, EVIDENCE, CheckBook, Client, Server,
    now_ms, ts_compact, ts_human, write_json, write_text,
)

BACKEND = Path("/workspace/backend")
FRONTEND = Path("/workspace/frontend")
BACKEND_PORT = 13040
UI_PORT = 8040
REQUIRED = ["drill_compare", "drill_stable", "drill_energy", "drill_asan_clean"]
DRILL_NAME = {
    "drill_compare": "对照合取", "drill_stable": "稳定比收口",
    "drill_energy": "能量漂移门", "drill_asan_clean": "安检净跑",
    "drill_hot_cfl": "烫手稳定比",
}

DOM_EXTRACT_JS = r"""
() => {
  const q = (s) => document.querySelector(s);
  const qa = (s) => [...document.querySelectorAll(s)];
  const attrs = (sel, ...names) => {
    const el = q(sel); const o = {};
    for (const n of names) o[n] = el ? el.getAttribute(n) : null;
    return o;
  };
  const txt = (sel) => { const el = q(sel); return el ? el.textContent.replace(/\s+/g, ' ').trim() : null; };
  const meters = qa('[data-gate]').map((m) => ({
    gate: m.getAttribute('data-gate'),
    cls: m.className,
    val: (m.querySelector('.val') || {}).textContent ? m.querySelector('.val').textContent.trim() : null,
    lamp: (m.querySelector('.lamp') || {}).textContent ? m.querySelector('.lamp').textContent.trim() : null,
    lampCls: m.querySelector('.lamp') ? m.querySelector('.lamp').className : null,
  }));
  const surfaces = qa('[data-testid^="surface-"]').map((li) => ({
    key: li.getAttribute('data-testid').slice('surface-'.length),
    state: li.getAttribute('data-state'), cls: li.className,
  }));
  const ledger = qa('[data-testid="drill-ledger"] .drill-item').map((li) => ({
    id: li.getAttribute('data-record-id'),
    drill: li.getAttribute('data-drill-id'),
    path: li.getAttribute('data-path'),
    round: li.getAttribute('data-round-id'),
    cls: li.className,
    checks: [...li.querySelectorAll('.checks li')].map((k) => ({
      text: k.textContent.trim(), cls: k.className,
    })),
  }));
  const caseButtons = qa('[data-testid="case-button"]').map((b) => ({
    case: b.getAttribute('data-case-id'), round: b.getAttribute('data-round-id'), on: b.className.includes('on'),
  }));
  return {
    url: location.href,
    title: document.title,
    benchTitle: txt('[data-testid="bench-title"]'),
    roundBadge: attrs('[data-testid="round-badge"]', 'data-round-id'),
    strip: attrs('[data-testid="round-strip"]', 'data-round-id', 'data-case-id'),
    stripEmpty: !!q('[data-testid="round-strip-empty"]'),
    four: attrs('[data-testid="four-gates-chip"]', 'data-ok'),
    alignment: attrs('[data-testid="alignment-chip"]', 'data-ok'),
    roundPath: txt('[data-testid="round-path-tag"]'),
    summary: {
      text: q('[data-testid="summary-pre"]') ? q('[data-testid="summary-pre"]').textContent : null,
      round: q('[data-testid="summary-pre"]') ? q('[data-testid="summary-pre"]').getAttribute('data-round-id') : null,
    },
    summaryMeta: txt('[data-testid="summary-meta"]'),
    counters: attrs('[data-testid="counters"]', 'data-solve', 'data-asan', 'data-drill'),
    contourMeta: txt('[data-testid="contour-meta"]'),
    hasWavePath: !!q('[data-testid="wave-path"]'),
    meters, surfaces,
    lastDrill: attrs('[data-testid="last-drill-result"]', 'data-record-id'),
    ledgerCount: ledger.length, ledger: ledger.slice(0, 40),
    caseButtons,
    error: txt('[data-testid="error-banner"]'),
    sideChecked: q('[data-testid="side-check"]') ? q('[data-testid="side-check"]').checked : null,
    pathMode: (q('[data-testid="path-switch"] .on') || {}).textContent ? q('[data-testid="path-switch"] .on').textContent.trim() : null,
  };
}
"""


def setup_env() -> None:
    tn = Path.home() / "toolchain-native/usr"
    pw_libs = [
        Path.home() / "pw-root3/usr/lib/x86_64-linux-gnu",
        Path.home() / "pw-root3/usr/lib",
        Path.home() / "pw-root/usr/lib/x86_64-linux-gnu",
        Path.home() / "pw-root/usr/lib",
    ]
    extra_path = [str(Path.home() / "toolchain/bin"), str(tn / "bin"),
                  str(Path.home() / ".local/bin"),
                  str(Path.home() / "pw-root3/usr/bin"), str(Path.home() / "pw-root/usr/bin")]
    os.environ["PATH"] = ":".join([p for p in extra_path if Path(p).exists()] + [os.environ.get("PATH", "")])
    libs = [str(p) for p in pw_libs] + [
        f"{tn}/lib/x86_64-linux-gnu", f"{tn}/lib/gcc/x86_64-linux-gnu/12", f"{tn}/lib"]
    os.environ["LD_LIBRARY_PATH"] = ":".join(libs + [os.environ.get("LD_LIBRARY_PATH", "")])


def toolchain_ld_path() -> str:
    """被测后端 / vite 子进程使用的运行库路径（与 run_green.ensure_toolchain_env 一致）。"""
    tn = Path.home() / "toolchain-native/usr"
    return ":".join([
        f"{tn}/lib/x86_64-linux-gnu",
        f"{tn}/lib/gcc/x86_64-linux-gnu/12",
        f"{tn}/lib",
    ])


def wait_http(url: str, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return
        except Exception as e:  # noqa: BLE001
            last = str(e)
        time.sleep(1.0)
    raise TimeoutError(f"等待 {url} 超时：{last}")


def lamp_state(dom_meter: dict) -> str:
    cls = dom_meter.get("lampCls") or ""
    if "bad" in cls:
        return "bad"
    if "ok" in cls:
        return "ok"
    return "idle"


def compare_dom_api(cb: CheckBook, tag: str, dom: dict, api_snap: dict,
                    expected_case: str | None = None) -> dict:
    """把浏览器 DOM 快照与 /api/rounds 同工况最新轮次逐项比对。"""
    checks = []

    def chk(name: str, ok: bool, detail: Any = None) -> bool:
        cb.check(f"浏览器-{tag}-{name}", ok, detail)
        checks.append({"项": name, "通过": bool(ok), "详情": detail})
        return ok

    cid = (dom.get("strip") or {}).get("data-case-id") or expected_case
    rid = (dom.get("roundBadge") or {}).get("data-round-id") or (dom.get("summary") or {}).get("round")
    bundle = (api_snap.get("各工况最新轮次") or {}).get(cid) if cid else None
    chk("DOM当前工况在接口台账中", bool(bundle), {"dom_case": cid})
    if not bundle:
        return {"checks": checks, "bundle": None}
    chk("轮次徽章==接口轮次号", rid == bundle["轮次号"], {"dom": rid, "api": bundle["轮次号"]})
    chk("摘要pre轮次属性==接口", dom["summary"]["round"] == bundle["轮次号"],
        {"dom": dom["summary"]["round"], "api": bundle["轮次号"]})
    chk("四闸chip==门闩.四项齐",
        (dom.get("four") or {}).get("data-ok") == str(bool(bundle["门闩"]["四项齐"])).lower(),
        {"dom": dom.get("four"), "api": bundle["门闩"]["四项齐"]})
    chk("对齐chip==对齐.对齐",
        (dom.get("alignment") or {}).get("data-ok") == str(bool(bundle["对齐"]["对齐"])).lower(),
        {"dom": dom.get("alignment"), "api": bundle["对齐"]["对齐"]})
    # 摘要全文与接口同源文本一致（React textContent 保留换行）
    dom_text = dom["summary"]["text"] or ""
    api_text = bundle["摘要"]["文本"]
    chk("摘要DOM全文==接口摘要文本", dom_text == api_text,
        {"dom_len": len(dom_text), "api_len": len(api_text),
         "dom_head": dom_text[:120], "api_head": api_text[:120]})
    # 班次计数
    dc = dom.get("counters") or {}
    ac = api_snap.get("班次") or {}
    chk("班次DOM三数==接口班次",
        str(dc.get("data-solve")) == str(ac.get("求解次数"))
        and str(dc.get("data-asan")) == str(ac.get("安检次数"))
        and str(dc.get("data-drill")) == str(ac.get("演练次数")),
        {"dom": dc, "api": ac})
    # 六块 Meter 灯态与 bundle 门闩/原始安检一致
    meter_map = {m["gate"]: m for m in dom.get("meters", [])}
    g = bundle["门闩"]
    expect_lamp = {
        "稳定比": "ok" if g["稳定比"]["通过"] else "bad",
        "能量漂移": "ok" if g["能量漂移"]["通过"] else "bad",
        "对照误差": "ok" if g["对照误差"]["通过"] else "bad",
        "内存安检": "idle" if bundle.get("安检") is None else ("ok" if bundle["安检"].get("安检净") else "bad"),
        "求解耗时": "ok" if g["求解耗时"]["通过"] else "bad",
        "安检耗时": "idle" if bundle.get("安检") is None else ("ok" if g["安检耗时"]["通过"] else "bad"),
    }
    for gate, exp in expect_lamp.items():
        m = meter_map.get(gate)
        chk(f"闸列灯态[{gate}]==接口", bool(m) and lamp_state(m) == exp,
            {"dom": m and {"lamp": m["lamp"], "cls": m["lampCls"], "val": m["val"]}, "期望": exp})
    # 五面状态点
    surf_map = {s["key"]: s for s in dom.get("surfaces", [])}
    for k in ("弦床轮廓", "闸列灯态", "摘要文本", "演练核对", "班次统计"):
        st = (bundle.get("对齐", {}).get("五处", {}).get(k) or {}).get("状态")
        ds = (surf_map.get(k) or {}).get("state")
        chk(f"五面状态[{k}]==接口对齐", ds == st, {"dom": ds, "api": st})
    chk("弦床轮廓SVG已绘制", bool(dom.get("hasWavePath")) and bool((bundle.get("求解") or {}).get("位移全表")),
        {"hasPath": dom.get("hasWavePath")})
    # 演练台账 DOM 记录与接口记录逐条同轮同路径
    api_recs = {r["记录id"]: r for r in api_snap.get("演练记录", [])}
    for item in dom.get("ledger", []):
        rec = api_recs.get(item["id"])
        if not rec:
            chk(f"台账DOM记录{item['id']}在接口存在", False, item)
            continue
        chk(f"台账记录{item['id']}路径/轮次==接口",
            item["path"] == (rec.get("路径标记") or "") and item["round"] == rec["round_id"],
            {"dom": {"path": item["path"], "round": item["round"]},
             "api": {"path": rec.get("路径标记"), "round": rec["round_id"]}})
    return {"checks": checks, "bundle_round": bundle["轮次号"]}


def main() -> int:
    setup_env()
    t0 = now_ms()
    tstamp = ts_compact(t0)
    ev_dir = EVIDENCE / "browser"
    ev_dir.mkdir(parents=True, exist_ok=True)
    cb = CheckBook("浏览器双路径UI一致性")
    dom_log: list[dict[str, Any]] = []
    shots: list[dict[str, str]] = []

    ledger_dir = Path("/workspace/data-run/ledger")
    shutil.rmtree(ledger_dir, ignore_errors=True)

    srv = Server(BACKEND, BACKEND_PORT, root_env="/workspace", label="browser-fixed",
                 extra_env={"LD_LIBRARY_PATH": toolchain_ld_path()})
    api = srv.start(wait_timeout=420)
    vite_log_f = open("/tmp/wavecage-vite-8040.log", "wb")
    vite_env = os.environ.copy()
    # vite/node 不需要 pw-root3 的 Chromium 依赖闭包；用工具链运行库保持与绿跑同环境。
    vite_env["LD_LIBRARY_PATH"] = toolchain_ld_path()
    vite = subprocess.Popen(
        ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", str(UI_PORT), "--strictPort"],
        cwd=str(FRONTEND), env=vite_env, stdout=vite_log_f, stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,
    )
    try:
        wait_http(f"http://127.0.0.1:{UI_PORT}/", timeout=180)
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                      "--disable-setuid-sandbox", "--font-render-hinting=none"],
            )
            page = browser.new_page(viewport={"width": 1720, "height": 1080}, locale="zh-CN")
            page.on("console", lambda m: None)
            page.goto(f"http://127.0.0.1:{UI_PORT}/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector('[data-testid="round-strip-empty"], [data-testid="round-strip"]', timeout=30000)
            time.sleep(0.8)

            def dom(tag: str) -> dict:
                d = page.evaluate(DOM_EXTRACT_JS)
                d["_tag"] = tag
                d["_时刻"] = ts_human()
                dom_log.append(d)
                return d

            def shot(name: str, full: bool = True) -> str:
                p = ev_dir / f"{name}-{tstamp}.png"
                page.screenshot(path=str(p), full_page=full)
                rel = str(p.relative_to(EVIDENCE))
                shots.append({"节点": name, "文件": rel})
                return rel

            def api_rounds() -> dict:
                return api.get("/api/rounds")

            def click_testid(tid: str) -> None:
                page.click(f'[data-testid="{tid}"]')

            def select_drill(did: str) -> None:
                page.select_option('[data-testid="drill-select"]', did)

            def badge_rid() -> str | None:
                el = page.query_selector('[data-testid="round-badge"]')
                return el.get_attribute("data-round-id") if el else None

            def wait_badge_rid(rid: str, timeout: float = 90.0) -> None:
                page.wait_for_function(
                    f"() => document.querySelector('[data-testid=round-badge]')"
                    f"?.getAttribute('data-round-id') === {json.dumps(rid)}",
                    timeout=timeout * 1000,
                )

            def wait_badge_changed(old: str | None, timeout: float = 90.0) -> str:
                """点击推进后等轮次徽标切换到一个新轮号，返回新轮号（避免抢在响应前操作）。"""
                page.wait_for_function(
                    f"""() => {{
                      const el = document.querySelector('[data-testid="round-badge"]');
                      const r = el ? el.getAttribute('data-round-id') : null;
                      return !!r && r !== {json.dumps(old)};
                    }}""",
                    timeout=timeout * 1000,
                )
                time.sleep(0.25)
                return badge_rid() or ""

            def wait_chip(ok: bool, timeout: float = 90.0) -> None:
                page.wait_for_function(
                    f"""() => {{
                      const el = document.querySelector('[data-testid="four-gates-chip"]');
                      return el && el.getAttribute('data-ok') === '{str(ok).lower()}';
                    }}""", timeout=timeout * 1000,
                )

            def wait_ledger_item(did: str, path: str, timeout: float = 120.0) -> None:
                page.wait_for_function(
                    f"""() => [...document.querySelectorAll('[data-testid="drill-ledger"] .drill-item')]
                       .some(li => li.getAttribute('data-drill-id') === {json.dumps(did)}
                         && li.getAttribute('data-path') === {json.dumps(path)})""",
                    timeout=timeout * 1000)

            def newest_ledger_id() -> str | None:
                # 台账按最新在前渲染，第一个 .drill-item 即当前最新记录。
                el = page.query_selector('[data-testid="drill-ledger"] .drill-item')
                return el.get_attribute("data-record-id") if el else None

            def run_drill_ui(did: str, path: str, timeout: float = 150.0) -> None:
                """选演练→点击→严格等“本次新记录”落账并被 last-drill 块指向。

                仅 wait_ledger_item(did,path) 不够：同一 (did,path) 可能已有旧记录
                （乙路径 drill_energy 在切入段已跑过 D0005，末段四演练又跑 D0010），
                谓词会立刻命中旧项，DOM 快照可能抢在本次 refresh 渲染前取到旧轮。
                这里以点击前最新记录 id 为基线，等待 last-drill 块出现不同的新 D 号，
                且该 D 号在台账中确为本次 (did,path) 记录——台账项随 /api/rounds 刷新
                同一次渲染出现，故此后 DOM 五面必已绑定新轮。
                """
                select_drill(did)
                old_last = newest_ledger_id()
                click_testid("drill-btn")
                page.wait_for_function(
                    f"""() => {{
                      const ld = document.querySelector('[data-testid="last-drill-result"]');
                      const rid = ld ? ld.getAttribute('data-record-id') : null;
                      if (!rid || rid === {json.dumps(old_last or "")}) return false;
                      const li = document.querySelector(
                        `[data-testid="drill-ledger"] .drill-item[data-record-id="${{rid}}"]`);
                      return !!li
                        && li.getAttribute('data-drill-id') === {json.dumps(did)}
                        && li.getAttribute('data-path') === {json.dumps(path)};
                    }}""",
                    timeout=timeout * 1000,
                )
                time.sleep(0.25)

            def open_case(cid: str) -> None:
                page.click(f'[data-testid="case-button"][data-case-id="{cid}"]')
                time.sleep(0.2)

            def solve_ui(cid: str) -> str:
                """点工况 → 推进求解 → 等新轮徽标，返回新轮号。"""
                open_case(cid)
                old = badge_rid()
                click_testid("solve-btn")
                return wait_badge_changed(old)

            def asan_ui_expect_green(expect_rid: str | None = None) -> None:
                click_testid("asan-btn")
                wait_chip(True, timeout=90)
                if expect_rid:
                    wait_badge_rid(expect_rid, timeout=30)
                page.wait_for_function(
                    "() => document.querySelector('[data-testid=alignment-chip]')?.getAttribute('data-ok') === 'true'",
                    timeout=30000)
                time.sleep(0.3)

            # ============ 浏览器路径甲：正序（正弦安全弦 → 轻拨安全弦 → 细网格 → 四演练） ============
            page.click('[data-testid="path-switch"] [data-path="甲"]')

            rid_a_safe = solve_ui("sine_safe")
            time.sleep(0.3)
            d = dom("甲-safe-求解后(安检未跑)")
            compare_dom_api(cb, "甲-safe-solve", d, api_rounds(), "sine_safe")
            cb.check("浏览器甲-safe 首轮轮次号为 R 单调号", bool(rid_a_safe.startswith("R")), rid_a_safe)
            shot("browser-pathA-safe-solve-pending")

            asan_ui_expect_green(rid_a_safe)
            d = dom("甲-safe-四闸齐")
            compare_dom_api(cb, "甲-safe-green", d, api_rounds(), "sine_safe")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("甲-safe-写出摘要")
            compare_dom_api(cb, "甲-safe-export", d, api_rounds(), "sine_safe")
            shot("browser-pathA-safe-green")

            # 甲-轻拨安全弦 pluck_safe（第二类安全弦的真实浏览器留档）
            rid_a_pluck = solve_ui("pluck_safe")
            time.sleep(0.3)
            d = dom("甲-pluck-求解后")
            compare_dom_api(cb, "甲-pluck-solve", d, api_rounds(), "pluck_safe")
            asan_ui_expect_green(rid_a_pluck)
            d = dom("甲-pluck-四闸齐")
            compare_dom_api(cb, "甲-pluck-green", d, api_rounds(), "pluck_safe")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("甲-pluck-写出摘要")
            compare_dom_api(cb, "甲-pluck-export", d, api_rounds(), "pluck_safe")
            shot("browser-pathA-pluck-green")

            # 甲-细网格
            rid_a_fine = solve_ui("fine_mesh")
            time.sleep(0.3)
            d = dom("甲-fine-求解后(安检未跑)")
            compare_dom_api(cb, "甲-fine-solve", d, api_rounds(), "fine_mesh")
            asan_ui_expect_green(rid_a_fine)
            d = dom("甲-fine-四闸齐")
            compare_dom_api(cb, "甲-fine-green", d, api_rounds(), "fine_mesh")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("甲-fine-写出摘要")
            compare_dom_api(cb, "甲-fine-export", d, api_rounds(), "fine_mesh")
            shot("browser-pathA-fine-green")

            # 甲路径四演练（真实 UI 点击；演练后 UI 自动切到绑定工况）
            for did in REQUIRED:
                run_drill_ui(did, "甲")
                d = dom(f"甲-演练-{did}")
                compare_dom_api(cb, f"甲-drill-{did}", d, api_rounds())
            shot("browser-pathA-drills-ledger", full=True)

            # ============ 浏览器路径乙：倒序（摘要切入 → 演练切入 → 污染探针 → 收口 → 四演练） ============
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="round-strip"], [data-testid="round-strip-empty"]', timeout=30000)
            time.sleep(0.8)
            # 摘要切入：在 sine_safe 上点“写出弦况摘要”（只读），记录班次前后
            c_before = api.get("/api/status")
            open_case("sine_safe")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            c_after = api.get("/api/status")
            cb.check("乙-摘要切入：UI 只读摘要不增班次",
                     c_before["求解次数"] == c_after["求解次数"]
                     and c_before["安检次数"] == c_after["安检次数"]
                     and c_before["演练次数"] == c_after["演练次数"],
                     {"前": {k: c_before[k] for k in ("求解次数", "安检次数", "演练次数")},
                      "后": {k: c_after[k] for k in ("求解次数", "安检次数", "演练次数")}})
            d = dom("乙-摘要切入只读")
            compare_dom_api(cb, "乙-summary-entry", d, api_rounds(), "sine_safe")
            shot("browser-pathB-summary-entry")

            # 演练切入：乙路径先跑能量漂移门（fine_mesh）
            page.click('[data-testid="path-switch"] [data-path="乙"]')
            page.uncheck('[data-testid="side-check"]')
            run_drill_ui("drill_energy", "乙")
            d = dom("乙-演练切入-energy")
            compare_dom_api(cb, "乙-entry-drill", d, api_rounds())
            shot("browser-pathB-drill-entry")
            entry_fine_rid = badge_rid()

            # 乙-safe 衔接推进 + 安检（solve_ui 内部记录旧轮号、点击并等待新轮徽标）
            rid_bs = solve_ui("sine_safe")
            asan_ui_expect_green(rid_bs)
            d = dom("乙-safe-green")
            compare_dom_api(cb, "乙-safe-green", d, api_rounds(), "sine_safe")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("乙-safe-写出摘要")
            compare_dom_api(cb, "乙-safe-export", d, api_rounds(), "sine_safe")
            shot("browser-pathB-safe-green")

            # 乙-pluck：倒序下第二类安全弦同样推进→同轮安检→摘要比对
            rid_bp = solve_ui("pluck_safe")
            time.sleep(0.3)
            d = dom("乙-pluck-求解后")
            compare_dom_api(cb, "乙-pluck-solve", d, api_rounds(), "pluck_safe")
            asan_ui_expect_green(rid_bp)
            d = dom("乙-pluck-green")
            compare_dom_api(cb, "乙-pluck-green", d, api_rounds(), "pluck_safe")
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("乙-pluck-写出摘要")
            compare_dom_api(cb, "乙-pluck-export", d, api_rounds(), "pluck_safe")
            shot("browser-pathB-pluck-green")

            # 乙-fine 推进后、安检前：污染探针（先记录能量切入轮，确保推进开出新轮）
            open_case("fine_mesh")
            old_fine_rid = badge_rid() or entry_fine_rid
            click_testid("solve-btn")
            bf_rid = wait_badge_changed(old_fine_rid)
            wait_chip(False, timeout=30)
            time.sleep(0.3)
            d = dom("乙-fine-solve-未安检")
            compare_dom_api(cb, "乙-fine-pending", d, api_rounds(), "fine_mesh")
            mem_meter = next((m for m in d["meters"] if m["gate"] == "内存安检"), {})
            cb.check("乙-fine 推进后内存灯为未跑（UI 闸列不预借安检）",
                     lamp_state(mem_meter) == "idle" and "未跑" in (mem_meter.get("lamp") or ""),
                     mem_meter)
            cb.check("乙-fine 新推进轮号与等待一致", d["roundBadge"]["data-round-id"] == bf_rid,
                     {"dom": d["roundBadge"]["data-round-id"], "waited": bf_rid, "old": old_fine_rid})
            shot("browser-pathB-fine-pending")

            # 污染探针 1：UI 勾选旁侧 → 跑安检净跑（sine），不得刷亮 fine
            page.check('[data-testid="side-check"]')
            run_drill_ui("drill_asan_clean", "旁侧")
            open_case("fine_mesh")
            wait_badge_rid(bf_rid, timeout=30)
            d = dom("乙-fine-旁侧安检后仍未跑")
            compare_dom_api(cb, "乙-fine-after-side-asan", d, api_rounds(), "fine_mesh")
            cb.check("浏览器负例：旁侧安检净跑后 fine 仍停同一轮且四闸否/内存未跑",
                     d["roundBadge"]["data-round-id"] == bf_rid
                     and d["four"]["data-ok"] == "false"
                     and lamp_state(next((m for m in d["meters"] if m["gate"] == "内存安检"), {})) == "idle",
                     {"rid": d["roundBadge"]["data-round-id"], "bf_rid": bf_rid,
                      "four": d["four"], "mem": next((m for m in d["meters"] if m["gate"] == "内存安检"), None)})
            shot("browser-pathB-fine-after-side-asan")

            # 污染探针 2：旁侧烫手稳定比
            run_drill_ui("drill_hot_cfl", "旁侧")
            open_case("fine_mesh")
            wait_badge_rid(bf_rid, timeout=30)
            d = dom("乙-fine-旁侧烫手后轮次不变")
            cb.check("浏览器负例：旁侧烫手演练不覆写 fine 轮次",
                     d["roundBadge"]["data-round-id"] == bf_rid,
                     {"dom": d["roundBadge"], "bf_rid": bf_rid})

            # 乙-fine 正式安检收口（取消旁侧勾选，路径乙，挂回原推进轮）
            page.uncheck('[data-testid="side-check"]')
            asan_ui_expect_green(bf_rid)
            d = dom("乙-fine-收口四闸齐")
            compare_dom_api(cb, "乙-fine-green", d, api_rounds(), "fine_mesh")
            cb.check("浏览器乙-fine 安检收口挂回原推进轮", d["roundBadge"]["data-round-id"] == bf_rid,
                     {"收口轮": d["roundBadge"]["data-round-id"], "推进轮": bf_rid})
            click_testid("export-btn")
            page.wait_for_function(
                "() => document.querySelector('[data-testid=summary-meta]')?.textContent?.includes('已导出')",
                timeout=30000)
            time.sleep(0.3)
            d = dom("乙-fine-收口摘要")
            compare_dom_api(cb, "乙-fine-export", d, api_rounds(), "fine_mesh")
            shot("browser-pathB-fine-green")

            # 乙路径四演练（UI，非旁侧）
            for did in REQUIRED:
                run_drill_ui(did, "乙")
                d = dom(f"乙-演练-{did}")
                compare_dom_api(cb, f"乙-drill-{did}", d, api_rounds())
            shot("browser-pathB-drills-ledger", full=True)

            # 终态：回到 fine（注意最后一个乙演练 drill_asan_clean 会把视图切到 sine）
            open_case("fine_mesh")
            time.sleep(0.5)
            dom("终态-fine")
            shot("browser-final-full", full=True)
            try:
                page.locator('[data-testid="gates-panel"]').screenshot(
                    path=str(ev_dir / f"browser-gates-final-{tstamp}.png"))
                shots.append({"节点": "gates-panel-final",
                              "文件": str((ev_dir / f'browser-gates-final-{tstamp}.png').relative_to(EVIDENCE))})
                page.locator('[data-testid="drill-ledger"]').screenshot(
                    path=str(ev_dir / f"browser-ledger-final-{tstamp}.png"))
                shots.append({"节点": "drill-ledger-final",
                              "文件": str((ev_dir / f'browser-ledger-final-{tstamp}.png').relative_to(EVIDENCE))})
            except Exception as e:  # noqa: BLE001
                cb.check("浏览器元素截图", False, str(e))

            browser.close()

        # 接口侧最终台账摘要
        final_snap = api.get("/api/rounds")
        ui_report = {
            "样本角色": "浏览器真实页面-接口一致性证据",
            "样本编号": f"BROWSER-{tstamp}",
            "导出时刻": ts_human(t0),
            "浏览器": "Playwright Chromium (headless, --no-sandbox)",
            "入口": f"Vite http://127.0.0.1:{UI_PORT} → 代理后端 {BACKEND_PORT}（修复版轮次台账）",
            "截图": shots,
            "DOM快照序列": dom_log,
            "接口终态": {
                "当前工况": final_snap.get("当前工况"),
                "当前轮次号": final_snap.get("当前轮次号"),
                "班次": final_snap.get("班次"),
                "轮次总数": final_snap.get("轮次总数"),
                "演练记录数": len(final_snap.get("演练记录") or []),
                "各工况最新轮次": {cid: {"轮次号": b["轮次号"], "四闸齐": b["门闩"]["四项齐"],
                                  "对齐": b["对齐"]["对齐"], "路径": b.get("路径标记")}
                                 for cid, b in (final_snap.get("各工况最新轮次") or {}).items()},
                "演练记录路径分布": _path_dist(final_snap.get("演练记录") or []),
                "终态口径说明": "末段乙路径四必备演练按 compare→stable→energy→asan_clean 顺序各跑一次："
                                "drill_energy 绑定 fine_mesh，会为其新开一个仅求解的演练轮（目录演练按设计不安检，"
                                "内存闸如实显示未跑、四闸不齐，但五面对齐仍为齐），故终态 open_case('fine_mesh') "
                                "落在该乙-energy 演练轮；fine_mesh 当轮推进+同轮净化安检收口的绿态证据见 DOM 快照 "
                                "乙-fine-green / 乙-fine-export、截图 browser-pathB-fine-green 与 "
                                "run_green 的 archives/pathB-fine-*.json。最后一个乙演练 drill_asan_clean 绑定 "
                                "sine_safe 且含净化安检（净绿）。",
            },
            "核对账本": cb.report(),
            "结论": "浏览器 DOM 五面与同轮接口返回逐项一致" if cb.all_ok else "存在 DOM/接口分歧，见账本",
        }
        write_json(ev_dir / f"browser-consistency-{tstamp}.json", ui_report)
        write_json(ev_dir / "browser-consistency-latest.json", ui_report)
        write_text(ev_dir / f"browser-consistency-{tstamp}.md", _md(ui_report))
        write_text(ev_dir / "browser-consistency-latest.md", _md(ui_report))
        if DATA_EVIDENCE.exists():
            shutil.copytree(EVIDENCE / "browser", DATA_EVIDENCE / "browser", dirs_exist_ok=True)
        print(f"[BROWSER] 证据：{ev_dir / f'browser-consistency-{tstamp}.json'}")
        print(f"[BROWSER] 核对 {cb.report()['通过数']}/{cb.report()['总数']} 全部通过={cb.all_ok}")
        for i in cb.items:
            if not i["通过"]:
                print("  FAIL:", i["核对项"], "|", json.dumps(i["详情"], ensure_ascii=False)[:300])
        return 0 if cb.all_ok else 2
    finally:
        try:
            os.killpg(os.getpgid(vite.pid), 15)
            time.sleep(1)
            if vite.poll() is None:
                os.killpg(os.getpgid(vite.pid), 9)
        except Exception:  # noqa: BLE001
            vite.terminate()
        vite_log_f.close()
        srv.stop()


def _path_dist(recs: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in recs:
        k = r.get("路径标记") or "未标"
        out[k] = out.get(k, 0) + 1
    return out


def _md(rep: dict) -> str:
    cb = rep["核对账本"]
    L = [f"# 浏览器一致性证据 {rep['样本编号']}", "",
         f"- 导出时刻：{rep['导出时刻']}", f"- 核对：**{cb['通过数']}/{cb['总数']} 全部通过={cb['全部通过']}**",
         f"- {rep['结论']}", "", "## 截图", ""]
    for s in rep["截图"]:
        L.append(f"- {s['节点']}：`evidence/{s['文件']}`")
    L += ["", "## 接口终态", "",
          f"- 班次：{json.dumps(rep['接口终态']['班次'], ensure_ascii=False)}",
          f"- 轮次总数：{rep['接口终态']['轮次总数']}；演练记录：{rep['接口终态']['演练记录数']}",
          f"- 演练路径分布：{json.dumps(rep['接口终态']['演练记录路径分布'], ensure_ascii=False)}", ""]
    L += ["## 失败项", ""]
    fails = [i for i in cb["核对项"] if not i["通过"]]
    L.append("无。" if not fails else "")
    for i in fails:
        L.append(f"- {i['核对项']}：`{json.dumps(i['详情'], ensure_ascii=False)[:300]}`")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
