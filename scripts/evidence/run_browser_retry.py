# -*- coding: utf-8 -*-
"""浏览器双路径取证的安静窗口重试驱动器（不改动 browser_check.py 的任何判定）。

与 run_green_retry.py 同一纪律：
1. 每次浏览器尝试前，用 ASan 二进制对三工况做连续两轮安静基准（复用
   run_green_retry 的门控与失败分类器），避免在 CPU 挤占窗口里启动
   长达数分钟的 Playwright 双路径序列（挤占会让 ASan 墙钟越过 30000ms，
   使 wait_chip(True) 等不到绿闸而硬超时）；
2. 安静时原样运行 scripts/evidence/browser_check.py（DOM↔API 严格比对、
   全部选择器契约与截图判定均不变）；
3. browser_check 正常结束（rc=2 且写出一致性账本）时，若失败项全部属于
   负载超时族（含闸门连锁项）则重试；出现真实 DOM/接口分歧立即停止；
   进程硬崩溃（Playwright 超时/启动失败等）保留逐次日志并重试上限次，
   若为确定性选择器/环境缺陷会在每次尝试同样位置暴露，供人工修复。

结果写入 /tmp/browser-retry-driver.result.json 与
/workspace/evidence/browser/retry-driver-<ts>.json。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_green_retry as rgr  # noqa: E402  复用安静基准与超时族分类器

WORKSPACE = Path("/workspace")
BROWSER_SCRIPT = WORKSPACE / "scripts" / "evidence" / "browser_check.py"
BROWSER_EVIDENCE = WORKSPACE / "evidence" / "browser"
RESULT = Path("/tmp/browser-retry-driver.result.json")
MAX_ATTEMPTS = int(__import__("os").environ.get("BROWSER_RETRY_MAX", "3"))


def newest_browser_report() -> Path | None:
    files = [p for p in BROWSER_EVIDENCE.glob("browser-consistency-2*.json")
             if p.is_file() and "latest" not in p.name]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def analyze_browser_attempt(log_text: str, rc: int) -> dict[str, Any]:
    tally = None
    for line in log_text.splitlines():
        if "[BROWSER] 核对" in line and "全部通过=" in line:
            tally = line.strip()
    report_path = newest_browser_report()
    failed_items: list[dict[str, Any]] = []
    if report_path is not None:
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            cb = rep.get("核对账本") or {}
            failed_items = [it for it in (cb.get("核对项") or []) if not it.get("通过", True)]
        except (OSError, json.JSONDecodeError) as e:
            rgr.log(f"读取浏览器报告失败：{e}")

    if rc == 0 and tally and "全部通过=True" in tally and not failed_items:
        return {"verdict": "success", "tally": tally, "report": str(report_path)}

    if rc == 2 and failed_items:
        report_text = ""
        try:
            report_text = report_path.read_text(encoding="utf-8", errors="replace") if report_path else ""
        except OSError:
            pass
        marks, global_ev = rgr.classify_failure_items(failed_items, [], report_text)
        names = [it.get("核对项") for it in failed_items]
        verdict = "contention" if all(marks) else "real-failure"
        return {"verdict": verdict, "rc": rc, "tally": tally,
                "fail_count": len(failed_items), "timeout_marks": marks,
                "timeout_evidence": global_ev, "failed_names": names,
                "report": str(report_path)}

    # 硬崩溃（Playwright 等待超时、浏览器启动失败、异常 traceback 等）。
    crash_markers = ["TimeoutError", "Timeout ", "timed out", "超时",
                     "Executable doesn't exist", "BrowserType.launch"]
    hit = [m for m in crash_markers if m in log_text]
    tail = "\n".join(log_text.splitlines()[-25:])
    return {"verdict": "crash", "rc": rc, "tally": tally,
            "crash_markers": hit, "tail": tail, "report": str(report_path)}


def main() -> int:
    attempts: list[dict[str, Any]] = []
    for n in range(1, MAX_ATTEMPTS + 1):
        rgr.log(f"[BROWSER-RETRY] ========== 第 {n}/{MAX_ATTEMPTS} 次浏览器尝试 ==========")
        quiet = rgr.wait_for_quiet()
        log_path = Path(f"/tmp/run-browser-retry-{n}.log")
        t0 = time.time()
        rgr.log(f"[BROWSER-RETRY] 启动 {BROWSER_SCRIPT}（日志 {log_path}）")
        with log_path.open("wb") as lf:
            proc = subprocess.run([sys.executable, str(BROWSER_SCRIPT)],
                                  cwd=str(WORKSPACE), stdout=lf, stderr=subprocess.STDOUT)
        elapsed = round(time.time() - t0, 1)
        text = log_path.read_text(encoding="utf-8", errors="replace")
        analysis = analyze_browser_attempt(text, proc.returncode)
        analysis.update({"attempt": n, "elapsed_s": elapsed, "log": str(log_path),
                        "quiet_bench": quiet})
        attempts.append(analysis)
        detail = {k: v for k, v in analysis.items() if k not in ("quiet_bench", "tail")}
        rgr.log(f"[BROWSER-RETRY] 尝试 {n} 结束 rc={proc.returncode} 用时 {elapsed}s "
                f"判定={analysis['verdict']} 明细={json.dumps(detail, ensure_ascii=False)[:1200]}")

        if analysis["verdict"] == "success":
            result = {"success": True, "attempt": n, "result_at": time.strftime("%F %T"),
                      "attempts": attempts}
            RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                BROWSER_EVIDENCE.mkdir(parents=True, exist_ok=True)
                ts = time.strftime("%Y%m%d-%H%M%S")
                (BROWSER_EVIDENCE / f"retry-driver-{ts}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as e:
                rgr.log(f"[BROWSER-RETRY] 写入 evidence 驱动结果失败（不影响验收）：{e}")
            rgr.log("[BROWSER-RETRY] BROWSER_SUCCESS")
            return 0

        if analysis["verdict"] == "real-failure":
            result = {"success": False, "stop_reason": "non-contention DOM/API divergence",
                      "result_at": time.strftime("%F %T"), "attempts": attempts}
            RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            rgr.log("[BROWSER-RETRY] 出现真实 DOM/接口分歧，停止重试")
            return 2

        # contention（rc=2 全超时族）或 crash：等待后重试。
        if n < MAX_ATTEMPTS:
            rgr.log(f"[BROWSER-RETRY] {analysis['verdict']} 族失败，45s 后重试")
            time.sleep(45)

    result = {"success": False, "stop_reason": "max attempts exhausted",
              "result_at": time.strftime("%F %T"), "attempts": attempts}
    RESULT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    rgr.log("[BROWSER-RETRY] BROWSER_RETRY_EXHAUSTED")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
