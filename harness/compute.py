"""Compute limits for commands Harness runs itself (validation gates).

Until leases exist (milestone M2), every command is pinned to the first `nproc - free_cpus`
cores and thread pools are capped to the same number, so the owner always keeps free cores.
"""

from __future__ import annotations

import os
import shutil

THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
               "NUMEXPR_MAX_THREADS", "VECLIB_MAXIMUM_THREADS", "OPENCV_NUM_THREADS")


def usable_cpus(free_cpus: int) -> int:
    return max(1, (os.cpu_count() or 1) - free_cpus)


def limited(argv: list[str], env: dict[str, str],
            free_cpus: int) -> tuple[list[str], dict[str, str]]:
    """Command and environment that run `argv` on at most `nproc - free_cpus` cores."""
    use = usable_cpus(free_cpus)
    env = {**env, **dict.fromkeys(THREAD_VARS, str(use))}
    if shutil.which("taskset"):
        return ["taskset", "-c", f"0-{use - 1}", *argv], env
    return argv, env
