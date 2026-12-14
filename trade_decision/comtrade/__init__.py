"""COMTRADE route: text2sql over UN Comtrade country-level goods trade. See comtrade_tool.py.

    from trade_decision import comtrade
    comtrade.send(sid, question)        # stateful turn (session["comtrade"])
    comtrade.confirm(sid, "proceed")    # run the query waiting for confirmation
    comtrade.run(question)              # stateless pipeline (thinking layer)
"""

from trade_decision.comtrade.comtrade_prompts.comtrade_prompts_all import (
    PROMPT_A_SKELETON_BIBLE as COMTRADE_SKELETON_BIBLE,
)
from trade_decision.comtrade.comtrade_tool import (
    clarification_pending,
    confirm,
    confirmation_pending,
    last_trace,
    reset,
    run,
    send,
)

__all__ = [
    "COMTRADE_SKELETON_BIBLE",
    "clarification_pending",
    "confirm",
    "confirmation_pending",
    "last_trace",
    "reset",
    "run",
    "send",
]
