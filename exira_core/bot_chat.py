# exira_core/bot_chat.py
"""
One-call chat for the main website: POST /chat (see api/main.py).

The website owns users, companies and the session list. It sends
user_id + company_id (+ session_id after the first call) and a message, and
gets back the answer text, charts as JSON, and any question the bot asks back.

Each chat session keeps its working state in the key-value store under
workspace id "chat-<session_id>". If that state has expired, it is rebuilt
from the database (same as resuming a session in the app).

    result = chat(user_id="u1", company_id=3, session_id=None,
                  message="Top buyers of coffee in Germany?")

Onboarding is not handled here: company_id must already exist for the user.
"""

import datetime as _dt
import decimal
import json
import re
from contextlib import contextmanager
from typing import Optional

from database import info_database as db
from exira_core import workspace as ws
from exira_core.chat import handle_message, push_turn
from exira_core.kv import KV, Busy, key
from exira_core.state import (
    S, UserError, WorkspaceNotFound, delete_workspace, load_state, new_state, save_state, use_state,
)

MESSAGE_TYPES = ("typed", "suggestion", "clarification", "hs_pick")


class ChatError(Exception):
    """A problem the caller should see, with the HTTP status to use."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ───────────────────────── workspace per chat session ─────────────────────────

def _wid(session_id: int) -> str:
    return f"chat-{session_id}"


def _start_new(user_id: str, company_id: int):
    """Fresh state: sign in, open the company, create a session. Uses S."""
    ws.login(user_id)
    try:
        ws.open_company(company_id)
    except UserError:
        raise ChatError(404, f"Company {company_id} not found for user {user_id}.")
    try:
        ws.new_session()
    except UserError as exc:
        raise ChatError(409, str(exc))
    if S.session_id is None:                       # limit hit inside begin_without_scope
        raise ChatError(409, "That company already has 10 sessions. Delete one first.")


def _rebuild(user_id: str, company_id: int, session_id: int):
    """State expired or never existed here: reopen the session from the database. Uses S."""
    row = db.get_session(session_id)
    if not row or row["user_id"] != user_id or row["company_id"] != company_id:
        raise ChatError(404, f"Session {session_id} not found for this user and company.")
    ws.login(user_id)
    ws.open_company(company_id)
    ws.resume_session(session_id)


@contextmanager
def _session(user_id: str, company_id: int, session_id: Optional[int]):
    """Lock, load (or create / rebuild), make it S, save afterwards."""
    if session_id is None:
        state = new_state()
        with use_state(state):
            _start_new(user_id, company_id)
        session_id = state["session_id"]

        with KV.lock(key("wslock", _wid(session_id))):
            with use_state(state):
                try:
                    yield state
                finally:
                    save_state(_wid(session_id), state)
        return

    wid = _wid(session_id)
    try:
        with KV.lock(key("wslock", wid)):
            try:
                state = load_state(wid)
            except WorkspaceNotFound:
                state = new_state()
                with use_state(state):
                    _rebuild(user_id, company_id, session_id)

            if state.get("userid") != user_id or state.get("company_id") != company_id:
                raise ChatError(404, f"Session {session_id} not found for this user and company.")

            state["notices"] = []
            with use_state(state):
                try:
                    yield state
                finally:
                    save_state(wid, state)
    except Busy:
        raise ChatError(409, "This session is still answering a previous message. Try again shortly.")


# ───────────────────────── response building ─────────────────────────

def _clean(value):
    """JSON-safe copy: Decimal -> float, dates -> ISO strings."""
    def default(o):
        if isinstance(o, decimal.Decimal):
            return float(o)
        if isinstance(o, (_dt.date, _dt.datetime, _dt.time)):
            return o.isoformat()
        return str(o)
    return json.loads(json.dumps(value, default=default))


def _chart(spec: dict, rows: list, source: str) -> Optional[dict]:
    spec = spec or {}
    ctype = spec.get("type") or "none"
    if ctype == "none" or not rows:
        return None
    return {
        "source": source,                              # trade | thinking
        "type": ctype,                                 # bar_chart | line_chart | pie_chart | scatter_chart | structured_table
        "title": spec.get("title"),
        "x": spec.get("x_column"),
        "y": spec.get("y_column"),
        "series": spec.get("series_column"),
        "trendline": spec.get("trendline_column"),
        "columns": spec.get("columns") or (list(rows[0].keys()) if isinstance(rows[0], dict) else []),
        "rows": rows,
    }


def _charts_from(trace: dict) -> list:
    if not isinstance(trace, dict):
        return []
    out = []
    if trace.get("charts"):                            # several trade sub-questions
        for c in trace["charts"]:
            t = c.get("trace") or {}
            ch = _chart(t.get("visualization"), t.get("rows"), "trade")
            if ch:
                ch["qid"] = c.get("qid")
                out.append(ch)
    else:
        ch = _chart(trace.get("visualization"), trace.get("rows"), "trade")
        if ch:
            out.append(ch)
    for r in trace.get("thinking") or []:
        for c in r.get("charts") or []:
            ch = _chart(c.get("visualization"), c.get("rows"), "thinking")
            if ch:
                out.append(ch)
    return out


def _thinking_from(trace: dict, debug: bool) -> list:
    if not isinstance(trace, dict):
        return []
    out = []
    for r in trace.get("thinking") or []:
        steps = []
        for s in r.get("steps") or []:
            step = {k: s.get(k) for k in ("n", "sub_question", "tool", "status", "response", "row_count", "seconds")}
            if debug:
                step.update({k: s.get(k) for k in ("why", "sql", "error", "citations")})
            steps.append(step)
        out.append({"task_id": r.get("task_id"), "query": r.get("query"),
                    "stopped_reason": r.get("stopped_reason"), "steps": steps})
    return out


def _web_from(trace: dict) -> list:
    if not isinstance(trace, dict):
        return []
    sources = []
    if isinstance(trace.get("web"), dict):
        sources += trace["web"].get("sources") or []
    for r in trace.get("thinking") or []:
        sources += r.get("sources") or []
    return sources


def _result(start: int, debug: bool) -> dict:
    """Everything the turns added since `start`, plus what the bot waits for."""
    new = S.turns[start:]
    replies = [t for t in new if t["role"] == "assistant"]
    notes = [t["content"] for t in new if t["role"] == "system"]

    answer = "\n\n".join(t["content"] for t in replies if t.get("content")).strip()
    charts, thinking, web = [], [], []
    for t in replies:
        charts += _charts_from(t.get("trace"))
        thinking += _thinking_from(t.get("trace"), debug)
        web += _web_from(t.get("trace"))

    if S.pending_clarify:
        status = "needs_clarification"
    elif S.selecting:
        status = "needs_hs_pick"
    elif replies and all(str(t.get("content", "")).startswith("Error") for t in replies):
        status = "error"
    else:
        status = "answered"

    out = {
        "session_id": S.session_id,
        "status": status,
        "answer": answer,
        "charts": charts,
        "hs_options": list(S.options or []) if status == "needs_hs_pick" else [],
        "clarification": ({"question": S.pending_clarify.get("question"),
                           "options": S.pending_clarify.get("options")}
                          if status == "needs_clarification" else None),
        "suggestions": list(S.options or []) if status == "answered" else [],
        "thinking_steps": thinking,
        "web_sources": list(dict.fromkeys(str(s) for s in web)),
        "notes": notes + [n.get("message", "") for n in (S.notices or []) if isinstance(n, dict)],
        "scope": {"label": S.scope_label, "hs_code": S.hs_code},
        "error": answer if status == "error" else None,
    }
    if debug:
        out["debug"] = {"traces": [t.get("trace") for t in replies]}
    return _clean(out)


# ───────────────────────── the call ─────────────────────────

def _send(text: str, message_type: str, hs_code: Optional[str]):
    if S.stage != "chat":
        raise ChatError(409, "This session is not open for chat.")

    if message_type == "clarification":
        if not S.pending_clarify:
            raise ChatError(400, "The bot is not waiting for a clarification in this session.")
        handle_message(text)                           # resume_clarification records the pick
        return

    if message_type == "hs_pick":
        if not S.selecting:
            raise ChatError(400, "The bot is not waiting for an HS pick in this session.")
        push_turn("user", text)
        handle_message(text)
        return

    push_turn("user", text)
    sent = text
    if hs_code and not (S.selecting or S.pending_clarify):
        sent = f"{text} (HS {hs_code})"               # explicit HS: the engine skips its picker
    handle_message(sent, from_list=(message_type == "suggestion" and not S.selecting))


def chat(user_id: str, company_id: int, message: Optional[str] = None,
         session_id: Optional[int] = None, message_type: str = "typed",
         hs_code: Optional[str] = None, end_session: bool = False, debug: bool = False) -> dict:
    user_id = (user_id or "").strip()
    message = (message or "").strip()
    message_type = (message_type or "typed").strip().lower()

    if not user_id:
        raise ChatError(400, "user_id is required.")
    if message_type not in MESSAGE_TYPES:
        raise ChatError(400, f"message_type must be one of: {', '.join(MESSAGE_TYPES)}.")
    if not message and not end_session:
        raise ChatError(400, "message is required.")
    if end_session and session_id is None:
        raise ChatError(400, "end_session needs a session_id.")
    if hs_code:
        hs_code = re.sub(r"[.\-\s]", "", str(hs_code))
        if not re.fullmatch(r"\d{2,10}", hs_code):
            raise ChatError(400, "hs_code must be 2 to 10 digits, e.g. 0901.")

    with _session(user_id, company_id, session_id) as state:
        start = len(S.turns)
        try:
            if message:
                _send(message, message_type, hs_code)
            result = _result(start, debug)
            if end_session:
                ws.end_session()
                result["status"] = "session_ended"
                result["session_summary"] = S.session_notes
        except UserError as exc:
            raise ChatError(400, str(exc))

    if end_session:
        delete_workspace(_wid(result["session_id"]))   # a later call reopens it from the database
    return result
