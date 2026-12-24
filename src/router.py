# router.py
import re
import json
from engine_adapter import ENGINE, HS2_DOMAIN_MAP
from hs_memory import collect_hs_from_memory
from persona.tweaked_exira import build_and_save_persona, load_persona, persona_to_text
from summarizer.session_summarizer import query_summary
from summarizer.classifier import classify_query, tag_flow
from summarizer.analyzer import resolve_query
from summarizer.question_flow_builder import build_flow
from summarizer.connector import FlowRun
from summarizer.web_search import web_search, as_context
from summarizer.memory_answer import answer_from_memory
from summarizer.clarify import options_from, answers_question, rejection_message
from summarizer.answer_recall import summarise_answers, capture
from summarizer.hs_scope_recall import answer_hs_scope_recall
from summarizer.captured_response_memory import compact_captured_responses
from trade_decision.trade_decision_orchestrator import attach_trade_decisions
from trade_decision.trade_mini_connector import execute_trade_parent
from trade_decision.thinking.thinking_master import run as thinking_run
from trade_decision import comtrade as COMTRADE
import hs_layer as HS
from database import info_database as db
from currency.currency_resolver import (
    resolve_currency_context,
    resolve_request_currency_context,
    rewrite_query_to_usd,
    convert_engine_response_for_user,
    convert_result_for_user,
    currency_trace,
)

MAX_SESSION_QUERIES = 5
HISTORY_LIMIT = 12

EXIT_WORDS = {"exit", "quit"}

YES = {"y", "yes", "ok", "proceed", "run"}





# ───────────────────────── memory ─────────────────────────



def build_memory(user_product_info, old_session, append_queries, persona, answers=None) -> dict:

    return {

        "user_product_info": user_product_info or "",

        "old_session_summary": old_session or "",

        "current_session_queries": append_queries[-MAX_SESSION_QUERIES:],

        "persona": persona_to_text(persona) if persona else "",

        "captured_responses": compact_captured_responses(answers),

    }





MULTI_MARKERS = (" and also", " also ", " then ", " as well as",

                 " additionally", " besides that", " after that")





def looks_multi(text: str) -> bool:

    """Cheap guard: does this resolved query hold more than one ask?"""

    low = f" {(text or '').lower()} "

    if any(m in low for m in MULTI_MARKERS):

        return True

    if low.count("?") > 1:

        return True

    return len([s for s in low.split(".") if s.strip()]) > 2





RESOLVED_CHARS = 600





def memory_entry(text: str, sent: str) -> str:

    """What goes into current_session_queries: the user's own words only."""

    return (text or "").strip()





# ───────────────────────── console io ─────────────────────────



def collect_text(resp: dict) -> str:

    """Everything Exira said in one response, as plain text for the history."""

    return "\n".join(

        m["content"] for m in resp.get("messages", [])

        if m.get("type") in ("answer", "clarification") and m.get("content")

    ).strip()





def trade_succeeded(resp: dict) -> bool:

    """True only when the engine actually returned rows."""

    for m in resp.get("messages", []):

        if m.get("type") != "answer":

            continue

        data = m.get("data") or {}

        stage = (data.get("meta") or {}).get("stage")

        if stage and stage != "success":

            return False

        if data.get("error"):

            return False

        if (data.get("meta") or {}).get("data_status") in {"NO_DATA", "UNKNOWN"}:
            return False
        if (data.get("meta") or {}).get("data_status") == "INSUFFICIENT_HISTORY":
            return True
        if "rows" in data:

            return bool(data.get("rows"))

    return True





def render(resp: dict) -> list[str]:

    """Print engine messages, return the selectable options it offered."""

    messages = resp.get("messages", [])

    # the domain clarification text already lists the options, so don't echo them twice

    has_selector = any(m.get("type") == "domain_selector" for m in messages)



    options = []

    for m in messages:

        kind = m.get("type")

        if kind == "domain_selector":

            continue

        if kind in ("answer", "clarification"):

            print(f"\n{m['content']}\n")

        elif kind == "confirm":

            print(f"\nRun this?\n  {m['data']['resolved_query']}")

        elif kind == "followup":

            items = m["data"]["items"]

            if not has_selector:

                print(f"\n{m['content']}")

                for i, q in enumerate(items, 1):

                    print(f"  {i}. {q}")

            options = items

    return options





def read_input(options: list[str], selecting: bool) -> tuple[str, bool]:

    """Returns (text, picked_from_list)."""

    prompt = "\nSelect> " if selecting else "\nQuery> "

    raw = input(prompt).strip()

    if raw.isdigit() and options and 1 <= int(raw) <= len(options):

        picked = options[int(raw) - 1]

        print(f"-> {picked}")

        return picked, True

    return raw, False





# ───────────────────────── scope selection ─────────────────────────



def is_hs_digits(text: str) -> bool:

    return bool(re.fullmatch(r"\d{2,10}", re.sub(r"[.\-\s]", "", text or "")))





def clean_hs(text: str) -> str:

    return re.sub(r"[.\-\s]", "", text or "")





def enter_scope_manually() -> str | None:

    """Accepts an HS code OR a product name. Returns the raw choice, or None to quit."""

    raw = input("Enter an HS code (digits) or a product name, or 'exit': ").strip()

    if not raw or raw.lower() in EXIT_WORDS:

        return None

    return clean_hs(raw) if is_hs_digits(raw) else raw





def choose_scope(candidates: list[dict]) -> str | None:

    """None found -> ask. One found -> use it. Several -> pick, or type a code/product."""

    if not candidates:

        return enter_scope_manually()



    if len(candidates) == 1:

        pick = candidates[0]

        print(f"Using HS {pick['code']} - {pick['domain']} (from your profile).")

        return pick["code"]



    print("\nHS codes from your profile:")

    for i, c in enumerate(candidates, 1):

        print(f"  {i}. HS {c['code']} - {c['domain']}")

    print("  0. None of these - enter a different HS code or a product name")



    while True:

        raw = input("Select> ").strip()

        if not raw or raw.lower() in EXIT_WORDS:

            return None

        if raw == "0":

            return enter_scope_manually()

        if raw.isdigit() and 1 <= int(raw) <= len(candidates):

            return candidates[int(raw) - 1]["code"]

        # anything else: treat as an HS code or a product name

        return clean_hs(raw) if is_hs_digits(raw) else raw





def ask_scope_shift(current_label: str, candidates: list[dict]) -> str | None:

    """After a completed query. Enter keeps the scope, 'c' changes it.



    Returns the new choice, "" to keep, or None to quit.

    """

    raw = input(f"\n[{current_label or 'no scope yet'}] Enter to continue, 'c' to change scope: ").strip().lower()

    if raw in EXIT_WORDS:

        return None

    if raw != "c":

        return ""

    picked = choose_scope(candidates)

    return "" if picked is None else picked





def remember_hs(candidates: list[dict], code: str) -> None:

    """Add a manually typed HS code to the list so it's offered next time."""

    if not is_hs_digits(code):

        return

    if any(c["code"] == code for c in candidates):

        return

    candidates.append({

        "code": code,

        "domain": HS2_DOMAIN_MAP.get(code[:2].zfill(2), "Unknown / Other"),

        "source": "current_session",

    })

    candidates.sort(key=lambda x: x["code"])





def starter_followups(hs_code: str) -> list[str]:

    return [

        f"Who are the top buyers of HS {hs_code} in the last 24 months?",

        f"Which countries are showing increasing demand for HS {hs_code} in the last 24 months?",

        f"Which month does demand for HS {hs_code} usually peak over the last 36 months?",

    ]





# ───────────────────────── session ─────────────────────────



def begin_session(old_session_memory: str = "", user_product_info: str = "",

                  session_id=None) -> str | None:

    """One chat session.



    session_id keys the persona and the stored answers. Pass None to run

    without any persistence, which is useful for a quick test."""



    append_queries: list[str] = []

    persona_turns: list[dict] = []

    history: list[dict] = []          # [{"role": "USER"|"EXIRA", "content": ...}]

    # the newest answers come back from the database, so a session resumed

    # days later still knows what it already told the user

    answers: list[dict] = db.get_answers(session_id) if session_id else []

    persona = load_persona(session_id) if session_id else None



    if answers:

        print(f"\nPicking up {len(answers)} earlier answer"

              f"{'s' if len(answers) != 1 else ''} from this session.")



    memory = build_memory(user_product_info, old_session_memory, append_queries, persona, answers)

    candidates = collect_hs_from_memory(memory, HS2_DOMAIN_MAP)

    # A new session starts with no scope: the first product question sets it
    # through the normal engine flow (HS domain pick). choose_scope() is kept
    # for the mid-chat 'c' scope change.
    hs_code = None
    scope_label = ""

    sid = ENGINE.start()
    ENGINE.inject_memory(sid, memory)
    ENGINE.skip_setup(sid)

    print("\nWelcome! Ask about any product, HS code, market, buyer or supplier. "
          "There is no trade scope yet: it is set from your first product question.")
    options = []
    selecting = ENGINE.scope_pending(sid)



    # the handlers below write back here, so the loop keeps its state

    state = {
        "options": options,
        "selecting": selecting,
        "memory": memory,
        "last_trade_execution": None,
        "currency_context": {"active": False, "status": "no_conversion"},
    }



    # ─────────────── handlers the connector calls ───────────────



    def personal_handler(question: str) -> str:

        return answer_from_memory(question, state["memory"])



    def web_handler(question: str) -> str:

        print("\nLooking this up on the web...")

        return as_context(web_search(question, state["memory"]),

                          "From the web")



    def _trade_task_query(task: dict) -> str:
        """Read the executable query from a Mini Connector task."""
        return str(
            task.get("resolved_query")
            or task.get("query")
            or task.get("question")
            or task.get("text")
            or ""
        ).strip()


    def _text2sql_task_handler(task: dict) -> dict:
        """
        Execute ONE atomic Trade task through the existing Text2SQL engine.

        This preserves the current CLI behavior:
        - ENGINE.send()
        - HS-domain selection
        - clarification handling
        - confirmation handling
        - trade-success detection
        """
        question = _trade_task_query(task)
        currency_ctx = state.get("currency_context") or {}
        execution_question = rewrite_query_to_usd(question, currency_ctx)

        if not question:
            return {
                "status": "FINAL",
                "text": "",
                "ok": False,
                "pending": False,
                "needs_answer": False,
                "error": "TEXT2SQL task has an empty query.",
                "generated_questions": [],
            }

        raw_resp = ENGINE.send(
            sid,
            execution_question,
            source="resolved_dependency" if task.get("bound_product") else ("resolved_discovery" if task.get("discover_product") else ("split_task" if task.get("subquery_id") else None)),
            hs_scope=HS.for_route(task.get("hs_scope"), "TEXT2SQL") or {"products": [], "hs_only": []},
        )
        resp = convert_engine_response_for_user(raw_resp, currency_ctx)

        state["options"] = (
            render(resp)
            or state["options"]
        )

        state["selecting"] = (
            ENGINE.scope_pending(sid)
        )

        if state["selecting"]:
            return {
                "status": "FINAL",
                "text": collect_text(resp),
                "ok": False,
                "pending": True,
                "needs_answer": False,
                "generated_questions": [],
            }

        # ----------------------------------------------------
        # Existing CLI clarification behavior
        # ----------------------------------------------------

        if ENGINE.clarification_pending(sid):
            asked = collect_text(resp)

            opts = (
                options_from(asked)
                or state["options"][:3]
            )

            if opts:
                print(f"\n{asked}\n")

                for i, option in enumerate(
                    opts,
                    1,
                ):
                    print(
                        f"  {i}. {option}"
                    )

                print(
                    "  or type your own answer"
                )

                try:
                    reply = input(
                        "Answer> "
                    ).strip()

                except (
                    EOFError,
                    KeyboardInterrupt,
                ):
                    reply = ""

                if (
                    reply.isdigit()
                    and 1
                    <= int(reply)
                    <= len(opts)
                ):
                    chosen = opts[
                        int(reply) - 1
                    ]

                elif reply:
                    verdict = (
                        answers_question(
                            asked,
                            reply,
                        )
                    )

                    if verdict["ok"]:
                        chosen = reply

                    else:
                        return {"status":"FINAL","text":"Clarification could not be verified.","ok":False,"error":"UNRESOLVED_CLARIFICATION"}

                else:
                    return {"status":"FINAL","text":"Clarification was not supplied.","ok":False,"error":"UNRESOLVED_CLARIFICATION"}

                print(
                    f"-> {chosen}"
                )

                raw_resp = ENGINE.send(
                    sid,
                    rewrite_query_to_usd(chosen, currency_ctx),
                )
                resp = convert_engine_response_for_user(raw_resp, currency_ctx)

                state["options"] = (
                    render(resp)
                    or state["options"]
                )

                state["selecting"] = (
                    ENGINE.scope_pending(
                        sid
                    )
                )

                if state[
                    "selecting"
                ]:
                    return {
                        "status": "FINAL",
                        "text": collect_text(
                            resp
                        ),
                        "ok": False,
                        "pending": True,
                        "needs_answer": False,
                        "generated_questions": [],
                    }

        said = collect_text(resp)
        last_raw = raw_resp

        # ----------------------------------------------------
        # Existing confirmation behavior
        # ----------------------------------------------------

        if (
            resp.get("state")
            == "AWAITING_CONFIRMATION"
        ):
            if (
                input(
                    "Proceed? (y/n): "
                )
                .strip()
                .lower()
                in YES
            ):
                done_raw = ENGINE.confirm(
                    sid,
                    "proceed",
                )

            else:
                done_raw = ENGINE.confirm(
                    sid,
                    "cancel",
                )

            done = convert_engine_response_for_user(done_raw, currency_ctx)
            state["options"] = (
                render(done)
                or state["options"]
            )

            said = (
                collect_text(done)
                or said
            )

            last_raw = done_raw

        return {
            "status": "FINAL",
            "text": said,
            "ok": trade_succeeded(last_raw),
            "pending": False,
            "needs_answer": False,
            "data": resp if raw_resp is last_raw else convert_engine_response_for_user(last_raw, currency_ctx),
            "generated_questions": [],
        }


    def _comtrade_task_handler(task: dict) -> dict:
        """
        COMTRADE executor (CLI): one atomic Trade task on UN Comtrade country data.

        Same behaviour as the CLI Text2SQL handler: a clarification is asked once
        here, then Proceed? (y/n) before the query runs.
        """
        question = _trade_task_query(task)
        if not question:
            return {"status": "FINAL", "text": "", "ok": False, "pending": False,
                    "needs_answer": False, "error": "COMTRADE task has an empty query.",
                    "generated_questions": []}

        resp = COMTRADE.send(sid, question, source="resolved_dependency" if task.get("bound_product") else ("split_task" if task.get("subquery_id") else None), hs_contract=HS.comtrade_contract(task.get("hs_scope")))
        if resp.get("error"):
            return {"status": "FINAL", "text": "", "ok": False, "pending": False,
                    "needs_answer": False, "error": str(resp["error"]),
                    "generated_questions": []}
        state["options"] = render(resp) or state["options"]

        if COMTRADE.clarification_pending(sid):
            asked = collect_text(resp)
            opts = options_from(asked) or state["options"][:3]
            if opts:
                print(f"\n{asked}\n")
                for i, option in enumerate(opts, 1):
                    print(f"  {i}. {option}")
                print("  or type your own answer")
                try:
                    reply = input("Answer> ").strip()
                except (EOFError, KeyboardInterrupt):
                    reply = ""
                if reply.isdigit() and 1 <= int(reply) <= len(opts):
                    chosen = opts[int(reply) - 1]
                elif reply:
                    verdict = answers_question(asked, reply)
                    if not verdict["ok"]:
                        return {"status":"FINAL","text":"Clarification could not be verified.","ok":False,"error":"UNRESOLVED_CLARIFICATION"}
                    chosen = reply
                else:
                    return {"status":"FINAL","text":"Clarification was not supplied.","ok":False,"error":"UNRESOLVED_CLARIFICATION"}
                print(f"-> {chosen}")
                resp = COMTRADE.send(sid, chosen)
                state["options"] = render(resp) or state["options"]

        said = collect_text(resp)
        last = resp
        if resp.get("state") == "AWAITING_CONFIRMATION":
            decision = "proceed" if input("Proceed? (y/n): ").strip().lower() in YES else "cancel"
            last = COMTRADE.confirm(sid, decision)
            state["options"] = render(last) or state["options"]
            said = collect_text(last) or said

        trace = next((m.get("data") for m in reversed(last.get("messages") or [])
                      if m.get("type") == "answer" and isinstance(m.get("data"), dict)), None)
        return {
            "status": "FINAL",
            "text": said,
            "ok": bool(trace) and (trace.get("meta") or {}).get("stage") == "success" and trade_succeeded(last),
            "pending": False,
            "needs_answer": False,
            "data": trace,
            "generated_questions": [],
        }


    def _thinking_task_handler(
        task: dict,
    ) -> dict:
        """
        THINKING executor: runs the Thinking Layer for one trade task.

            Decision Layer -> Mini Connector -> Trade Router -> HERE
                -> trade_decision.thinking.thinking_master.run(query, engine_id, dependency_answers)

        The thinking master runs its own sub-question loop (max 5) and returns
        a final answer, so this always returns status FINAL.
        """

        query = _trade_task_query(
            task
        )
        currency_ctx = state.get("currency_context") or {}
        execution_query = rewrite_query_to_usd(query, currency_ctx)

        dependency_answers = (
            task.get(
                "dependency_answers"
            )
            or {}
        )

        # HS codes come from the HS layer above the routes, as a note for the master.
        hs_note = HS.thinking_note(task.get("hs_scope"))
        if hs_note:
            execution_query = f"{execution_query}\n\n{hs_note}"
            print("[HS LAYER · THINKING]", hs_note)

        final_raw = thinking_run(
            execution_query,
            sid,
            dependency_answers=dependency_answers,
        )
        final = convert_result_for_user(final_raw, currency_ctx)

        print("\n========== THINKING LAYER ==========")
        for step in final.get("steps") or []:
            print(
                f"  step {step['n']} [{step['tool']}] {step['status']}: "
                f"{step['sub_question']}"
            )
        print(
            f"  stopped: {final.get('stopped_reason')}  "
            f"({final.get('seconds')}s)"
        )
        if final.get("error"):
            print(f"  error: {final['error']}")
        print("====================================\n")

        state.setdefault(
            "thinking_results",
            [],
        ).append(
            {
                "task_id": (
                    task.get("task_id")
                    or task.get("id")
                ),
                **final,
            }
        )

        # answered = any(
        #     step.get("status") == "ok"
        #     for step in final.get("steps") or []
        # )
        answered = any(
        step.get("status") == "ok"
        for step in final.get("steps") or []) or (
        not final.get("steps")
        and bool(dependency_answers)
        and not final.get("error")
        )

        return {
            "status": "FINAL",
            "answer": final.get("text", ""),
            "ok": bool(
                final.get("text")
            ) and answered,
            "data": {
                "thinking": True,
                "charts": final.get("charts") or [],
                "sources": final.get("sources") or [],
                "steps": final.get("steps") or [],
                "stopped_reason": final.get("stopped_reason"),
            },
            "error": final.get("error") or "",
            "generated_questions": [],
        }

    def trade_handler(
        question: str,
        node: dict = None,
    ) -> dict:
        """
        Execute one outer TRADE parent through the Trade Mini Connector.

        Flow:
            FlowRun
                -> trade_handler(question, node)
                -> execute_trade_parent(...)
                -> trade_router.py
                   -> TEXT2SQL
                   -> THINKING
        """

        # HS resolution layer: tell the engine where this node's products came from.
        ENGINE.set_hs_context(
            sid,
            node.get("hs_context") if isinstance(node, dict) else {},
        )

        # ----------------------------------------------------
        # Backward-compatible fallback
        # ----------------------------------------------------

        if not isinstance(
            node,
            dict,
        ):
            return _text2sql_task_handler(
                {
                    "task_id":
                        "legacy-trade",
                    "id":
                        "legacy-trade",
                    "query":
                        question,
                    "text":
                        question,
                    "route":
                        "TRADE",
                    "trade_executor":
                        "TEXT2SQL",
                }
            )

        decision = node.get(
            "trade_decision"
        )

        if not isinstance(
            decision,
            dict,
        ):
            return _text2sql_task_handler(
                {
                    **node,
                    "query":
                        question,
                    "text":
                        question,
                    "resolved_query":
                        question,
                    "trade_executor":
                        "TEXT2SQL",
                }
            )

        # ----------------------------------------------------
        # Preserve FlowRun's rewritten runtime question.
        # ----------------------------------------------------

        runtime_node = dict(
            node
        )

        runtime_node[
            "resolved_query"
        ] = question

        runtime_node[
            "query"
        ] = question

        runtime_node[
            "text"
        ] = question

        # ----------------------------------------------------
        # Mini Connector
        # ----------------------------------------------------

        result = execute_trade_parent(
            parent_node=
                runtime_node,
            text2sql_handler=
                _text2sql_task_handler,
            thinking_handler=
                _thinking_task_handler,
            comtrade_handler=
                _comtrade_task_handler,
        )

        state[
            "last_trade_execution"
        ] = result

        print(
            "\n"
            "===== TRADE MINI CONNECTOR RESULT ====="
        )

        print(
            json.dumps(
                result,
                indent=2,
                ensure_ascii=False,
                default=str,
            )
        )

        print(
            "======================================="
            "\n"
        )

        return {
            "text": str(
                result.get(
                    "text",
                    "",
                )
                or ""
            ).strip(),

            "ok": bool(
                result.get(
                    "ok",
                    False,
                )
            ),

            "pending": bool(
                result.get(
                    "pending",
                    False,
                )
            ),

            "needs_answer": bool(
                result.get(
                    "needs_answer",
                    False,
                )
            ),

            "trade_execution":
                result,
        }


    handlers = {"personal": personal_handler,

                "trade": trade_handler,

                "web": web_handler}



    def run_flow(question: str, current_message: str | None = None) -> str:
        """
        Build, classify, apply the Trade Decision Layer, then walk the flow.

        PERSONAL and WEB nodes remain unchanged.
        TRADE nodes receive a trade_decision before FlowRun starts.
        """
        state["last_trade_execution"] = None
        state["thinking_results"] = []

        flow = tag_flow(
            build_flow(question, state["memory"]),
            state["memory"],
        )

        has_trade = any((n.get("route") or "TRADE") == "TRADE" for n in flow.get("questions", []))
        currency_ctx = (
            resolve_request_currency_context(
                current_message=current_message or question,
                resolved_query=question,
                memory=state["memory"],
            )
            if has_trade
            else {"active": False, "status": "no_conversion"}
        )
        state["currency_context"] = currency_ctx
        if currency_ctx.get("status") in {"ambiguous", "error"}:
            detail = currency_ctx.get("ambiguity") or currency_ctx.get("reason") or "Currency could not be resolved safely."
            return f"I could not safely resolve the currency for this trade query. {detail} Please specify the currency name or ISO code."
        if currency_ctx.get("active"):
            print("\n===== CURRENCY RESOLVER =====")
            print(json.dumps(currency_trace(currency_ctx), indent=2, ensure_ascii=False, default=str))
            print("================================\n")

        # HS layer: once per TRADE node, above the three trade routes.
        resolved = HS.resolve_flow(flow, sid)
        while resolved["picker"]:
            pick = resolved["picker"]
            print(f"\n{pick['question']}\n")
            try:
                reply = input("Pick (number, domain or HS codes)> ").strip()
            except (EOFError, KeyboardInterrupt):
                reply = "1"
            HS.apply_picker_answer(resolved["flow"], sid, pick, reply or "1")
            resolved = HS.resolve_flow(resolved["flow"], sid)
        flow = resolved["flow"]

        # NEW: TRADE -> TEXT2SQL / COMTRADE / THINKING / SPLIT decision.
        # This stage only annotates TRADE parent nodes.
        flow = attach_trade_decisions(flow)

        print("\n===== FLOW AFTER TRADE DECISION =====")
        print(json.dumps(flow, indent=2, ensure_ascii=False, default=str))
        print("=====================================\n")

        run = FlowRun(
            flow,
            state["memory"],
            handlers,
            original_question=question,
        )
        out = run.start()

        while out["status"] == "needs_hs_pick":
            pick, _ = read_input(state["options"], True)

            if not pick or pick.lower() in EXIT_WORDS:
                return "Stopped there — no HS scope was chosen."

            raw_resp = ENGINE.send(sid, pick)
            resp = convert_engine_response_for_user(raw_resp, state.get("currency_context") or {})
            state["options"] = render(resp) or state["options"]
            state["selecting"] = ENGINE.scope_pending(sid)

            if state["selecting"]:
                continue

            out = run.resume()

        return out["answer"]

    # ─────────────── the loop ───────────────

    while True:
        try:

            text, from_list = read_input(state["options"], state["selecting"])
        except (EOFError, KeyboardInterrupt):

            print()

            break



        if not text or text.lower() in EXIT_WORDS:

            break



        state["memory"] = build_memory(user_product_info, old_session_memory,

                                       append_queries, persona)

        ENGINE.inject_memory(sid, state["memory"])



        if state["selecting"]:

            # this turn is an HS domain pick, not a question

            try:

                raw_resp = ENGINE.send(sid, text)
                resp = convert_engine_response_for_user(raw_resp, state.get("currency_context") or {})

                state["options"] = render(resp) or state["options"]

                state["selecting"] = ENGINE.scope_pending(sid)

            except Exception as exc:

                print(f"  error: {exc}\n")

            continue



        try:

            if from_list:
                # Suggested questions are already standalone, but they must still
                # pass through Flow Builder -> Classifier -> Decision Layer.
                sent = text
                answer = run_flow(sent, current_message=text)

                if state["selecting"]:
                    if answer:
                        history.append({"role": "USER", "content": text})
                        history.append({"role": "EXIRA", "content": answer})
                    continue

            else:

                # ---- deterministic HS-scope recall ----
                state["memory"]["hs_cache"] = ENGINE.hs_cache(sid)
                hs_recall = answer_hs_scope_recall(
                    text,
                    current_scope=ENGINE.current_scope(sid),
                    hs_cache=state["memory"].get("hs_cache") or {},
                    recent_questions=append_queries,
                    captured_responses=answers,
                )
                if hs_recall is not None:
                    answer = hs_recall
                    print(f"\n{answer}\n")
                    history.append({"role": "USER", "content": text})
                    history.append({"role": "EXIRA", "content": answer})
                    history = history[-HISTORY_LIMIT:]
                    continue

                # ---- resolve, then split, tag and walk ----

                resolution = resolve_query(text, history, state["memory"])



                if resolution["blocked"]:

                    print(f"\n{resolution['message']}\n")

                    continue



                if resolution["dropped_note"]:

                    print(f"\n{resolution['dropped_note']}")



                # asking about an answer they already have: nothing else runs

                if resolution.get("recall"):

                    answer = summarise_answers(

                        text, answers, resolution.get("recall_scope", "last"))

                    print(f"\n{answer}\n")

                    history.append({"role": "USER", "content": text})

                    history.append({"role": "EXIRA", "content": answer})

                    history = history[-HISTORY_LIMIT:]

                    continue



                sent = resolution["resolved_query"] or text



                route = classify_query(sent, state["memory"])

                if route == "PERSONAL" and not looks_multi(sent):

                    answer = answer_from_memory(sent, state["memory"])

                else:

                    answer = run_flow(sent, current_message=text)

                    if state["selecting"]:

                        history.append({"role": "USER", "content": text})

                        continue



                print(f"\n{answer}\n")



            history.append({"role": "USER", "content": text})

            if answer:

                history.append({"role": "EXIRA", "content": answer})

                capture(answers, text, answer)

                if session_id:

                    db.save_answer(session_id, text, answer)



        except Exception as exc:

            print(f"  error: {exc}\n")

            continue



        history = history[-HISTORY_LIMIT:]



        # ---- memory upkeep, only after a completed question ----

        append_queries.append(memory_entry(text, ""))

        if len(append_queries) > MAX_SESSION_QUERIES:

            append_queries = [query_summary(append_queries)[0]]



        if session_id:

            persona_turns.append({"role": "user", "content": text})

            try:

                persona = build_and_save_persona(session_id, persona_turns,

                                                 recent_turns=1, persona=persona)

            except Exception as exc:

                print(f"  persona update failed: {exc}\n")



        # ---- scope shift, only after a completed question ----

        new_choice = ask_scope_shift(scope_label, candidates)

        if new_choice is None:

            break

        if new_choice and new_choice != (hs_code or scope_label):

            if is_hs_digits(new_choice):

                hs_code = new_choice

                scope_label = f"HS {hs_code}"

                remember_hs(candidates, hs_code)

                ENGINE.set_hs(sid, hs_code)

                state["options"] = starter_followups(hs_code)

                state["selecting"] = False

                print(f"\nSwitched to HS {hs_code}. Try:")

                for i, q in enumerate(state["options"], 1):

                    print(f"  {i}. {q}")

            else:

                hs_code = None

                scope_label = new_choice

                print(f"\nSwitching to {new_choice}...")

                resp = ENGINE.send(sid, new_choice)

                state["options"] = render(resp) or state["options"]

                state["selecting"] = ENGINE.scope_pending(sid)



    if not append_queries:

        return None

    return query_summary(append_queries)[0]





# ───────────────────────── run directly ─────────────────────────

#

#   python router.py

#

# Prints the session summary instead of saving it, so you can run it freely.



if __name__ == "__main__":

    # A session row is needed, since persona and answers are keyed on it.

    db.init_db()

    USER_ID = "router_demo"



    companies = db.list_companies(USER_ID)

    if companies:

        COMPANY_ID = companies[0]["company_id"]

    else:

        COMPANY_ID = db.create_company(USER_ID, "Demo Company", "")



    sessions = db.list_sessions(COMPANY_ID)

    SESSION_ID = (
        sessions[0]["session_id"]
        if sessions
        else db.create_session(COMPANY_ID)
    )



    company = db.get_company(COMPANY_ID)

    row = db.get_session(SESSION_ID)



    print("=" * 60)

    print(f"user    : {USER_ID}")

    print(f"company : {company['company_name']} (slot {company['slot']})")

    print(f"session : slot {row['slot']}")

    print("=" * 60)



    summary = begin_session(

        old_session_memory=row["session_summary"] or "",

        user_product_info=company["company_profile"] or "",

        session_id=SESSION_ID,

    )



    if summary:

        db.save_session(SESSION_ID, session_summary=summary, ended=True)



    print("\n" + "=" * 60)

    if summary:
        print("SESSION SUMMARY (saved):\n")
        print(summary)
        print(summary)
    else:
        print("No questions were asked, so there is no summary.")
    print("=" * 60)