# worker.py -- media-transcoder worker daemon (runs on the GPU host).
# Waits on the media host for a job (one long ssh session; the media host watches
# its own ~/reencode_farm/queue and answers the moment a job lands), claims one job
# at a time, re-encodes it via core, and files the job as done/failed.
# Claim protocol (ssh mv = atomic) supports multiple workers / a future farm.

import fcntl
import json
import os
import socket
import subprocess
import time

from media_transcoder import core

# Remote queue dir on the media host (relative to its home), matches submit's
# MEDIA_TRANSCODER_QUEUE_DIR there. Not a secret — just a directory name.
QUEUE_DIR = os.environ.get("MEDIA_TRANSCODER_REMOTE_QUEUE", "reencode_farm")
LOCK = os.environ.get("MEDIA_TRANSCODER_LOCK", "/tmp/media-transcoder-worker.lock")
# The media host checks its queue dir every WAIT_POLL s (a local stat, no login) and
# gives up after WAIT_MAX s so the worker reconnects about once an hour. Polling from
# here with a fresh ssh every 15 s was ~200 logins/hour: 70% of blacklodge's journal.
WAIT_POLL = int(os.environ.get("MEDIA_TRANSCODER_WAIT_POLL", "5"))
WAIT_MAX = int(os.environ.get("MEDIA_TRANSCODER_WAIT_MAX", "3600"))
RETRY_SECS = 30
# A dead link (media host rebooted, Wi-Fi drop) ends the session within ~90 s.
KEEPALIVE = ["-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"]


def ssh(cmdstring):
    return subprocess.run(core.SSH + [cmdstring], check=False, capture_output=True, text=True)


def wait_script(poll=WAIT_POLL, limit=WAIT_MAX):
    """Shell run on the media host: print "job" and exit as soon as the queue holds
    a job, or print "idle" after `limit` seconds."""
    return (f'q=~/{QUEUE_DIR}/queue; n=0; while [ "$n" -lt {limit} ]; do '
            f'for f in "$q"/*.json; do [ -e "$f" ] && {{ echo job; exit 0; }}; done; '
            f'sleep {poll}; n=$((n+{poll})); done; echo idle')


def wait_for_job(run=subprocess.run):
    """Block until the media host reports a queued job. Returns "job", "idle"
    (nothing arrived within WAIT_MAX) or None (ssh failed or the link died)."""
    try:
        r = run(core.SSH[:-1] + KEEPALIVE + [core.SSH[-1], wait_script()],
                check=False, capture_output=True, text=True, timeout=WAIT_MAX + 120)
    except subprocess.TimeoutExpired:
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and out in ("job", "idle") else None


def claim():
    r = ssh(
        f'for f in ~/{QUEUE_DIR}/queue/*.json; do [ -e "$f" ] || continue; '
        f'mv "$f" ~/{QUEUE_DIR}/claimed/ 2>/dev/null && {{ basename "$f"; break; }}; done')
    name = r.stdout.strip()
    if not name:
        return None, None
    r2 = ssh(f"cat ~/{QUEUE_DIR}/claimed/{name}")
    try:
        return name, json.loads(r2.stdout)
    except ValueError:
        return name, {"source": None, "_error": "unparseable job json"}


def move(name, dest):
    ssh(f"mv ~/{QUEUE_DIR}/claimed/{name} ~/{QUEUE_DIR}/{dest}")


def file_job(name, job, dest, result):
    """Record the outcome in the job json (read by the media host's notifier),
    then file it. The write lands in claimed/ first so the move into done/ or
    failed/ — what the notifier watches — is atomic."""
    job["result"] = dict(job.pop("result_info", {}), **result,
                         worker=socket.gethostname(), finished=int(time.time()))
    r = subprocess.run(core.SSH + [f"cat > ~/{QUEUE_DIR}/claimed/{name}"],
                       input=json.dumps(job, indent=1), text=True,
                       capture_output=True, check=False)
    if r.returncode != 0:
        core.log("could not record result for " + name + ": " + r.stderr.strip()[-150:])
    move(name, dest)


def main():
    core.log(f"worker up (waiting on ~/{QUEUE_DIR}/queue on {core.HOST})")
    while True:
        try:
            state = wait_for_job()
            if state == "idle":
                continue
            if state is None:
                core.log("wait for jobs failed; retrying in " + str(RETRY_SECS) + "s")
                time.sleep(RETRY_SECS)
                continue
            with open(LOCK, "a+") as lf:
                try:
                    fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    time.sleep(RETRY_SECS)  # another batch/worker holds the lock
                    continue
                name, job = claim()
                if not name:
                    # another worker took it, or the mv failed: don't spin on it
                    time.sleep(15)
                    continue
                core.log("job " + name + ": " + (job.get("source") or "?"))
                try:
                    result = core.process_job(job)
                    file_job(name, job, "done", {"status": "done", "detail": result})
                    core.log("job " + name + " DONE: " + result)
                except Exception as e:  # noqa: BLE001 — one bad job must not kill the worker
                    try:
                        file_job(name, job, "failed",
                                 {"status": "failed", "error": str(e)[:300]})
                    except Exception as move_err:  # noqa: BLE001 — best-effort filing
                        core.log("could not file job " + name + " as failed: " + str(move_err)[:150])
                    core.log("job " + name + " FAILED: " + str(e)[:300])
        except Exception as e:  # noqa: BLE001 — the daemon loop never exits on error
            core.log("worker loop error: " + str(e)[:200])
            time.sleep(RETRY_SECS)

if __name__ == "__main__":
    main()