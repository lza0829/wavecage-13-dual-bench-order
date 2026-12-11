# -*- coding: utf-8 -*-
"""绿跑安静窗口重试驱动器（不改动 run_green.py 的任何判定与门限）。

背景：本机为共享宿主上的 WSL2 容器（8 核 / 3.4GB），宿主或同机负载突发时，
ASan 二进制墙钟会从空闲实测的约 0.1s 被放大到 36–52s，越过
``安检耗时 ≤ 30000ms`` 门限并触发 35s 子进程超时。2026-12-11 的
108/131 → 125/131 → 126/131 三次绿跑，剩余失败全部是这一负载超时族，
产品侧修复（台账两轮 finalize、超时字典工况编号、探针时序断言）均已生效。

本驱动做三件事：
1. 每次尝试前用 ASan 二进制对三工况做空闲基准，最坏墙钟 ≤ BENCH_MAX_MS 才开跑
   （阈值 3000ms，距 30000ms 门限有 10 倍余量；空闲实测 50–90ms）；
2. 在安静窗口原样运行 ``scripts/evidence/run_green.py``（131 项核对、
   15000/30000ms 门限均不变）；
3. 失败时读取当次 green-sample 的核对账本，若**所有**失败项都属于负载超时族
   （详情含 ≥30000ms 安检耗时或超时/时限标记），等待后重试；
   若出现非超时族失败（对齐/记录/班次/断言逻辑）或进程崩溃，立即停止并留痕，
   不用重试掩盖真实缺陷。

结果写入 /tmp/green-retry-driver.result.json 与
/workspace/evidence/green/retry-driver-<ts>.json。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

WORKSPACE = Path("/workspace")
GREEN_SCRIPT = WORKSPACE / "scripts" / "evidence" / "run_green.py"
EVIDENCE_GREEN = WORKSPACE / "evidence" / "green"
TMP_LOG = Path("/tmp/green-retry-driver.log")
RESULT = Path("/tmp/green-retry-driver.result.json")
TN = Path.home() / "toolchain-native" / "usr"
TOOLCHAIN_LIB = ":".join([
    str(TN / "lib/x86_64-linux-gnu"),
    str(TN / "lib/gcc/x86_64-linux-gnu/12"),
    str(TN / "lib"),
])
CASES = ["sine_safe", "pluck_safe", "fine_mesh"]
MAX_ATTEMPTS = int(os.environ.get("GREEN_RETRY_MAX", "6"))
BENCH_MAX_MS = float(os.environ.get("GREEN_BENCH_MAX_MS", "3000"))
BENCH_TIMEOUT_S = float(os.environ.get("GREEN_BENCH_TIMEOUT_S", "20"))
QUIET_WAIT_CAP_S = float(os.environ.get("GREEN_QUIET_WAIT_CAP", "1200"))
QUIET_CONFIRM = int(os.environ.get("GREEN_QUIET_CONFIRM", "2"))
QUIET_CONFIRM_GAP_S = float(os.environ.get("GREEN_QUIET_CONFIRM_GAP", "20"))
ATTEMPT_GAP_S = float(os.environ.get("GREEN_ATTEMPT_GAP", "45"))
TIMEOUT_MARK_RE = re.compile(r"超时|超过子进程时限|墙钟")


def log(msg: str) -> None:
    print(f"[RETRY {time.strftime('%F %T')}] {msg}", flush=True)


def asan_benchmark() -> tuple[bool, dict[str, Any]]:
    """跑一遍三工况 ASan 二进制测墙钟；任一超时/非零/ASan 报告即判不安静。"""
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = TOOLCHAIN_LIB + ":" + env.get("LD_LIBRARY_PATH", "")
    env["ASAN_OPTIONS"] = "halt_on_error=1:abort_on_error=1:detect_leaks=0"
    timings: dict[str, Any] = {}
    worst = 0.0
    for case in CASES:
        t0 = time.perf_counter()
        try:
            p = subprocess.run(
                [str(WORKSPACE / "cpp" / "build-asan" / "wavecage_run"),
                 "--case", case, "--format", "kv", "--time-limit-ms", "30000"],
                capture_output=True, text=True, env=env, timeout=BENCH_TIMEOUT_S,
            )
            ms = round((time.perf_counter() - t0) * 1000, 1)
            text = (p.stdout or "") + (p.stderr or "")
            asan_hit = "AddressSanitizer" in text
            timings[case] = {"wall_ms": ms, "rc": p.returncode, "asan": asan_hit}
            worst = max(worst, ms)
            if p.returncode != 0 or asan_hit:
                return False, {"timings": timings, "worst_ms": worst,
                               "threshold_ms": BENCH_MAX_MS, "reason": "asan 非零退出或报告"}
        except subprocess.TimeoutExpired:
            timings[case] = {"wall_ms": BENCH_TIMEOUT_S * 1000.0, "rc": "bench-timeout"}
            worst = BENCH_TIMEOUT_S * 1000.0
            return False, {"timings": timings, "worst_ms": worst,
                           "threshold_ms": BENCH_MAX_MS, "reason": "基准自身超时"}
    ok = worst <= BENCH_MAX_MS
    return ok, {"timings": timings, "worst_ms": round(worst, 1), "threshold_ms": BENCH_MAX_MS}


def loadavg() -> str:
    try:
        return Path("/proc/loadavg").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def wait_for_quiet() -> dict[str, Any]:
    """连续 QUIET_CONFIRM 轮基准全部达标才放行，避免单轮侥幸后在运行中段撞上竞争波。"""
    deadline = time.time() + QUIET_WAIT_CAP_S
    info: dict[str, Any] = {}
    confirm_hits = 0
    while True:
        ok, info = asan_benchmark()
        info["loadavg"] = loadavg()
        confirm_hits = confirm_hits + 1 if ok else 0
        log(f"安静基准 ok={ok} confirm={confirm_hits}/{QUIET_CONFIRM} "
            f"{json.dumps(info, ensure_ascii=False)}")
        if ok and confirm_hits >= QUIET_CONFIRM:
            return info
        if time.time() >= deadline:
            log("等待安静窗口达上限，仍启动本次尝试（由验收账本如实记录）")
            return info
        time.sleep(QUIET_CONFIRM_GAP_S if ok else 30)


def newest_sample() -> Path | None:
    files = [p for p in EVIDENCE_GREEN.glob("green-sample-2*.json")
             if p.is_file() and "latest" not in p.name]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def blob_timeout_evidence(blob: str) -> bool:
    """一段失败详情/日志里是否存在负载超时族证据（超时词或 ≥30000ms 计时键值）。"""
    if TIMEOUT_MARK_RE.search(blob):
        return True
    # 只认计时键旁边的大数（避免把演练记录里的“执行时刻毫秒”时间戳误判为耗时）。
    for key_pat in (r"安检ms", r"求解ms", r"耗时毫秒", r"实际毫秒"):
        for m in re.finditer(key_pat + r"[\"']?\s*[:：]\s*\"?(\d+(?:\.\d+)?)", blob):
            if float(m.group(1)) >= 30000:
                return True
    return False


# 四门槛中直接依赖 ASan 墙钟结果的两个门。闸门核对项的详情通常只有六个布尔门闩、
# 不带毫秒数，需要与同批带毫秒数的“耗时合规”核对项配对才能认出超时族连锁。
ASAN_TIMING_GATES = {"内存安检", "安检耗时"}

# 演练类下游核对项：其详情可能只含 {记录id, round_id, 核对:[...]}（如
# “路径乙 演练「安检净跑」(drill_asan_clean) 执行通过”），本身不带毫秒数；
# 只要同批/全样本存在 ≥30s 超时硬证据，且失败项名称属于 ASan 净跑演练的
# 执行/净绿判定，即认作同一超时族连锁。成功判定永远要求 131/131，
# 本分类只决定“是否原样重试”，不可能把失败误报为成功。
DRILL_CHAIN_NAME_RE = re.compile(
    r"drill_asan_clean\) 执行通过|安检净跑确为净化编译净绿|"
    r"旁侧安检净跑自身确实净绿|收口后摘要变四闸齐"
)


def classify_failure_items(
    failed_items: list[dict[str, Any]], fail_lines: list[str], sample_text: str = ""
) -> tuple[bool, list[bool], bool]:
    """判定失败集合是否整体可归因于 CPU 挤占下的 ASan 墙钟超时。

    返回 (是否全部属于超时族, 逐项标记, 批内是否存在超时硬证据)。
    保守原则：
    - 失败项自身详情含超时词/≥30000ms 计时 → 超时族；
    - 六布尔闸门项且为假门闩全部是 ASan 墙钟依赖门、且全局有硬证据 → 连锁；
    - ASan 净跑演练的执行/净绿下游项，名称命中链词汇且全局有硬证据 → 连锁；
    - 全样本 JSON 文本（含各轮/各演练记录的耗时毫秒）参与硬证据扫描，
      以覆盖详情被精简的核对项；
    - 任何稳定比/对照/能量等非计时门为假且无超时证据，都判 real-failure
      停止重试，不用重试掩盖真实缺陷。
    """
    item_blobs = [json.dumps(it, ensure_ascii=False) for it in failed_items]
    global_evidence = any(blob_timeout_evidence(b) for b in item_blobs) or \
        any(blob_timeout_evidence(ln) for ln in fail_lines) or \
        bool(sample_text and blob_timeout_evidence(sample_text))
    marks: list[bool] = []
    for it in failed_items:
        det = it.get("详情", it)
        name = str(it.get("核对项", ""))
        if blob_timeout_evidence(json.dumps(det, ensure_ascii=False)):
            marks.append(True)
            continue
        companion = False
        if global_evidence and isinstance(det, dict) and det and \
                all(isinstance(v, bool) for v in det.values()):
            false_keys = {k for k, v in det.items() if v is False}
            # 闸门项本身不含毫秒；只有当它为假的门闩全部是 ASan 墙钟依赖门时才连锁。
            companion = bool(false_keys) and false_keys <= ASAN_TIMING_GATES
        if not companion and global_evidence and DRILL_CHAIN_NAME_RE.search(name):
            companion = True
        marks.append(companion)
    if failed_items:
        all_family = all(marks)
    else:
        all_family = bool(fail_lines) and all(blob_timeout_evidence(ln) for ln in fail_lines)
    return all_family, marks, global_evidence


def analyze_attempt(log_text: str, rc: int) -> dict[str, Any]:
    tally = re.search(r"核对\s*(\d+)/(\d+)\s*全部通过=(True|False)", log_text)
    fail_lines = [ln for ln in log_text.splitlines() if "FAIL:" in ln]
    sample_path = newest_sample()
    failed_items: list[dict[str, Any]] = []
    sample_text = ""
    if sample_path is not None:
        try:
            sample_text = sample_path.read_text(encoding="utf-8", errors="replace")
            sample = json.loads(sample_text)
            cb = sample.get("核对账本") or {}
            failed_items = [it for it in (cb.get("核对项") or []) if not it.get("通过", True)]
        except (OSError, json.JSONDecodeError) as e:
            log(f"读取当次样本失败：{e}")
    if rc == 0 and tally and tally.group(3) == "True" and not failed_items:
        return {"verdict": "success", "tally": tally.group(0), "sample": str(sample_path)}
    if rc == 1 or (rc not in (0, 2)):
        return {"verdict": "crash", "rc": rc, "tally": tally.group(0) if tally else None,
                "fail_lines": fail_lines[-10:], "sample": str(sample_path)}
    # rc == 2：核对未全过。判定整个失败集合是否都属于负载超时族（含闸门/演练连锁项）。
    contention_only, marks, global_evidence = classify_failure_items(
        failed_items, fail_lines, sample_text)
    if failed_items:
        names = [it.get("核对项") for it in failed_items]
    else:
        # 样本不可用时退化为日志行判定
        names = [ln.strip()[:160] for ln in fail_lines]
    return {
        "verdict": "contention" if contention_only else "real-failure",
        "rc": rc,
        "tally": tally.group(0) if tally else None,
        "fail_count": len(failed_items or fail_lines),
        "timeout_marks": marks,
        "timeout_evidence": global_evidence,
        "failed_names": names,
        "sample": str(sample_path) if sample_path else None,
    }


def main() -> int:
    attempts: list[dict[str, Any]] = []
    for n in range(1, MAX_ATTEMPTS + 1):
        log(f"========== 第 {n}/{MAX_ATTEMPTS} 次绿跑尝试 ==========")
        quiet = wait_for_quiet()
        log_path = Path(f"/tmp/run-green-retry-{n}.log")
        t0 = time.time()
        log(f"启动 {GREEN_SCRIPT}（日志 {log_path}）")
        with log_path.open("wb") as lf:
            proc = subprocess.run([sys.executable, str(GREEN_SCRIPT)],
                                  cwd=str(WORKSPACE), stdout=lf, stderr=subprocess.STDOUT)
        elapsed = round(time.time() - t0, 1)
        text = log_path.read_text(encoding="utf-8", errors="replace")
        analysis = analyze_attempt(text, proc.returncode)
        analysis.update({"attempt": n, "elapsed_s": elapsed, "log": str(log_path),
                         "quiet_bench": quiet})
        attempts.append(analysis)
        log(f"尝试 {n} 结束 rc={proc.returncode} 用时 {elapsed}s 判定={analysis['verdict']} "
            f"明细={json.dumps({k: v for k, v in analysis.items() if k not in ('quiet_bench',)}, ensure_ascii=False)[:800]}")
        if analysis["verdict"] == "success":
            result = {"success": True, "attempt": n, "result_at": time.strftime("%F %T"),
                      "attempts": attempts}
            RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                ts = time.strftime("%Y%m%d-%H%M%S")
                (EVIDENCE_GREEN / f"retry-driver-{ts}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as e:
                log(f"写入 evidence 驱动结果失败（不影响验收）：{e}")
            log(f"GREEN_SUCCESS at attempt {n}")
            return 0
        if analysis["verdict"] == "real-failure":
            result = {"success": False, "stop_reason": "non-contention failures",
                      "result_at": time.strftime("%F %T"), "attempts": attempts}
            RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            log("出现非负载超时族失败，停止重试以暴露真实缺陷")
            return 2
        if analysis["verdict"] == "crash":
            result = {"success": False, "stop_reason": "runner crashed",
                      "result_at": time.strftime("%F %T"), "attempts": attempts}
            RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            log("run_green 进程崩溃，停止重试")
            return 1
        if n < MAX_ATTEMPTS:
            log(f"负载超时族失败，{ATTEMPT_GAP_S:.0f}s 后重试")
            time.sleep(ATTEMPT_GAP_S)
    result = {"success": False, "stop_reason": "max attempts exhausted (contention)",
              "result_at": time.strftime("%F %T"), "attempts": attempts}
    RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    log("GREEN_RETRY_EXHAUSTED")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
