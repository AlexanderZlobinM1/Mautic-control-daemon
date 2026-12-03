"""Opt-in real process/lock regression. Run only inside a disposable Linux PID namespace."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcd_agent import daemon


# Use the production renderer and executor. The fixture console exits the update
# stage normally and waits in trigger until it receives a progress or exit signal.
CONSOLE = """
import os, signal, sys
from pathlib import Path
if sys.argv[1] == "mautic:campaigns:trigger":
    def heartbeat(*_):
        with open("progress", "a") as out:
            out.write("x")
    signal.signal(signal.SIGUSR1, heartbeat)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGUSR2, lambda *_: sys.exit(0))
    Path("trigger.pid").write_text(str(os.getpid()))
    while True:
        signal.pause()
else:
    with open("updates", "a") as out:
        out.write(" ".join(sys.argv[1:]) + "\\n")
"""


@unittest.skipUnless(os.environ.get("MCD_WATCHDOG_PID_SANDBOX") == "1", "requires disposable Linux PID namespace")
class CampaignWatchdogProcessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.path = Path(tmp.name)
        (self.path / "bin").mkdir()
        (self.path / "bin/console").write_text(CONSOLE)
        self.cfg = SimpleNamespace(php_bin=sys.executable, mautic_run_as_user=None,
                                   segment_kill_grace_sec=1, worker_watchdog_sec=60,
                                   campaign_rebuild_min_repeat_sec=1, campaign_rebuild_priority_parallel=1,
                                   cmd_campaign_rebuild_template="mautic:campaigns:update --campaign-id={id}")
        self.store = daemon.TaskStore(str(self.path / "state.db"))
        self.addCleanup(self.store.close)
        self.running = {}
        self.watchdog = {}
        self.key = daemon._task_key(self.root, "campaign_native_fallback", 0)
        # A pre-fix launcher or a crash between spawn and INSERT can leave no row.
        journal_launch = self._testMethodName != "test_restart_discovers_preexisting_unrecorded_group"
        launcher = os.fork()
        if launcher == 0:
            try:
                executor = daemon._PriorityTaskExecutor()
                daemon._ACTIVE_PRIORITY_EXECUTOR = executor
                store = daemon.TaskStore(str(self.path / "state.db"))
                executor.launch(self.cfg, root=self.root, task_type="campaign_native_fallback", entity_id=0,
                                args=daemon._campaign_native_fallback_args(self.cfg, self.root),
                                interval_sec=1, max_parallel=1, timeout_sec=0,
                                store=store if journal_launch else None, running={},
                                on_start=lambda pid: (self.path / "leader.pid").write_text(str(pid)))
                while True:
                    signal.pause()
            finally:
                os._exit(1)
        self.launcher = launcher
        self.addCleanup(self.stop_launcher)
        self.wait_for(lambda: (self.path / "trigger.pid").is_file() and (self.path / "trigger.pid").stat().st_size)
        self.pid = int((self.path / "leader.pid").read_text())
        self.child = int((self.path / "trigger.pid").read_text())
        self.addCleanup(self.cleanup_group)
        if journal_launch:
            self.adopt()
            self.assertEqual(self.running[self.key].pid, self.pid)
            self.assertEqual(len(self.running), 1)

    def stop_launcher(self):
        if self.launcher:
            os.kill(self.launcher, signal.SIGKILL)
            os.waitpid(self.launcher, 0)
            self.launcher = None

    def cleanup_group(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            self.assertLess(time.monotonic(), deadline, "timed out waiting for fixture")
            time.sleep(.025)

    def adopt(self):
        daemon._reconcile_running_state(store=self.store, running=self.running, popens={})
        daemon._sync_external_running_tasks_unfenced(installs=[SimpleNamespace(root=self.root)],
                                                    running=self.running, popens={}, store=self.store)

    def restart(self):
        self.stop_launcher()
        self.assertEqual(daemon._pid_process_identity(self.pid)["parent_process_id"], 1)
        self.watchdog.clear()
        self.running.clear()
        self.store.close()
        self.store = daemon.TaskStore(str(self.path / "state.db"))
        self.addCleanup(self.store.close)
        self.adopt()
        self.assertEqual(list(self.running), [self.key])
        self.assertEqual(len(self.store.running_rows()), 1)

    def tick(self, elapsed, pending=5):
        clock = time.time
        monotonic = time.monotonic
        # The DB result and elapsed time are controlled. /proc, flock, signals,
        # process ownership, renderer, executor and durable TaskStore are real.
        with (patch.object(daemon.time, "time", side_effect=lambda: clock() + elapsed),
              patch.object(daemon.time, "monotonic", side_effect=lambda: monotonic() + elapsed),
              patch.object(daemon, "MauticDB") as database,
              patch.object(daemon, "_campaign_native_fallback_metrics",
                           return_value={"pending_due": pending, "email_stats": 0})):
            database.return_value.fetch_count.return_value = 0
            daemon._monitor_running(config=self.cfg, store=self.store, running=self.running, popens={},
                                    db_configs_by_root={self.root: object()}, external_task_watchdog=self.watchdog)

    def test_restart_discovers_preexisting_unrecorded_group(self):
        self.assertEqual(self.store.running_rows(), [])
        self.restart()
        self.assertEqual(self.running[self.key].pid, self.pid)
        os.kill(self.child, 0)

    def test_normal_completion_persists_exit_code(self):
        os.kill(self.child, signal.SIGUSR2)
        self.wait_for(lambda: not self.store.running_rows())
        result = self.store.conn.execute("SELECT state, rc FROM tasks WHERE task_key=?", (self.key,)).fetchall()
        self.assertEqual([tuple(row) for row in result], [("done", 0)])

    def test_progress_across_a_day_and_restart(self):
        self.tick(0)
        for index, elapsed in enumerate((43000, 86000, 130000, 174000)):
            if index == 2:
                self.restart()
            os.kill(self.child, signal.SIGUSR1)
            self.wait_for(lambda: (self.path / "progress").exists() and
                          (self.path / "progress").stat().st_size == index + 1)
            self.tick(elapsed, pending=5-index)
            self.assertEqual(self.running[self.key].pid, self.pid)
            os.kill(self.child, 0)
        os.kill(self.child, signal.SIGUSR2)
        self.wait_for(lambda: not Path(f"/proc/{self.pid}").exists())

    def test_stalled_after_restart_releases_lock_and_dispatches_next_campaign(self):
        self.restart()
        contender = daemon._task_locked_args(self.key, ["/bin/true"], root=self.root,
                                              task_type="campaign_native_fallback")
        self.assertEqual(subprocess.run(contender).returncode, 75)
        executor = daemon._PriorityTaskExecutor()
        self.assertEqual(daemon._dispatch_due_campaign_rebuilds(
            config=self.cfg, root=self.root, due_ids=[17], running=self.running,
            priority_executor=executor, on_success=lambda _: self.fail("overlapping campaign")), [])
        self.tick(0)
        self.tick(1900)
        self.tick(3800, pending=4)  # Independent DB movement renews the lease.
        self.assertIn(self.key, self.running)
        os.kill(self.child, 0)
        self.assertEqual(subprocess.run(contender).returncode, 75)
        self.tick(5700, pending=4)
        self.wait_for(lambda: not Path(f"/proc/{self.child}").exists())
        self.watchdog.clear()
        self.adopt()  # A reconciliation between SIGKILL and terminal readback preserves the claim.
        self.tick(5800)
        self.assertNotIn(self.key, self.running)
        receipt = self.store.get_runtime_sync(daemon._SCHEDULER_RECONCILIATION_RECEIPT_KEY)
        self.assertEqual(receipt["reason"], "campaign_fallback_no_progress")
        self.assertTrue(receipt["evidence"]["orphaned"])
        self.assertEqual(receipt["evidence"]["signals_sent"], ["SIGTERM", "SIGKILL"])
        self.assertFalse(receipt["evidence"]["process_group_alive_after"])
        self.assertEqual(subprocess.run(contender).returncode, 0)
        done = threading.Event()
        ids = daemon._dispatch_due_campaign_rebuilds(
            config=self.cfg, root=self.root, due_ids=[17], running=self.running,
            priority_executor=executor, on_success=lambda _: done.set())
        self.assertEqual(ids, [17])
        self.assertTrue(done.wait(5))
        self.assertIn("--campaign-id=17", (self.path / "updates").read_text())
