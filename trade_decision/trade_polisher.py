# trade_decision/trade_polisher.py
"""Trade Polisher - cleans one TRADE node's answer before it goes back to FlowRun.

Position in the flow (runs once per outer TRADE node, never per sq1/sq2):

    FlowRun._run_node (summarizer/connector.py)
        -> trade handler (ui_trade)
        -> execute_trade_parent        (trade_mini_connector.py)
             -> TEXT2SQL / COMTRADE / THINKING, DIRECT or SPLIT
        -> polish_trade_result()       <- THIS FILE
        -> FlowRun stores two versions:
               raw_answers[qid]  -> used by dependent nodes (_prepare, _hs_context)
               answers[qid]      -> used by the final connector (_combine)

The hook in FlowRun only calls this when the trade result is finished and ok:
pending HS picks, clarifications and failures (ok=False) never reach here.

If this function raises an error or returns empty text, FlowRun keeps the
original mini connector text, so a bug here cannot break an answer.

Contract:
    input   result    dict from the trade handler: text, ok, pending,
                      needs_answer, trade_execution (parts, decision_type ...)
            question  the runtime question FlowRun sent for this node
            node      the full flow node (id, route, depends_on, trade_decision)
    output  the same dict; only "text" should change. Charts are not touched.

TODO (colleague): fill PROMPT_POLISH and the body of polish_trade_result().
"""

from typing import Any, Dict


# Prompt for the Gemini polish call. Left empty on purpose.
PROMPT_POLISH = """"""


def polish_trade_result(
    result: Dict[str, Any],
    question: str,
    node: Dict[str, Any],
) -> Dict[str, Any]:
    """Polish one TRADE node's result. Currently a pass-through."""
    return result