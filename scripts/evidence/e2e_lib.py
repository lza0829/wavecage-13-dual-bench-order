# -*- coding: utf-8 -*-
"""弦笼双路径取证共享库：HTTP 客户端、被测服务进程管理、样本落盘。

仅使用标准库 + 已安装的 fastapi/uvicorn，便于在干净环境复跑。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

WORKSPACE = Path("/workspace")
EVIDENCE = WORKSPACE / "evidence"
DATA_EVIDENCE = WORKSPACE / "data-run" / "evidence"


def now_ms() -> int:
    return int(time.time() * 1000)


def ts_compact(ms: int | None = None) -> str:
    return datetime.fromtimestamp((ms or now_ms()) / 1000).strftime("%Y%m%d-%H%M%S")


def ts_human(ms: int | None = None) -> str:
    return datetime.fromtimestamp((ms or now_ms()) / 1000).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, base: str, tag: str = ""):
        self.base = base.rstrip("/")
        self.tag = tag
        self.exchanges: list[dict[str, Any]] = []

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float = 120.0) -> tuple[int, Any, str, float]:
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            ms = (time.perf_counter() - t0) * 1000
            self.exchanges.append({"method": method, "path": path, "body": body,
                                   "status": e.code, "resp": _maybe_json(raw), "ms": round(ms, 1),
                                   "时刻": ts_human()})
            raise HttpError(e.code, raw)
        ms = (time.perf_counter() - t0) * 1000
        parsed = _maybe_json(raw)
        self.exchanges.append({"method": method, "path": path, "body": body,
                               "status": status, "resp": parsed, "ms": round(ms, 1),
                               "时刻": ts_human()})
        return status, parsed, raw, ms

    def get(self, path: str, timeout: float = 120.0, retries: int = 2) -> Any:
        """GET 只读，允许对瞬时 5xx / 连接抖动重试（每次失败都已记入 exchanges）。

        POST 不做自动重试，避免重复推进/重复计数。
        """
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                _, j, _, _ = self._request("GET", path, timeout=timeout)
                return j
            except HttpError as e:
                last = e
                if e.status < 500 or attempt == retries:
                    raise
            except (urllib.error.URLError, OSError, TimeoutError) as e:  # noqa: PERF203
                last = e
                if attempt == retries:
                    raise
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"GET {path} 重试耗尽：{last}")

    def post(self, path: str, body: dict | None = None, timeout: float = 180.0) -> Any:
        _, j, _, _ = self._request("POST", path, body=body or {}, timeout=timeout)
        return j


def _maybe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw


class Server:
    """启动一个 uvicorn 被测服务；退出时确保子进程结束。"""

    def __init__(self, backend_dir: Path, port: int, root_env: str | None = None,
                 extra_env: dict[str, str] | None = None, label: str = "server"):
        self.backend_dir = Path(backend_dir)
        self.port = port
        self.label = label
        self.root_env = root_env
        self.extra_env = extra_env or {}
        self.proc: subprocess.Popen | None = None
        self.log_path = Path(f"/tmp/wavecage-{label}-{port}.log")

    def start(self, wait_timeout: float = 420.0) -> Client:
        env = os.environ.copy()
        if self.root_env:
            env["弦笼目录"] = self.root_env
        env.update(self.extra_env)
        # 确保用户态 pip 安装的包可用（python3 -m uvicorn 通常已在 user site）
        env.setdefault("PYTHONUNBUFFERED", "1")
        log_f = self.log_path.open("wb")
        cmd = [sys.executable, "-m", "uvicorn", "app.main:app",
               "--host", "127.0.0.1", "--port", str(self.port)]
        self.proc = subprocess.Popen(
            cmd, cwd=str(self.backend_dir), env=env,
            stdout=log_f, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid if os.name == "posix" else None,
        )
        client = Client(f"http://127.0.0.1:{self.port}", tag=self.label)
        deadline = time.time() + wait_timeout
        last_err = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.label} 进程提前退出 code={self.proc.returncode}，见 {self.log_path}")
            try:
                h = client.get("/api/health", timeout=5)
                if h.get("状态") == "正常":
                    return client
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
            time.sleep(1.5)
        raise TimeoutError(f"{self.label} 等待就绪超时：{last_err}；日志 {self.log_path}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                time.sleep(2)
                if self.proc.poll() is None:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()
        self.proc = None


def write_json(path: Path, obj: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False),
                    encoding="utf-8")
    return path


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def mirror_to_data_evidence(rel_dir: str) -> None:
    """把 /workspace/evidence/<rel_dir> 复制到 data-run/evidence/<rel_dir>（compose 挂载可见）。"""
    src = EVIDENCE / rel_dir
    dst = DATA_EVIDENCE / rel_dir
    if not src.exists():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for p in src.rglob("*"):
        if p.is_file():
            shutil.copy2(p, dst / p.relative_to(src))


def sha256_file(p: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


class CheckBook:
    """轻量断言账本：记录每项核对的通过/失败与证据。"""

    def __init__(self, name: str):
        self.name = name
        self.items: list[dict[str, Any]] = []

    def check(self, key: str, ok: bool, detail: Any = None) -> bool:
        self.items.append({"核对项": key, "通过": bool(ok), "详情": detail})
        return bool(ok)

    @property
    def all_ok(self) -> bool:
        return all(i["通过"] for i in self.items)

    def report(self) -> dict[str, Any]:
        return {
            "账本": self.name,
            "通过数": sum(1 for i in self.items if i["通过"]),
            "总数": len(self.items),
            "全部通过": self.all_ok,
            "核对项": self.items,
        }
