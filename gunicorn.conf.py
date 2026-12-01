"""Gunicorn server hooks for docker-entrypoint.sh.

Command-line flags in the entrypoint carry the settings; this file only holds
the hooks, which gunicorn cannot take as flags.
"""

import os


def child_exit(server, worker):
    # prometheus_client multiprocess mode keeps one sample file per worker pid.
    # A dead worker's "live*" gauges have to be dropped by hand, or a worker
    # recycled by --max-requests keeps reporting its last values (audit 8 WS5-3).
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(worker.pid)
