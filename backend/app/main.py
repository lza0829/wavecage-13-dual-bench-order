# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .catalog import CASES, DRILLS
from .ledger import Ledger, format_clock, stamp_compact
from .workspace import WaveWorkspace

ROOT = Path(
    os.environ.get("弦笼目录")
    or os.environ.get("WAVECAGE_ROOT")
    or str(Path(__file__).resolve().parents[2])
)
SOLVE_MS_LIMIT = float(os.environ.get("求解耗时上限毫秒") or 15000)
ASAN_MS_LIMIT = float(os.environ.get("安检耗时上限毫秒") or 30000)

app = FastAPI(title="弦笼")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ws = WaveWorkspace(ROOT)
ledger = Ledger(
    ws,
    ws.data / "ledger",
    solve_limit_ms=SOLVE_MS_LIMIT,
    asan_limit_ms=ASAN_MS_LIMIT,
)

# 取证样本允许的两个根：仓库 evidence/ 与运行目录 data-run/evidence/（compose 挂载）。
EVIDENCE_ROOTS = [ROOT / "evidence", ws.data / "evidence"]


class CaseBody(BaseModel):
    编号: str = Field(min_length=1)
    路径: str | None = None  # 验收路径标记：甲 / 乙（仅入台账，不影响计算）
    旁侧: bool = False      # 旁侧干扰演练（如烫手稳定比），不计入路径口径


class DrillBody(BaseModel):
    编号: str = Field(min_length=1)
    路径: str | None = None
    旁侧: bool = False


def _班次() -> dict[str, int]:
    return ledger.counters()


def _validate_case(case_id: str) -> None:
    if case_id not in {c["编号"] for c in CASES}:
        raise HTTPException(400, "未知工况")


def _validate_drill(drill_id: str) -> dict[str, Any]:
    d = next((x for x in DRILLS if x["编号"] == drill_id), None)
    if not d:
        raise HTTPException(400, "未知演练")
    return d


@app.on_event("startup")
def _startup() -> None:
    ws.ensure_builds()


@app.get("/api/health")
def health():
    return {"状态": "正常", "服务": "弦笼"}


@app.get("/api/status")
def status():
    tools = ws.tool_status()
    snap = ledger.snapshot()
    active = snap["当前轮次"]
    return {
        "求解次数": ws.stats.solve_count,
        "安检次数": ws.stats.asan_count,
        "演练次数": ws.stats.drill_count,
        "进程异常": ws.stats.process_faults,
        "工况数": len(CASES),
        "编译器就绪": tools["编译器"],
        "构建器就绪": tools["构建器"],
        "普通二进制就绪": tools["普通二进制"],
        "净化二进制就绪": tools["净化二进制"],
        "当前工况": snap["当前工况"],
        "当前轮次号": snap["当前轮次号"],
        "当前轮次对齐": bool(active and active["对齐"]["对齐"]) if active else None,
        "当前轮次四闸齐": bool(active and active["门闩"]["四项齐"]) if active else None,
        "轮次总数": snap["轮次总数"],
        "演练记录数": len(snap["演练记录"]),
        "说明": "弦笼实验台运行中。左侧弦册选工况，中间弦床看轮廓，右侧闸列看裁决，底栏跑演练与摘要；五处数据按轮次同轮对齐。",
    }


@app.get("/api/catalog")
def catalog():
    return {"工况": CASES, "演练": DRILLS}


@app.post("/api/solve")
def solve(body: CaseBody):
    _validate_case(body.编号)
    r = ws.solve(body.编号, SOLVE_MS_LIMIT)
    round_ = ledger.apply_solve(body.编号, r, path_tag=body.路径)
    return {
        "结果": r,
        "门闩": round_.gates,
        "班次": _班次(),
        "轮次": round_.bundle(),
    }


@app.post("/api/asan")
def asan(body: CaseBody):
    _validate_case(body.编号)
    r = ws.asan_run(body.编号, ASAN_MS_LIMIT)
    round_ = ledger.apply_asan(body.编号, r, path_tag=body.路径)
    return {
        "结果": r,
        "门闩": round_.gates,
        "班次": _班次(),
        "轮次": round_.bundle(),
    }


@app.post("/api/drill")
def drill(body: DrillBody):
    d = _validate_drill(body.编号)
    case_id = d["工况"]
    # 演练内部的求解 / 安检都是针对演练绑定工况的真实新进程，计入对应班次读数。
    solve_r = ws.solve(case_id, SOLVE_MS_LIMIT)
    asan_r = None
    if d.get("要安检"):
        asan_r = ws.asan_run(case_id, ASAN_MS_LIMIT)
    ws.stats.drill_count += 1

    checks: list[dict[str, Any]] = []
    if "期望总通过" in d:
        checks.append(("总通过", bool(solve_r.get("总通过")) == bool(d["期望总通过"])))
    if d.get("期望稳定比红"):
        checks.append(("稳定比红", not bool(solve_r.get("稳定比通过"))))
    if "期望安检净" in d and asan_r is not None:
        checks.append(("安检净", bool(asan_r.get("安检净")) == bool(d["期望安检净"])))
    passed = all(ok for _, ok in checks) if checks else bool(solve_r.get("总通过"))
    check_dicts = [{"项": k, "通过": v} for k, v in checks]

    round_, rec = ledger.apply_drill(
        d,
        solve_r,
        asan_r,
        check_dicts,
        passed,
        path_tag=body.路径,
        side=body.旁侧,
    )

    return {
        "演练": d,
        "求解": solve_r,
        "安检": asan_r,
        "核对": check_dicts,
        "演练通过": passed,
        "门闩": round_.gates,
        "班次": _班次(),
        "轮次": round_.bundle(),
        "演练记录": rec,
    }


@app.get("/api/last")
def last():
    round_ = ledger.active_round()
    if round_ is None:
        from .ledger import compute_gates

        empty_gates = compute_gates(None, None, ws.stats.process_faults,
                                   SOLVE_MS_LIMIT, ASAN_MS_LIMIT)
        return {
            "最近求解": None,
            "最近安检": None,
            "门闩": empty_gates,
            "轮次": None,
            "班次": _班次(),
        }
    return {
        "最近求解": round_.solve,
        "最近安检": round_.asan,
        "门闩": round_.gates,
        "轮次": round_.bundle(),
        "班次": _班次(),
    }


@app.get("/api/rounds")
def rounds():
    """轮次台账快照：页面五处展示与接口判定的唯一同源数据。"""
    return ledger.snapshot()


@app.get("/api/export")
def export(case: str | None = Query(default=None, description="指定工况编号；缺省为当前工作台轮次")):
    if case is not None:
        _validate_case(case)
    round_ = ledger.round_for_export(case)
    exported_at = format_clock()
    if round_ is None:
        lines = [
            "弦况摘要",
            f"导出时刻：{exported_at}",
            "工况：（尚未推进）",
            "当前工况尚无轮次记录；请先执行推进求解（倒序入口读取旧摘要不会产生新轮次）。",
            "班次：求解 %d；安检 %d；演练 %d"
            % (ws.stats.solve_count, ws.stats.asan_count, ws.stats.drill_count),
        ]
        return {
            "文本": "\n".join(lines),
            "行": lines,
            "导出时刻": exported_at,
            "轮次号": None,
            "工况编号": case,
            "轮次": None,
        }
    text = "\n".join(round_.summary_lines)
    return {
        "文本": text,
        "行": round_.summary_lines,
        "导出时刻": exported_at,
        "导出时刻毫秒": int(__import__("time").time() * 1000),
        "轮次号": round_.round_id,
        "工况编号": round_.case_id,
        "对齐": round_.alignment,
        "轮次": round_.bundle(),
    }


# ---------------- 取证样本（红态 / 绿态 / 档案 / 记录） ----------------

def _safe_evidence_path(rel: str) -> Path | None:
    rel = (rel or "").strip().lstrip("/")
    if ".." in Path(rel).parts:
        return None
    for root in EVIDENCE_ROOTS:
        p = (root / rel).resolve()
        try:
            p.relative_to(root.resolve())
        except ValueError:
            continue
        if p.is_file():
            return p
    return None


@app.get("/api/evidence/list")
def evidence_list():
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in EVIDENCE_ROOTS:
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(root))
            key = rel
            if key in seen:
                continue
            seen.add(key)
            items.append({
                "路径": rel,
                "字节": p.stat().st_size,
                "修改时刻": format_clock(p.stat().st_mtime * 1000),
            })
    manifest = None
    for root in EVIDENCE_ROOTS:
        mp = root / "manifest.json"
        if mp.is_file():
            try:
                manifest = json.loads(mp.read_text(encoding="utf-8"))
                break
            except OSError:
                pass
    return {"样本": items, "清单": manifest, "根目录": [str(r) for r in EVIDENCE_ROOTS]}


@app.get("/api/evidence/file")
def evidence_file(path: str = Query(...)):
    p = _safe_evidence_path(path)
    if p is None:
        raise HTTPException(404, "取证文件不存在")
    if p.suffix.lower() == ".json":
        try:
            return JSONResponse(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return JSONResponse({"文本": p.read_text(encoding="utf-8", errors="replace")})
    return JSONResponse({"路径": path, "文本": p.read_text(encoding="utf-8", errors="replace")})
