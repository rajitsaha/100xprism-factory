#!/usr/bin/env python3
"""Run the test suite, one process per test module, several at a time.

    python3 scripts/run_tests.py                    # everything
    python3 scripts/run_tests.py test_plan test_pg  # some modules

Prints the full output of a module only when it fails. A module that takes longer than the
limit prints every thread's stack and fails, so a hang names the test instead of the job
being cancelled with no log.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMIT_SECONDS = 600
RUN_ONE = ("import faulthandler, sys, unittest; "
           f"faulthandler.dump_traceback_later({LIMIT_SECONDS}, exit=True); "
           "unittest.main(module=None, argv=['unittest', '-v', sys.argv[1]])")


def run(module: str) -> tuple[str, int, float, str]:
    path = os.pathsep.join(str(ROOT / name) for name in ("src", "tests"))
    started = time.monotonic()
    done = subprocess.run([sys.executable, "-c", RUN_ONE, module], cwd=ROOT, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONPATH": path})
    return module, done.returncode, time.monotonic() - started, done.stdout


def main(names: list[str]) -> int:
    # Biggest file first: it is the slowest, and starting it last would leave one process running alone.
    files = sorted((ROOT / "tests").glob("test_*.py"), key=lambda f: -f.stat().st_size)
    modules = names or [f.stem for f in files]
    total, failed, skipped = 0, [], []
    with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        for future in as_completed([pool.submit(run, m) for m in modules]):
            module, code, seconds, output = future.result()
            count = re.search(r"^Ran (\d+) test", output, re.M)
            total += int(count[1]) if count else 0
            skipped += [f"{module}: {reason}" for reason in re.findall(r"\.\.\. skipped (.+)$", output, re.M)]
            print(f"{'FAIL' if code else 'ok  '} {module} ({seconds:.0f}s)", flush=True)
            if code:
                failed.append(module)
                print(output, flush=True)
    for reason in sorted(set(skipped)):
        print(f"skipped {skipped.count(reason)} in {reason}")
    print(f"{total} tests in {len(modules)} modules" + (f"; FAILED: {', '.join(sorted(failed))}" if failed else "; all passed"))
    return 1 if failed or not total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
