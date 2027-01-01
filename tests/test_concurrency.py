"""Offline repair queue replay. Never starts a worker, a model or a repository command."""

import sqlite3
import unittest
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Job:
    project: str
    number: int
    repos: frozenset[str]  # Opaque identities of the Git common directories.
    ready_ms: int
    duration_ms: int
    priority: int = 2
    memory_kib: int = 1


@dataclass(frozen=True)
class Run:
    job: Job
    start_ms: int

    @property
    def end_ms(self) -> int:
        return self.start_ms + self.job.duration_ms

    @property
    def wait_ms(self) -> int:
        return self.start_ms - self.job.ready_ms


def replay(
    jobs: Iterable[Job], *, slots: int = 1, budget_kib: int, drain_ms: int | None = None
) -> list[Run]:
    """Replay eligible attempts, charging their peak RSS for the entire lease.

    Identical service times under concurrency are an optimistic assumption. A drain
    leaves running attempts intact and admits only one at a time from then on.
    """
    if any(type(n) is not int or n < 1 for n in (slots, budget_kib)):
        raise ValueError("槽位和内存预算必须为正整数")
    if drain_ms is not None and (type(drain_ms) is not int or drain_ms < 0):
        raise ValueError("回退时刻无效")
    waiting = list(jobs)
    for j in waiting:
        values = j.number, j.priority, j.ready_ms, j.duration_ms, j.memory_kib
        if (
            not isinstance(j.project, str)
            or not j.project
            or not isinstance(j.repos, frozenset)
            or not j.repos
            or not all(isinstance(repo, str) and repo for repo in j.repos)
            or any(type(n) is not int for n in values)
            or j.ready_ms < 0
            or j.duration_ms < 1
            or not 1 <= j.memory_kib <= budget_kib
            or j.priority not in range(4)
            or j.number < 1
        ):
            raise ValueError("缺失仓库或排队数据无效，或单次修复超出预算")

    def fits(job, active):
        return (
            len(active) < limit
            and job.memory_kib + sum(r.job.memory_kib for r in active) <= budget_kib
            and all(
                r.job.project != job.project and r.job.repos.isdisjoint(job.repos)
                for r in active
            )
        )

    waiting.sort(key=lambda j: (j.priority, j.number))
    runs: list[Run] = []
    active: list[Run] = []
    now, limit, cursor, reserved = 0, slots, "", ""
    while waiting:
        if drain_ms is not None and now >= drain_ms:
            limit, reserved = 1, ""
        active = [r for r in active if r.end_ms > now]
        busy = {r.job.project for r in active}
        heads = {}
        for j in waiting:
            if j.ready_ms <= now and j.project not in busy:
                heads.setdefault(j.project, j)
        order = sorted(heads, key=lambda p: (p != reserved, p <= cursor, p))
        if order and len(active) < limit:
            first = heads[order[0]]
            if fits(first, active):
                chosen = first
                reserved = ""
            else:
                # Protect this project's next turn. Other projects may use spare
                # capacity only if they cannot postpone its earliest start.
                reserved = first.project
                for start in sorted(r.end_ms for r in active):
                    later = [r for r in active if r.end_ms > start]
                    if fits(first, later):
                        later.append(Run(first, start))
                        break
                chosen = next(
                    (
                        j
                        for j in (heads[p] for p in order[1:])
                        if fits(j, active)
                        and (now + j.duration_ms <= start or fits(j, later))
                    ),
                    None,
                )
            if chosen:
                waiting.remove(chosen)
                cursor = chosen.project
                runs.append(Run(chosen, now))
                active.append(runs[-1])
                continue
        now = min(
            [r.end_ms for r in active]
            + [j.ready_ms for j in waiting if j.ready_ms > now]
        )
    return runs


class ReplayTest(unittest.TestCase):
    def test_single_slot_matches_claim_order_and_skips_idle_time(self):
        jobs = [
            Job("A", 1, frozenset("x"), 0, 2, priority=3),
            Job("A", 3, frozenset("x"), 0, 2, priority=0),
            Job("A", 2, frozenset("x"), 0, 2, priority=0),
            Job("B", 1, frozenset("y"), 0, 3, priority=3),
            Job("C", 1, frozenset("z"), 20, 2),
        ]
        serial = replay(jobs, budget_kib=3)
        self.assertEqual(
            [(r.job.project, r.job.number, r.wait_ms) for r in serial],
            [("A", 2, 0), ("B", 1, 2), ("A", 3, 5), ("A", 1, 7), ("C", 1, 0)],
        )
        self.assertEqual(replay(jobs, slots=3, budget_kib=3, drain_ms=0), serial)

    def test_shared_repo_and_project_exclusion_with_an_independent_slot(self):
        jobs = [
            Job("A", 1, frozenset("xy"), 0, 10),
            Job("A", 2, frozenset("z"), 0, 6),
            Job("B", 1, frozenset("yz"), 0, 4),
            Job("C", 1, frozenset("c"), 0, 15),
            Job("D", 1, frozenset("z"), 1, 11),
        ]
        runs = replay(jobs, slots=3, budget_kib=3)
        self.assertEqual(
            [(r.job.project, r.start_ms) for r in runs],
            [("A", 0), ("C", 0), ("B", 10), ("D", 14), ("A", 25)],
        )

    def test_short_jobs_cannot_starve_large_job_or_exceed_memory(self):
        jobs = [
            Job("A", 1, frozenset("a"), 0, 11, memory_kib=3),
            Job("B", 1, frozenset("b"), 0, 7, memory_kib=4),
            *(Job("C", i, frozenset("c"), 0, 5) for i in range(1, 6)),
        ]
        runs = replay(jobs, slots=2, budget_kib=4)
        self.assertEqual([r.start_ms for r in runs], [0, 0, 5, 11, 18, 23, 28])
        self.assertEqual(runs[3].job.project, "B")

    def test_drain_preserves_active_work_then_admits_one_at_a_time(self):
        jobs = [Job(p, 1, frozenset(p), 0, d) for p, d in zip("ABCD", [9, 4, 7, 6])]
        runs = replay(jobs, slots=2, budget_kib=4, drain_ms=4)
        self.assertEqual([r.start_ms for r in runs], [0, 0, 9, 16])
        self.assertEqual([r.end_ms for r in runs], [9, 4, 16, 22])

    def test_drain_resumes_at_last_claim_not_a_parallel_reservation(self):
        jobs = [
            Job(p, 1, frozenset(repo), 0, d)
            for p, repo, d in zip("ABCD", "xxyx", [10, 3, 6, 4])
        ]
        runs = replay(jobs, slots=2, budget_kib=2, drain_ms=1)
        self.assertEqual(
            [(r.job.project, r.start_ms) for r in runs],
            [("A", 0), ("C", 0), ("D", 10), ("B", 14)],
        )

    def test_missing_or_impossible_resources_cannot_be_replayed(self):
        job = Job("A", 1, frozenset("x"), 0, 2)
        for invalid in (
            replace(job, repos=frozenset()),
            replace(job, repos="abc"),
            replace(job, priority=True),
            replace(job, number=True),
            replace(job, memory_kib=0),
            replace(job, memory_kib=5),
            replace(job, duration_ms=0),
            replace(job, ready_ms=-1),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replay([invalid], budget_kib=4)
        with self.assertRaises(ValueError):
            replay([job], slots=0, budget_kib=4)

    def test_real_recovery_releases_only_the_expired_repair_slot(self):
        from bugpilot import db, worker

        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(db.SCHEMA)
            conn.executescript("""
                INSERT INTO users(id,name,code_hash) VALUES(1,'test','test');
                INSERT INTO projects(id,name,root,access,repos)
                    VALUES('A','test','/test','lan','[]');
                INSERT INTO bugs(project_id,number,reporter_id,reporter,description,
                    priority,module,device,version,steps,expected,status,created_at,updated_at)
                    VALUES('A',1,1,'','',2,'','','','','','fixing','','');
            """)
            insert = (
                "INSERT INTO runs(project_id,number,stage,started_at,heartbeat,branch)"
                " VALUES('A',1,?,'',0,'test')"
            )
            conn.execute(insert, ("merge",))
            conn.execute(insert, ("prepare",))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(insert, ("repair",))
            worker.recover(conn, scope="repair")
            self.assertEqual(
                conn.execute("SELECT status FROM bugs").fetchone()[0], "pending"
            )
            conn.execute("UPDATE bugs SET status='fixing'")
            conn.execute(insert, ("commit",))
            worker.recover(conn, scope="repair")
            self.assertEqual(
                conn.execute("SELECT status FROM bugs").fetchone()[0], "manual"
            )
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT result FROM runs ORDER BY id")],
                ["running", "interrupted", "interrupted"],
            )

    def test_stale_lease_rejects_old_callbacks_and_signals_cancel(self):
        import os
        import tempfile
        import threading
        from pathlib import Path
        from unittest.mock import patch

        from bugpilot import db, worker

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, BUGPILOT_HOME=tmp, BUGPILOT_NOTIFY_NO_WAKE="1"):
                db.setup()
                with db.connect(write=True) as conn:
                    conn.execute(
                        "INSERT INTO users(id,name,code_hash,admin) VALUES(1,'admin','h',1)"
                    )
                    conn.execute(
                        "INSERT INTO projects(id,name,root,access,repos) "
                        "VALUES('P1','Demo','/tmp','lan','[]')"
                    )
                    conn.execute(
                        "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                        "priority,module,device,version,steps,expected,status,created_at,updated_at) "
                        "VALUES('P1',1,1,'admin','desc',2,'','','','','','fixing',?,?)",
                        (db.now(), db.now()),
                    )
                    rid = conn.execute(
                        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                        "VALUES('P1',1,'agent','running',?,0,'bugpilot/bug-P1-1')",
                        (db.now(),),
                    ).lastrowid
                    assert rid is not None
                    worker.recover(conn, scope="repair")

                # 旧租约回调均应被拒绝
                with self.assertRaises(RuntimeError):
                    worker.pulse(rid)
                with self.assertRaises(RuntimeError):
                    worker.record_commit(rid, "app: abcdef1")
                with self.assertRaises(RuntimeError):
                    worker.finish(
                        rid,
                        worker.Outcome(result="manual", error="stale"),
                    )

                # 心跳线程遇到瞬态锁竞争应重试，遇到租约失效则触发 on_lease_lost
                lost = threading.Event()
                stop = threading.Event()
                calls = 0

                def fake_pulse(_rid):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise sqlite3.OperationalError("database is locked")
                    raise RuntimeError("任务租约失效")

                with (
                    patch.object(worker, "HEARTBEAT_SECONDS", 0.01),
                    patch.object(worker, "pulse", side_effect=fake_pulse),
                    patch.object(stop, "wait", side_effect=[False, False, False, True]),
                ):
                    worker.heartbeats(rid, stop, lost.set)
                self.assertEqual(calls, 2)
                self.assertTrue(lost.is_set())
                self.assertTrue(Path(tmp, "bugpilot.sqlite3").is_file())
