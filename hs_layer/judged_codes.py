# hs_layer/judged_codes.py
"""
The HS codes of a product stay the same from chat to chat.

Why
    The AI decides which codes are the product, and it doesn't always decide the same. "Spices" was 0904
    and 0910 in one chat and only 0910 in the next one, so the same question had two answers.

What happens now
    The codes that were found for a product in the records of all companies are kept for every chat, in the
    store of the sessions. The next question about this product takes them from there. That also saves a
    search in the database and a call to the AI.

    Only the codes of a market are kept, never those of a user's own trade. A word with several meanings
    ("apple") isn't kept either: there the question decides.

Public API
    find(store, about)              -> what was kept, None when there is nothing
    keep(store, about, judged)      -> keeps it, unless another chat was faster
    about: everything that the codes depend on. When one part changes, they are found again.

Env
    HS_KEEP_FOR_ALL_CHATS   (default: 1)    0 = every chat finds the codes itself, as before
    They are kept for ENGINE_SESSION_TTL_SECONDS (7 days).
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, Optional, Sequence

KEEP_FOR_ALL_CHATS = (os.getenv("HS_KEEP_FOR_ALL_CHATS") or "1").strip() != "0"


def _key(about: Sequence[Any]) -> str:
    return "hs_codes:" + hashlib.sha256("|".join(map(str, about)).encode("utf-8")).hexdigest()


def find(store: Any, about: Sequence[Any]) -> Optional[Dict[str, Any]]:
    if store is None or not KEEP_FOR_ALL_CHATS:
        return None
    try:
        return store.load(_key(about))
    except Exception as exc:  # without the store, the codes are found as before
        print(f"[HS_LAYER] kept codes not read: {type(exc).__name__}: {exc}")
        return None


def keep(store: Any, about: Sequence[Any], judged: Dict[str, Any]) -> None:
    if store is None or not KEEP_FOR_ALL_CHATS:
        return
    try:
        if not store.exists(_key(about)):
            store.save(_key(about), judged)
    except Exception as exc:
        print(f"[HS_LAYER] codes not kept: {type(exc).__name__}: {exc}")
