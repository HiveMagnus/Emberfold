"""Prepares the next compaction between turns, and gives the model back as soon as anyone else needs it."""
import contextvars
import json
import logging
import re
import threading
import time
import urllib.request
from contextlib import contextmanager

logger = logging.getLogger(__name__)
QUIET_SECONDS = 5  # A quick follow-up message should not meet a summary that has only just begun.
POLL_SECONDS = 0.5
WAIT_SECONDS = 1800  # How long a job waits for a free model before it gives up.
ATTEMPTS = 3
TURN_SECONDS = 1800  # A turn whose end Hermes never reported stops counting after this time.
LOAD = re.compile(r"^llamacpp:requests_(processing|deferred)(?:\{[^}]*\})?\s+([0-9.]+)", re.M)

_lock = threading.Lock()
_model = threading.Lock()  # One job at a time uses the model.
_jobs = {}
_turns = {}
_passes = 0


def server_load(url, opener=None):
    """How many requests a llama.cpp server works on and how many wait. None when it does not say, for whatever reason."""
    try:
        with (opener or urllib.request.build_opener()).open(url.rstrip("/") + "/metrics", timeout=5) as response:
            found = dict(LOAD.findall(response.read(1024 * 1024).decode("utf-8", "replace")))
        return (float(found["processing"]), float(found["deferred"]))
    except Exception:
        return None


def single_slot(url, opener):
    """Whether this is a llama.cpp server that keeps one conversation at a time."""
    try:
        with opener.open(url.rstrip("/") + "/props", timeout=5) as response:
            return json.loads(response.read(16 * 1024 * 1024)).get("total_slots") == 1
    except Exception:
        return False


@contextmanager
def foreground(key, wait):
    """A compaction that someone waits for. It ends the job of its own session and keeps every other job away from the model."""
    global _passes
    with _lock:
        _passes += 1
    try:
        give_way(key)
        stop(key, wait)
        yield
    finally:
        with _lock:
            _passes -= 1


def turn(key, running):
    with _lock:
        if running:
            _turns[key] = time.monotonic()
        else:
            _turns.pop(key, None)


def _occupied():
    with _lock:
        for key in [key for key, began in _turns.items() if time.monotonic() - began > TURN_SECONDS]:
            del _turns[key]
        return bool(_passes or _turns)


def cancellable():
    """Hermes's own way to abort an auxiliary model call. Without it a job could not give the model back."""
    try:
        from agent.auxiliary_client import aux_interrupt_protection, aux_progress_hook
    except ImportError:
        return None

    @contextmanager
    def protection(job):
        # Hermes streams a call only for a caller that follows its progress, and only a streamed call ends early.
        # A cancelled plain request would keep the model busy until its answer is complete.
        with aux_interrupt_protection(cancel_event=job), aux_progress_hook(lambda: None):
            yield
    return protection


class Job:
    """One prepared compaction of one session. `over` ends it, and `paused` makes it wait for the model again."""

    def __init__(self, key, work, load):
        self.key, self.work, self.load = key, work, load
        self.over, self.paused, self.dropped = threading.Event(), threading.Event(), threading.Event()
        context = contextvars.copy_context()  # Hermes selects the profile with context variables.
        self.thread = threading.Thread(target=lambda: context.run(self._run), name="emberfold-prepare", daemon=True)

    def is_set(self):
        """Whether to stop now. The name lets Hermes use the job as a cancel event."""
        return self.over.is_set() or self.paused.is_set()

    def free(self):
        """Checked before each model call. Another request that is running has priority."""
        if _occupied():
            self.paused.set()
            return False
        load = self.load()
        if load and sum(load) > 0 and not self.is_set():
            time.sleep(POLL_SECONDS)  # The server may still be closing this job's previous request.
            load = self.load()
        if load and sum(load) > 0:
            self.paused.set()
        return not self.is_set()

    def _watch(self, done):
        while not done.wait(POLL_SECONDS):
            # The model works on this job's own request. A waiting one belongs to someone else.
            if (load := self.load()) and load[1] > 0:
                self.paused.set()

    def _run(self):
        try:
            protection = cancellable()
            deadline = time.monotonic() + WAIT_SECONDS
            attempts = 0
            while attempts < ATTEMPTS:
                while True:
                    self.paused.clear()
                    if self.over.wait(QUIET_SECONDS) or time.monotonic() > deadline:
                        return
                    if self.free():
                        break
                while not _model.acquire(timeout=POLL_SECONDS):
                    if self.over.is_set() or time.monotonic() > deadline:
                        return
                done = threading.Event()
                try:
                    if not self.free():
                        continue
                    threading.Thread(target=self._watch, args=(done,), name="emberfold-watch", daemon=True).start()
                    attempts += 1
                    with protection(self):
                        self.work(self)
                except Exception:
                    if not self.is_set():
                        raise
                finally:
                    done.set()
                    _model.release()
                if not self.paused.is_set() or self.over.is_set():
                    return
        except Exception as error:
            # The next compaction then does its own work, as it would without this job.
            logger.info("Emberfold could not prepare the next compaction (%s)", type(error).__name__)
        finally:
            with _lock:
                if _jobs.get(self.key) is self:
                    del _jobs[self.key]


def start(key, work, load):
    if not cancellable():
        return None
    stop(key)
    job = Job(key, work, load)
    with _lock:
        _jobs[key] = job
    job.thread.start()
    return job


def stop(key, wait=0, drop=False):
    """Ends the job of a session. What it has finished is saved before the wait returns, unless nobody needs it any more."""
    with _lock:
        job = _jobs.get(key)
    if job:
        if drop:
            job.dropped.set()
        job.over.set()
        if wait and job.thread is not threading.current_thread():
            job.thread.join(wait)
    return job


def give_way(key=None):
    """Someone needs the model. A turn of the same session ends its job, other work only interrupts one."""
    with _lock:
        jobs = list(_jobs.values())
    for job in jobs:
        (job.over if job.key == key else job.paused).set()
