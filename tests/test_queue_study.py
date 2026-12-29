"""Measure eligible work on a disposable queue. No model, external data or parallel worker."""

import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bugpilot import db, worker

if __package__:
    from .test_concurrency import Job, Run, replay
else:
    from test_concurrency import Job, Run, replay


# One new interpreter per attempt so ru_maxrss measures this child, not an
# earlier job or the test runner. Compile a fixed fixture without executing it.
_CHECK = """
import resource, sys
source = "def example(value): return value + 1\\n" * 600
for _ in range(4):
    compile(source, "<fixture>", "exec")
usage = resource.getrusage(resource.RUSAGE_SELF)
print(round(1000 * (usage.ru_utime + usage.ru_stime)),
      usage.ru_maxrss // 1024 if sys.platform == "darwin" else usage.ru_maxrss)
"""


def measure() -> tuple[list[Run], int]:
    # A and B share a repository. C and D can proceed independently.
    repos = {"A": ["x"], "B": ["x", "y"], "C": ["z"], "D": ["w"]}
    with (
        tempfile.TemporaryDirectory() as base,
        patch.dict(
            os.environ,
            BUGPILOT_HOME=str(Path(base) / "home"),
            BUGPILOT_CACHE=str(Path(base) / "cache"),
            BUGPILOT_WORKTREES=str(Path(base) / "worktrees"),
            BUGPILOT_PREVIEWS=str(Path(base) / "previews"),
            BUGPILOT_PREVIEW_ID="study",
        ),
    ):
        db.setup()
        with db.connect(write=True) as conn:
            # A saved, inert selection avoids probing the host's agent catalogue.
            db.save_setting(
                conn, "agents", '{"active":"","favorites":[],"interval_minutes":30}'
            )
            conn.execute("INSERT INTO users(id,name,code_hash) VALUES(1,'test','test')")
            for pid, names in repos.items():
                conn.execute(
                    "INSERT INTO projects(id,name,root,access,repos) VALUES(?,?,?,'lan',?)",
                    (
                        pid,
                        pid,
                        str(Path(base) / pid),
                        json.dumps(
                            [{"path": str(Path(base) / name)} for name in names]
                        ),
                    ),
                )
                stamp = db.now()
                conn.executemany(
                    "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                    "priority,module,device,version,steps,expected,created_at,updated_at) "
                    "VALUES(?,?,1,'','',?,'','','','','',?,?)",
                    [
                        (pid, n, priority, stamp, stamp)
                        for n, priority in enumerate((2, 0, 1), 1)
                    ],
                )

        runs = []
        cpu_ms = 0
        ready = time.monotonic_ns()
        while claim := worker.claim():
            start = time.monotonic_ns()
            output = subprocess.check_output(
                [sys.executable, "-I", "-S", "-c", _CHECK],
                cwd=base,
                env={},
                text=True,
                timeout=10,
            )
            cpu, memory = map(int, output.split())
            cpu_ms += cpu
            worker.finish(claim["id"], worker.Outcome(result="more"))
            end = time.monotonic_ns()
            ticket = claim["ticket"]
            job = Job(
                ticket["project_id"],
                ticket["number"],
                frozenset(repo["path"] for repo in claim["repos"]),
                ready_ms=0,
                duration_ms=round((end - start) / 1e6),
                priority=ticket["priority"],
                memory_kib=memory,
            )
            runs.append(Run(job, round((start - ready) / 1e6)))
        return runs, cpu_ms


def summary(runs: list[Run]) -> dict:
    waits = sorted(run.wait_ms for run in runs)
    return {
        "count": len(runs),
        "wait_p50_ms": statistics.median(waits),
        "wait_p95_ms": waits[math.ceil(0.95 * len(waits)) - 1],
        "elapsed_ms": max(run.end_ms for run in runs),
    }


def benchmark():
    observed, cpu = measure()
    jobs = [run.job for run in observed]
    peak = max(job.memory_kib for job in jobs)
    print(
        "实测临时串行队列",
        summary(observed),
        {"child_cpu_ms": cpu, "max_child_kib": peak},
    )
    for slots, budget in ((1, peak), (2, peak), (2, peak * 2)):
        runs = replay(jobs, slots=slots, budget_kib=budget)
        print(f"离线回放 {slots} 槽 / {budget} KiB", summary(runs))


class QueueStudyTest(unittest.TestCase):
    def test_replay_matches_real_serial_claims_and_measures_child_resources(self):
        with (
            patch.object(worker, "execute", side_effect=AssertionError),
            patch.object(worker.notify, "wake", side_effect=AssertionError),
        ):
            runs, cpu = measure()
        jobs = [run.job for run in runs]
        self.assertEqual(len(jobs), 12)
        self.assertGreater(cpu, 0)
        self.assertGreater(summary(runs)["wait_p95_ms"], 0)
        self.assertTrue(all(job.memory_kib > 0 for job in jobs))
        peak = max(job.memory_kib for job in jobs)
        serial = replay(jobs, budget_kib=peak)
        self.assertEqual([r.job for r in serial], jobs)
        self.assertEqual([j.number for j in jobs], [2] * 4 + [3] * 4 + [1] * 4)
        self.assertEqual([j.project for j in jobs], list("ABCD" * 3))
        self.assertFalse(jobs[0].repos.isdisjoint(jobs[1].repos))


if __name__ == "__main__":
    benchmark()
