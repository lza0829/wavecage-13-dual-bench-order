# -*- coding: utf-8 -*-
"""绿态样本与双路径验收：对修复后的弦笼服务跑通
路径甲（推进求解→弦床→闸列→摘要→演练）与
路径乙（摘要/演练切入→推进求解→净化安检→弦床→闸列），
并执行旁侧烫手演练 / 旁侧安检净跑污染控制、只读假冒轮次控制、班次递增核对，
导出绿态样本、三类工况（正弦安全弦/轻拨安全弦/细网格）实测档案、四演练记录、路径摘要与清单。

运行（先 source scripts/evidence/local_env.sh 亦可，脚本会自行补 PATH）：
    python3 scripts/evidence/run_green.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_lib import (  # noqa: E402
    DATA_EVIDENCE, EVIDENCE, CheckBook, Client, Server,
    now_ms, sha256_file, ts_compact, ts_human, write_json, write_text,
)

FIXED_BACKEND = Path("/workspace/backend")
PORT = 13040
REQUIRED_DRILLS = ["drill_compare", "drill_stable", "drill_energy", "drill_asan_clean"]
DRILL_TITLE = {
    "drill_compare": "对照合取",
    "drill_stable": "稳定比收口",
    "drill_energy": "能量漂移门",
    "drill_asan_clean": "安检净跑",
    "drill_hot_cfl": "烫手稳定比",
    "drill_oob_red": "越界安检红",
}
CONDITIONS = [
    ("safe", "sine_safe", "正弦安全弦"),
    ("pluck", "pluck_safe", "轻拨安全弦"),
    ("fine", "fine_mesh", "细网格弦"),
]


def ensure_toolchain_env() -> None:
    tn = Path.home() / "toolchain-native/usr"
    extra = [str(Path.home() / "toolchain/bin"), str(tn / "bin"),
             str(Path.home() / ".local/bin")]
    cur = os.environ.get("PATH", "")
    os.environ["PATH"] = ":".join([p for p in extra if Path(p).exists()] + [cur])
    lib = f"{tn}/lib/x86_64-linux-gnu:{tn}/lib/gcc/x86_64-linux-gnu/12:{tn}/lib"
    os.environ["LD_LIBRARY_PATH"] = lib + ":" + os.environ.get("LD_LIBRARY_PATH", "")


def counters_of(resp: dict) -> dict[str, int]:
    c = resp.get("班次") or {}
    return {k: int(c.get(k, 0)) for k in ("求解次数", "安检次数", "演练次数")}


def assert_round_coherent(cb: CheckBook, tag: str, bundle: dict, expect_four: bool = True) -> bool:
    """核对一个轮次束：同工况、五处对齐、四门槛（可选要求全齐）。"""
    gates = bundle.get("门闩") or {}
    align = bundle.get("对齐") or {}
    solve = bundle.get("求解") or {}
    asan = bundle.get("安检")
    ok = True
    ok &= cb.check(f"{tag} 轮次存在号", bool(bundle.get("轮次号")), bundle.get("轮次号"))
    ok &= cb.check(f"{tag} 五处同轮对齐", bool(align.get("对齐")), align.get("问题"))
    ok &= cb.check(f"{tag} 弦床轮廓非空且属本轮",
                   bool((solve.get("位移全表") or [])) and solve.get("工况编号") == bundle.get("工况编号"),
                   {"格点数": solve.get("格点数"), "轮廓点数": len(solve.get("位移全表") or [])})
    # 灯态与原始判定逐项一致（台账对齐里已算，这里再独立复核）
    lamp = gates.get("灯态") or {}
    ok &= cb.check(f"{tag} 稳定比灯==求解判定", lamp.get("稳定比") == bool(solve.get("稳定比通过")))
    ok &= cb.check(f"{tag} 能量灯==求解判定", lamp.get("能量漂移") == bool(solve.get("能量通过")))
    ok &= cb.check(f"{tag} 对照灯==求解判定", lamp.get("对照误差") == bool(solve.get("对照通过")))
    if asan is not None:
        ok &= cb.check(f"{tag} 内存灯==安检判定",
                       lamp.get("内存安检") == bool(asan.get("安检净"))
                       and asan.get("工况编号") == bundle.get("工况编号"),
                       {"安检净": asan.get("安检净"), "工况": asan.get("工况编号")})
        ok &= cb.check(f"{tag} 四门槛同轮齐", bool(gates.get("四项齐")) is expect_four
                       and all(gates[k]["通过"] for k in ("稳定比", "对照误差", "能量漂移", "内存安检")),
                       {k: gates.get(k, {}).get("通过") for k in
                        ("稳定比", "对照误差", "能量漂移", "内存安检", "求解耗时", "安检耗时")})
        ok &= cb.check(f"{tag} 耗时合规", gates.get("求解耗时", {}).get("通过")
                       and gates.get("安检耗时", {}).get("通过"),
                       {"求解ms": gates.get("求解耗时", {}).get("实际毫秒"),
                        "安检ms": gates.get("安检耗时", {}).get("实际毫秒")})
    else:
        ok &= cb.check(f"{tag} 本轮无安检时内存如实记未跑（不得借用异轮值）",
                       gates.get("内存安检", {}).get("实际") == "未跑"
                       and gates.get("内存安检", {}).get("通过") is False,
                       gates.get("内存安检"))
    # 摘要文本与轮次同源
    text = (bundle.get("摘要") or {}).get("文本", "")
    ok &= cb.check(f"{tag} 摘要含轮次号/工况号/四项数值",
                   bundle.get("轮次号") in text and bundle.get("工况编号") in text
                   and str(solve.get("稳定比")) in text
                   and str(solve.get("能量漂移")) in text
                   and str(solve.get("最大对照误差")) in text,
                   {"摘要指纹": (bundle.get("摘要") or {}).get("指纹")})
    return ok


def run_required_drills(client: Client, cb: CheckBook, path_tag: str,
                       tstamp: str) -> list[dict]:
    records = []
    for did in REQUIRED_DRILLS:
        r = client.post("/api/drill", {"编号": did, "路径": path_tag})
        rec = r.get("演练记录") or {}
        title = DRILL_TITLE[did]
        checks_ok = all(k["通过"] for k in (r.get("核对") or [])) if r.get("核对") else bool(r.get("演练通过"))
        cb.check(f"路径{path_tag} 演练「{title}」({did}) 执行通过",
                 bool(r.get("演练通过")) and checks_ok,
                 {"核对": r.get("核对"), "记录id": rec.get("记录id"),
                  "round_id": rec.get("round_id"), "路径标记": rec.get("路径标记")})
        cb.check(f"路径{path_tag} 演练「{title}」记录带路径标记且可复查",
                 rec.get("路径标记") == path_tag and bool(rec.get("记录id"))
                 and rec.get("round_id") == (r.get("轮次") or {}).get("轮次号")
                 and rec.get("同轮对齐") is True,
                 {"记录": rec})
        if did == "drill_asan_clean":
            cb.check(f"路径{path_tag} 安检净跑确为净化编译净绿",
                     bool((r.get("安检") or {}).get("安检净")) is True
                     and any(k["项"] == "安检净" and k["通过"] for k in r.get("核对") or []),
                     {"安检": r.get("安检")})
        if did == "drill_energy":
            cb.check(f"路径{path_tag} 能量漂移门绑定细网格且能量在门内",
                     r["演练"]["工况"] == "fine_mesh"
                     and bool((r.get("求解") or {}).get("能量通过")),
                     {"能量漂移": (r.get("求解") or {}).get("能量漂移")})
        records.append(rec)
    write_json(EVIDENCE / "drill-records" / f"drills-path{path_tag}-{tstamp}.json",
               {"路径": path_tag, "导出时刻": ts_human(), "演练记录": records})
    return records


def main() -> int:
    ensure_toolchain_env()
    export_ms = now_ms()
    tstamp = ts_compact(export_ms)
    cb = CheckBook("甲乙双路径全验收")

    # 干净台账（计数本身在进程内从 0 开始；JSONL 重新生成）
    ledger_dir = FIXED_BACKEND.parent.parent / "data-run" / "ledger"
    if ledger_dir.exists():
        shutil.rmtree(ledger_dir, ignore_errors=True)

    srv = Server(FIXED_BACKEND, PORT, root_env="/workspace", label="green-fixed")
    client = srv.start(wait_timeout=420)
    artifacts: dict[str, Any] = {"时间戳": tstamp, "导出时刻": ts_human(export_ms)}
    all_drill_records: list[dict] = []
    counter_chain: list[dict] = []
    try:
        catalog = client.get("/api/catalog")
        cb.check("目录含10工况6演练", len(catalog["工况"]) == 10 and len(catalog["演练"]) == 6,
                 {"工况": len(catalog["工况"]), "演练": len(catalog["演练"])})
        st0 = client.get("/api/status")
        c_start = {"求解次数": st0["求解次数"], "安检次数": st0["安检次数"], "演练次数": st0["演练次数"]}
        counter_chain.append({"阶段": "服务启动后", "班次": c_start})
        cb.check("干净启动三类班次均为0", c_start == {"求解次数": 0, "安检次数": 0, "演练次数": 0}, c_start)

        # ================= 路径甲：正序 =================
        pathA: dict[str, Any] = {"次序": ["推进求解", "弦床查看", "闸列裁决", "弦况摘要", "演练"],
                                 "工况轮次": {}, "班次核对": {}}
        pathA_c0 = dict(c_start)
        for key, case_id, title in CONDITIONS:
            c_before = client.get("/api/status")
            cb.check(f"甲-{title} 推进求解前状态可读", True)
            rs = client.post("/api/solve", {"编号": case_id, "路径": "甲"})
            solve_bundle = rs["轮次"]
            rid_solve = solve_bundle["轮次号"]
            c_after_solve = counters_of(rs)
            cb.check(f"甲-{title} 推进求解使求解班次+1",
                     c_after_solve["求解次数"] == c_before["求解次数"] + 1,
                     {"前": c_before["求解次数"], "后": c_after_solve["求解次数"]})
            counter_chain.append({"阶段": f"甲-{key}-solve", "班次": c_after_solve})

            # 弦床：轮廓直接来自该轮求解
            contour = {
                "格点数": (rs["结果"] or {}).get("格点数"),
                "完整轮廓点数": len((rs["结果"] or {}).get("位移全表") or []),
                "抽样点数": len((rs["结果"] or {}).get("位移抽样") or []),
                "轮廓指纹": solve_bundle["对齐"]["五处"]["弦床轮廓"]["详情"]["指纹"],
            }
            cb.check(f"甲-{title} 弦床轮廓落数", contour["完整轮廓点数"] == contour["格点数"]
                     and contour["抽样点数"] > 0, contour)

            # 闸列（求解后、安检前）：内存如实未跑，其余三闸由真实求解判定
            g_solve = rs["门闩"]
            cb.check(f"甲-{title} 求解后稳定/能量/对照三闸判定与二进制一致",
                     g_solve["稳定比"]["通过"] and g_solve["能量漂移"]["通过"]
                     and g_solve["对照误差"]["通过"],
                     {k: g_solve[k] for k in ("稳定比", "能量漂移", "对照误差")})

            # 净化安检（同轮挂接）——四项门槛同轮成立
            ra = client.post("/api/asan", {"编号": case_id, "路径": "甲"})
            asan_bundle = ra["轮次"]
            cb.check(f"甲-{title} 安检挂接同一轮次号（不另开新轮）",
                     asan_bundle["轮次号"] == rid_solve,
                     {"solve轮": rid_solve, "asan轮": asan_bundle["轮次号"]})
            c_after_asan = counters_of(ra)
            cb.check(f"甲-{title} 净化安检使安检班次+1",
                     c_after_asan["安检次数"] == c_after_solve["安检次数"] + 1,
                     {"前": c_after_solve["安检次数"], "后": c_after_asan["安检次数"]})
            counter_chain.append({"阶段": f"甲-{key}-asan", "班次": c_after_asan})
            assert_round_coherent(cb, f"甲-{title}", asan_bundle, expect_four=True)

            # 闸列/摘要经 GET 复查：/api/rounds 与 /api/export?case= 必须与响应同轮同源
            rounds = client.get("/api/rounds")
            latest = rounds["各工况最新轮次"][case_id]
            cb.check(f"甲-{title} /api/rounds 最新轮==安检后同轮",
                     latest["轮次号"] == asan_bundle["轮次号"]
                     and latest["门闩"] == asan_bundle["门闩"],
                     {"rounds轮": latest["轮次号"]})
            ex = client.get(f"/api/export?case={case_id}")
            cb.check(f"甲-{title} /api/export 与轮次摘要同文同号",
                     ex["轮次号"] == asan_bundle["轮次号"]
                     and ex["文本"] == asan_bundle["摘要"]["文本"]
                     and ex["对齐"]["对齐"] is True,
                     {"export轮": ex.get("轮次号")})
            # /api/last 为当前工作台轮（最后操作的 fine）；safe 用 rounds  map 已核
            archive = {
                "路径": "甲", "工况类别": key, "工况编号": case_id, "工况标题": title,
                "导出时刻": ts_human(), "轮次束": asan_bundle, "弦床轮廓": contour,
                "班次核对": {"solve后": c_after_solve, "asan后": c_after_asan},
            }
            write_json(EVIDENCE / "archives" / f"pathA-{key}-{case_id}-{tstamp}.json", archive)
            pathA["工况轮次"][key] = archive
            pathA["班次核对"][key] = archive["班次核对"]
            time.sleep(0.05)

        # 路径甲演练段：四项必备演练各留记录
        drills_A = run_required_drills(client, cb, "甲", tstamp)
        all_drill_records.extend(drills_A)
        cA_end = client.get("/api/status")
        pathA["演练记录"] = drills_A
        pathA["结束班次"] = {"求解次数": cA_end["求解次数"], "安检次数": cA_end["安检次数"],
                             "演练次数": cA_end["演练次数"]}
        pathA["三类班次均较路径起点上升"] = (
            pathA["结束班次"]["求解次数"] > pathA_c0["求解次数"]
            and pathA["结束班次"]["安检次数"] > pathA_c0["安检次数"]
            and pathA["结束班次"]["演练次数"] > pathA_c0["演练次数"])
        cb.check("路径甲跑完后求解/安检/演练三类班次稳步递升",
                 pathA["三类班次均较路径起点上升"], {"起点": pathA_c0, "终点": pathA["结束班次"]})
        write_text(EVIDENCE / "summaries" / f"pathA-summary-{tstamp}.txt",
                   _path_summary("甲", pathA, drills_A))

        # ================= 路径乙：倒序 =================
        pathB: dict[str, Any] = {"次序": ["摘要/演练切入", "推进求解", "净化安检", "弦床", "闸列"],
                                 "入口控制": {}, "工况轮次": {}, "污染负例": {}, "班次核对": {}}
        cB_c0 = {"求解次数": cA_end["求解次数"], "安检次数": cA_end["安检次数"],
                 "演练次数": cA_end["演练次数"]}

        # B-0 摘要切入：只读若干次，班次与轮次不得变化（禁止重读旧摘要假冒新轮）
        c_read_before = client.get("/api/status")
        rid_before_read = client.get("/api/rounds")["当前轮次号"]
        for p in ("/api/export?case=sine_safe", "/api/export?case=fine_mesh",
                  "/api/last", "/api/rounds", "/api/export"):
            client.get(p)
        c_read_after = client.get("/api/status")
        rid_after_read = client.get("/api/rounds")["当前轮次号"]
        reads_no_mutation = (
            c_read_before["求解次数"] == c_read_after["求解次数"]
            and c_read_before["安检次数"] == c_read_after["安检次数"]
            and c_read_before["演练次数"] == c_read_after["演练次数"]
            and rid_before_read == rid_after_read)
        pathB["入口控制"]["摘要重读不产生新轮/不计班次"] = reads_no_mutation
        cb.check("路径乙-摘要切入：仅重读旧摘要不增加班次、不产生新轮（反假冒）",
                 reads_no_mutation, {"轮次": rid_before_read, "班次": dict(c_read_after)})

        # B-1 演练切入：先跑「能量漂移门」(fine_mesh) 作为倒序入口演练（乙标记）
        r_entry = client.post("/api/drill", {"编号": "drill_energy", "路径": "乙"})
        entry_rec = r_entry["演练记录"]
        all_drill_records.append(entry_rec)
        cb.check("路径乙-演练切入：能量漂移门记录标记乙且通过",
                 r_entry["演练通过"] and entry_rec["路径标记"] == "乙"
                 and entry_rec["工况编号"] == "fine_mesh", entry_rec)
        counter_chain.append({"阶段": "乙-演练切入energy", "班次": counters_of(r_entry)})

        # B-safe：衔接推进求解（正弦安全弦）→ 净化安检（同轮）
        key, case_id, title = CONDITIONS[0]
        c0s = client.get("/api/status")
        rs = client.post("/api/solve", {"编号": case_id, "路径": "乙"})
        rid_bs = rs["轮次"]["轮次号"]
        c_bs_solve = counters_of(rs)
        cb.check("乙-safe 推进求解班次+1且轮次号为新轮（不同于任何旧读轮）",
                 c_bs_solve["求解次数"] == c0s["求解次数"] + 1 and rid_bs != rid_before_read,
                 {"新轮": rid_bs})
        ra = client.post("/api/asan", {"编号": case_id, "路径": "乙"})
        bundle_bs = ra["轮次"]
        cb.check("乙-safe 安检挂接同轮", bundle_bs["轮次号"] == rid_bs)
        assert_round_coherent(cb, f"乙-{title}", bundle_bs, expect_four=True)
        ex_bs = client.get(f"/api/export?case={case_id}")
        cb.check("乙-safe 摘要与接口同轮一致", ex_bs["轮次号"] == rid_bs
                 and ex_bs["文本"] == bundle_bs["摘要"]["文本"])
        arch_bs = {"路径": "乙", "工况类别": key, "工况编号": case_id, "工况标题": title,
                   "入口": "摘要重读 + 演练切入后衔接", "导出时刻": ts_human(),
                   "轮次束": bundle_bs, "班次核对": {"solve后": c_bs_solve, "asan后": counters_of(ra)}}
        write_json(EVIDENCE / "archives" / f"pathB-{key}-{case_id}-{tstamp}.json", arch_bs)
        pathB["工况轮次"][key] = arch_bs
        pathB["班次核对"][key] = arch_bs["班次核对"]

        # B-pluck：倒序衔接第二类安全弦「轻拨安全弦」（用户明确要求与 sine_safe 并列留档）
        pk, pcase, ptitle = CONDITIONS[1]
        c0p = client.get("/api/status")
        rsp = client.post("/api/solve", {"编号": pcase, "路径": "乙"})
        rid_bp = rsp["轮次"]["轮次号"]
        c_bp_solve = counters_of(rsp)
        cb.check("乙-pluck 轻拨安全弦推进求解班次+1且开新轮",
                 c_bp_solve["求解次数"] == c0p["求解次数"] + 1 and rid_bp != rid_bs,
                 {"新轮": rid_bp, "工况": pcase})
        rap = client.post("/api/asan", {"编号": pcase, "路径": "乙"})
        bundle_bp = rap["轮次"]
        cb.check("乙-pluck 安检挂接同一轮次号", bundle_bp["轮次号"] == rid_bp,
                 {"solve轮": rid_bp, "asan轮": bundle_bp["轮次号"]})
        assert_round_coherent(cb, f"乙-{ptitle}", bundle_bp, expect_four=True)
        ex_bp = client.get(f"/api/export?case={pcase}")
        cb.check("乙-pluck 摘要与接口同轮同文",
                 ex_bp["轮次号"] == rid_bp and ex_bp["文本"] == bundle_bp["摘要"]["文本"]
                 and ex_bp["对齐"]["对齐"] is True,
                 {"export轮": ex_bp.get("轮次号")})
        arch_bp = {"路径": "乙", "工况类别": pk, "工况编号": pcase, "工况标题": ptitle,
                   "入口": "摘要/演练切入 + 乙-safe 之后衔接推进", "导出时刻": ts_human(),
                   "轮次束": bundle_bp,
                   "班次核对": {"solve后": c_bp_solve, "asan后": counters_of(rap)}}
        write_json(EVIDENCE / "archives" / f"pathB-{pk}-{pcase}-{tstamp}.json", arch_bp)
        pathB["工况轮次"][pk] = arch_bp
        pathB["班次核对"][pk] = arch_bp["班次核对"]

        # B-fine：衔接推进细网格 → 插入旁侧污染探针 → 再净化安检收口
        key, case_id, title = CONDITIONS[2]
        c0f = client.get("/api/status")
        rsf = client.post("/api/solve", {"编号": case_id, "路径": "乙"})
        rid_bf = rsf["轮次"]["轮次号"]
        bundle_bf_solve = rsf["轮次"]
        c_bf_solve = counters_of(rsf)
        cb.check("乙-fine 推进求解开出全新轮", c_bf_solve["求解次数"] == c0f["求解次数"] + 1,
                 {"新轮": rid_bf})
        cb.check("乙-fine 仅求解时内存闸如实未跑（不预借安检）",
                 bundle_bf_solve["门闩"]["内存安检"]["实际"] == "未跑"
                 and bundle_bf_solve["门闩"]["四项齐"] is False)
        summary_fine_before_side = client.get(f"/api/export?case={case_id}")
        fp_before = summary_fine_before_side["轮次"]["摘要"]["指纹"]

        # 污染探针 1：旁侧跑「安检净跑」(sine_safe 净化净绿)，不得把 fine 未安检摘要刷成通过
        r_side_asan = client.post("/api/drill", {"编号": "drill_asan_clean", "旁侧": True})
        side_asan_rec = r_side_asan["演练记录"]
        all_drill_records.append(side_asan_rec)
        cb.check("旁侧安检净跑自身确实净绿（对照探针有效）",
                 r_side_asan["演练通过"] and (r_side_asan.get("安检") or {}).get("安检净") is True,
                 side_asan_rec)
        rounds_after_side = client.get("/api/rounds")
        fine_latest_after_side = rounds_after_side["各工况最新轮次"]["fine_mesh"]
        ex_fine_after_side = client.get("/api/export?case=fine_mesh")
        probe_asan_isolation = (
            fine_latest_after_side["轮次号"] == rid_bf
            and fine_latest_after_side["安检"] is None
            and fine_latest_after_side["门闩"]["内存安检"]["实际"] == "未跑"
            and fine_latest_after_side["门闩"]["四项齐"] is False
            and ex_fine_after_side["轮次号"] == rid_bf
            and "内存安检：未跑" in ex_fine_after_side["文本"]
            and "四闸同轮齐：否" in ex_fine_after_side["文本"]
            and ex_fine_after_side["轮次"]["摘要"]["指纹"] == fp_before
        )
        pathB["污染负例"]["旁侧安检净跑不刷亮倒序fine摘要"] = {
            "旁侧记录": {"记录id": side_asan_rec["记录id"], "工况": side_asan_rec["工况编号"],
                        "路径标记": side_asan_rec["路径标记"]},
            "fine仍停留轮": rid_bf,
            "fine内存闸": fine_latest_after_side["门闩"]["内存安检"],
            "fine四闸齐": fine_latest_after_side["门闩"]["四项齐"],
            "通过隔离": probe_asan_isolation,
        }
        cb.check("负例：旁侧「安检净跑」不能把倒序 fine 卡未跑的摘要强行刷成通过",
                 probe_asan_isolation, pathB["污染负例"]["旁侧安检净跑不刷亮倒序fine摘要"])

        # 污染探针 2：旁侧「烫手稳定比」(cfl_hot 红) 不得混入乙路径统计/覆写 fine 口径
        r_hot = client.post("/api/drill", {"编号": "drill_hot_cfl", "旁侧": True})
        hot_rec = r_hot["演练记录"]
        all_drill_records.append(hot_rec)
        cb.check("旁侧烫手稳定比按预期判红（演练核对稳定比红成立）",
                 any(k["项"] == "稳定比红" and k["通过"] for k in r_hot["核对"])
                 and r_hot["门闩"]["稳定比"]["通过"] is False, hot_rec)
        rounds_hot = client.get("/api/rounds")
        fine_after_hot = rounds_hot["各工况最新轮次"]["fine_mesh"]
        ex_fine_after_hot = client.get("/api/export?case=fine_mesh")
        probe_hot_isolation = (
            fine_after_hot["轮次号"] == rid_bf
            and ex_fine_after_hot["轮次号"] == rid_bf
            and ex_fine_after_hot["轮次"]["摘要"]["指纹"] == fp_before
            and isinstance(rounds_hot["演练记录"], list)
            and len(rounds_hot["演练记录"]) >= 2
        )
        # 乙路径口径只统计路径标记为乙的四演练记录，旁侧两条标记为“旁侧”
        b_records = [d for d in rounds_hot["演练记录"] if d.get("路径标记") == "乙"]
        side_records = [d for d in rounds_hot["演练记录"] if d.get("路径标记") == "旁侧"]
        required_b_cover = {did: [d["记录id"] for d in b_records if d["演练编号"] == did]
                            for did in REQUIRED_DRILLS}
        pathB["污染负例"]["旁侧烫手稳定比隔离"] = {
            "旁侧记录": {"记录id": hot_rec["记录id"], "工况": hot_rec["工况编号"],
                        "稳定比": r_hot["求解"].get("稳定比"), "稳定比灯": r_hot["门闩"]["稳定比"]["通过"]},
            "fine轮未被覆写": fine_after_hot["轮次号"] == rid_bf,
            "乙路径演练覆盖": required_b_cover,
            "旁侧记录数": len(side_records),
        }
        # 此刻乙路径只有切入演练 D0005（energy）；乙路径四项必备演练的完整一套
        # 在本路径末段 run_required_drills("乙") 才补齐，因此这里不能要求四覆盖
        # 已齐，只核“口径隔离”：乙桶只含乙标记记录、旁侧桶恰为两条探针、
        # 切入 energy 在乙桶内、两条旁侧探针均未混入乙桶。
        probe_scope_ok = (
            all(d.get("路径标记") == "乙" for d in b_records)
            and len(side_records) == 2
            and required_b_cover["drill_energy"] == [entry_rec["记录id"]]
            and not any(d["演练编号"] in ("drill_hot_cfl", "drill_asan_clean")
                        for d in b_records)
        )
        pathB["污染负例"]["旁侧烫手稳定比隔离"]["口径隔离成立"] = probe_scope_ok
        cb.check("负例：旁侧「烫手稳定比」不覆写 fine 倒序轮、不混入乙路径口径",
                 probe_hot_isolation and fine_after_hot["轮次号"] == rid_bf
                 and probe_scope_ok,
                 pathB["污染负例"]["旁侧烫手稳定比隔离"])

        # B-fine 正式净化安检收口：必须挂回同一个 B-fine 轮，四闸同轮齐
        raf = client.post("/api/asan", {"编号": case_id, "路径": "乙"})
        bundle_bf = raf["轮次"]
        c_bf_asan = counters_of(raf)
        cb.check("乙-fine 净化安检挂接原推进轮（同一轮号收口）", bundle_bf["轮次号"] == rid_bf,
                 {"solve轮": rid_bf, "asan轮": bundle_bf["轮次号"]})
        assert_round_coherent(cb, f"乙-{title}", bundle_bf, expect_four=True)
        ex_bf = client.get(f"/api/export?case={case_id}")
        cb.check("乙-fine 收口后摘要变四闸齐且与接口同文",
                 ex_bf["轮次号"] == rid_bf and "四闸同轮齐：是" in ex_bf["文本"]
                 and ex_bf["文本"] == bundle_bf["摘要"]["文本"],
                 {"内存": bundle_bf["门闩"]["内存安检"], "四闸齐": bundle_bf["门闩"]["四项齐"]})
        arch_bf = {"路径": "乙", "工况类别": key, "工况编号": case_id, "工况标题": title,
                   "入口": "摘要切入 + 污染探针后衔接推进/安检收口", "导出时刻": ts_human(),
                   "轮次束": bundle_bf, "污染探针": pathB["污染负例"],
                   "班次核对": {"solve后": c_bf_solve, "污染后": counters_of(r_hot), "asan后": c_bf_asan}}
        write_json(EVIDENCE / "archives" / f"pathB-{key}-{case_id}-{tstamp}.json", arch_bf)
        pathB["工况轮次"][key] = arch_bf
        pathB["班次核对"][key] = arch_bf["班次核对"]

        # 路径乙演练段：四项必备演练各留乙标记记录（完整一套）
        drills_B = run_required_drills(client, cb, "乙", tstamp)
        all_drill_records.extend(drills_B)
        cB_end = client.get("/api/status")
        pathB["演练记录"] = drills_B
        pathB["结束班次"] = {"求解次数": cB_end["求解次数"], "安检次数": cB_end["安检次数"],
                             "演练次数": cB_end["演练次数"]}
        pathB["三类班次均较路径起点上升"] = (
            pathB["结束班次"]["求解次数"] > cB_c0["求解次数"]
            and pathB["结束班次"]["安检次数"] > cB_c0["安检次数"]
            and pathB["结束班次"]["演练次数"] > cB_c0["演练次数"])
        cb.check("路径乙跑完后求解/安检/演练三类班次稳步递升",
                 pathB["三类班次均较路径起点上升"], {"起点": cB_c0, "终点": pathB["结束班次"]})
        write_text(EVIDENCE / "summaries" / f"pathB-summary-{tstamp}.txt",
                   _path_summary("乙", pathB, drills_B))

        # ================= 全局：班次链单调 + 页面/接口同源 =================
        final_status = client.get("/api/status")
        final_rounds = client.get("/api/rounds")
        chain_ok = all(
            counter_chain[i + 1]["班次"]["求解次数"] >= counter_chain[i]["班次"]["求解次数"]
            and counter_chain[i + 1]["班次"]["安检次数"] >= counter_chain[i]["班次"]["安检次数"]
            and counter_chain[i + 1]["班次"]["演练次数"] >= counter_chain[i]["班次"]["演练次数"]
            for i in range(len(counter_chain) - 1))
        cb.check("全过程班次读数单调不退步", chain_ok, counter_chain)
        cb.check("最终 /api/status 与 /api/rounds 班次一致",
                 final_status["求解次数"] == final_rounds["班次"]["求解次数"]
                 and final_status["安检次数"] == final_rounds["班次"]["安检次数"]
                 and final_status["演练次数"] == final_rounds["班次"]["演练次数"],
                 {"status": {k: final_status[k] for k in ("求解次数", "安检次数", "演练次数")},
                  "rounds": final_rounds["班次"]})

        # 接口自洽：每个工况最新轮次的门闩与其求解/安检原始标志一致（页面将渲染同一对象）
        for cid, b in final_rounds["各工况最新轮次"].items():
            s, a, g = b.get("求解") or {}, b.get("安检"), b.get("门闩") or {}
            cb.check(f"终态接口自洽-{cid}",
                     g.get("稳定比", {}).get("通过") == bool(s.get("稳定比通过"))
                     and g.get("能量漂移", {}).get("通过") == bool(s.get("能量通过"))
                     and g.get("对照误差", {}).get("通过") == bool(s.get("对照通过"))
                     and (a is None or g.get("内存安检", {}).get("通过") == bool(a.get("安检净"))),
                     {"轮": b.get("轮次号"), "对齐": b.get("对齐", {}).get("对齐")})

        # 证据接口可列出刚导出的样本（服务端 data-run/evidence 与仓库 evidence 双根）
        ev_list = client.get("/api/evidence/list")
        cb.check("/api/evidence/list 可检索取证产物", len(ev_list.get("样本", [])) > 0,
                 {"数量": len(ev_list.get("样本", []))})

        # ================= 组装绿态样本 =================
        green_sample = {
            "样本角色": "绿态样本（甲乙双路径当轮严密对齐）",
            "样本编号": f"GREEN-{tstamp}",
            "导出时刻": ts_human(export_ms),
            "导出时刻毫秒": export_ms,
            "与红态样本排开说明": "红态样本见 evidence/red/red-sample-*.json（修复前基线，导出时刻更早）；"
                            "本绿态样本为修复后同一轮验收导出，文件名时间戳清晰晚于红态。",
            "修复要点": [
                "轮次台账：每次 solve/asan/drill 生成单调轮次号，五处展示绑定同一轮束；",
                "门闩只由本轮同工况 solve+asan 计算，删除跨全局槽位回退拼接；",
                "按工况保留最新轮次，切换邻近工况显示该工况自己的轮次；",
                "演练记录持久化 JSONL 并带路径标记（甲/乙/旁侧），四演练两路径各有记录；",
                "前端按轮次束单一数据源渲染，动作响应与 /api/rounds、/api/export 同源。",
            ],
            "四门槛": {"门槛": ["稳定比", "对照误差", "能量漂移", "内存安检"],
                      "附加": ["求解耗时≤15000ms", "安检耗时≤30000ms", "进程异常=0"]},
            "路径甲": _public_path(pathA),
            "路径乙": _public_path(pathB),
            "班次链": counter_chain,
            "全部演练记录": all_drill_records,
            "核对账本": cb.report(),
            "总体结论": "通过：甲乙两路径在正弦安全弦 sine_safe、轻拨安全弦 pluck_safe、"
                      "细网格 fine_mesh 三类工况下四门槛同轮齐、五处对齐，"
                      "四演练两路径记录齐备，污染负例被隔离，班次稳步递升。"
                      if cb.all_ok else "未完全通过，见核对账本失败项。",
        }
        green_path = EVIDENCE / "green" / f"green-sample-{tstamp}.json"
        write_json(green_path, green_sample)
        write_json(EVIDENCE / "green" / "green-sample-latest.json", green_sample)
        write_text(EVIDENCE / "green" / f"green-sample-{tstamp}.md", _green_markdown(green_sample, green_path.name))
        write_text(EVIDENCE / "green" / "green-sample-latest.md",
                   _green_markdown(green_sample, f"green-sample-{tstamp}.json"))

        # 完整 HTTP 交换留档
        write_json(EVIDENCE / "green" / f"http-exchanges-{tstamp}.json",
                   {"导出时刻": ts_human(), "交换": client.exchanges})

        # 清单 + 报告
        _write_manifest(tstamp, green_sample, green_path)
        write_text(EVIDENCE / "ACCEPTANCE-REPORT.md", _report_markdown(green_sample))
        # 同步到 compose 挂载的 data-run/evidence
        if DATA_EVIDENCE.exists():
            shutil.copytree(EVIDENCE, DATA_EVIDENCE, dirs_exist_ok=True)
        print(f"[GREEN] 绿态样本：{green_path}")
        print(f"[GREEN] 核对 {cb.report()['通过数']}/{cb.report()['总数']} 全部通过={cb.all_ok}")
        if not cb.all_ok:
            for i in cb.items:
                if not i["通过"]:
                    print("  FAIL:", i["核对项"], "|", json.dumps(i["详情"], ensure_ascii=False)[:300])
        return 0 if cb.all_ok else 2
    finally:
        srv.stop()


def _public_path(p: dict) -> dict:
    """精简路径对象用于主样本（轮次束已在 archives 全文落盘，这里保留关键判定）。"""
    out = {"次序": p.get("次序"), "入口控制": p.get("入口控制"),
           "班次核对": p.get("班次核对"), "结束班次": p.get("结束班次"),
           "三类班次均较路径起点上升": p.get("三类班次均较路径起点上升"),
           "污染负例": p.get("污染负例", {})}
    out["工况轮次摘要"] = {
        k: {"工况编号": v["工况编号"], "轮次号": v["轮次束"]["轮次号"],
            "四闸齐": v["轮次束"]["门闩"]["四项齐"],
            "五处对齐": v["轮次束"]["对齐"]["对齐"],
            "关键值": {
                "稳定比": v["轮次束"]["求解"].get("稳定比"),
                "能量漂移": v["轮次束"]["求解"].get("能量漂移"),
                "最大对照误差": v["轮次束"]["求解"].get("最大对照误差"),
                "内存安检": v["轮次束"]["门闩"]["内存安检"]["实际"],
                "求解ms": v["轮次束"]["门闩"]["求解耗时"]["实际毫秒"],
                "安检ms": v["轮次束"]["门闩"].get("安检耗时", {}).get("实际毫秒"),
            }}
        for k, v in p.get("工况轮次", {}).items()}
    out["演练记录"] = [{"记录id": d.get("记录id"), "演练": d.get("演练标题"),
                       "工况": d.get("工况标题"), "路径": d.get("路径标记"),
                       "通过": d.get("演练通过"), "轮次": d.get("round_id"),
                       "核对": d.get("核对")} for d in p.get("演练记录", [])]
    return out


def _path_summary(tag: str, path: dict, drills: list[dict]) -> str:
    L = [f"路径{tag} 弦况摘要与班次核对（导出时刻 {ts_human()}）", "=" * 64]
    for key, arch in path.get("工况轮次", {}).items():
        b = arch["轮次束"]
        L += [
            "",
            f"【{arch['工况标题']} / {arch['工况编号']}】轮次 {b['轮次号']}（路径{tag}）",
            f"  稳定比={b['求解'].get('稳定比')}（{'过' if b['门闩']['稳定比']['通过'] else '红'}）",
            f"  能量漂移={b['求解'].get('能量漂移')}（{'过' if b['门闩']['能量漂移']['通过'] else '红'}）",
            f"  最大对照误差={b['求解'].get('最大对照误差')}（{'过' if b['门闩']['对照误差']['通过'] else '红'}）",
            f"  内存安检={b['门闩']['内存安检']['实际']}（{'过' if b['门闩']['内存安检']['通过'] else '红/未跑'}）",
            f"  耗时：求解 {b['门闩']['求解耗时']['实际毫秒']}ms / 安检 {b['门闩'].get('安检耗时', {}).get('实际毫秒')}ms",
            f"  四门槛同轮齐={b['门闩']['四项齐']}；五处对齐={b['对齐']['对齐']}",
            f"  摘要文本指纹={b['摘要']['指纹']}",
        ]
        cc = arch.get("班次核对", {})
        L.append(f"  班次核对快照：{json.dumps(cc, ensure_ascii=False)}")
    L += ["", f"路径{tag} 四项必备演练执行记录："]
    for d in drills:
        L.append(f"  - {d['记录id']} {d['演练标题']}（{d['演练编号']}）工况={d['工况编号']} "
                 f"路径={d['路径标记']} 通过={d['演练通过']} 轮次={d['round_id']} "
                 f"核对={[(k['项'], k['通过']) for k in d['核对']]} 时刻={d['执行时刻']}")
    if path.get("结束班次"):
        L += ["", f"路径{tag} 结束班次：{json.dumps(path['结束班次'], ensure_ascii=False)}",
              f"三类班次较路径起点稳步递升：{path.get('三类班次均较路径起点上升')}"]
    return "\n".join(L) + "\n"


def _green_markdown(sample: dict, fname: str) -> str:
    cb = sample["核对账本"]
    L = [f"# 绿态样本 {sample['样本编号']}", "",
         f"- 导出时刻：**{sample['导出时刻']}**",
         f"- 文件：`evidence/green/{fname}`",
         f"- 核对：**{cb['通过数']}/{cb['总数']} 全部通过={cb['全部通过']}**",
         "", "## 双路径关键结果", ""]
    for tag in ("甲", "乙"):
        p = sample[f"路径{tag}"]
        L.append(f"### 路径{tag}（{'正序' if tag == '甲' else '倒序'}）")
        for k, v in p.get("工况轮次摘要", {}).items():
            L.append(f"- {k} {v['工况编号']} 轮次 `{v['轮次号']}`：四闸齐=**{v['四闸齐']}**，"
                     f"五处对齐=**{v['五处对齐']}**；稳定比 {v['关键值']['稳定比']}、"
                     f"能量漂移 {v['关键值']['能量漂移']}、对照误差 {v['关键值']['最大对照误差']}、"
                     f"内存安检 {v['关键值']['内存安检']}、耗时 {v['关键值']['求解ms']}/{v['关键值']['安检ms']}ms")
        L.append("- 演练记录：" + "；".join(f"{d['演练']}[{d['路径']}]={'过' if d['通过'] else '红'}"
                                          for d in p.get("演练记录", [])))
        L.append(f"- 班次递升：{p.get('三类班次均较路径起点上升')}；结束班次 {p.get('结束班次')}")
        L.append("")
    L += ["## 负例/污染控制", ""]
    nb = sample["路径乙"].get("污染负例", {})
    for k, v in nb.items():
        L.append(f"- **{k}**：隔离成立={v.get('通过隔离', v.get('fine轮未被覆写'))}")
    L += ["", "## 失败项（若有）", ""]
    fails = [i for i in cb["核对项"] if not i["通过"]]
    if not fails:
        L.append("无。全部核对项通过。")
    for i in fails:
        L.append(f"- {i['核对项']}：`{json.dumps(i['详情'], ensure_ascii=False)[:400]}`")
    return "\n".join(L) + "\n"


def _write_manifest(tstamp: str, green_sample: dict, green_path: Path) -> None:
    files = []
    for p in sorted(EVIDENCE.rglob("*")):
        if p.is_file() and p.name != "manifest.json":
            rel = str(p.relative_to(EVIDENCE))
            files.append({"路径": rel, "字节": p.stat().st_size, "sha256_16": sha256_file(p),
                          "修改时刻": ts_human(p.stat().st_mtime * 1000)})
    manifest = {
        "清单生成时刻": ts_human(),
        "本轮时间戳": tstamp,
        "总体结论": green_sample["总体结论"],
        "绿态样本": str(green_path.relative_to(EVIDENCE)),
        "红态样本指针": "red/red-sample-latest.json",
        "样本排开": "红态=修复前基线复现（更早导出时刻）；绿态=修复后甲乙双路径同轮对齐（本次导出）",
        "文件": files,
    }
    write_json(EVIDENCE / "manifest.json", manifest)


def _report_markdown(sample: dict) -> str:
    cb = sample["核对账本"]
    return f"""# 弦笼 13-dual-bench-order 修复验收报告

生成时刻：{sample['导出时刻']}
绿态样本：`evidence/green/{sample['样本编号']}.json`
红态样本：`evidence/red/red-sample-latest.json`（修复前基线现场）

## 一、缺陷与修复

原系统只有全局 `_last_solve/_last_asan` 两个槽位，演练内部异工况求解会覆写全局态，
门闩还会跨轮/跨工况回退拼接；前端五处展示没有共同轮次凭据。倒序（先读摘要/先跑演练，
再衔接推进求解）后，闸列灯态与摘要滞留或错配旧值，班次却上涨，演练条与摘要互不认账。

修复（后端 `app/ledger.py` + `app/main.py` + `app/workspace.py`，前端 `src/App.jsx`）：

1. 引入单调**轮次台账**：每次求解/安检/演练生成 `R####` 轮次束，五处展示绑定同一轮；
2. 门闩只由**本轮同工况** solve+asan 计算，删除跨槽位回退；本轮未安检如实显示“未跑”；
3. 按工况保留最新轮次与完整轮次日志，切换邻近工况显示该工况自己的数据；
4. 演练记录持久化 `data-run/ledger/drill-records.jsonl`，带 `甲/乙/旁侧` 路径标记；
5. 前端改为轮次束单一数据源，新增轮次徽标、五处对齐与四闸齐标识、演练台账；
6. 构建增加编译器/源码指纹标记，避免跨工具链误用旧二进制。

## 二、验收矩阵（脚本 `scripts/evidence/run_green.py` 实测）

- 路径甲：推进求解 → 弦床轮廓 → 闸列 → 弦况摘要 → 四项演练。三类工况各一轮含同轮净化安检并留档案：
  正弦安全弦 `sine_safe`、轻拨安全弦 `pluck_safe`、细网格弦 `fine_mesh`。
- 路径乙：摘要只读切入 + 演练切入 → 推进求解 → 净化安检 → 弦床/闸列/摘要复查；
  同样覆盖 sine_safe / pluck_safe / fine_mesh 三类档案；细网格轮中插入旁侧「安检净跑」
  「烫手稳定比」污染探针后再安检收口。
- 四项演练「对照合取 / 稳定比收口 / 能量漂移门 / 安检净跑」在甲乙两路径各有可查验记录（`evidence/drill-records/`）。
- 工况实测档案：`evidence/archives/path{{A,B}}-{{safe,pluck,fine}}-*.json`；路径摘要：`evidence/summaries/`。
- 负例控制：只读旧摘要不产生新轮/不计班次；旁侧安检净跑不能刷亮未安检的 fine 摘要；
  旁侧烫手稳定比不覆写 fine 轮、不混入乙路径口径；全过程三类班次单调递升。
- 浏览器真实页面一致性取证（DOM 五面 ↔ /api/rounds 同轮）：`evidence/browser/browser-consistency-latest.md`。
- 20261211-121804 首次绿跑曾因冷构建无并行上限 + DrvFs 扫描抖动触发瞬时 ENOMEM 而中止，
  现场留存于 `evidence/partial-run-20261211-1218-crash/`；其后构建并行度封顶为 2、
  指纹扫描重试降级、GET 客户端重试，本报告对应为修复后完整重跑结果。

## 三、核对结果

{cb['通过数']}/{cb['总数']} 项核对通过；全部通过 = {cb['全部通过']}。

{sample['总体结论']}

完整逐项详情见绿态样本 `核对账本` 与 `evidence/green/http-exchanges-{sample['样本编号'].removeprefix('GREEN-')}.json`。
"""


if __name__ == "__main__":
    raise SystemExit(main())
