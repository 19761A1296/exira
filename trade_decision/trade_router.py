from __future__ import annotations

from typing import Any, Callable, Dict, Optional


VALID_EXECUTORS = {
    "TEXT2SQL",
    "COMTRADE",
    "THINKING",
}


def route_trade_task(
    task: Dict[str, Any],
    text2sql_handler: Callable,
    thinking_handler: Callable,
    comtrade_handler: Optional[Callable] = None,
) -> Dict[str, Any]:
    """
    Route ONE atomic TRADE task.

    The task is already classified by the Decision Layer.

    This function does not decide anything.
    It only dispatches:

        TEXT2SQL  -> text2sql_handler(task)   (shipment data)
        COMTRADE  -> comtrade_handler(task)   (UN Comtrade country data)
        THINKING  -> thinking_handler(task)
    """

    executor = str(
        task.get(
            "trade_executor",
            "",
        )
    ).upper().strip()

    if executor not in VALID_EXECUTORS:
        raise ValueError(
            f"Invalid trade executor: "
            f"{executor!r}"
        )

    handlers = {
        "TEXT2SQL": text2sql_handler,
        "COMTRADE": comtrade_handler,
        "THINKING": thinking_handler,
    }

    handler = handlers[executor]

    if handler is None:
        raise RuntimeError(
            f"{executor} handler is not configured."
        )

    return handler(
        task
    )
