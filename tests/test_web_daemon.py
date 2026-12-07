"""power_plan_web 后台脱离运行与启动脚本回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen

import server

ROOT = Path(__file__).resolve().parents[1]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_pid(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if os.name == "nt":
            probe = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            if str(pid) not in (probe.stdout or ""):
                return
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.1)


def _wait_health(port: int, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.2)
    raise AssertionError(f"等待 {url} 就绪超时: {last_err}")


class PowerPlanWebDaemonTests(unittest.TestCase):
    def test_start_server_bat_defaults_to_daemon_and_supports_foreground(self):
        text = (ROOT / "start_server.bat").read_text(encoding="utf-8")
        self.assertIn("--daemon", text)
        self.assertIn("--foreground", text)

    def test_main_foreground_runs_in_process(self):
        with patch.object(server, "run") as fake_run:
            server.main(["--foreground", "--host", "127.0.0.1", "--port", "0"])
            fake_run.assert_called_once()

    def test_server_daemon_mode_survives_parent_exit(self):
        port = _pick_free_port()
        env = dict(os.environ)
        env.pop("PYTEST_CURRENT_TEST", None)
        env.pop("SCADA_FOREGROUND", None)
        env.pop("_SCADA_WEB_DAEMON_CHILD", None)
        env["POWER_PLAN_DISABLE_VENV_BOOTSTRAP"] = "1"
        cmd = [
            sys.executable,
            "-X", "utf8",
            "-B",
            str(ROOT / "server.py"),
            "--daemon",
            "--host", "127.0.0.1",
            "--port", str(port),
        ]
        daemon_pid = 0
        try:
            res = subprocess.run(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
                check=False,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"power_plan_web 启动退出异常: stdout={res.stdout!r}, stderr={res.stderr!r}",
            )
            match = re.search(r"PID=(\d+)", res.stdout or "")
            self.assertIsNotNone(match, f"未在输出中发现后台 PID: {res.stdout!r}")
            daemon_pid = int(match.group(1))
            payload = _wait_health(port, timeout=15.0)
            self.assertTrue(payload.get("ok") or payload.get("status") == "ok", payload)
        finally:
            if daemon_pid:
                _terminate_pid(daemon_pid)


if __name__ == "__main__":
    unittest.main()
