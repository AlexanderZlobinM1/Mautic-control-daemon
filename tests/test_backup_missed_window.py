import ast
import inspect
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcd_agent import daemon


def scheduler():
    node = next(n for n in ast.walk(ast.parse(inspect.getsource(daemon)))
                if isinstance(n, ast.If) and ast.unparse(n.test).startswith(
                    "config.backup_enabled and config.backup_schedule_enabled"))
    loop = ast.For(target=ast.Name(id="_tick",ctx=ast.Store()),
                   iter=ast.Tuple(elts=[ast.Constant(value=0)],ctx=ast.Load()),
                   body=[node],orelse=[])
    return compile(ast.fix_missing_locations(ast.Module(body=[loop],type_ignores=[])),
                   "<backup-schedule>","exec")


@pytest.mark.parametrize("blocker",["lock","worker","claim"])
def test_missed_window_retries_after_release_and_restart(tmp_path,blocker):
    store = daemon.TaskStore(str(tmp_path/"state.db"))
    clock = [datetime(2026,12,5,2,59)]
    busy = [True]
    cfg = SimpleNamespace(backup_enabled=True,backup_schedule_enabled=True,
        backup_schedule_quiet_hour=2,backup_schedule_quiet_minute=0,
        backup_schedule_quiet_window_min=60,backup_schedule_interval_sec=86400,
        backup_storage_kind="sftp",backup_storage_host="fixture-storagebox")
    launched = []
    class Thread:
        def __init__(self,target,**kwargs): self.target=target
        def start(self): self.target()
        def is_alive(self): return False
    def run(config,selector):
        launched.append((config,selector))
        return SimpleNamespace(ok=True,message="completed")
    namespace = dict(vars(daemon))
    namespace.update(config=cfg,store=store,
        datetime=SimpleNamespace(now=lambda:clock[0]),
        time=SimpleNamespace(time=lambda:clock[0].timestamp()),
        # A long scheduler pass may have started before the backup window.
        now=clock[0].timestamp()-3600,last_backup_schedule_ts=0,last_backup_schedule_day="",
        backup_thread=SimpleNamespace(is_alive=lambda:busy[0]) if blocker=="worker" else None,
        backup_lock_active=lambda config:busy[0] and blocker=="lock",
        _backup_done_for_local_date=lambda *args:False,
        backup_run=run,threading=SimpleNamespace(Thread=Thread))
    if blocker=="claim":
        assert daemon._backup_schedule_claim(store,"2026-12-05",clock[0].timestamp(),86400)
    code=scheduler()
    exec(code,namespace)
    state=store.get_runtime_sync(daemon._BACKUP_SCHEDULE_STATE_KEY)
    assert state["pending_retry"]["run_day"]=="2026-12-05"
    assert state["pending_retry"]["next_due"]==clock[0].timestamp()+60
    assert launched==[]
    store.close()
    store=daemon.TaskStore(str(tmp_path/"state.db"))
    namespace["store"]=store
    try:
        # Even a restarted daemon does not hammer the busy guard every tick.
        exec(code,namespace)
        assert launched==[]
        clock[0]=datetime(2026,12,5,3,1)
        namespace["now"]=clock[0].timestamp()
        busy[0]=False
        if blocker=="claim":
            daemon._backup_schedule_receipt(store,"2026-12-05","failed",namespace["now"],"prior owner released")
        exec(code,namespace)
        assert launched==[(cfg,None)]
        assert store.get_runtime_sync(daemon._BACKUP_SCHEDULE_STATE_KEY)["status"]=="succeeded"
        # Restore the agent's volatile fields. The durable receipt still owns
        # this daily slot even if an old backup-status snapshot is returned.
        namespace.update(last_backup_schedule_ts=0,last_backup_schedule_day="",backup_thread=None)
        clock[0]=datetime(2026,12,5,12,0)
        namespace["now"]=clock[0].timestamp()
        exec(code,namespace)
        assert len(launched)==1
        assert launched[0][0].backup_storage_host=="fixture-storagebox"
    finally:
        store.close()


def test_start_after_missed_window_catches_up_but_not_before_start():
    cfg=SimpleNamespace(backup_enabled=True,backup_schedule_enabled=True,
        backup_schedule_quiet_hour=2,backup_schedule_quiet_minute=0,
        backup_schedule_quiet_window_min=60,backup_schedule_interval_sec=86400)
    store=daemon.TaskStore(":memory:")
    run=Mock(return_value=SimpleNamespace(ok=True,message="ok"))
    class Thread:
        def __init__(self,target,**kw):self.target=target
        def start(self):self.target()
        def is_alive(self):return False
    clock=[datetime(2026,12,5,1,59)]
    ns=dict(vars(daemon))
    ns.update(config=cfg,store=store,datetime=SimpleNamespace(now=lambda:clock[0]),
        time=SimpleNamespace(time=lambda:clock[0].timestamp()),now=clock[0].timestamp(),
        last_backup_schedule_ts=0,last_backup_schedule_day="",backup_thread=None,
        backup_lock_active=lambda _:False,_backup_done_for_local_date=lambda *a:False,
        backup_run=run,threading=SimpleNamespace(Thread=Thread))
    code=scheduler()
    try:
        exec(code,ns)
        run.assert_not_called()
        clock[0]=datetime(2026,12,5,12,49);ns["now"]=clock[0].timestamp()
        ns["last_backup_schedule_ts"]=ns["now"]-60
        exec(code,ns)
        run.assert_not_called()
        ns["last_backup_schedule_ts"]=0
        exec(code,ns)
        run.assert_called_once_with(cfg,None)
    finally:
        store.close()


def test_running_receipt_preserves_claim_lease_after_restart(tmp_path):
    path=str(tmp_path/'state.db')
    store=daemon.TaskStore(path)
    assert daemon._backup_schedule_claim(store,'2026-12-05',1000.0,86400)
    daemon._backup_schedule_receipt(store,'2026-12-05','running',1001.0,'started')
    store.close()
    store=daemon.TaskStore(path)
    try:
        assert store.get_runtime_sync(daemon._BACKUP_SCHEDULE_STATE_KEY)['claimed_at']==1000.0
        assert not daemon._backup_schedule_claim(store,'2026-12-05',1100.0,86400)
    finally:
        store.close()
