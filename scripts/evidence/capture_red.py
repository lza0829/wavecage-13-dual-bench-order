# -*- coding: utf-8 -*-
"""红态样本取证：在未修复的初始快照（git worktree /tmp/wavecage-orig，HEAD e60c075）
上复现“倒序切入后闸列/摘要滞留旧值、跨工况拼接、演练与摘要互不认账”的现场，
把完整 HTTP 交换与分歧判定导出为带导出时刻的红态样本。

运行：python3 scripts/evidence/capture_red.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_lib import (  # noqa: E402
    EVIDENCE, CheckBook, Server, ts_compact, ts_human, now_ms,
    write_json, write_text, mirror_to_data_evidence,
)

BASELINE = Path("/tmp/wavecage-orig")
PORT = 13041


def ensure_toolchain_env() -> None:
    tn = Path.home() / "toolchain-native/usr"
    extra = [str(Path.home() / "toolchain/bin"), str(tn / "bin"),
             str(Path.home() / ".local/bin")]
    cur = os.environ.get("PATH", "")
    os.environ["PATH"] = ":".join([p for p in extra if Path(p).exists()] + [cur])
    lib = f"{tn}/lib/x86_64-linux-gnu:{tn}/lib/gcc/x86_64-linux-gnu/12:{tn}/lib"
    os.environ["LD_LIBRARY_PATH"] = lib + ":" + os.environ.get("LD_LIBRARY_PATH", "")


def g(j: dict, *keys, default=None):
    cur = j
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    return cur if cur is not None else default


def main() -> int:
    ensure_toolchain_env()
    if not (BASELINE / "backend/app/main.py").exists():
        raise SystemExit(f"基线 worktree 不存在：{BASELINE}（先 git worktree add /tmp/wavecage-orig HEAD）")

    export_ms = now_ms()
    tstamp = ts_compact(export_ms)
    cb = CheckBook("红态复现-原始快照")
    scene: dict = {"步骤": []}

    srv = Server(BASELINE / "backend", PORT, root_env=str(BASELINE),
                 label="red-baseline")
    client = srv.start()
    try:
        # ---------- 0. 初始班次 ----------
        st0 = client.get("/api/status")
        c0 = {"求解": st0["求解次数"], "安检": st0["安检次数"], "演练": st0["演练次数"]}
        scene["初始班次"] = c0

        # ---------- 1. 正序锚点：细网格求解 + 同轮安检，建立“旧值现场” ----------
        t0 = now_ms()
        r_solve_fine_1 = client.post("/api/solve", {"编号": "fine_mesh"})
        solve_f1 = r_solve_fine_1["结果"]
        cnt_after_s1 = r_solve_fine_1["班次"]
        r_asan_fine_1 = client.post("/api/asan", {"编号": "fine_mesh"})
        asan_f1 = r_asan_fine_1["结果"]
        gates_f1 = r_asan_fine_1["门闩"]
        cnt_after_a1 = r_asan_fine_1["班次"]
        ex_fine_old = client.get("/api/export?case=fine_mesh") if False else client.get("/api/export")
        # 旧版 export 不支持 case 参数（会被 FastAPI 忽略多余 query? 无此参数则 422? 旧版无 case 形参，
        # 额外 query 会被忽略）——直接用无参 export，它读全局 _last_solve/_last_asan。
        old_memory_actual = g(gates_f1, "内存安检", "实际")
        old_asan_ms = asan_f1.get("耗时毫秒")

        scene["锚点_细网格旧轮"] = {
            "时刻": ts_human(t0),
            "solve": {"工况": solve_f1.get("工况编号"), "稳定比": solve_f1.get("稳定比"),
                      "稳定比通过": solve_f1.get("稳定比通过"), "能量漂移": solve_f1.get("能量漂移"),
                      "对照误差": solve_f1.get("最大对照误差"), "耗时ms": solve_f1.get("耗时毫秒")},
            "asan": {"工况": asan_f1.get("工况编号"), "安检净": asan_f1.get("安检净"),
                     "耗时ms": asan_f1.get("耗时毫秒")},
            "门闩_内存安检": gates_f1.get("内存安检"),
            "export文本": ex_fine_old.get("文本"),
            "班次": cnt_after_a1,
        }
        cb.check("锚点：细网格旧轮四闸（含安检）在原始实现下可建立绿值",
                gates_f1["稳定比"]["通过"] and gates_f1["能量漂移"]["通过"]
                and gates_f1["对照误差"]["通过"] and gates_f1["内存安检"]["通过"],
                {"内存实际": old_memory_actual})

        # ---------- 2. 倒序入口之一：读取摘要（只读，不应产生新轮/新计数语义） ----------
        ex_read = client.get("/api/export")
        last_read = client.get("/api/last")
        scene["倒序入口_读摘要"] = {
            "export轮次标识": None,  # 旧版无轮次号
            "export首行": ex_read.get("行", [None])[0],
            "last最近求解工况": g(last_read, "最近求解", "工况编号"),
            "last最近安检工况": g(last_read, "最近安检", "工况编号"),
        }

        # ---------- 3. 倒序入口之二：触发旁侧演练「对照合取」(绑定 sine_safe，不安检) ----------
        r_drill_compare = client.post("/api/drill", {"编号": "drill_compare"})
        dcmp_solve = r_drill_compare["求解"]
        dcmp_gates = r_drill_compare["门闩"]
        dcmp_memory = dcmp_gates.get("内存安检", {})
        scene["倒序入口_演练对照合取"] = {
            "演练标题": r_drill_compare["演练"]["标题"],
            "演练绑定工况": r_drill_compare["演练"]["工况"],
            "演练内求解工况": dcmp_solve.get("工况编号"),
            "演练通过": r_drill_compare["演练通过"],
            "核对": r_drill_compare["核对"],
            "门闩_稳定比": dcmp_gates.get("稳定比"),
            "门闩_内存安检": dcmp_memory,
            "关键缺陷_内存闸来源工况": "演练本轮未跑安检；旧 _gates 回退全局 _last_asan",
            "全局最近安检工况": g(client.get("/api/last"), "最近安检", "工况编号"),
            "班次": r_drill_compare["班次"],
        }
        # 客观分歧 A：演练本轮求解是 sine_safe，但内存安检灯却沿用 fine_mesh 旧安检的“净”
        mismatch_cross_case = (
            dcmp_solve.get("工况编号") == "sine_safe"
            and dcmp_memory.get("实际") == "净"
            and dcmp_memory.get("通过") is True
        )
        cb.check("红态缺陷A：倒序演练响应把异工况(fine_mesh)旧安检拼进本轮(sine_safe)闸列",
                 mismatch_cross_case,
                 {"本轮求解": dcmp_solve.get("工况编号"),
                  "内存灯": dcmp_memory, "锚点旧安检工况": "fine_mesh"})

        # ---------- 4. 衔接推进求解：回到细网格新一轮（模拟路径乙衔接推进） ----------
        cnt_before_s2 = client.get("/api/status")
        r_solve_fine_2 = client.post("/api/solve", {"编号": "fine_mesh"})
        solve_f2 = r_solve_fine_2["结果"]
        gates_f2 = r_solve_fine_2["门闩"]
        memory_f2 = gates_f2.get("内存安检", {})
        last_after = client.get("/api/last")
        ex_after = client.get("/api/export")
        cnt_after_s2 = r_solve_fine_2["班次"]

        # 闸列内存灯在新一轮求解后仍绑定步骤1的旧安检对象（同一旧耗时值原地不动）。
        # 旧版 _gates 对 solve 响应也会回退全局 _last_asan；内存灯本身只有 通过/实际，
        # 旧安检的耗时数值落在“安检耗时.实际毫秒”（round 2 位）与 /api/last.最近安检。
        stale_gate_ms = gates_f2.get("安检耗时", {}).get("实际毫秒")
        stale_memory_identical = (
            memory_f2.get("实际") == "净"
            and memory_f2.get("通过") is True
            and stale_gate_ms is not None
            and abs(float(stale_gate_ms) - round(float(old_asan_ms or 0), 2)) < 1e-9
            and g(last_after, "最近安检", "耗时毫秒") == old_asan_ms
            and g(last_after, "最近安检", "工况编号") == "fine_mesh"
        )
        # 班次计数确实上涨
        counters_rose = (
            cnt_after_s2["求解次数"] == cnt_after_a1["求解次数"] + 2  # drill_compare 内部 1 + 本次 1
            and cnt_after_s2["演练次数"] == cnt_after_a1["演练次数"] + 1
        )
        scene["衔接推进_细网格新一轮"] = {
            "新求解": {"工况": solve_f2.get("工况编号"), "稳定比": solve_f2.get("稳定比"),
                       "耗时ms": solve_f2.get("耗时毫秒"), "摘要": solve_f2.get("摘要")},
            "门闩_内存安检(本轮solve响应)": memory_f2,
            "last_最近安检": {"工况": g(last_after, "最近安检", "工况编号"),
                              "耗时ms": g(last_after, "最近安检", "耗时毫秒"),
                              "安检净": g(last_after, "最近安检", "安检净")},
            "export摘要文本": ex_after.get("文本"),
            "班次_前": {"求解": cnt_before_s2["求解次数"], "安检": cnt_before_s2["安检次数"],
                       "演练": cnt_before_s2["演练次数"]},
            "班次_后": cnt_after_s2,
            "闸列内存灯是否滞留旧安检值": stale_memory_identical,
            "班次是否上涨": counters_rose,
        }
        cb.check("红态缺陷B：新一轮推进后闸列内存灯滞留上一轮旧安检数值（原地不动）",
                 stale_memory_identical,
                 {"旧安检耗时ms": old_asan_ms, "新一轮内存闸": memory_f2})
        cb.check("红态现象对照：班次计数持续上涨（与闸列滞留并存）",
                 counters_rose, {"班次": cnt_after_s2})

        # ---------- 5. 摘要 vs 演练条 各说各话 ----------
        drill_bar_case = r_drill_compare["演练"]["工况"]
        summary_case = "fine_mesh" if "细网格" in (ex_after.get("文本") or "") else "?"
        scene["摘要与演练互不认账"] = {
            "底栏摘要工况": summary_case,
            "演练条最近演练工况": drill_bar_case,
            "演练记录是否可经接口复查": False,  # 旧版无 /api/rounds、无演练台账，记录只存在于单次响应
            "旧版是否有轮次号": False,
            "说明": "摘要读全局 _last_solve（细网格新一轮），演练条停留在 drill_compare(sine_safe)，"
                    "二者无共同轮次标识；刷新后演练核对记录即从接口消失。",
        }
        cb.check("红态缺陷C：底栏摘要(细网格新轮)与演练条(对照合取/sine_safe)无同轮凭据、互不认账",
                 summary_case == "fine_mesh" and drill_bar_case == "sine_safe",
                 scene["摘要与演练互不认账"])

        # ---------- 6. 旁侧烫手演练污染口径（cfl_hot 红态混入全局） ----------
        r_hot = client.post("/api/drill", {"编号": "drill_hot_cfl"})
        hot_gates = r_hot["门闩"]
        scene["旁侧烫手稳定比演练"] = {
            "演练": r_hot["演练"]["标题"], "绑定工况": r_hot["演练"]["工况"],
            "期望稳定比红_核对": r_hot["核对"],
            "响应门闩_稳定比": hot_gates.get("稳定比"),
            "响应门闩_内存安检": hot_gates.get("内存安检"),
            "班次": r_hot["班次"],
            "说明": "旧系统该旁侧演练直接覆写全局 _last_solve=cfl_hot，随后 /api/last 与 "
                    "/api/export 全部切到烫手红工况，倒序路径口径被旁侧演练带走。",
        }
        cb.check("红态缺陷D：旁侧烫手演练覆写全局最近态，污染倒序路径统计口径",
                 g(client.get("/api/last"), "最近求解", "工况编号") == "cfl_hot",
                 {"覆写后全局最近求解": "cfl_hot"})

        red_sample = {
            "样本角色": "红态样本（缺陷现场）",
            "样本编号": f"RED-{tstamp}",
            "导出时刻": ts_human(export_ms),
            "导出时刻毫秒": export_ms,
            "被测基线": {
                "路径": str(BASELINE),
                "git提交": "e60c075498ef4f317557cd78d2ae533df534e20e",
                "说明": "initial snapshot: wavecage 13-dual-bench-order（修复前）",
                "端口": PORT,
            },
            "缺陷机理": [
                "后端只有全局 _last_solve/_last_asan 两个槽位，演练内部异工况求解会覆写它们；",
                "_gates 对缺失安检回退全局 _last_asan，导致本轮 solve 与异轮/异工况 asan 拼接；",
                "无轮次号、无按工况轮次台账、无持久演练记录，前端五处展示没有同轮凭据；",
                "倒序（先读摘要/先跑演练）再衔接推进时，闸列灯态与摘要滞留或错配旧值，班次却上涨。",
            ],
            "复现序列": [
                "1) solve fine_mesh + asan fine_mesh 建立旧绿值",
                "2) GET /api/export、/api/last 从摘要切入",
                "3) POST /api/drill drill_compare（sine_safe，不安检）",
                "4) POST /api/solve fine_mesh 衔接推进",
                "5) GET /api/last、/api/export 查看闸列与摘要",
                "6) POST /api/drill drill_hot_cfl 旁侧污染",
            ],
            "现场": scene,
            "HTTP交换": client.exchanges,
            "核对账本": cb.report(),
            "红态结论": "复现成功：原始快照在倒序路径下存在闸列跨轮/跨工况滞留与摘要-演练错配。"
                       if not cb.all_ok else "未复现到预期缺陷（需检查脚本/环境）",
        }
        out_json = EVIDENCE / "red" / f"red-sample-{tstamp}.json"
        write_json(out_json, red_sample)
        latest = EVIDENCE / "red" / "red-sample-latest.json"
        write_json(latest, red_sample)
        md = _red_markdown(red_sample, out_json.name)
        out_md = EVIDENCE / "red" / f"red-sample-{tstamp}.md"
        write_text(out_md, md)
        write_text(EVIDENCE / "red" / "red-sample-latest.md", md)
        mirror_to_data_evidence("red")
        defect_hits = [i for i in cb.items if i["核对项"].startswith("红态缺陷")]
        print(f"[RED] 红态样本已导出：{out_json}")
        print(f"[RED] 核对 {cb.report()['通过数']}/{cb.report()['总数']}；"
              f"四类缺陷命中 {sum(1 for i in defect_hits if i['通过'])}/{len(defect_hits)}")
        for i in cb.items:
            if not i["通过"]:
                print("  MISS:", i["核对项"], "|", json.dumps(i["详情"], ensure_ascii=False)[:400])
        return 0 if cb.all_ok else 3
    finally:
        srv.stop()


def _red_markdown(sample: dict, fname: str) -> str:
    lines = [
        f"# 红态样本 {sample['样本编号']}",
        "",
        f"- 导出时刻：**{sample['导出时刻']}**",
        f"- 基线：{sample['被测基线']['git提交']}（修复前初始快照）",
        f"- 文件：`evidence/red/{fname}`",
        "",
        "## 结论",
        sample["红态结论"],
        "",
        "## 命中的缺陷核对",
    ]
    for i in sample["核对账本"]["核对项"]:
        mark = "🔴 命中缺陷" if i["通过"] else "⚪ 未命中"
        lines.append(f"- {mark}｜{i['核对项']}")
    lines += ["", "## 关键现场数据", ""]
    sc = sample["现场"]
    if "锚点_细网格旧轮" in sc:
        a = sc["锚点_细网格旧轮"]
        lines.append(f"- 锚点细网格旧安检内存闸：`{a['门闩_内存安检']}`")
    if "倒序入口_演练对照合取" in sc:
        d = sc["倒序入口_演练对照合取"]
        lines.append(f"- 演练「对照合取」本轮求解={d['演练内求解工况']}，"
                     f"响应内存闸=`{d['门闩_内存安检']}`（实际={d['门闩_内存安检'].get('实际')}）")
    if "衔接推进_细网格新一轮" in sc:
        n = sc["衔接推进_细网格新一轮"]
        lines.append(f"- 衔接推进后内存闸=`{n['门闩_内存安检(本轮solve响应)']}`")
        lines.append(f"- 闸列滞留旧值判定：`{n['闸列内存灯是否滞留旧安检值']}`；"
                     f"班次上涨：`{n['班次是否上涨']}`")
    lines += ["", "完整 HTTP 请求/响应交换见同名 JSON 的 `HTTP交换` 字段。", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
