"""HS layer: product -> HS codes, once per TRADE question, above the three trade routes.

    from hs_layer import resolve_flow, apply_picker_answer, for_route, comtrade_contract, thinking_note

See hs_layer/hs_layer.py for the flow and hs_layer/hs_resolver.py for the ladder.
"""

from hs_layer.hs_layer import (
    apply_picker_answer,
    comtrade_contract,
    decider_summary,
    for_route,
    has_scope,
    no_un_figures,
    read_pick_reply,
    resolve_flow,
    strip_contract,
    sub_question,
    thinking_note,
    thinking_products,
    truncate_for_comtrade,
    what_was_assumed,
)

__all__ = [
    "apply_picker_answer",
    "comtrade_contract",
    "decider_summary",
    "for_route",
    "has_scope",
    "no_un_figures",
    "read_pick_reply",
    "resolve_flow",
    "strip_contract",
    "sub_question",
    "thinking_note",
    "thinking_products",
    "truncate_for_comtrade",
    "what_was_assumed",
]
