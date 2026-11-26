"""Real resource benchmark (idle RSS/Private memory, CPU %, process count).

Covers required scenario:
- Scenario 17: Sustained background standby CPU and memory measurement

Measures the ENTIRE process tree (never under-reports when run through a venv shim).
Can be invoked directly against either source Python or the packaged Windows exe:
    python tests/test_resources.py --duration 20
    python tests/test_resources.py --exe "dist\\个人知识库助手\\个人知识库助手.exe" --duration 30
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pka.core.config_store import create_default_config, save_config
from pka.core.directory_manager import sync_directories
from pka.desktop.ipc import IPC_CMD_RUN_ARCHIVE, IPC_CMD_SHUTDOWN, find_daemon_hwnd, send_daemon_command


def _collect_tree(root_proc: psutil.Process) -> list[psutil.Process]:
    procs = [root_proc]
    try:
        procs.extend(root_proc.children(recursive=True))
    except psutil.Error:
        pass
    return procs


def _tree_mem_mb(procs: list[psutil.Process]) -> tuple[float, float]:
    rss = 0
    priv = 0
    for pr in procs:
        try:
            m = pr.memory_info()
            rss += m.rss
            priv += getattr(m, "private", m.rss)
        except psutil.Error:
            pass
    return rss / (1024 * 1024), priv / (1024 * 1024)


def _tree_cpu_seconds(procs: list[psutil.Process]) -> float:
    total = 0.0
    for pr in procs:
        try:
            t = pr.cpu_times()
            total += t.user + t.system
        except psutil.Error:
            pass
    return total


def run_benchmark(
    exe_path: Path | None = None,
    duration_seconds: int = 20,
    sample_interval: float = 1.0,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="pka_bench_") as tmp:
        tmp_path = Path(tmp)
        vault = tmp_path / "bench_vault"
        data_dir = tmp_path / "bench_data"
        (vault / "01 当前项目" / "测试项目").mkdir(parents=True)
        (vault / "03 知识资源" / "计算机专业知识").mkdir(parents=True)
        data_dir.mkdir()

        cfg = create_default_config(vault_path=str(vault))
        cfg["hotkeys"] = {"index": "Ctrl+Alt+F5", "archive": "Ctrl+Alt+F6"}
        sync_directories(cfg)
        save_config(cfg, data_dir)

        if exe_path is not None:
            cmd = [str(exe_path), "--data-dir", str(data_dir), "--no-startup-notify"]
            mode_label = f"packaged_exe ({exe_path.name})"
        else:
            py_exe = Path(sys.executable)
            pyw = py_exe.with_name("pythonw.exe")
            runner = pyw if pyw.is_file() else py_exe
            cmd = [str(runner), str(PROJECT_ROOT / "main.py"), "--data-dir", str(data_dir), "--no-startup-notify"]
            mode_label = f"python_source ({runner.name})"

        proc = subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.time() + 10.0
            while time.time() < deadline and not find_daemon_hwnd(data_dir):
                time.sleep(0.1)
            if not find_daemon_hwnd(data_dir):
                raise RuntimeError("Daemon did not become ready within 10s")

            root_p = psutil.Process(proc.pid)
            time.sleep(2.0)

            tree = _collect_tree(root_p)
            for pr in tree:
                try:
                    pr.cpu_percent(interval=None)
                except psutil.Error:
                    pass

            cpu_sec_start = _tree_cpu_seconds(tree)
            wall_start = time.perf_counter()

            rss_samples_mb: list[float] = []
            private_samples_mb: list[float] = []
            cpu_samples: list[float] = []
            proc_counts: list[int] = []

            steps = max(3, int(duration_seconds / sample_interval))
            for _ in range(steps):
                time.sleep(sample_interval)
                tree = _collect_tree(root_p)
                rss_mb, priv_mb = _tree_mem_mb(tree)
                rss_samples_mb.append(rss_mb)
                private_samples_mb.append(priv_mb)
                proc_counts.append(len(tree))
                step_cpu = 0.0
                for pr in tree:
                    try:
                        step_cpu += pr.cpu_percent(interval=None)
                    except psutil.Error:
                        pass
                cpu_samples.append(step_cpu)

            cpu_sec_end = _tree_cpu_seconds(_collect_tree(root_p))
            wall_elapsed = time.perf_counter() - wall_start
            avg_cpu_pct = ((cpu_sec_end - cpu_sec_start) / max(0.001, wall_elapsed)) * 100.0

            proc_snapshot = []
            for pr in _collect_tree(root_p):
                try:
                    m = pr.memory_info()
                    proc_snapshot.append(
                        {
                            "pid": pr.pid,
                            "name": pr.name(),
                            "rss_mb": round(m.rss / (1024 * 1024), 2),
                            "private_mb": round(getattr(m, "private", m.rss) / (1024 * 1024), 2),
                        }
                    )
                except psutil.Error:
                    pass

            # Trigger a real archive batch via IPC and inspect post-archive memory
            (vault / "0301 性能基准测试笔记.md").write_text("# Benchmark\n", encoding="utf-8")
            t_arc0 = time.perf_counter()
            ok_arc, _ = send_daemon_command(data_dir, IPC_CMD_RUN_ARCHIVE, expect_reply=True)
            archive_ms = (time.perf_counter() - t_arc0) * 1000.0
            time.sleep(1.5)
            post_rss_mb, post_priv_mb = _tree_mem_mb(_collect_tree(root_p))
            archived_ok = (vault / "03 知识资源" / "计算机专业知识" / "性能基准测试笔记.md").is_file()

            return {
                "mode": mode_label,
                "pid": proc.pid,
                "duration_seconds": round(wall_elapsed, 2),
                "samples": len(rss_samples_mb),
                "process_count_max": max(proc_counts),
                "processes": proc_snapshot,
                "rss_mb_min": round(min(rss_samples_mb), 2),
                "rss_mb_avg": round(sum(rss_samples_mb) / len(rss_samples_mb), 2),
                "rss_mb_max": round(max(rss_samples_mb), 2),
                "private_mb_avg": round(sum(private_samples_mb) / len(private_samples_mb), 2),
                "private_mb_max": round(max(private_samples_mb), 2),
                "idle_cpu_pct_avg": round(avg_cpu_pct, 4),
                "idle_cpu_pct_max": round(max(cpu_samples), 2),
                "archive_ipc_ok": bool(ok_arc and archived_ok),
                "archive_latency_ms": round(archive_ms, 1),
                "post_archive_rss_mb": round(post_rss_mb, 2),
                "post_archive_private_mb": round(post_priv_mb, 2),
            }
        finally:
            send_daemon_command(data_dir, IPC_CMD_SHUTDOWN, expect_reply=False)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_source_daemon_idle_resources() -> None:
    """Automated test verifying strict lightweight standby resource bounds."""
    stats = run_benchmark(exe_path=None, duration_seconds=6, sample_interval=1.0)
    assert stats["archive_ipc_ok"] is True
    assert float(stats["rss_mb_avg"]) < 50.0
    assert float(stats["idle_cpu_pct_avg"]) < 1.0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Benchmark idle RAM & CPU of PersonalKnowledgeAssistant")
    parser.add_argument("--exe", type=str, default=None, help="Path to packaged 个人知识库助手.exe")
    parser.add_argument("--duration", type=int, default=20, help="Standby observation duration in seconds")
    args = parser.parse_args()

    exe = Path(args.exe) if args.exe else None
    result = run_benchmark(exe_path=exe, duration_seconds=args.duration)
    print(json.dumps(result, ensure_ascii=False, indent=2))
