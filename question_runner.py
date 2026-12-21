# question_runner.py — background question runs for the Streamlit UI.
#
# Gives app_ui_v2_stable.py three things without touching any backend module:
#
#   1. STOP   Each question runs in a worker thread against a private copy of the
#             chat state (StagedState) and a forked engine session. Nothing the run
#             does is visible until commit(). A stopped run is thrown away whole:
#             no turns, no append_queries, no captured answers, no persona, no DB
#             rows, no engine history.
#   2. QUEUE  The page keeps rendering while the worker runs, so the user can type
#             the next question (the UI keeps one waiting).
#   3. STEPS  step("trade") etc. moves a user-facing checklist forward. Internal
#             names (analyzer, flow builder, VeloDB…) never reach the user.
#
# How the app's functions end up writing to the private copy:
#   the app's module-level `S` is a SessionProxy. On the Streamlit thread it is
#   st.session_state; on a worker thread it is that job's StagedState.

from __future__ import annotations

import copy
import threading
import time
import traceback
import uuid
from typing import Any, Callable, Iterable

import streamlit as st

from trade_decision.session_store import STORE


# ─────────────────────────── user-facing steps ───────────────────────────
# Internal stage            -> what the user sees
#   analyzer / classifier   -> understand
#   flow builder / tagger   -> plan
#   memory / persona answer -> profile
#   text2sql / VeloDB / HS  -> trade
#   sonar web search        -> web
#   connector combine       -> write
STEP_LABELS = {
    "understand": "Understanding your question",
    "resume":     "Applying your choice",
    "plan":       "Breaking it into steps",
    "profile":    "Checking your company profile",
    "trade":      "Pulling trade data",
    "web":        "Checking the web",
    "write":      "Writing the answer",
}

# order route steps are slotted in between "plan" and "write"
_ROUTE_ORDER = ["profile", "trade", "web"]

TEMP_ENGINE_PREFIX = "exira:uijob:"


class Cancelled(BaseException):
    """Raised inside a worker at the next checkpoint after Stop.

    BaseException on purpose: the app's handlers catch Exception and would
    otherwise turn a stop into an "Error: …" turn.
    """


# ─────────────────────────── state plumbing ───────────────────────────

class StagedState(dict):
    """A plain dict with attribute access, standing in for st.session_state."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        self[name] = value

    def __delattr__(self, name):
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None


_TLS = threading.local()


def _target():
    state = getattr(_TLS, "state", None)
    return st.session_state if state is None else state


class SessionProxy:
    """`S` for the app: session_state on the UI thread, the job's copy in a worker."""

    def __getattr__(self, name):
        return getattr(_target(), name)

    def __setattr__(self, name, value):
        setattr(_target(), name, value)

    def __delattr__(self, name):
        delattr(_target(), name)

    def __getitem__(self, key):
        return _target()[key]

    def __setitem__(self, key, value):
        _target()[key] = value

    def __delitem__(self, key):
        del _target()[key]

    def __contains__(self, key):
        return key in _target()

    def __iter__(self):
        return iter(list(_target().keys()))

    def get(self, key, default=None):
        return _target().get(key, default)

    def setdefault(self, key, default=None):
        return _target().setdefault(key, default)

    def keys(self):
        return _target().keys()

    def pop(self, key, *default):
        return _target().pop(key, *default)


def in_worker() -> bool:
    return getattr(_TLS, "job", None) is not None


def current_job() -> "Job | None":
    return getattr(_TLS, "job", None)


# ─────────────────────────── the job ───────────────────────────

class Job:
    """One question in flight. Lives in st.session_state["ui_job"]."""

    def __init__(self, text: str, *, from_list: bool, push_user: bool, kind: str):
        self.id = uuid.uuid4().hex[:8]
        self.text = text
        self.from_list = from_list
        self.push_user = push_user
        self.kind = kind                  # "question" | "answer" (HS pick / clarification)
        self.status = "running"           # running | done | failed
        self.cancel = threading.Event()
        self.started_at = time.time()
        self.finished_at: float | None = None
        self.error = ""

        first = ["resume"] if kind == "answer" else ["understand", "plan"]
        self.steps: list[str] = first + ["write"]
        self.current: str = self.steps[0]
        self.done: set[str] = set()
        self.counts: dict[str, int] = {}
        self.totals: dict[str, int] = {}

        self.state: StagedState | None = None
        self.real_sid: str | None = None
        self.temp_sid: str | None = None
        self.deferred: list[tuple[Callable, tuple, dict]] = []
        self.warnings: list[str] = []
        self.thread: threading.Thread | None = None

    # ---- progress ----

    def elapsed(self) -> float:
        return (self.finished_at or time.time()) - self.started_at

    def view(self) -> list[dict]:
        """[{key, label, state}] where state is done | current | pending."""
        out = []
        for key in self.steps:
            label = STEP_LABELS.get(key, key)
            total = self.totals.get(key, 0)
            if total > 1:
                n = min(max(self.counts.get(key, 0), 1), total)
                label = f"{label} · part {n} of {total}"
            if key in self.done:
                state = "done"
            elif key == self.current and self.status == "running":
                state = "current"
            else:
                state = "pending"
            out.append({"key": key, "label": label, "state": state})
        return out


def step(key: str) -> None:
    """Move the running job's checklist to `key`. No-op on the UI thread.

    Also the cancellation checkpoint: raises Cancelled after Stop.
    """
    job = current_job()
    if job is None:
        return
    if job.cancel.is_set():
        raise Cancelled()
    if key not in job.steps:
        # slot route steps before "write", in a stable order
        insert_at = job.steps.index("write") if "write" in job.steps else len(job.steps)
        if key in _ROUTE_ORDER:
            for later in _ROUTE_ORDER[_ROUTE_ORDER.index(key) + 1:]:
                if later in job.steps:
                    insert_at = min(insert_at, job.steps.index(later))
        job.steps.insert(insert_at, key)
    idx = job.steps.index(key)
    job.done.update(job.steps[:idx])
    job.done.discard(key)
    job.current = key
    job.counts[key] = job.counts.get(key, 0) + 1


def plan_steps(routes: Iterable[str]) -> None:
    """Called once the question is split: show only the sources it will use."""
    job = current_job()
    if job is None:
        return
    routes = [str(r or "TRADE").upper() for r in routes]
    wanted = {"PERSONAL": "profile", "TRADE": "trade", "WEB": "web"}
    totals: dict[str, int] = {}
    for r in routes:
        key = wanted.get(r, "trade")
        totals[key] = totals.get(key, 0) + 1
    base = [k for k in job.steps if k not in _ROUTE_ORDER and k != "write"]
    job.steps = base + [k for k in _ROUTE_ORDER if k in totals] + ["write"]
    job.totals = totals


def checkpoint() -> None:
    job = current_job()
    if job is not None and job.cancel.is_set():
        raise Cancelled()


def persist(fn: Callable, *args, **kwargs):
    """Run a DB write now on the UI thread, or after commit inside a worker."""
    job = current_job()
    if job is None:
        return fn(*args, **kwargs)
    job.deferred.append((fn, args, kwargs))
    return None


def warn(message: str) -> None:
    """st.warning on the UI thread; collected and shown after commit in a worker."""
    job = current_job()
    if job is None:
        st.warning(message)
    else:
        job.warnings.append(message)


# ─────────────────────────── engine fork ───────────────────────────

def _fork_engine(sid: str | None) -> str | None:
    if not sid:
        return None
    state = STORE.load(sid)
    if state is None:
        return None
    temp = f"{TEMP_ENGINE_PREFIX}{uuid.uuid4().hex}"
    STORE.save(temp, copy.deepcopy(state))
    return temp


def _merge_engine(job: Job) -> None:
    if not (job.temp_sid and job.real_sid):
        return
    state = STORE.load(job.temp_sid)
    if state is not None:
        with STORE.lock(job.real_sid):
            STORE.save(job.real_sid, state)
    _drop_engine(job)


def _drop_engine(job: Job) -> None:
    if job.temp_sid:
        try:
            STORE.delete(job.temp_sid)
        except Exception as exc:
            print(f"[question_runner] could not drop temp engine {job.temp_sid}: {exc}")


# ─────────────────────────── start / commit / stop ───────────────────────────

def _stage(keys: Iterable[str], shallow: Iterable[str]) -> StagedState:
    shallow = set(shallow)
    staged = StagedState()
    ss = st.session_state
    for k in keys:
        if k not in ss:
            continue
        value = ss[k]
        if k in shallow and isinstance(value, list):
            staged[k] = list(value)
            continue
        try:
            staged[k] = copy.deepcopy(value)
        except Exception as exc:
            print(f"[question_runner] could not copy state key {k!r} ({exc}); sharing it")
            staged[k] = value
    return staged


def start(job: Job, run: Callable[[Job], None], *, keys: Iterable[str],
          shallow: Iterable[str] = ()) -> Job:
    """Snapshot state, fork the engine session, run `run(job)` in a thread."""
    job.state = _stage(keys, shallow)
    job.real_sid = job.state.get("sid")
    job.temp_sid = _fork_engine(job.real_sid)
    if job.temp_sid:
        job.state["sid"] = job.temp_sid

    def _body():
        _TLS.state = job.state
        _TLS.job = job
        try:
            run(job)
            if job.cancel.is_set():
                raise Cancelled()
            job.done.update(job.steps)
            job.status = "done"
        except Cancelled:
            job.status = "failed"
            job.error = "stopped"
        except Exception as exc:
            traceback.print_exc()
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished_at = time.time()
            if job.cancel.is_set():
                _drop_engine(job)
            _TLS.state = None
            _TLS.job = None

    job.thread = threading.Thread(target=_body, name=f"exira-q-{job.id}", daemon=True)
    job.thread.start()
    return job


def _changed(a: Any, b: Any) -> bool:
    if a is b:
        return False
    try:
        return bool(a != b)
    except Exception:
        return True


def commit(job: Job, *, keys: Iterable[str]) -> None:
    """Fold a finished run back into st.session_state (UI thread only)."""
    staged = job.state or StagedState()
    staged["sid"] = job.real_sid if job.real_sid else staged.get("sid")
    _merge_engine(job)

    ss = st.session_state
    for k in keys:
        if k in staged and (k not in ss or _changed(staged[k], ss[k])):
            ss[k] = staged[k]

    for fn, args, kwargs in job.deferred:
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            print(f"[question_runner] deferred write {getattr(fn, '__name__', fn)} failed: {exc}")
            job.warnings.append(f"Saving failed: {exc}")


def stop(job: Job) -> None:
    """Throw the run away. The thread stops at its next checkpoint."""
    job.cancel.set()
    _drop_engine(job)