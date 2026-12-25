"""运维脚本、JSONStore 持久性/跨进程锁、优雅停机与遗留清理回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from app import config as cfg
from app import migration, owner_store, whitelist_store
from app.store import JSONStore

REPO_ROOT = Path(__file__).resolve().parent.parent


class JSONStoreDurabilityAndLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_calls_fsync_on_file_and_parent_dir_and_cleans_tmp(self) -> None:
        path = self.root / "sub" / "state.json"
        store = JSONStore(path, default={"count": 0})
        fsync_fds: list[int] = []
        orig_fsync = os.fsync

        def spy_fsync(fd: int) -> None:
            fsync_fds.append(fd)
            orig_fsync(fd)

        with patch("app.store.os.fsync", side_effect=spy_fsync):
            store.write({"count": 42})

        self.assertEqual(store.read(), {"count": 42})
        # 至少对临时文件本身和父目录各自调用一次 fsync
        self.assertGreaterEqual(len(fsync_fds), 2)
        # 临时文件清理干净，仅留数据文件和 sidecar .lock
        leftovers = sorted(p.name for p in path.parent.iterdir())
        self.assertEqual(leftovers, [".state.json.lock", "state.json"])

    def test_read_nonexistent_parent_does_not_create_directory(self) -> None:
        missing_dir = self.root / "never_created"
        store = JSONStore(missing_dir / "prefs.json", default={"a": 1})
        val = store.read()
        self.assertEqual(val, {"a": 1})
        self.assertFalse(missing_dir.exists())

    def test_reentrant_lock_and_update_helper(self) -> None:
        path = self.root / "counter.json"
        store = JSONStore(path, default={"n": 0})

        with store.lock:
            with store.lock:
                cur = store.read()
                cur["n"] += 1
                store.write(cur)

        result = store.update(lambda d: {"n": d["n"] + 4})
        self.assertEqual(result, {"n": 5})
        self.assertEqual(store.read(), {"n": 5})

    def test_failed_write_preserves_original_data(self) -> None:
        path = self.root / "safe.json"
        store = JSONStore(path, default={})
        store.write({"status": "good"})

        with self.assertRaises(TypeError):
            store.write({"bad": object()})

        self.assertEqual(store.read(), {"status": "good"})
        self.assertEqual([p for p in path.parent.glob("*.tmp")], [])

    def test_corrupt_json_raises_instead_of_returning_default(self) -> None:
        path = self.root / "corrupt.json"
        path.write_text("{broken json", encoding="utf-8")
        store = JSONStore(path, default={"safe": True})
        with self.assertRaises(json.JSONDecodeError):
            store.read()

    def test_cross_process_flock_serializes_concurrent_updates(self) -> None:
        """启动两个独立子进程并发做 read-modify-write，验证 sidecar flock 不丢更新。"""
        path = self.root / "shared.json"
        store = JSONStore(path, default={"n": 0})
        store.write({"n": 0})

        worker_code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.store import JSONStore

store = JSONStore(Path(sys.argv[2]), default={"n": 0})
for _ in range(25):
    store.update(lambda d: {"n": d["n"] + 1})
"""
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        p1 = subprocess.Popen(
            [sys.executable, "-c", worker_code, str(REPO_ROOT), str(path)],
            env=env,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", worker_code, str(REPO_ROOT), str(path)],
            env=env,
        )
        self.assertEqual(p1.wait(timeout=15), 0)
        self.assertEqual(p2.wait(timeout=15), 0)
        self.assertEqual(store.read()["n"], 50)


class DeadMultiUserCleanupTests(unittest.TestCase):
    def test_removed_dead_symbols_absent_and_active_layout_intact(self) -> None:
        self.assertFalse(hasattr(cfg, "PENDING_REQUESTS_FILE"))
        self.assertFalse(hasattr(owner_store, "transfer_owner"))
        self.assertFalse(hasattr(whitelist_store, "update_whitelist"))
        self.assertFalse(hasattr(migration, "list_known_users"))
        # 保留单用户目录结构与核心接口
        self.assertEqual(cfg.user_data_dir("abc12345").name, "abc12345")
        self.assertEqual(cfg.user_data_dir("abc12345").parent.name, "users")
        self.assertTrue(callable(owner_store.claim_owner))
        self.assertTrue(callable(whitelist_store.add_whitelist))
        self.assertTrue(callable(whitelist_store.delete_whitelist))
        self.assertTrue(callable(migration.run_all_migrations))


class GracefulShutdownTests(unittest.TestCase):
    def test_graceful_shutdown_waits_for_active_booking_and_caps_at_grace_period(self) -> None:
        try:
            from app import main as app_main
        except ModuleNotFoundError:
            self.skipTest("fastapi/apscheduler unavailable in bare host python")

        calls: list[str] = []

        class FakeScheduler:
            running = True
            _executors = {"default": type("Ex", (), {"_instances": {}})()}

            def pause(self) -> None:
                calls.append("pause")

            def shutdown(self, wait: bool = True) -> None:
                calls.append(f"shutdown(wait={wait})")

        # 场景 1：无活跃任务，立刻停机不阻塞
        t0 = time.monotonic()
        with patch.object(app_main, "scheduler", FakeScheduler()), \
                patch.object(app_main, "_active_shutdown_blockers", return_value=(0, [])):
            asyncio.run(app_main._graceful_shutdown_scheduler(grace_seconds=2.0))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(calls, ["pause", "shutdown(wait=False)"])

        # 场景 2：活跃任务在宽限期内自然结束
        calls.clear()
        states = iter([(0, ["u1"]), (0, [])])
        with patch.object(app_main, "scheduler", FakeScheduler()), \
                patch.object(app_main, "_active_shutdown_blockers", side_effect=lambda: next(states, (0, []))):
            asyncio.run(app_main._graceful_shutdown_scheduler(grace_seconds=2.0))
        self.assertEqual(calls, ["pause", "shutdown(wait=False)"])

        # 场景 3：活跃任务超时，受宽限期上限约束不会永久挂死
        calls.clear()
        t1 = time.monotonic()
        with patch.object(app_main, "scheduler", FakeScheduler()), \
                patch.object(app_main, "_active_shutdown_blockers", return_value=(1, ["u1"])):
            asyncio.run(app_main._graceful_shutdown_scheduler(grace_seconds=0.3))
        elapsed = time.monotonic() - t1
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(calls, ["pause", "shutdown(wait=False)"])


class OpsScriptsAndConfigTests(unittest.TestCase):
    def test_shell_scripts_pass_bash_syntax_check(self) -> None:
        scripts = sorted((REPO_ROOT / "scripts").glob("*.sh")) + [REPO_ROOT / "prepare.sh"]
        self.assertGreaterEqual(len(scripts), 5)
        for script in scripts:
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {script}: {proc.stderr}")

    def test_compose_files_configure_json_file_log_rotation(self) -> None:
        for fname in ("docker-compose.yml", "docker-compose.nas.yml"):
            text = (REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertRegex(text, r"logging:\s*\n\s+driver:\s*json-file", msg=fname)
            self.assertRegex(text, r'max-size:\s*"10m"', msg=fname)
            self.assertRegex(text, r'max-file:\s*"5"', msg=fname)

    def test_deploy_script_has_no_hardcoded_personal_creds_and_fails_cleanly_when_unset(self) -> None:
        deploy_text = (REPO_ROOT / "scripts" / "deploy-nas.sh").read_text(encoding="utf-8")
        # 不包含 11 位个人手机号硬编码或域名硬编码默认值
        self.assertIsNone(re.search(r"1[3-9]\d{9}", deploy_text))
        for key in ("NAS_USER", "NAS_HOST", "NAS_CONNECT_HOST"):
            self.assertIn(f'{key}="${{{key}:-}}"', deploy_text)
        self.assertIn('NAS_PORT="${NAS_PORT:-22}"', deploy_text)
        # .gitignore 排除 .env.deploy，模板存在
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".env.deploy", gitignore.splitlines())
        self.assertTrue((REPO_ROOT / ".env.deploy.example").is_file())

        # --help 不依赖 .env.deploy
        env = {k: v for k, v in os.environ.items() if not k.startswith("NAS_")}
        env["DEPLOY_ENV_FILE"] = "/nonexistent/.env.deploy"
        help_res = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "deploy-nas.sh"), "--help"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("--rollback", help_res.stdout)

        # 未配置 NAS_USER / NAS_HOST 时报错退出并给出明确指引
        err_res = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "deploy-nas.sh"), "--status"],
            capture_output=True, text=True, env=env,
        )
        self.assertNotEqual(err_res.returncode, 0)
        self.assertIn(".env.deploy.example", err_res.stderr)

    def test_prepare_and_dockerfile_pin_upstream_sha_and_requirements(self) -> None:
        prep = (REPO_ROOT / "prepare.sh").read_text(encoding="utf-8")
        self.assertRegex(prep, r"FAIRTICKET_COMMIT=.*[0-9a-f]{40}")
        reqs = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
        for pkg in ("requests==", "fastapi==", "uvicorn[standard]==", "apscheduler==", "pydantic==", "chinese-calendar==", "json5=="):
            self.assertIn(pkg, reqs)
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY requirements.txt /app/requirements.txt", dockerfile)
        self.assertIn("pip install -r /app/requirements.txt", dockerfile)

    def test_backup_script_excludes_locks_and_enforces_keep_days_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "scripts").mkdir()
            backup_copy = work / "scripts" / "backup.sh"
            backup_copy.write_text((REPO_ROOT / "scripts" / "backup.sh").read_text(encoding="utf-8"), encoding="utf-8")
            backup_copy.chmod(0o755)

            (work / "data" / "users" / "u1").mkdir(parents=True)
            (work / "data" / "users" / "u1" / "routes.json").write_text('{"routes":[]}', encoding="utf-8")
            (work / "data" / "users" / "u1" / ".routes.json.lock").write_text("", encoding="utf-8")
            (work / "data" / "users" / "u1" / "partial.tmp").write_text("x", encoding="utf-8")
            (work / "runtime" / "users" / "u1").mkdir(parents=True)
            (work / "runtime" / "users" / "u1" / "session.cookies").write_text("cookie", encoding="utf-8")
            (work / "runtime" / "users" / "u1" / "login_qr.png").write_bytes(b"png")

            out_dir = work / "backups"
            out_dir.mkdir()
            old_archive = out_dir / "train-grabber-20200101-000000.tar.gz"
            old_archive.write_bytes(b"old")
            old_mtime = time.time() - 45 * 86400
            os.utime(old_archive, (old_mtime, old_mtime))

            recent_archive = out_dir / "train-grabber-20261220-000000.tar.gz"
            recent_archive.write_bytes(b"recent")
            recent_mtime = time.time() - 5 * 86400
            os.utime(recent_archive, (recent_mtime, recent_mtime))

            proc = subprocess.run(
                ["bash", str(backup_copy), str(out_dir)],
                capture_output=True, text=True,
                env={k: v for k, v in os.environ.items() if k != "KEEP_DAYS"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # 默认 KEEP_DAYS=30：45 天前的旧备份被清理，5 天前的保留
            self.assertFalse(old_archive.exists())
            self.assertTrue(recent_archive.exists())

            created = [p for p in out_dir.glob("train-grabber-*.tar.gz") if p != recent_archive]
            self.assertEqual(len(created), 1)
            # 检查归档内容不包含 .lock / .tmp / login_qr.png
            listing = subprocess.check_output(["tar", "-tzf", str(created[0])], text=True)
            self.assertIn("data/users/u1/routes.json", listing)
            self.assertIn("runtime/users/u1/session.cookies", listing)
            self.assertNotIn(".lock", listing)
            self.assertNotIn(".tmp", listing)
            self.assertNotIn("login_qr.png", listing)

            # KEEP_DAYS=0 不删除旧备份
            old_archive.write_bytes(b"old2")
            os.utime(old_archive, (old_mtime, old_mtime))
            proc2 = subprocess.run(
                ["bash", str(backup_copy), str(out_dir)],
                capture_output=True, text=True,
                env={**os.environ, "KEEP_DAYS": "0"},
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertTrue(old_archive.exists())


if __name__ == "__main__":
    unittest.main()
