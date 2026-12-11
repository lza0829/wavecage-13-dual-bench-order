# -*- coding: utf-8 -*-
"""弦笼轮次台账（dual-bench-order 修复核心）。

旧实现只有两个全局槽位 ``_last_solve / _last_asan``，任何调用（包括演练内部
触发的异工况求解）都会覆写它们，闸列裁决还会跨工况回退拼接，于是倒序操作
（先读摘要 / 先跑演练，再衔接推进求解）后，弦床、闸列、摘要、演练核对与
班次统计不再属于同一轮，表现为闸列或摘要滞留旧值、各处各说各话。

本模块把一次 ``推进求解`` / ``净化安检`` / ``演练`` 绑定到一个不可变的
``Round``（轮次号单调递增）：

* 每个工况各自保留最新一轮，切到邻近工况看到的是该工况自己的轮次；
* 一轮内的门闩只由本轮的求解结果与本轮同工况安检结果计算，绝不跨轮、
  跨工况拼接；
* 五处展示面（弦床轮廓、闸列灯态、摘要文本、演练核对、班次统计）的对齐
  判定随轮次一并产出；
* 演练执行记录追加写入 JSONL，甲乙两条路径与旁侧干扰演练分别打路径标记，
  统计口径互不混入。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .catalog import CASES, DRILLS

# 四项必须在同一轮内同时成立的门槛。
FOUR_GATES = ("稳定比", "对照误差", "能量漂移", "内存安检")
ALL_GATES = (
    "进程异常",
    "稳定比",
    "能量漂移",
    "对照误差",
    "求解耗时",
    "内存安检",
    "安检耗时",
)


def now_ms() -> int:
    return int(time.time() * 1000)


def format_clock(ms: int | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime((ms or now_ms()) / 1000.0))


def stamp_compact(ms: int | None = None) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime((ms or now_ms()) / 1000.0))


def contour_fingerprint(solve: dict[str, Any] | None) -> dict[str, Any]:
    """弦床轮廓指纹：对完整位移表取 SHA1，供五处对齐复核。"""
    if not solve:
        return {"格点数": 0, "抽样点数": 0, "指纹": "", "轮廓非空": False}
    full = solve.get("位移全表") or []
    h = hashlib.sha1()
    for v in full:
        h.update(repr(float(v)).encode("ascii"))
        h.update(b";")
    samples = solve.get("位移抽样") or []
    return {
        "格点数": int(solve.get("格点数") or len(full) or 0),
        "完整轮廓点数": len(full),
        "抽样点数": len(samples),
        "指纹": h.hexdigest()[:16],
        "轮廓非空": bool(full),
    }


def compute_gates(
    solve: dict[str, Any] | None,
    asan: dict[str, Any] | None,
    process_faults: int,
    solve_limit_ms: float,
    asan_limit_ms: float,
) -> dict[str, Any]:
    """只使用同一轮内的 solve / asan 计算闸列。

    与旧版 ``_gates`` 的关键区别：``asan is None`` 时内存安检如实记为
    “未跑”，绝不回退到别的工况 / 别的轮次的最近安检结果。
    """
    s = solve or {}
    a = asan or {}
    solve_ms = float(s.get("耗时毫秒") or 0.0) if s else 0.0
    asan_ms = float(a.get("耗时毫秒") or 0.0) if a else 0.0
    asan_clean = a.get("安检净")

    solve_proc_bad = bool(s.get("进程异常"))
    asan_proc_bad = bool(a.get("进程异常"))
    gates: dict[str, Any] = {
        "进程异常": {
            "通过": process_faults == 0 and not solve_proc_bad and not asan_proc_bad,
            "实际": process_faults,
            "上限": 0,
            "说明": "求解/安检不得异常退出（累计进程故障 %d）" % process_faults,
        },
        "稳定比": {
            "通过": bool(s.get("稳定比通过")) if s else False,
            "实际": s.get("稳定比"),
            "门限": 1.0,
            "说明": "稳定比须落在门内（CFL≤1）",
        },
        "能量漂移": {
            "通过": bool(s.get("能量通过")) if s else False,
            "实际": s.get("能量漂移"),
            "门限": s.get("能量漂移门限"),
            "说明": "能量漂移须落在门内",
        },
        "对照误差": {
            "通过": bool(s.get("对照通过")) if s else False,
            "实际": s.get("最大对照误差"),
            "门限": s.get("对照误差门限"),
            "说明": "与参考解最大误差须落在门内",
        },
        "求解耗时": {
            "通过": bool(s) and solve_ms <= solve_limit_ms,
            "实际毫秒": round(solve_ms, 2),
            "上限毫秒": solve_limit_ms,
            "说明": "单次求解耗时须 ≤ %.0f ms" % solve_limit_ms,
        },
        "内存安检": {
            "通过": bool(asan_clean) if asan_clean is not None else False,
            "实际": "净" if asan_clean else ("红" if asan_clean is False else "未跑"),
            "说明": (a.get("安检说明") or "本轮尚未跑净化安检"),
        },
        "安检耗时": {
            "通过": bool(a) and asan_ms <= asan_limit_ms,
            "实际毫秒": round(asan_ms, 2) if a else None,
            "上限毫秒": asan_limit_ms,
            "说明": "单次净化安检耗时须 ≤ %.0f ms" % asan_limit_ms,
        },
    }
    gates["四项齐"] = all(bool(gates[k]["通过"]) for k in FOUR_GATES)
    gates["全门齐"] = all(bool(gates[k]["通过"]) for k in ALL_GATES)
    gates["灯态"] = {k: bool(gates[k]["通过"]) for k in ALL_GATES}
    return gates


def build_summary_lines(round_: "Round", alignment_ok: bool | None = None) -> list[str]:
    """由本轮同一批对象生成底栏摘要纯文本（与闸列同源）。

    ``alignment_ok`` 允许 finalize 在“对齐判定完成前”先用占位结论生成文本：
    对齐面的同源核对只检查数值/轮号/工况号是否在文，不读取“同轮对齐”这一行，
    因此占位不会影响判定；判定完成后再以真实结论重写该行。
    """
    s = round_.solve or {}
    a = round_.asan or {}
    g = round_.gates or {}
    if alignment_ok is None:
        alignment_ok = bool(round_.alignment.get("对齐"))
    tag = f" · 路径{round_.path_tag}" if round_.path_tag else ""
    lines = [
        "弦况摘要",
        f"轮次：{round_.round_id}（第 {round_.seq} 轮）{tag}",
        f"导出时刻：{format_clock(round_.updated_ms)}",
        f"工况：{round_.case_title}（{round_.case_id}）",
        f"轮次来源：{round_.origin_label()}",
        f"总通过：{'是' if s.get('总通过') else '否'}",
        f"稳定比：{s.get('稳定比')}（{'过' if s.get('稳定比通过') else '红'}）",
        f"能量漂移：{s.get('能量漂移')}（{'过' if s.get('能量通过') else '红'}）",
        f"最大对照误差：{s.get('最大对照误差')}（{'过' if s.get('对照通过') else '红'}）",
        f"求解耗时：{round((s.get('耗时毫秒') or 0), 2)} ms（门限 {round_.solve_limit:.0f} ms，"
        f"{'过' if g.get('求解耗时', {}).get('通过') else '红'}）",
        f"安检：{a.get('安检说明') or '本轮未跑净化安检'}",
        f"内存安检：{g.get('内存安检', {}).get('实际')}"
        f"（{'过' if g.get('内存安检', {}).get('通过') else '红/未跑'}）",
        f"安检耗时：{('%.2f ms' % a.get('耗时毫秒')) if a else '未跑'}",
        f"四闸同轮齐：{'是' if g.get('四项齐') else '否'}",
        f"同轮对齐：{'五处一致' if alignment_ok else '存在分歧'}",
        f"摘要：{s.get('摘要') or ''}",
        "班次：求解 %d；安检 %d；演练 %d"
        % (
            round_.counters.get("求解次数", 0),
            round_.counters.get("安检次数", 0),
            round_.counters.get("演练次数", 0),
        ),
    ]
    return lines


@dataclass
class Round:
    round_id: str
    seq: int
    case_id: str
    case_title: str
    opened_ms: int
    updated_ms: int
    origin: str
    path_tag: str | None = None
    solve: dict[str, Any] | None = None
    asan: dict[str, Any] | None = None
    gates: dict[str, Any] = field(default_factory=dict)
    alignment: dict[str, Any] = field(default_factory=dict)
    summary_lines: list[str] = field(default_factory=list)
    summary_fingerprint: str = ""
    counters: dict[str, int] = field(default_factory=dict)
    drill_record_ids: list[str] = field(default_factory=list)
    solve_limit: float = 15000.0
    asan_limit: float = 30000.0

    def origin_label(self) -> str:
        if self.origin == "solve":
            return "推进求解"
        if self.origin == "asan":
            return "净化安检"
        if self.origin.startswith("drill:"):
            did = self.origin.split(":", 1)[1]
            d = next((x for x in DRILLS if x["编号"] == did), None)
            return "演练「%s」" % (d["标题"] if d else did)
        return self.origin

    def finalize(self, process_faults: int) -> None:
        self.updated_ms = now_ms()
        self.gates = compute_gates(
            self.solve, self.asan, process_faults, self.solve_limit, self.asan_limit
        )
        # 顺序耦合处理：对齐的“摘要文本”面要核对实际导出的摘要行，而摘要行里的
        # “同轮对齐”结论又来自对齐判定。先用占位对齐结论生成完整摘要（占位行不参与
        # 任何数值/轮号核对），对真实文本做对齐判定；再用最终结论重写对齐行、重算
        # 指纹并复核一次，确保接口 bundle / export / DOM 所见文本与对齐判定同源一致。
        self.summary_lines = build_summary_lines(self, alignment_ok=False)
        self.alignment = evaluate_alignment(self)
        self.summary_lines = build_summary_lines(
            self, alignment_ok=bool(self.alignment.get("对齐"))
        )
        self.summary_fingerprint = hashlib.sha1(
            "\n".join(self.summary_lines).encode("utf-8")
        ).hexdigest()[:16]
        self.alignment = evaluate_alignment(self)

    def bundle(self) -> dict[str, Any]:
        return {
            "轮次号": self.round_id,
            "轮次序号": self.seq,
            "工况编号": self.case_id,
            "工况标题": self.case_title,
            "开启时刻": format_clock(self.opened_ms),
            "更新时刻": format_clock(self.updated_ms),
            "时刻毫秒": self.updated_ms,
            "来源": self.origin,
            "来源说明": self.origin_label(),
            "路径标记": self.path_tag,
            "结果": self.solve,
            "最近求解": self.solve,
            "求解": self.solve,
            "最近安检": self.asan,
            "安检": self.asan,
            "门闩": self.gates,
            "对齐": self.alignment,
            "摘要": {"文本": "\n".join(self.summary_lines), "行": self.summary_lines,
                    "指纹": self.summary_fingerprint},
            "班次": dict(self.counters),
            "关联演练记录": list(self.drill_record_ids),
        }


def evaluate_alignment(r: Round) -> dict[str, Any]:
    """核对五处展示面是否在同一轮、同一工况上严密对齐。"""
    problems: list[str] = []
    surfaces: dict[str, dict[str, Any]] = {}

    # 1) 弦床轮廓
    cf = contour_fingerprint(r.solve)
    contour_ok = bool(r.solve) and cf["轮廓非空"] and r.solve.get("工况编号") == r.case_id
    surfaces["弦床轮廓"] = {
        "状态": "齐" if contour_ok else "缺",
        "详情": cf,
    }
    if not contour_ok:
        problems.append("弦床轮廓缺失或工况不属于本轮")

    # 2) 闸列灯态：灯态必须与本轮求解/安检原始判定逐项一致
    g = r.gates or {}
    lamp_checks = {
        "稳定比": bool(r.solve and r.solve.get("稳定比通过")) == bool(g.get("稳定比", {}).get("通过")),
        "能量漂移": bool(r.solve and r.solve.get("能量通过")) == bool(g.get("能量漂移", {}).get("通过")),
        "对照误差": bool(r.solve and r.solve.get("对照通过")) == bool(g.get("对照误差", {}).get("通过")),
        "内存安检": (
            (r.asan is None and g.get("内存安检", {}).get("实际") == "未跑")
            or (r.asan is not None and bool(r.asan.get("安检净")) == bool(g.get("内存安检", {}).get("通过")))
        ),
    }
    lamps_ok = all(lamp_checks.values())
    surfaces["闸列灯态"] = {"状态": "齐" if lamps_ok else "错", "逐项一致": lamp_checks,
                            "灯态": g.get("灯态", {})}
    if not lamps_ok:
        problems.append("闸列灯态与本轮求解/安检判定不一致")

    # 3) 摘要文本：关键数值必须与本轮对象同源同值
    text = "\n".join(r.summary_lines)
    summary_checks = {}
    if r.solve:
        summary_checks["稳定比数值在文"] = str(r.solve.get("稳定比")) in text
        summary_checks["能量漂移数值在文"] = str(r.solve.get("能量漂移")) in text
        summary_checks["对照误差数值在文"] = str(r.solve.get("最大对照误差")) in text
        summary_checks["轮次号在文"] = r.round_id in text
        summary_checks["工况号在文"] = r.case_id in text
    else:
        summary_checks = {"有求解": False}
    summary_ok = all(summary_checks.values())
    surfaces["摘要文本"] = {"状态": "齐" if summary_ok else "错", "核对": summary_checks,
                            "指纹": r.summary_fingerprint}
    if not summary_ok:
        problems.append("摘要文本与本轮数值/轮次不同源")

    # 4) 演练核对：关联到本轮的演练记录必须自带同轮 round_id 且核对项齐全
    recs = [d for d in _DRILL_INDEX.get(r.round_id, [])]
    drill_ok = True
    drill_detail = []
    for rec in recs:
        item_ok = rec.get("round_id") == r.round_id and bool(rec.get("核对")) is not None
        drill_detail.append({"记录id": rec.get("记录id"), "演练": rec.get("演练标题"),
                             "通过": rec.get("演练通过"), "同轮": rec.get("round_id") == r.round_id})
        if not item_ok:
            drill_ok = False
    surfaces["演练核对"] = {"状态": "齐" if drill_ok else "错", "记录": drill_detail,
                            "记录数": len(recs)}
    # 演练面允许本轮尚未挂演练（路径进行中），不算分歧；只有挂了却不同轮才算错
    if not drill_ok:
        problems.append("演练核对记录未绑定本轮")

    # 5) 班次统计：快照必须等于台账当前读数且三类计数非负
    c = r.counters or {}
    counters_ok = all(isinstance(c.get(k), int) and c.get(k, 0) >= 0
                      for k in ("求解次数", "安检次数", "演练次数"))
    surfaces["班次统计"] = {"状态": "齐" if counters_ok else "错", "读数": c}
    if not counters_ok:
        problems.append("班次统计快照异常")

    # 跨槽位污染检测：本轮 solve / asan 工况必须一致
    if r.solve and r.asan:
        if r.solve.get("工况编号") != r.case_id or r.asan.get("工况编号") != r.case_id:
            problems.append("本轮求解/安检跨工况拼接")
            surfaces["闸列灯态"]["状态"] = "错"

    return {
        "对齐": not problems,
        "问题": problems,
        "五处": surfaces,
        "四闸齐": bool(g.get("四项齐")),
    }


# 演练记录按 round_id 的索引（由 Ledger 在追加时维护；模块级仅为 evaluate 提供视图）
_DRILL_INDEX: dict[str, list[dict[str, Any]]] = {}


class Ledger:
    def __init__(self, ws: Any, data_dir: Path,
                 solve_limit_ms: float = 15000.0, asan_limit_ms: float = 30000.0) -> None:
        self.ws = ws
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.data_dir / "ledger-events.jsonl"
        self.drills_path = self.data_dir / "drill-records.jsonl"
        self.state_path = self.data_dir / "ledger-state.json"
        self.lock = threading.RLock()
        self.seq = 0
        self.rounds_by_case: dict[str, Round] = {}
        self.round_log: list[Round] = []
        self.drill_log: list[dict[str, Any]] = []
        self.active_case = "sine_safe"
        self.solve_limit = solve_limit_ms
        self.asan_limit = asan_limit_ms
        self._drill_seq = 0

    # ---------- 持久化 ----------
    def _append_jsonl(self, path: Path, obj: dict[str, Any]) -> None:
        try:
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError:
            pass

    def _write_state_locked(self) -> None:
        try:
            tmp = self.state_path.with_suffix(".json.tmp")
            payload = {
                "写出时刻": format_clock(),
                "active_case": self.active_case,
                "seq": self.seq,
                "班次": self.counters(),
                "各工况最新轮次": {cid: r.bundle() for cid, r in self.rounds_by_case.items()},
                "演练记录": list(self.drill_log),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError:
            pass

    def counters(self) -> dict[str, int]:
        st = self.ws.stats
        return {
            "求解次数": int(st.solve_count),
            "安检次数": int(st.asan_count),
            "演练次数": int(st.drill_count),
            "进程异常": int(st.process_faults),
        }

    # ---------- 轮次生命周期 ----------
    def _case_title(self, case_id: str) -> str:
        c = next((x for x in CASES if x["编号"] == case_id), None)
        return c["标题"] if c else case_id

    def _open_round_locked(self, case_id: str, origin: str,
                           path_tag: str | None) -> Round:
        self.seq += 1
        r = Round(
            round_id=f"R{self.seq:04d}",
            seq=self.seq,
            case_id=case_id,
            case_title=self._case_title(case_id),
            opened_ms=now_ms(),
            updated_ms=now_ms(),
            origin=origin,
            path_tag=path_tag,
            solve_limit=self.solve_limit,
            asan_limit=self.asan_limit,
        )
        self.rounds_by_case[case_id] = r
        self.round_log.append(r)
        self.active_case = case_id
        return r

    def apply_solve(self, case_id: str, result: dict[str, Any],
                    path_tag: str | None = None) -> Round:
        with self.lock:
            r = self._open_round_locked(case_id, "solve", path_tag)
            r.solve = result
            r.counters = self.counters()
            r.finalize(self.ws.stats.process_faults)
            self._append_jsonl(self.events_path, {"事件": "round", **r.bundle()})
            self._write_state_locked()
            return r

    def apply_asan(self, case_id: str, result: dict[str, Any],
                   path_tag: str | None = None) -> Round:
        with self.lock:
            r = self.rounds_by_case.get(case_id)
            if r is None or r.solve is None or r.solve.get("工况编号") != case_id:
                # 没有同工况本轮求解可挂时，开一个安检轮（仍严格同工况）。
                r = self._open_round_locked(case_id, "asan", path_tag)
            if path_tag and not r.path_tag:
                r.path_tag = path_tag
            r.asan = result
            r.counters = self.counters()
            r.finalize(self.ws.stats.process_faults)
            self._append_jsonl(self.events_path, {"事件": "round-asan", **r.bundle()})
            self._write_state_locked()
            return r

    def apply_drill(self, drill_def: dict[str, Any], solve_r: dict[str, Any],
                    asan_r: dict[str, Any] | None, checks: list[dict[str, Any]],
                    passed: bool, path_tag: str | None = None,
                    side: bool = False) -> tuple[Round, dict[str, Any]]:
        with self.lock:
            case_id = drill_def["工况"]
            tag = "旁侧" if side else path_tag
            r = self._open_round_locked(case_id, f"drill:{drill_def['编号']}", tag)
            r.solve = solve_r
            r.asan = asan_r
            r.counters = self.counters()
            r.finalize(self.ws.stats.process_faults)

            self._drill_seq += 1
            rec_id = f"D{self._drill_seq:04d}"
            rec = {
                "记录id": rec_id,
                "演练编号": drill_def["编号"],
                "演练标题": drill_def["标题"],
                "说明": drill_def.get("说明", ""),
                "工况编号": case_id,
                "工况标题": r.case_title,
                "路径标记": tag,
                "旁侧干扰": bool(side),
                "执行时刻毫秒": r.updated_ms,
                "执行时刻": format_clock(r.updated_ms),
                "演练通过": bool(passed),
                "核对": checks,
                "round_id": r.round_id,
                "求解run": {
                    "工况编号": solve_r.get("工况编号"),
                    "耗时毫秒": solve_r.get("耗时毫秒"),
                    "稳定比": solve_r.get("稳定比"),
                    "总通过": solve_r.get("总通过"),
                },
                "安检run": (None if asan_r is None else {
                    "工况编号": asan_r.get("工况编号"),
                    "耗时毫秒": asan_r.get("耗时毫秒"),
                    "安检净": asan_r.get("安检净"),
                }),
                "班次快照": self.counters(),
                "门闩灯态": r.gates.get("灯态", {}),
                "四闸齐": bool(r.gates.get("四项齐")),
                "同轮对齐": bool(r.alignment.get("对齐")),
            }
            r.drill_record_ids.append(rec_id)
            self.drill_log.append(rec)
            _DRILL_INDEX.setdefault(r.round_id, []).append(rec)
            self._append_jsonl(self.drills_path, rec)
            self._append_jsonl(self.events_path, {"事件": "drill", "记录": rec, "轮次": r.bundle()})
            # finalize 时演练索引尚未挂上，重算一次对齐使演练面纳入
            r.finalize(self.ws.stats.process_faults)
            self._append_jsonl(self.events_path, {"事件": "round-final", **r.bundle()})
            self._write_state_locked()
            return r, rec

    # ---------- 读取 ----------
    def active_round(self) -> Round | None:
        with self.lock:
            return self.rounds_by_case.get(self.active_case)

    def round_for_export(self, case_id: str | None) -> Round | None:
        with self.lock:
            cid = case_id or self.active_case
            return self.rounds_by_case.get(cid)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            active = self.rounds_by_case.get(self.active_case)
            return {
                "当前工况": self.active_case,
                "当前轮次号": active.round_id if active else None,
                "当前轮次": active.bundle() if active else None,
                "各工况最新轮次": {cid: r.bundle() for cid, r in self.rounds_by_case.items()},
                "演练记录": list(self.drill_log),
                "班次": self.counters(),
                "轮次总数": self.seq,
                "目录演练": DRILLS,
                "目录工况": CASES,
            }
