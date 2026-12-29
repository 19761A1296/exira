# app_ui_v2.py — Premium Streamlit UI for EXIRA. Does not modify any backend file.
#
# This file is a presentation-only parallel entry point built from app.py.
# Backend modules, routing, prompts, SQL logic, memory, persona and web search are untouched.
#
# Run with:  python -m streamlit run app_ui_v2.py
#
# The CLI modules (src/router.py, src/run_pipeline.py) use input(), which
# Streamlit cannot drive. This file reimplements those two loops as UI steps
# while calling the same backend functions. The onboarding wizard follows
# run_pipeline's flow exactly: DB lookup -> narrow -> pick from list -> scrape
# -> approve each field -> resolve again -> build profile, with 3 attempts.

import json
import time
import re
import html

import altair as alt

import pandas as pd
import streamlit as st

# ---------- Password gate (active only when EXIRA_PASSWORD is set) ----------
import os, hmac
from dotenv import load_dotenv
load_dotenv()

def _check_password():
    if st.session_state.get("auth_ok"):
        return
    st.title("Exira")
    pwd = st.text_input("Password", type="password")
    if pwd and hmac.compare_digest(pwd, os.getenv("EXIRA_PASSWORD", "")):
        st.session_state["auth_ok"] = True
        st.rerun()
    elif pwd:
        st.error("Wrong password")
    st.stop()

if os.getenv("EXIRA_PASSWORD"):
    _check_password()
# ---------------------------------------------------------------------------


try:
    import plotly.express as px
    import plotly.graph_objects as go
    PLOTLY_AVAILABLE = True
except Exception:
    px = None
    go = None
    PLOTLY_AVAILABLE = False

from engine_adapter import ENGINE, HS2_DOMAIN_MAP
from charts.exira_charts import build_figure, apply_theme, PLOTLY_CONFIG
from hs_memory import collect_hs_from_memory

from database import info_database as db
from database.snowflake_db import companies_list, build_query, run_query
from extraction.extracting_urls import get_company_information_links
from reporting.report_generator import init_report, update_report, log_report
from persona.tweaked_exira import (
    build_and_save_persona,
    load_persona,
    persona_to_text,
    save_persona,
    update_persona_after_turn,
)
import question_runner as qr
from summarizer.session_summarizer import query_summary, session_summary
from summarizer.classifier import classify_query, tag_flow
from summarizer.question_flow_builder import build_flow
from summarizer.connector import FlowRun
from summarizer.analyzer import resolve_query
from summarizer.web_search import web_search, as_context
from summarizer.memory_answer import answer_from_memory
from summarizer.user_summary import build_user_summary, shipments_not_read_card
from summarizer import three_answers
from summarizer.user_summary_aggregate import aggregate
from summarizer.clarify import options_from, answers_question, rejection_message
from summarizer.answer_recall import summarise_answers, capture, preview
from summarizer.hs_scope_recall import answer_hs_scope_recall
from summarizer.captured_response_memory import compact_captured_responses, stamp_execution_context
from trade_decision.trade_decision_orchestrator import attach_trade_decisions
from trade_decision.trade_mini_connector import execute_trade_parent, _comtrade_result_is_no_data
from trade_decision.thinking.thinking_master import run as thinking_run
from trade_decision import comtrade as COMTRADE
import hs_layer as HS
from currency.currency_resolver import (
    resolve_currency_context,
    resolve_request_currency_context,
    rewrite_query_to_usd,
    convert_engine_response_for_user,
    convert_result_for_user,
    currency_trace,
)

MAX_SESSION_QUERIES = 5
MAX_ATTEMPTS = 3
NARROW_THRESHOLD = 30

st.set_page_config(
    page_title="EXIRA | Trade Intelligence",
    page_icon="✦",
    layout="wide",
    initial_sidebar_state="expanded"
)


# =========================================================
# PREMIUM UI STYLING
# =========================================================

EXIRA_PALETTE = [
    "#5B8CFF",
    "#22D3EE",
    "#8B5CF6",
    "#2DD4BF",
    "#F59E0B",
    "#FB7185",
    "#60A5FA",
    "#34D399",
    "#C084FC",
    "#F97316",
]

st.markdown(
    """
<style>
:root {
  --ex-bg: #020303;
  --ex-bg2: #0a0a0b;
  --ex-panel: #101010;
  --ex-panel2: #161616;
  --ex-panel3: #0d0e12;
  --ex-border: rgba(255, 255, 255, 0.09);
  --ex-border-strong: rgba(255, 255, 255, 0.16);
  --ex-primary: #6FE2FF;
  --ex-cyan: #6FE2FF;
  --ex-purple: #D8D3FF;
  --ex-peach: #FFBA6A;
  --ex-green: #22c55e;
  --ex-text: #F3F4F6;
  --ex-text2: rgba(255, 255, 255, 0.72);
  --ex-muted: rgba(255, 255, 255, 0.5);
  --ex-grad: linear-gradient(90deg,#FFBA6A,#D8D3FF 55%,#6FE2FF);
  --ex-on-grad: #0A0B0E;
}

html, body, [class*="css"] {
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}

.stApp {
  background:
    radial-gradient(circle at 82% 0%, rgba(111,226,255,.07), transparent 30%),
    radial-gradient(circle at 10% 4%, rgba(255,186,106,.05), transparent 26%),
    radial-gradient(circle at 50% 100%, rgba(216,211,255,.04), transparent 40%),
    #020303 !important;
  color: var(--ex-text) !important;
}

[data-testid="stHeader"] {
  background: #020303 !important;
  border-bottom: 1px solid rgba(255,255,255,.06) !important;
  backdrop-filter: blur(14px);
}

#MainMenu, footer { visibility: hidden; }

.block-container {
  max-width: 1480px;
  padding-top: 1.65rem !important;
  padding-bottom: 7rem !important;
}

/* ---------- sidebar ---------- */
[data-testid="stSidebar"] {
  background: #050505 !important;
  border-right: 1px solid var(--ex-border) !important;
}
[data-testid="stSidebar"] > div:first-child { padding-top: 1rem !important; }
[data-testid="stSidebar"] p,
[data-testid="stSidebar"] span,
[data-testid="stSidebar"] div,
[data-testid="stSidebar"] label { color: #E4E5E7; }

.exira-brand { padding: .65rem .55rem .9rem .55rem; margin-bottom: .25rem; }
.exira-brand-row { display:flex; align-items:center; gap:.68rem; }
.exira-mark {
  width:38px; height:38px; border-radius:12px; display:flex; align-items:center; justify-content:center;
  font-size:1.15rem; font-weight:800; color:#0A0B0E !important;
  background:linear-gradient(90deg,#FFBA6A,#D8D3FF 55%,#6FE2FF);
  box-shadow:0 10px 28px rgba(111,226,255,.18);
}
.exira-brand-name { color:#fff; font-size:1.12rem; font-weight:800; letter-spacing:.08em; }
.exira-brand-sub { color:#8E8F93; font-size:.72rem; margin-top:.05rem; }
.exira-section-label {
  color:#8A8B8F !important; font-size:.66rem; font-weight:800; letter-spacing:.12em;
  text-transform:uppercase; margin:.65rem 0 .45rem 0;
}
.exira-mini-card {
  border:1px solid var(--ex-border); background:#101010; border-radius:14px;
  padding:.68rem .76rem; margin:.34rem 0;
}
.exira-mini-kicker { color:#78797D !important; font-size:.65rem; text-transform:uppercase; letter-spacing:.08em; }
.exira-mini-value { color:#F3F4F6 !important; font-size:.9rem; font-weight:700; margin-top:.12rem; overflow-wrap:anywhere; }
.exira-status-row { display:flex; gap:.38rem; flex-wrap:wrap; margin:.42rem 0 .72rem 0; }
.exira-status-pill {
  border:1px solid rgba(34,197,94,.22); background:rgba(34,197,94,.09); color:#baf7ce !important;
  border-radius:999px; padding:.26rem .48rem; font-size:.67rem;
}

/* ---------- hero ---------- */
.exira-hero {
  border:1px solid var(--ex-border);
  background:linear-gradient(180deg, rgba(255,255,255,.06), rgba(255,255,255,.025));
  border-radius:20px;
  padding:1.18rem 1.25rem 1.12rem 1.25rem;
  margin:.7rem 0 1rem 0 !important;
  box-shadow:0 18px 50px rgba(0,0,0,.14);
  overflow:visible !important;
  position:relative;
  z-index:1;
}
.exira-hero-top { display:flex; align-items:flex-start; justify-content:space-between; gap:1rem; }
.exira-eyebrow {
  color:#FFBA6A !important; font-size:.7rem; font-weight:800; letter-spacing:.12em;
  text-transform:uppercase; line-height:1.35 !important; display:block; padding-top:.08rem; margin-bottom:.18rem;
}
.exira-title { color:#F3F4F6 !important; font-size:1.58rem; font-weight:800; margin-top:0; line-height:1.24 !important; }
.exira-subtitle { color:#B8B9BC !important; font-size:.88rem; margin-top:.35rem; max-width:800px; line-height:1.58 !important; }
.exira-scope-badge {
  display:inline-flex; align-items:center; gap:.4rem; padding:.5rem .72rem; border-radius:999px;
  background:rgba(111,226,255,.12); border:1px solid rgba(111,226,255,.28); color:#F3F4F6 !important;
  font-size:.76rem; line-height:1.15 !important; white-space:nowrap; flex-shrink:0; margin-top:.05rem;
}
.exira-dot { width:7px; height:7px; border-radius:50%; background:#6FE2FF; box-shadow:0 0 12px #6FE2FF; }

/* ---------- ALL Streamlit buttons: force dark readable surface ---------- */
.stButton > button,
button[data-testid="stBaseButton-secondary"],
button[data-testid="stBaseButton-tertiary"],
button[kind="secondary"],
button[kind="tertiary"] {
  background:#1a1b1d !important;
  background-color:#1a1b1d !important;
  color:#F3F4F6 !important;
  border:1px solid rgba(255,255,255,.16) !important;
  border-radius:12px !important;
  box-shadow:none !important;
  font-weight:600 !important;
  white-space:normal !important;
  height:auto !important;
  min-height:2.65rem !important;
  line-height:1.35 !important;
  padding:.64rem .8rem !important;
}
.stButton > button *,
button[data-testid="stBaseButton-secondary"] *,
button[data-testid="stBaseButton-tertiary"] *,
button[kind="secondary"] *,
button[kind="tertiary"] * {
  color:#F3F4F6 !important;
  background:transparent !important;
  white-space:normal !important;
  overflow:visible !important;
  text-overflow:clip !important;
}
.stButton > button:hover,
button[data-testid="stBaseButton-secondary"]:hover,
button[data-testid="stBaseButton-tertiary"]:hover,
button[kind="secondary"]:hover,
button[kind="tertiary"]:hover {
  background:#242528 !important;
  background-color:#242528 !important;
  border-color:rgba(111,226,255,.60) !important;
  color:#fff !important;
}
button[data-testid="stBaseButton-primary"],
button[kind="primary"],
.stButton > button[kind="primary"] {
  background:linear-gradient(90deg,#FFBA6A,#D8D3FF 55%,#6FE2FF) !important;
  background-color:#D8D3FF !important;
  color:#0A0B0E !important;
  border:none !important;
  box-shadow:0 8px 24px rgba(111,226,255,.16) !important;
}
button[data-testid="stBaseButton-primary"] *,
button[kind="primary"] * { color:#0A0B0E !important; background:transparent !important; }
button[data-testid="stBaseButton-primary"]:hover,
button[kind="primary"]:hover {
  filter:brightness(1.06);
  color:#0A0B0E !important;
}

/* ---------- chat messages ---------- */
[data-testid="stChatMessage"] {
  background:#101010 !important;
  border:1px solid rgba(255,255,255,.12) !important;
  border-radius:18px !important;
  padding:.82rem .95rem !important;
  margin-bottom:.72rem !important;
  box-shadow:0 10px 30px rgba(0,0,0,.10) !important;
}
[data-testid="stChatMessage"] p,
[data-testid="stChatMessage"] span,
[data-testid="stChatMessage"] div,
[data-testid="stChatMessage"] li,
[data-testid="stChatMessage"] strong,
[data-testid="stChatMessage"] em,
[data-testid="stChatMessage"] h1,
[data-testid="stChatMessage"] h2,
[data-testid="stChatMessage"] h3,
[data-testid="stChatMessage"] h4 { color:#F3F4F6 !important; }
[data-testid="stChatMessage"] p,
[data-testid="stChatMessage"] li { line-height:1.62 !important; }
[data-testid="stChatMessage"]:has([data-testid="chatAvatarIcon-user"]) {
  background:#161616 !important;
  border-color:rgba(111,226,255,.28) !important;
}

/* ---------- pinned chat input: kill every default white wrapper ---------- */
[data-testid="stBottom"],
[data-testid="stBottom"] > div,
[data-testid="stBottom"] > div > div,
[data-testid="stBottomBlockContainer"],
[data-testid="stBottomBlockContainer"] > div,
[data-testid="stBottomBlockContainer"] > div > div,
[data-testid="stChatFloatingInputContainer"],
.stChatFloatingInputContainer,
section.main > div.block-container ~ div {
  background:#020303 !important;
  background-color:#020303 !important;
  box-shadow:none !important;
  border-color:transparent !important;
}
[data-testid="stBottomBlockContainer"] {
  border-top:1px solid rgba(255,255,255,.06) !important;
  padding-top:.5rem !important;
  padding-bottom:.7rem !important;
}
[data-testid="stBottomBlockContainer"]::before,
[data-testid="stBottomBlockContainer"]::after,
[data-testid="stBottom"]::before,
[data-testid="stBottom"]::after,
[data-testid="stChatFloatingInputContainer"]::before,
[data-testid="stChatFloatingInputContainer"]::after {
  content:none !important;
  display:none !important;
  background:none !important;
  box-shadow:none !important;
}
[data-testid="stChatInput"] {
  background:#15161b !important;
  background-color:#15161b !important;
  border:1px solid rgba(111,226,255,.38) !important;
  border-radius:16px !important;
  box-shadow:0 12px 32px rgba(0,0,0,.25) !important;
  overflow:hidden !important;
}
[data-testid="stChatInput"] > div,
[data-testid="stChatInput"] > div > div,
[data-testid="stChatInput"] [data-baseweb="textarea"] {
  background:#15161b !important;
  background-color:#15161b !important;
}
[data-testid="stChatInput"] textarea {
  background:#15161b !important;
  background-color:#15161b !important;
  color:#F3F4F6 !important;
  caret-color:#6FE2FF !important;
}
[data-testid="stChatInput"] textarea::placeholder { color:#808185 !important; opacity:1 !important; }
[data-testid="stChatInput"] button {
  background:rgba(111,226,255,.18) !important;
  background-color:rgba(111,226,255,.18) !important;
  color:#D8D3FF !important;
  border-radius:10px !important;
}
[data-testid="stChatInput"] button * { color:#D8D3FF !important; background:transparent !important; }
[data-testid="stChatInput"] button:hover { background:rgba(111,226,255,.30) !important; color:#fff !important; }

/* ---------- suggested questions ---------- */
.suggest-title { color:#8E8F93 !important; font-size:.78rem; font-weight:700; margin:.8rem 0 .48rem 0; }
/* ---------- clarification choices ---------- */
div[data-testid="stVerticalBlock"] div.clarify-zone + div button,
div.clarify-zone ~ div [data-testid="stButton"] button {
  background:transparent !important;
  color:#C9CACD !important;
  border:1px solid rgba(111,226,255,.28) !important;
  text-align:left !important;
  font-weight:400 !important;
  padding:.55rem .9rem !important;
  margin-bottom:.32rem !important;
  transition:background .15s ease, border-color .15s ease, color .15s ease;
}
div[data-testid="stVerticalBlock"] div.clarify-zone + div button:hover,
div.clarify-zone ~ div [data-testid="stButton"] button:hover {
  background:rgba(111,226,255,.16) !important;
  border-color:rgba(111,226,255,.55) !important;
  color:#fff !important;
}



/* ---------- custom analysis card ---------- */
.exira-analysis-card {
  display:flex; align-items:flex-start; gap:.72rem;
  background:linear-gradient(180deg,#141416,#0d0e12);
  border:1px solid rgba(111,226,255,.28);
  border-radius:15px; padding:.8rem .9rem; margin:.75rem 0;
  box-shadow:0 10px 28px rgba(0,0,0,.12);
}
.exira-analysis-pulse {
  width:10px; height:10px; border-radius:50%; margin-top:.3rem; flex:0 0 auto;
  background:#6FE2FF; box-shadow:0 0 0 0 rgba(111,226,255,.55);
  animation:exiraPulse 1.25s infinite;
}
@keyframes exiraPulse {
  0% { box-shadow:0 0 0 0 rgba(111,226,255,.55); }
  70% { box-shadow:0 0 0 10px rgba(111,226,255,0); }
  100% { box-shadow:0 0 0 0 rgba(111,226,255,0); }
}
.exira-analysis-title { color:#F3F4F6 !important; font-weight:750; font-size:.9rem; }
.exira-analysis-sub { color:#9A9B9E !important; font-size:.76rem; margin-top:.12rem; }

/* ---------- expanders ---------- */
[data-testid="stExpander"],
[data-testid="stExpander"] details,
[data-testid="stExpander"] summary,
[data-testid="stExpander"] [data-testid="stExpanderToggleIcon"],
[data-testid="stExpander"] [data-testid="stExpanderDetails"] {
  background:#15161b !important;
  background-color:#15161b !important;
  color:#E8E9EB !important;
}
[data-testid="stExpander"] {
  border:1px solid rgba(255,255,255,.10) !important;
  border-radius:12px !important;
  overflow:hidden !important;
}
[data-testid="stExpander"] summary { min-height:2.8rem !important; padding:.2rem .7rem !important; }
[data-testid="stExpander"] summary:hover,
[data-testid="stExpander"] details[open] summary { background:#1a1b1d !important; background-color:#1a1b1d !important; }
[data-testid="stExpander"] summary *,
[data-testid="stExpander"] [data-testid="stExpanderDetails"] * { color:#E8E9EB !important; }
[data-testid="stSidebar"] [data-testid="stExpander"],
[data-testid="stSidebar"] [data-testid="stExpander"] details,
[data-testid="stSidebar"] [data-testid="stExpander"] summary,
[data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stExpanderDetails"] {
  background:#101010 !important;
  background-color:#101010 !important;
}
[data-testid="stSidebar"] [data-testid="stExpander"] { margin-bottom:.42rem !important; }
[data-testid="stSidebar"] [data-testid="stExpander"] summary:hover,
[data-testid="stSidebar"] [data-testid="stExpander"] details[open] summary {
  background:#1f2022 !important;
  background-color:#1f2022 !important;
}

/* ---------- developer context ---------- */
.exira-dev-content {
  color:#E4E5E7 !important; font-size:.78rem; line-height:1.58; white-space:pre-wrap; overflow-wrap:anywhere;
  background:#0b0b0c; border:1px solid rgba(255,255,255,.09); border-radius:9px; padding:.72rem; margin-top:.2rem;
}
.exira-query-item {
  display:flex; align-items:flex-start; gap:.5rem; color:#E5E7EB !important; font-size:.77rem; line-height:1.45;
  background:#0b0b0c; border:1px solid rgba(255,255,255,.09); border-radius:8px; padding:.55rem; margin-bottom:.4rem;
}
.exira-query-item span { color:#E5E7EB !important; }
.exira-query-num {
  flex:0 0 auto; display:inline-flex; align-items:center; justify-content:center; min-width:21px; height:21px;
  border-radius:6px; background:rgba(111,226,255,.22); color:#F3F4F6 !important; font-size:.67rem; font-weight:800;
}

.exira-answer-card {
  background:#0b0b0c; border:1px solid rgba(255,255,255,.09); border-radius:9px;
  padding:.6rem .68rem; margin-bottom:.42rem;
}
.exira-answer-q {
  color:#D1D2D5 !important; font-size:.74rem; font-weight:700;
  line-height:1.4; margin-bottom:.3rem;
}
.exira-answer-a {
  color:#9A9B9E !important; font-size:.72rem; line-height:1.52;
  overflow-wrap:anywhere;
}

/* ---------- tabs/debug blocks ---------- */
[data-baseweb="tab-list"] { background:transparent !important; gap:.15rem !important; }
button[role="tab"] { background:transparent !important; color:#A9AAAD !important; }
button[role="tab"] * { color:#A9AAAD !important; background:transparent !important; }
button[role="tab"][aria-selected="true"],
button[role="tab"][aria-selected="true"] * { color:#fff !important; }
[data-baseweb="tab-panel"] { background:transparent !important; color:#E8E9EB !important; }
.exira-debug-block {
  background:#0b0b0c; border:1px solid rgba(255,255,255,.10); border-radius:10px;
  padding:.8rem .9rem; margin:.4rem 0; overflow:auto;
  color:#E4E5E7 !important; font-family:Consolas, "Courier New", monospace;
  font-size:.76rem; line-height:1.52; white-space:pre-wrap; overflow-wrap:anywhere;
}
.exira-debug-block * { color:#E4E5E7 !important; }
.exira-debug-heading { color:#F3F4F6 !important; font-size:.84rem; font-weight:750; margin:.7rem 0 .25rem 0; }

/* ---------- tables/dataframes ---------- */
[data-testid="stDataFrame"] {
  background:#0b0b0c !important; border:1px solid rgba(255,255,255,.10) !important;
  border-radius:12px !important; overflow:hidden !important;
}

/* ---------- chart cards ---------- */
.exira-chart-card {
  border:1px solid var(--ex-border); border-radius:16px;
  background:linear-gradient(180deg,#121214,#0b0b0c); padding:.78rem .9rem; margin:.75rem 0 .35rem 0;
}
.exira-chart-title { color:#F3F4F6 !important; font-size:1rem; font-weight:750; }
.exira-chart-sub { color:#808185 !important; font-size:.71rem; margin-top:.12rem; }
.exira-route {
  display:inline-flex; align-items:center; gap:.35rem; padding:.24rem .5rem; border-radius:999px;
  background:rgba(216,211,255,.10); border:1px solid rgba(216,211,255,.25); color:#D8D3FF !important;
  font-size:.67rem; margin-top:.28rem;
}

/* ---------- inputs outside chat ---------- */
[data-testid="stTextInput"] input,
[data-testid="stTextArea"] textarea {
  background:#15161b !important; color:#F3F4F6 !important; border-color:rgba(255,255,255,.12) !important;
}
[data-testid="stTextInput"] input::placeholder,
[data-testid="stTextArea"] textarea::placeholder { color:#7E7F83 !important; opacity:1 !important; }

.stAlert { border-radius:12px !important; }
hr { border-color:rgba(255,255,255,.08) !important; }
.modebar { opacity:.25 !important; }
.modebar:hover { opacity:.82 !important; }
::-webkit-scrollbar { width:8px; height:8px; }
::-webkit-scrollbar-track { background:#0b0b0c; }
::-webkit-scrollbar-thumb { background:#2a2b2e; border-radius:10px; }
::-webkit-scrollbar-thumb:hover { background:#3d3f44; }

@media (max-width:860px) {
  .block-container { padding-left:1rem !important; padding-right:1rem !important; }
  .exira-hero-top { flex-direction:column; }
}
</style>
    """,
    unsafe_allow_html=True,
)


# =========================================================
# UI HELPERS
# =========================================================

def _brand_block():
    brand_html = (
        '<div class="exira-brand">'
        '<div class="exira-brand-row">'
        '<div class="exira-mark">✦</div>'
        '<div>'
        '<div class="exira-brand-name">EXIRA</div>'
        '<div class="exira-brand-sub">'
        'Trade Intelligence Copilot'
        '</div>'
        '</div>'
        '</div>'
        '</div>'
    )

    st.markdown(
        brand_html,
        unsafe_allow_html=True
    )


def _hero(title: str, subtitle: str, badge: str = ""):
    safe_title = html.escape(str(title))
    safe_subtitle = html.escape(str(subtitle))
    safe_badge = html.escape(str(badge))

    if badge:
        badge_html = (
            '<div class="exira-scope-badge">'
            '<span class="exira-dot"></span>'
            f'{safe_badge}'
            '</div>'
        )
    else:
        badge_html = ""

    hero_html = (
        '<div class="exira-hero">'
        '<div class="exira-hero-top">'
        '<div>'
        '<div class="exira-eyebrow">EXIRA Intelligence</div>'
        f'<div class="exira-title">{safe_title}</div>'
        f'<div class="exira-subtitle">{safe_subtitle}</div>'
        '</div>'
        f'{badge_html}'
        '</div>'
        '</div>'
    )

    st.markdown(
        hero_html,
        unsafe_allow_html=True
    )

def _compact_number(value):
    try:
        n = float(value)
    except Exception:
        return str(value)

    sign = "-" if n < 0 else ""
    n = abs(n)

    if n >= 1_000_000_000:
        return f"{sign}{n / 1_000_000_000:.2f}B"

    if n >= 1_000_000:
        return f"{sign}{n / 1_000_000:.2f}M"

    if n >= 1_000:
        return f"{sign}{n / 1_000:.1f}K"

    if n.is_integer():
        return f"{sign}{int(n):,}"

    return f"{sign}{n:,.2f}"


def _number_prefix(
    column: str,
    title: str = ""
) -> str:

    blob = f"{column} {title}".upper()

    if "USD" in blob or "US$" in blob:
        return "$"

    if "INR" in blob or "RUPEE" in blob:
        return "₹"

    return ""


def _plotly_layout(fig, title: str = "", horizontal: bool = False):
    """Kept for backward compatibility — theme now lives in charts/exira_charts.py."""
    return apply_theme(fig, horizontal=horizontal)


# =========================================================
# SESSION STATE
# =========================================================

def init_state(d=None):

    d = st.session_state if d is None else d

    d.setdefault("stage", "login")

    d.setdefault("userid", "")

    d.setdefault(
        "user_product_info",
        ""
    )

    d.setdefault(
        "old_session",
        ""
    )

    d.setdefault(
        "report",
        None
    )

    d.setdefault(
        "persona",
        None
    )

    d.setdefault(
        "persona_turns",
        []
    )

    d.setdefault(
        "append_queries",
        []
    )

    d.setdefault(
        "sid",
        None
    )

    d.setdefault(
        "turns",
        []
    )

    d.setdefault(
        "options",
        []
    )

    d.setdefault(
        "selecting",
        False
    )

    d.setdefault(
        "pending_confirm",
        None
    )

    # Without this line the waiting HS question is lost: a run only keeps the keys listed here.
    d.setdefault(
        "pending_hs_pick",
        None
    )

    d.setdefault(
        "scope_label",
        ""
    )

    d.setdefault(
        "scope_history",
        []
    )

    d.setdefault(
        "hs_code",
        None
    )

    d.setdefault(
        "candidates",
        []
    )

    d.setdefault(
        "show_hs_panel",
        False
    )

    d.setdefault(
        "session_notes",
        ""
    )

    d.setdefault(
        "last_resolution",
        None
    )

    d.setdefault(
        "last_route",
        ""
    )

    d.setdefault(
        "pending_input",
        None
    )

    d.setdefault("flow_traces", [])        # [{"question","trace"}] per TRADE node
    d.setdefault("thinking_hs", [])        # HS layer traces of THINKING tasks in this flow
    d.setdefault("flow_run", None)  
    d.setdefault("pending_clarify", None)         # {"qid","question","options"} while open
    d.setdefault("last_flow", None)
    d.setdefault("flow_text", "")           # what the user typed
    d.setdefault("flow_sent", "")           # the resolved query that ran
    d.setdefault("last_trade_trace", None)
    d.setdefault("last_trade_execution", None)
    d.setdefault("thinking_results", [])
    d.setdefault("last_web", None)
    d.setdefault("company_id", None)
    d.setdefault("session_id", None)
    d.setdefault("company_slot", None)
    d.setdefault("session_slot", None)
    d.setdefault("company_name", "")
    d.setdefault("companies", [])
    d.setdefault("sessions", [])
    d.setdefault("answers", [])             # [{"question","answer"}] this session only

    # onboarding wizard

    d.setdefault(
        "onb_step",
        "input"
    )

    d.setdefault(
        "onb_text",
        ""
    )

    d.setdefault(
        "onb_urls",
        ""
    )

    d.setdefault(
        "onb_attempt",
        0
    )

    d.setdefault(
        "onb_scrape_attempt",
        0
    )

    d.setdefault(
        "onb_matches",
        []
    )

    d.setdefault(
        "onb_company",
        ""
    )

    d.setdefault(
        "onb_scraped_info",
        ""
    )

    d.setdefault(
        "onb_scraped_name",
        ""
    )

    d.setdefault(
        "onb_pending",
        {}
    )

    d.setdefault(
        "onb_after_urls",
        ""
    )

    d.setdefault(
        "onb_search_name",
        ""
    )

    d.setdefault(
        "onb_country",
        ""
    )

    d.setdefault(
        "onb_hs2",
        ""
    )

    d.setdefault(
        "onb_next_after_pick",
        ""
    )

    # why the "failed" step is shown, and what the "read_failed" step tries again
    d.setdefault(
        "onb_failure",
        ""
    )

    d.setdefault(
        "onb_retry",
        {}
    )


init_state()

# `S` is st.session_state on the UI thread and the running question's private
# copy inside a worker thread (see question_runner.py), so a stopped question
# never touches the real state.
S = qr.SessionProxy()


def _app_state_keys() -> frozenset:
    defaults = {}
    init_state(defaults)
    return frozenset(defaults) | {"currency_context", "q_started"}


# Keys a question run may read and write. UI-only keys (ui_job, ui_queue,
# ui_stopped, widget keys) are never staged or committed.
APP_STATE_KEYS = _app_state_keys()
# Append-only and large: copied as a new list, items shared.
SHALLOW_STATE_KEYS = ("turns",)
QUEUE_LIMIT = 1          # questions waiting behind the running one


def build_memory() -> dict:

    return {
        "user_product_info":
            S.user_product_info or "",

        "old_session_summary":
            S.old_session or "",

        "current_session_queries":
            S.append_queries[
                -MAX_SESSION_QUERIES:
            ],

        "persona":
            persona_to_text(S.persona)
            if S.persona
            else "",

        # Keep the conversational layer aware of the HS scopes already resolved
        # in this engine session.  The deterministic recall handler below uses
        # this directly; exposing it here also prevents memory prompts from being
        # blind to scope state that is visible in the UI.
        "hs_cache":
            ENGINE.hs_cache(S.sid)
            if S.sid
            else {"company": "", "rows": []},

        # Recent captured answers plus compact execution metadata (HS scope,
        # currency, route). This is authoritative conversational evidence.
        "captured_responses": compact_captured_responses(S.answers),
    }


# =========================================================
# ONBOARDING
# =========================================================

def onb_reset_for_retry():

    S.onb_matches = []
    S.onb_company = ""
    S.onb_scraped_info = ""
    S.onb_scraped_name = ""
    S.onb_pending = {}
    S.onb_scrape_attempt = 0
    S.onb_country = ""
    S.onb_hs2 = ""
    S.onb_failure = ""
    S.onb_retry = {}


def onb_lookup(
    name: str,
    country: str = "",
    hs2: str = ""
) -> list:

    if not name:
        return []

    try:

        return (
            companies_list(
                name,
                limit=500,
                country=country or None,
                hs2=hs2 or None
            )
            or []
        )

    except TypeError:

        if country or hs2:

            st.warning(
                "companies_list does not support "
                "country/HS filters yet."
            )

        try:

            return (
                companies_list(name)
                or []
            )

        except Exception as exc:

            st.error(
                f"Company lookup failed: {exc}"
            )

            return []

    except Exception as exc:

        st.error(
            f"Company lookup failed: {exc}"
        )

        return []


def onb_scrape(urls: str) -> dict:

    try:

        return (
            get_company_information_links(
                urls
            )
            or {}
        )

    except Exception as exc:

        st.error(
            f"Scrape failed: {exc}"
        )

        return {}


def onb_build_profile(
    company_name: str,
    scraped_info: str,
    without_shipments: bool = False
):
    """without_shipments: reading them failed, and the user goes on without them."""

    data = []

    if company_name and not without_shipments:

        try:

            df = run_query(
                build_query(
                    company_name
                )
            )

            if (
                isinstance(
                    df,
                    pd.DataFrame
                )
                and not df.empty
            ):

                agg = aggregate(df, company_name)
                facts = agg.get("text", "") if agg else ""
                if facts:
                    data.append(facts)
                    st.caption(
                        f"Pulled {len(df)} shipment rows "
                        f"for {company_name}."
                    )
                else:
                    st.caption(
                        f"No rows matched {company_name} on either side."
                    )


            else:

                st.caption(
                    f"No shipment rows found "
                    f"for {company_name}."
                )

        except Exception as exc:

            # Nothing is saved now: a profile made here would say "no shipments", which we don't know.
            # The real error stays in the log, because it can name the database server.
            print(f"[ONBOARDING] reading the shipments failed: {type(exc).__name__}: {exc}")
            S.onb_retry = {"company_name": company_name, "scraped_info": scraped_info}
            S.onb_step = "read_failed"
            return

    if scraped_info:

        data.append(
            scraped_info
        )

    update_report(
        S.report,

        source=(
            "db_pipeline"
            if company_name
            else "scraped_info"
        )
    )

    summary = ""

    try:

        # with nothing to read, the AI would write "no shipments", which we don't know
        if data or not without_shipments:
            summary = build_user_summary(
                company_name,
                data
            )

        if without_shipments:
            summary = shipments_not_read_card(company_name, summary or None)

    except Exception as exc:

        st.error(
            f"Profile build failed: {exc}"
        )

    log_report(
        S.report,
        tag="ui-onboarding"
    )

    onb_save_company(
        (company_name or S.onb_text or "Company").strip(),
        summary
    )


def onb_save_company(name: str, summary) -> bool:
    """Save the new company with its profile and go on to its sessions. False when it could not be added."""

    # the profile belongs to a company now, not to the user
    cid = db.create_company(
        S.userid,
        company_name=name,
        company_profile=summary or "",
        onboarding_report=S.report or {},
    )

    if cid is None:
        st.error(
            "That company could not be added — your company limit is reached, "
            "or a company with that name already exists."
        )
        return False

    S.company_id = cid
    S.company_name = name
    S.user_product_info = summary or ""
    S.old_session = ""
    S.persona = None

    # a brand new company has no sessions, so pick or create one next
    S.stage = "session_picker"
    return True


def onb_fail_or_retry(
    reason: str
):
    """Go to the "failed" step. It is a step of its own, because buttons that are drawn inside the click of
    another button are gone at the next run, so "Try again" did nothing."""

    S.onb_failure = reason
    S.onb_step = "failed"

    if S.onb_attempt >= MAX_ATTEMPTS:
        update_report(S.report, source=None)
        log_report(S.report, tag="exhausted")

    st.rerun()


# =========================================================
# NOTHING FOUND: TRY AGAIN, OR THREE SHORT ANSWERS
# =========================================================

def step_failed():

    st.warning(S.onb_failure)

    st.info(
        "You can also start without shipments and without a website. "
        "Just answer three short questions."
    )

    if st.button(
        "Answer 3 short questions",
        type="primary",
        key="onb_three_failed"
    ):
        S.onb_step = "three_answers"
        st.rerun()

    st.divider()

    if (
        S.onb_attempt
        >= MAX_ATTEMPTS
    ):

        st.error(
            f"Max attempts "
            f"({MAX_ATTEMPTS}) reached."
        )

        if st.button(
            "Continue without a profile"
        ):

            # no profile was built, so there is no company to attach it to
            S.user_product_info = ""
            S.old_session = ""
            S.persona = None
            S.candidates = []
            S.companies = db.list_companies(S.userid)
            S.stage = "company_picker" if S.companies else "login"

            st.rerun()

        return

    st.caption(
        f"Attempt {S.onb_attempt} "
        f"of {MAX_ATTEMPTS}."
    )

    extra = st.text_input(
        "Add more information "
        "and try again",
        key="onb_more"
    ).strip()

    if st.button(
        "Try again"
    ):

        if extra:

            S.onb_text = (
                f"{S.onb_text} "
                f"{extra}"
            ).strip()

        S.onb_urls = ""

        onb_reset_for_retry()

        S.onb_step = "input"

        st.rerun()


def onb_offer_three_answers():
    """The way out for a company without shipments and without a website."""

    st.divider()
    st.caption("No shipments and no website yet?")

    if st.button(
        "Answer 3 short questions instead",
        key="onb_three"
    ):
        S.onb_step = "three_answers"
        st.rerun()


def step_three_answers():

    st.subheader(
        "Three short questions"
    )

    st.caption(
        "Your profile is made from your answers. "
        "You can ask your questions right after."
    )

    typed = " ".join((S.onb_company or S.onb_scraped_name or S.onb_text or "").split())

    with st.form("onb_three_form"):
        company = st.text_input(
            "Company name",
            # a long text in step 1 was a description, not a name
            value=typed if len(typed) <= 80 else ""
        )
        products = st.text_input(
            f"1. {three_answers.QUESTIONS['products']}",
            placeholder="For example: cashew kernels and black pepper"
        )
        role = st.radio(
            f"2. {three_answers.QUESTIONS['role']}",
            three_answers.ROLES,
            index=None,
            horizontal=True
        )
        countries = st.text_input(
            f"3. {three_answers.QUESTIONS['countries']}"
        )
        sent = st.form_submit_button(
            "Create my profile",
            type="primary"
        )

    if st.button("← Back", key="onb_three_back"):
        onb_reset_for_retry()
        S.onb_step = "input"
        st.rerun()

    if not sent:
        return

    try:
        answers = three_answers.checked(company, products, role, countries)
    except ValueError as exc:
        st.error(str(exc))
        return

    if S.report is None:
        S.report = init_report()

    update_report(
        S.report,
        company_name=answers["company"],
        company_found_in_db=False,
        three_answers=answers,
        source="three_answers"
    )

    if onb_save_company(answers["company"], three_answers.card(answers)):
        log_report(S.report, tag="ui-onboarding")
        st.rerun()


# =========================================================
# THE SHIPMENTS COULD NOT BE READ
# =========================================================

def step_read_failed():

    st.warning(
        f"I could not read the shipments of {S.onb_retry.get('company_name') or 'this company'} just now. "
        "This doesn't mean that there are none."
    )

    again, go_on = st.columns(2)

    if again.button(
        "Try again",
        type="primary",
        use_container_width=True,
        key="onb_read_again"
    ):
        with st.spinner("Reading the shipments ..."):
            onb_build_profile(**S.onb_retry)
        st.rerun()

    if go_on.button(
        "Continue without shipments",
        use_container_width=True,
        key="onb_read_skip"
    ):
        onb_build_profile(**S.onb_retry, without_shipments=True)
        st.rerun()


def enter_pick(
    matches: list,
    search_name: str,
    next_step: str
):

    S.onb_matches = matches

    S.onb_search_name = (
        search_name
    )

    S.onb_next_after_pick = (
        next_step
    )

    S.onb_step = (
        "narrow"
        if len(matches) > NARROW_THRESHOLD
        else next_step
    )


# =========================================================
# ONBOARDING STEP 1
# =========================================================

def step_input():

    st.subheader(
        "Step 1 — who are you?"
    )

    st.info(
        "Fill in at least one of the two. "
        "Both is better."
    )

    text = st.text_area(
        "Company name / description "
        "(optional)",
        value=S.onb_text,
        height=100
    ).strip()

    urls = st.text_area(
        "Company URLs, one or more "
        "(optional)",
        value=S.onb_urls,
        height=80
    ).strip()

    go_on = st.button(
        "Continue",
        type="primary"
    )

    onb_offer_three_answers()

    if not go_on:
        return

    if not text and not urls:

        st.error(
            "Enter a company name "
            "or at least one URL."
        )

        return

    S.onb_text = text
    S.onb_urls = urls

    S.onb_attempt += 1

    if S.report is None:

        S.report = init_report()

    update_report(
        S.report,
        attempt=S.onb_attempt,
        company_input=text,
        url=urls
    )

    if text:

        matches = onb_lookup(
            text
        )

        if matches:

            enter_pick(
                matches,
                text,
                "pick_text"
            )

            st.rerun()

    if urls:

        S.onb_step = (
            "review_urls"
        )

    else:

        S.onb_after_urls = (
            "review_urls"
        )

        S.onb_step = (
            "ask_urls"
        )

    st.rerun()


# =========================================================
# NARROW COMPANY LIST
# =========================================================

def step_narrow():

    st.subheader(
        "Too many matches — narrow it down"
    )

    st.caption(
        f"{len(S.onb_matches)} companies "
        f"matched “{S.onb_search_name}”."
    )

    active = []

    if S.onb_country:

        active.append(
            f"country = {S.onb_country}"
        )

    if S.onb_hs2:

        active.append(
            f"HS {S.onb_hs2}"
        )

    if active:

        st.caption(
            "Filters applied: "
            + ", ".join(active)
        )

    country = st.text_input(
        "Country "
        "(leave blank to skip)",
        value=S.onb_country,
        key="nw_country"
    ).strip()

    hs2 = ""

    if (
        S.onb_country
        or country
    ):

        hs2 = st.text_input(
            "HS code — first 2 digits are used "
            "(leave blank to skip)",
            value=S.onb_hs2,
            key="nw_hs2"
        ).strip()

    c1, c2 = st.columns(2)

    if c1.button(
        "Apply filter",
        type="primary",
        use_container_width=True
    ):

        filtered = onb_lookup(
            S.onb_search_name,
            country=country,
            hs2=hs2
        )

        if filtered:

            S.onb_matches = (
                filtered
            )

            S.onb_country = (
                country
            )

            S.onb_hs2 = (
                hs2
            )

            if (
                len(filtered)
                <= NARROW_THRESHOLD
            ):

                S.onb_step = (
                    S.onb_next_after_pick
                )

            st.rerun()

        else:

            st.warning(
                "Nothing matched those filters — "
                "the previous list is kept."
            )

    if c2.button(
        f"Show all "
        f"{len(S.onb_matches)} anyway",
        use_container_width=True
    ):

        S.onb_step = (
            S.onb_next_after_pick
        )

        st.rerun()


# =========================================================
# PICK COMPANY FROM TEXT SEARCH
# =========================================================

def step_pick_text():

    st.subheader(
        "Step 2 — which company is yours?"
    )

    st.caption(
        f"Matches for "
        f"“{S.onb_search_name or S.onb_text}” "
        f"in the trade database:"
    )

    if (
        len(S.onb_matches)
        > NARROW_THRESHOLD
        and st.button(
            "🔎 Narrow this list"
        )
    ):

        S.onb_step = "narrow"
        st.rerun()

    for i, name in enumerate(
        S.onb_matches,
        1
    ):

        if st.button(
            f"{i}. {name}",
            key=f"pt_{i}",
            use_container_width=True
        ):

            S.onb_company = name

            update_report(
                S.report,
                company_name=name,
                company_found_in_db=True
            )

            if S.onb_urls:

                S.onb_step = (
                    "scrape_known"
                )

            else:

                S.onb_after_urls = (
                    "scrape_known"
                )

                S.onb_step = (
                    "ask_urls"
                )

            st.rerun()

    st.divider()

    if st.button(
        "None of these"
    ):

        if S.onb_urls:

            S.onb_step = (
                "review_urls"
            )

        else:

            S.onb_after_urls = (
                "review_urls"
            )

            S.onb_step = (
                "ask_urls"
            )

        st.rerun()


# =========================================================
# ASK URLS
# =========================================================

def step_ask_urls():

    st.subheader(
        "Links"
    )

    if S.onb_company:

        st.caption(
            f"Found **{S.onb_company}** "
            "in the database. "
            "Links are optional extra context."
        )

    else:

        st.caption(
            "Not found in the database. "
            "Links are needed to build a profile."
        )

    urls = st.text_input(
        "Company URLs (optional)",
        key="onb_ask_urls"
    ).strip()

    c1, c2 = st.columns(2)

    if (
        c1.button(
            "Use these links",
            type="primary"
        )
        and urls
    ):

        S.onb_urls = urls

        update_report(
            S.report,
            url=urls
        )

        S.onb_step = (
            S.onb_after_urls
        )

        st.rerun()

    if c2.button(
        "Skip"
    ):

        if S.onb_company:

            onb_build_profile(
                S.onb_company,
                ""
            )

            st.rerun()

        else:

            onb_fail_or_retry(
                "No company and no links, "
                "so nothing to work with."
            )

    if not S.onb_company:
        onb_offer_three_answers()


# =========================================================
# SCRAPE KNOWN COMPANY
# =========================================================

def step_scrape_known():

    st.subheader(
        f"Step 3 — extra context "
        f"for {S.onb_company}"
    )

    if not S.onb_pending:

        S.onb_scrape_attempt += 1

        with st.spinner(
            f"Reading "
            f"{S.onb_urls} ..."
        ):

            S.onb_pending = (
                onb_scrape(
                    S.onb_urls
                )
            )

    info = (
        S.onb_pending.get(
            "company_info"
        )
        or ""
    )

    st.caption(
        f"Attempt "
        f"{S.onb_scrape_attempt} "
        f"of {MAX_ATTEMPTS}"
    )

    if info:

        st.markdown(
            "**Scraped information**"
        )

        st.write(
            info
        )

    else:

        st.write(
            "_Nothing was scraped "
            "from those links._"
        )

    c1, c2, c3 = st.columns(3)

    if c1.button(
        "✅ Accept",
        type="primary",
        use_container_width=True
    ):

        update_report(
            S.report,
            scraped_info=info,
            source="db_pipeline"
        )

        onb_build_profile(
            S.onb_company,
            info
        )

        st.rerun()

    if c2.button(
        "🚫 Skip links",
        use_container_width=True
    ):

        onb_build_profile(
            S.onb_company,
            ""
        )

        st.rerun()

    with c3:

        retry_disabled = (
            S.onb_scrape_attempt
            >= MAX_ATTEMPTS
        )

        new_urls = st.text_input(
            "Different links",
            key="sk_urls",
            disabled=retry_disabled
        ).strip()

        if st.button(
            "🔁 Retry",
            use_container_width=True,
            disabled=retry_disabled
        ):

            if new_urls:

                S.onb_urls = (
                    new_urls
                )

                update_report(
                    S.report,
                    url=new_urls
                )

            S.onb_pending = {}

            st.rerun()


# =========================================================
# REVIEW URL EXTRACTION
# =========================================================

def step_review_urls():

    st.subheader(
        "Step 3 — reading your links"
    )

    if not S.onb_pending:

        S.onb_scrape_attempt += 1

        with st.spinner(
            f"Reading "
            f"{S.onb_urls} ..."
        ):

            S.onb_pending = (
                onb_scrape(
                    S.onb_urls
                )
            )

    name = (
        S.onb_pending.get(
            "company_name"
        )
        or ""
    )

    info = (
        S.onb_pending.get(
            "company_info"
        )
        or ""
    )

    st.caption(
        f"Attempt "
        f"{S.onb_scrape_attempt} "
        f"of {MAX_ATTEMPTS}"
    )

    st.markdown(
        "**company_name**"
    )

    if name:

        st.code(
            name
        )

        take_name = st.checkbox(
            "Accept this company name",
            value=True,
            key="rv_name"
        )

    else:

        st.write(
            "_nothing scraped_"
        )

        take_name = False

    st.markdown(
        "**company_info**"
    )

    if info:

        st.write(
            info
        )

        take_info = st.checkbox(
            "Accept this information",
            value=True,
            key="rv_info"
        )

    else:

        st.write(
            "_nothing scraped_"
        )

        take_info = False

    st.divider()

    c1, c2 = st.columns(2)

    if c1.button(
        "Continue",
        type="primary",
        use_container_width=True
    ):

        S.onb_scraped_name = (
            name
            if take_name
            else ""
        )

        S.onb_scraped_info = (
            info
            if take_info
            else ""
        )

        if S.onb_scraped_info:

            update_report(
                S.report,
                scraped_info=
                    S.onb_scraped_info
            )

        if S.onb_scraped_name:

            matches = onb_lookup(
                S.onb_scraped_name
            )

            if matches:

                enter_pick(
                    matches,
                    S.onb_scraped_name,
                    "pick_url"
                )

                st.rerun()

        if S.onb_scraped_info:

            update_report(
                S.report,
                company_name=
                    S.onb_scraped_name,
                company_found_in_db=False,
                source="scraped_info"
            )

            onb_build_profile(
                S.onb_scraped_name,
                S.onb_scraped_info
            )

            st.rerun()

        onb_fail_or_retry(
            "Nothing was accepted "
            "from those links."
        )

    with c2:

        retry_disabled = (
            S.onb_scrape_attempt
            >= MAX_ATTEMPTS
        )

        new_urls = st.text_input(
            "Different links",
            key="rv_urls",
            disabled=
                retry_disabled
        ).strip()

        if st.button(
            "🔁 Retry scrape",
            use_container_width=True,
            disabled=
                retry_disabled
        ):

            if new_urls:

                S.onb_urls = (
                    new_urls
                )

                update_report(
                    S.report,
                    url=new_urls
                )

            S.onb_pending = {}

            st.rerun()


# =========================================================
# PICK COMPANY FROM URL NAME
# =========================================================

def step_pick_url():

    st.subheader(
        "Found in the database"
    )

    st.caption(
        f"Matches for "
        f"“{S.onb_scraped_name}”:"
    )

    if (
        len(S.onb_matches)
        > NARROW_THRESHOLD
        and st.button(
            "🔎 Narrow this list"
        )
    ):

        S.onb_step = (
            "narrow"
        )

        st.rerun()

    for i, name in enumerate(
        S.onb_matches,
        1
    ):

        if st.button(
            f"{i}. {name}",
            key=f"pu_{i}",
            use_container_width=True
        ):

            update_report(
                S.report,
                company_name=name,
                company_found_in_db=True,
                source="db_pipeline"
            )

            onb_build_profile(
                name,
                S.onb_scraped_info
            )

            st.rerun()

    st.divider()

    if st.button(
        "None of these"
    ):

        update_report(
            S.report,
            company_name=
                S.onb_scraped_name,
            company_found_in_db=False,
            source="scraped_info"
        )

        if S.onb_scraped_info:

            onb_build_profile(
                S.onb_scraped_name,
                S.onb_scraped_info
            )

            st.rerun()

        else:

            onb_fail_or_retry(
                "No database match "
                "and no scraped information."
            )


ONB_STEPS = {
    "input":
        step_input,

    "narrow":
        step_narrow,

    "pick_text":
        step_pick_text,

    "ask_urls":
        step_ask_urls,

    "scrape_known":
        step_scrape_known,

    "review_urls":
        step_review_urls,

    "pick_url":
        step_pick_url,

    "failed":
        step_failed,

    "three_answers":
        step_three_answers,

    "read_failed":
        step_read_failed,
}


def page_onboarding():

    _hero(
        "Set up your EXIRA profile",

        "Connect your company identity "
        "so EXIRA can initialize the same "
        "onboarding flow and trade context "
        "used by the current app.",

        f"User · {S.userid}",
    )

    ONB_STEPS[
        S.onb_step
    ]()

    with st.sidebar:

        _brand_block()

        st.markdown(
            '<div class="exira-section-label">'
            'Onboarding'
            '</div>',
            unsafe_allow_html=True
        )

        st.write(
            f"Step: "
            f"`{S.onb_step}`"
        )

        with st.expander(
            "Onboarding report"
        ):

            report_text = json.dumps(S.report or {}, indent=2, ensure_ascii=False, default=str)
            st.markdown(
                '<div class="exira-debug-block">'
                f'{html.escape(report_text)}'
                '</div>',
                unsafe_allow_html=True,
            )


# =========================================================
# CHAT CORE
# =========================================================

def consume(
    resp: dict
) -> dict:

    out = {
        "texts": [],
        "confirm": None,
        "options": [],
        "trace": None,
        "state": resp.get(
            "state"
        )
    }

    for m in resp.get(
        "messages",
        []
    ):

        kind = m.get(
            "type"
        )

        if (
            kind
            == "domain_selector"
        ):

            continue

        if kind in (
            "answer",
            "clarification"
        ):

            out[
                "texts"
            ].append(
                m["content"]
            )

            if m.get(
                "data"
            ):

                out[
                    "trace"
                ] = m[
                    "data"
                ]

        elif (
            kind
            == "confirm"
        ):

            out[
                "confirm"
            ] = m[
                "data"
            ][
                "resolved_query"
            ]

        elif (
            kind
            == "followup"
        ):

            out[
                "options"
            ] = m[
                "data"
            ][
                "items"
            ]

    return out


def push_turn(
    role: str,
    content: str,
    trace=None
):

    qr.checkpoint()

    # ⏱ Response timer (testing): clock starts when the user sends a message and is
    # stamped on the next answer that carries a trace. Stored in the trace, so it is
    # saved with the answer and shown again when the chat is reopened.
    if role == "user":
        S["q_started"] = time.time()
    elif isinstance(trace, dict) and "elapsed_s" not in trace and S.get("q_started"):
        elapsed = time.time() - S["q_started"]
        if elapsed >= 1.0:  # skips instant re-pushes when an old chat is restored
            trace["elapsed_s"] = round(elapsed, 1)

    S.turns.append(
        {
            "role":
                role,

            "content":
                content,

            "trace":
                trace
        }
    )


def sync_scope(
    announce: bool = True
):

    scope = (
        ENGINE.current_scope(
            S.sid
        )
    )

    label = scope[
        "label"
    ]

    if (
        not label
        or label == S.scope_label
    ):

        return

    previous = (
        S.scope_label
    )

    S.scope_label = (
        label
    )

    S.hs_code = (
        scope[
            "hs_code"
        ]
    )

    if (
        not S.scope_history
        or S.scope_history[-1]
        != label
    ):

        S.scope_history.append(
            label
        )

    if scope[
        "hs_code"
    ]:

        remember_hs(
            scope[
                "hs_code"
            ]
        )

    if announce:

        note = (
            f"Scope: {label}"
            if not previous
            else
            f"Scope changed: "
            f"{previous} → {label}"
        )

        push_turn(
            "system",
            note
        )


def apply_engine_response(
    resp: dict
):

    parsed = consume(
        resp
    )

    for t in parsed[
        "texts"
    ]:

        push_turn(
            "assistant",
            t,
            parsed["trace"]
        )

    S.options = (
        parsed["options"]
        or S.options
    )

    S.selecting = (
        ENGINE.scope_pending(
            S.sid
        )
    )

    S.pending_confirm = (
        parsed["confirm"]
    )

    sync_scope()

    return parsed


def record_query(
    text: str
):

    S.append_queries.append(
        text
    )

    if (
        len(S.append_queries)
        > MAX_SESSION_QUERIES
    ):

        try:

            S.append_queries = [
                query_summary(
                    S.append_queries
                )[0]
            ]

        except Exception as exc:

            qr.warn(
                f"Query summary failed: "
                f"{exc}"
            )

    if S.session_id is not None:

        S.persona_turns.append(
            {
                "role":
                    "user",

                "content":
                    text
            }
        )

        try:

            # same as build_and_save_persona(), with the save held back until
            # the question commits (a stopped question saves nothing)
            S.persona = update_persona_after_turn(
                persona=(
                    S.persona
                    if S.persona is not None
                    else load_persona(S.session_id)
                ),
                messages_for_memory=S.persona_turns,
                user_id=S.session_id,
                recent_turns=1,
            )
            qr.persist(save_persona, S.persona, S.session_id)

        except Exception as exc:

            qr.warn(
                f"Persona update failed: "
                f"{exc}"
            )


def attach_meta():

    if (
        not S.turns
        or S.turns[-1]["role"]
        != "assistant"
    ):

        return

    tr = (
        S.turns[-1].get(
            "trace"
        )
        or {}
    )

    tr[
        "route"
    ] = S.last_route

    if S.last_resolution:

        tr[
            "resolution"
        ] = (
            S.last_resolution
        )

    S.turns[-1][
        "trace"
    ] = tr


def trade_succeeded() -> bool:

    if (
        not S.turns
        or S.turns[-1]["role"]
        != "assistant"
    ):

        return False

    trace = (
        S.turns[-1].get(
            "trace"
        )
        or {}
    )

    stage = (
        trace.get(
            "meta"
        )
        or {}
    ).get(
        "stage"
    )

    if (
        stage
        and stage
        != "success"
    ):

        return False

    if trace.get(
        "error"
    ):

        return False

    if "rows" in trace:

        return bool(
            trace.get(
                "rows"
            )
        )

    return True


def maybe_web(
    query: str,
    memory: dict,
    route: str
):

    data_ok = (
        trade_succeeded()
    )

    if (
        route != "WEB"
        and data_ok
    ):

        return

    if data_ok:

        heading = (
            "Additional context "
            "from the web"
        )

    else:

        heading = (
            "Your trade records had "
            "nothing to answer this, "
            "so here is what the web says"
        )

    with st.spinner(
        "Looking this up on the web..."
    ):

        result = web_search(
            query,
            memory
        )

    block = as_context(
        result,
        heading
    )

    if not block:

        if not data_ok:

            push_turn(
                "assistant",

                "Nothing came back "
                "from your trade records "
                "or the web for that. "
                "Try rephrasing it.",

                {
                    "route":
                        route,

                    "web":
                        result
                }
            )

        return

    push_turn(
        "assistant",
        block,
        {
            "route":
                "WEB",

            "web":
                result,

            "data_ok":
                data_ok,

            "resolution":
                S.last_resolution
        }
    )


def chat_history() -> list:

    out = []

    for t in S.turns:

        if (
            t["role"]
            == "user"
        ):

            out.append(
                {
                    "role":
                        "USER",

                    "content":
                        t["content"]
                }
            )

        elif (
            t["role"]
            == "assistant"
        ):

            out.append(
                {
                    "role":
                        "EXIRA",

                    "content":
                        t["content"]
                }
            )

    return out[-12:]



RESOLVED_CHARS = 600


def memory_entry(text: str, sent: str) -> str:
    """What goes into current_session_queries: the user's own words only."""
    return (text or "").strip()


def trace_ok(trace: dict) -> bool:
    """True only when the engine actually returned rows."""
    trace = trace or {}
    stage = (trace.get("meta") or {}).get("stage")
    if stage and stage != "success":
        return False
    if trace.get("error"):
        return False
    if (trace.get("meta") or {}).get("data_status") in {"NO_DATA", "UNKNOWN"}:
        return False
    if (trace.get("meta") or {}).get("data_status") == "INSUFFICIENT_HISTORY":
        return True
    if "rows" in trace:
        return bool(trace.get("rows"))
    return True


def current_currency_context() -> dict:
    return S.get("currency_context") or {"active": False, "status": "no_conversion"}


def currency_execution_text(text: str) -> str:
    return rewrite_query_to_usd(text, current_currency_context())


def currency_display_response(resp: dict) -> dict:
    return convert_engine_response_for_user(resp, current_currency_context())


# ─────────────── handlers the connector calls ───────────────

def ui_personal(question: str) -> str:
    qr.step("profile")
    return answer_from_memory(question, build_memory())


def ui_web(question: str) -> str:
    qr.step("web")
    result = web_search(question, build_memory())
    S.last_web = result
    return as_context(result, "From the web")


def _trade_task_query(task: dict) -> str:
    """Read the executable query from a Trade Mini Connector task."""
    return str(
        task.get("resolved_query")
        or task.get("query")
        or task.get("question")
        or task.get("text")
        or ""
    ).strip()


def _task_hs_scope(task: dict, route: str) -> dict:
    """HS scope from the HS layer for this task, as the route should see it.
    Always a dict for TEXT2SQL (empty = no scope), so text2sql never runs its own
    HS ladder or picker."""
    return HS.for_route(task.get("hs_scope"), route) or {"products": [], "hs_only": []}


def _text2sql_task_handler(task: dict) -> dict:
    """
    Execute ONE atomic Trade task through the existing Text2SQL engine.

    This is the old ui_trade engine behavior, moved behind the new
    Trade Router / Mini Connector architecture.
    """
    question = _trade_task_query(task)
    execution_question = currency_execution_text(question)

    if not question:
        return {
            "text": "",
            "ok": False,
            "pending": False,
            "needs_answer": False,
            "error": "TEXT2SQL task has an empty query.",
        }

    raw_resp = ENGINE.send(S.sid, execution_question, source="resolved_dependency" if task.get("bound_product") else ("resolved_discovery" if task.get("discover_product") else ("split_task" if task.get("subquery_id") else None)), hs_scope=_task_hs_scope(task, "TEXT2SQL"))

    print(
        "RAW TEXT2SQL ENGINE RESP:",
        json.dumps(raw_resp, default=str)[:],
    )

    resp = currency_display_response(raw_resp)
    parsed = consume(resp)

    if parsed["options"]:
        S.options = parsed["options"]

    S.selecting = ENGINE.scope_pending(S.sid)
    sync_scope()

    if S.selecting:
        # Show the domain question so the user knows what is being asked.
        for t in parsed["texts"]:
            push_turn("assistant", t)

        return {
            "text": "",
            "ok": False,
            "pending": True,
            "needs_answer": False,
        }
    
    if task.get("subquery_id") and ENGINE.clarification_pending(S.sid):
        return {"status": "FINAL", "text": "This part requires additional clarification before the trade scope can be verified.",
                "ok": False, "pending": False, "needs_answer": False, "error": "UNRESOLVED_SPLIT_CLARIFICATION"}

    if ENGINE.clarification_pending(S.sid):
        asked = "\n".join(
            t
            for t in parsed["texts"]
            if t
        ).strip()

        for t in parsed["texts"]:
            push_turn("assistant", t)

        opts = options_from(asked)

        if not opts:
            opts = (
                parsed["options"]
                or S.options
            )[:3]

        if not opts:
            return {
                "text": asked,
                "ok": False,
                "pending": False,
                "needs_answer": False,
            }

        S.pending_clarify = {
            "qid": "",
            "question": asked,
            "options": opts,
        }

        return {
            "text": "",
            "ok": False,
            "pending": False,
            "needs_answer": True,
        }

    trace = parsed["trace"]

    if parsed["confirm"]:
        done_raw = ENGINE.confirm(
            S.sid,
            "proceed",
        )

        parsed = consume(currency_display_response(done_raw))

        if parsed["options"]:
            S.options = parsed["options"]

        sync_scope()

        trace = (
            parsed["trace"]
            or trace
        )

    if trace:
        S.last_trade_trace = trace

        S.flow_traces.append(
            {
                "question": question,
                "task_id": str(
                    task.get("task_id")
                    or task.get("id")
                    or ""
                ),
                "trace": trace,
            }
        )

    answer_text = "\n".join(
        t
        for t in parsed["texts"]
        if t
    ).strip()

    return {
        "status": "FINAL",
        "text": answer_text,
        "ok": trace_ok(trace),
        "pending": False,
        "needs_answer": False,
        "data": trace,
        "generated_questions": [],
    }


def _comtrade_task_handler(task: dict) -> dict:
    """
    COMTRADE executor: ONE atomic Trade task on UN Comtrade country-level data.

        Decision Layer -> Mini Connector -> Trade Router -> HERE
            -> trade_decision.comtrade.send(S.sid, query)

    Stateful in the same engine session (its own session["comtrade"] section).
    Same behaviour as the Text2SQL handler: no HS picker, clarification pauses the
    flow (sub-queries auto-answer), confirmation is auto-proceeded.
    """
    question = _trade_task_query(task)

    if not question:
        return {
            "text": "",
            "ok": False,
            "pending": False,
            "needs_answer": False,
            "error": "COMTRADE task has an empty query.",
        }

    resp = COMTRADE.send(S.sid, question, source="resolved_dependency" if task.get("bound_product") else ("split_task" if task.get("subquery_id") else None), hs_contract=HS.comtrade_contract(task.get("hs_scope")))

    print(
        "RAW COMTRADE RESP:",
        json.dumps(resp, default=str)[:],
    )

    if resp.get("error"):
        return {
            "text": "",
            "ok": False,
            "pending": False,
            "needs_answer": False,
            "error": str(resp["error"]),
        }

    parsed = consume(resp)

    if parsed["options"]:
        S.options = parsed["options"]

    if task.get("subquery_id") and COMTRADE.clarification_pending(S.sid):
        return {"status": "FINAL", "text": "This part requires additional clarification before the trade scope can be verified.",
                "ok": False, "pending": False, "needs_answer": False, "error": "UNRESOLVED_SPLIT_CLARIFICATION"}

    if COMTRADE.clarification_pending(S.sid):
        asked = "\n".join(t for t in parsed["texts"] if t).strip()

        for t in parsed["texts"]:
            push_turn("assistant", t)

        opts = options_from(asked) or (parsed["options"] or S.options)[:3]

        if not opts:
            return {
                "text": asked,
                "ok": False,
                "pending": False,
                "needs_answer": False,
            }

        S.pending_clarify = {
            "qid": "",
            "question": asked,
            "options": opts,
            "route": "COMTRADE",       # the answer goes back to comtrade, not text2sql
        }

        return {
            "text": "",
            "ok": False,
            "pending": False,
            "needs_answer": True,
        }

    trace = parsed["trace"]

    if parsed["confirm"]:
        parsed = consume(COMTRADE.confirm(S.sid, "proceed"))

        if parsed["options"]:
            S.options = parsed["options"]

        trace = parsed["trace"] or trace

    if trace:
        S.last_trade_trace = trace

        S.flow_traces.append(
            {
                "question": question,
                "task_id": str(task.get("task_id") or task.get("id") or ""),
                "trace": trace,
            }
        )

    answer_text = "\n".join(t for t in parsed["texts"] if t).strip()

    return {
        "status": "FINAL",
        "text": answer_text,
        "ok": bool(trace) and (trace.get("meta") or {}).get("stage") == "success"
              and trace_ok(trace),
        "pending": False,
        "needs_answer": False,
        "data": trace,
        "generated_questions": [],
    }


def _thinking_task_handler(task: dict) -> dict:
    """
    THINKING executor: runs the Thinking Layer for one trade task.

        Decision Layer -> Mini Connector -> Trade Router -> HERE
            -> trade_decision.thinking.thinking_master.run(query, S.sid, dependency_answers)

    The thinking master runs its own sub-question loop (max 5) and returns a
    final answer, so this always returns status FINAL. The full result (charts,
    steps) is kept in S.thinking_results and attached to the turn by finish_flow.
    """
    query = _trade_task_query(task)
    execution_query = currency_execution_text(query)

    dependency_answers = (
        task.get("dependency_answers")
        or {}
    )

    # HS codes were resolved by the HS layer above the routes: the thinking master
    # adds them to each sub-question that names the product.
    if HS.has_scope(task.get("hs_scope")):
        S.thinking_hs.append({"question": query, "hs_scope": HS.for_route(task.get("hs_scope"), "THINKING")})

    final_raw = thinking_run(
        execution_query,
        S.sid,
        dependency_answers=dependency_answers,
        scope=task.get("hs_scope"),
    )
    final = convert_result_for_user(final_raw, current_currency_context())

    print(
        "\n========== THINKING LAYER =========="
    )
    for step in final.get("steps") or []:
        print(
            f"  step {step['n']} [{step['tool']}] {step['status']}: "
            f"{step['sub_question']}"
        )
    print(
        f"  stopped: {final.get('stopped_reason')}  ({final.get('seconds')}s)"
    )
    if final.get("error"):
        print(f"  error: {final['error']}")
    print(
        "====================================\n"
    )

    S.thinking_results.append(
        {
            "task_id": (
                task.get("task_id")
                or task.get("id")
            ),
            **final,
        }
    )

    answered = any(
        step.get("status") == "ok"
        for step in final.get("steps") or []
    ) or (
        not final.get("steps")
        and bool(dependency_answers)
        and not final.get("error")
    )

    return {
        "status": "FINAL",
        "answer": final.get("text", ""),
        "ok": bool(final.get("text")) and answered,
        "data": {
            "thinking": True,
            "task_id": task.get("task_id") or task.get("id"),
            "stopped_reason": final.get("stopped_reason"),
            "steps_used": final.get("steps_used"),
        },
        "error": final.get("error") or "",
        "generated_questions": [],
    }


def ui_trade(
    question: str,
    node: dict = None,
) -> dict:
    """
    Execute one outer TRADE parent through the new Trade Mini Connector.

    Flow:
        FlowRun
            -> ui_trade(question, node)
            -> execute_trade_parent(...)
            -> trade_router.py
               -> TEXT2SQL
               -> THINKING

    The complete Decision Layer result is attached to node["trade_decision"]
    before FlowRun starts.
    """
    qr.step("trade")

    # HS resolution layer: where did this node's products come from? (WEB/PERSONAL
    # parents enable the web HS6 step). Reset to {} for nodes without context.
    if S.sid:
        ENGINE.set_hs_context(
            S.sid,
            (node or {}).get("hs_context") if isinstance(node, dict) else {},
        )

    # ---------------------------------------------------------
    # Safety / backward-compatible fallback
    # ---------------------------------------------------------
    #
    # If this function is called outside the new FlowRun path,
    # there may be no full node yet. Preserve the old Text2SQL
    # behavior rather than crashing.
    # ---------------------------------------------------------

    if not isinstance(node, dict):
        return _text2sql_task_handler(
            {
                "task_id": "legacy-trade",
                "id": "legacy-trade",
                "query": question,
                "text": question,
                "route": "TRADE",
                "trade_executor": "TEXT2SQL",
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
                "query": question,
                "text": question,
                "resolved_query": question,
                "trade_executor": "TEXT2SQL",
            }
        )

    # ---------------------------------------------------------
    # Preserve FlowRun's rewritten runtime question.
    # ---------------------------------------------------------
    #
    # This matters when the outer Flow Builder node depends on
    # an earlier outer node. FlowRun may rewrite the question
    # using the earlier answer before dispatching it here.
    # ---------------------------------------------------------

    runtime_node = dict(node)

    runtime_node[
        "resolved_query"
    ] = question

    runtime_node[
        "query"
    ] = question

    runtime_node[
        "text"
    ] = question

    # ---------------------------------------------------------
    # Execute DIRECT / SPLIT through the Mini Connector.
    # ---------------------------------------------------------

    result = execute_trade_parent(
        parent_node=runtime_node,
        text2sql_handler=
            _text2sql_task_handler,
        thinking_handler=
            _thinking_task_handler,
        comtrade_handler=
            _comtrade_task_handler,
    )

    S.last_trade_execution = result

    print(f"\n===== TRADE RESULT {result.get('parent_id')} · {result.get('decision_type')} =====")
    for part_id, part in (result.get("parts") or {}).items():
        print(f"  [{part_id}] {part.get('executor')} · ok={part.get('ok')}")
        print(f"  {str(part.get('text') or part.get('error') or '').strip()[:800]}")
    print("=" * 50 + "\n")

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


FLOW_HANDLERS = {"personal": ui_personal, "trade": ui_trade, "web": ui_web}


# The connector's final combine pass is "Writing the answer" in the progress
# checklist. Wrapped here so summarizer/connector.py stays untouched; the step
# is a no-op outside a question run.
if not getattr(FlowRun._combine, "_exira_step", False):
    _connector_combine = FlowRun._combine

    def _combine_with_step(self):
        qr.step("write")
        return _connector_combine(self)

    _combine_with_step._exira_step = True
    FlowRun._combine = _combine_with_step


# ─────────────── the flow ───────────────

def last_assistant_text() -> str:
    """The newest assistant turn, for capturing the button path."""
    return next((t["content"] for t in reversed(S.turns)
                 if t["role"] == "assistant" and t["content"]), "")


def finish_flow(out: dict):
    """Called with a FlowRun result. Pushes the answer, or waits for a pick."""
    if out["status"] == "needs_hs_pick":
        # ui_trade already showed the question and the options; S.selecting is on
        return
    if out["status"] == "needs_answer":
        if S.pending_clarify:
            S.pending_clarify["qid"] = out.get("qid", "")
        return

    S.flow_run = None
    trace = dict(S.last_trade_trace or {})
    trace["route"] = S.last_route
    trace["resolution"] = S.last_resolution
    trace["flow"] = S.last_flow
    if S.last_trade_execution:
        trace["trade_execution"] = S.last_trade_execution
    trace["parts"] = out.get("answers") or {}
    trace["asked"] = out.get("asked") or {}

    # one entry per TRADE node, matched back to its question id
    asked = out.get("asked") or {}
    by_question = {v: k for k, v in asked.items()}
    charts = []
    for item in S.flow_traces:
        qid = by_question.get(item["question"])
        if qid:
            charts.append({"qid": qid, "trace": item["trace"]})
    charts.sort(key=lambda c: c["qid"])
    hs_resolutions = []
    for item in S.flow_traces:
        hs = (item.get("trace") or {}).get("hs_resolution")
        if hs:
            hs_resolutions.append({"question": item.get("question") or "", **hs})
    hs_resolutions.extend(S.thinking_hs or [])
    if not hs_resolutions and (S.last_trade_trace or {}).get("hs_resolution"):
        hs_resolutions.append(S.last_trade_trace["hs_resolution"])
    if hs_resolutions:
        trace["hs_resolutions"] = hs_resolutions
    if len(charts) > 1:
        trace["charts"] = charts
    if S.last_web:
        trace["web"] = S.last_web
    if S.thinking_results:
        trace["thinking"] = S.thinking_results
    currency_ctx = current_currency_context()
    if currency_ctx.get("active"):
        trace["currency"] = currency_trace(currency_ctx)

    # Which meaning of a word was used ("nuts"), when the HS layer chose one instead of asking.
    assumed = HS.what_was_assumed(S.last_flow)
    if assumed and out.get("answer"):
        out["answer"] = f"{out['answer']}\n\n{assumed}"

    trace = stamp_execution_context(trace)
    qr.step("write")
    push_turn("assistant", out["answer"], trace)
    record_query(memory_entry(S.flow_text, S.flow_sent))
    capture(S.answers, S.flow_text, out["answer"], trace=trace)
    if S.session_id is not None:
        qr.persist(db.save_answer, S.session_id, S.flow_text, out["answer"], trace=trace)

def resume_clarification(reply: str):
    """Send the user's clarification answer back into the paused node."""
    pending = S.pending_clarify
    if not pending:
        return

    options = pending["options"]
    chosen = ""

    if reply.strip().isdigit() and 1 <= int(reply) <= len(options):
        chosen = options[int(reply) - 1]
    else:
        verdict = answers_question(pending["question"], reply)
        if verdict["ok"]:
            chosen = reply.strip()
        else:
            chosen = options[0]
            push_turn("system", rejection_message(verdict["reason"], chosen))

    S.pending_clarify = None
    push_turn("user", chosen)

    # The question came from comtrade: its answer goes back to comtrade.
    if pending.get("route") == "COMTRADE":
        _resume_comtrade_clarification(chosen)
        return

    try:
        qr.step("trade")
        raw_resp = ENGINE.send(S.sid, currency_execution_text(chosen))
        parsed = consume(currency_display_response(raw_resp))
        if parsed["options"]:
            S.options = parsed["options"]
        sync_scope()

        # the answer may have named a new product, which the engine scopes first
        S.selecting = ENGINE.scope_pending(S.sid)
        if S.selecting:
            for t in parsed["texts"]:
                push_turn("assistant", t)
            return          # the HS gate in handle_message takes it from here

        # we pause once per node only, so a second question is taken as the answer
        if ENGINE.clarification_pending(S.sid):
            asked_again = "\n".join(t for t in parsed["texts"] if t).strip()
            for t in parsed["texts"]:
                push_turn("assistant", t)
            if S.flow_run:
                finish_flow(S.flow_run.supply_answer(asked_again, ok=False))
            return

        if parsed["confirm"]:
            done_raw = ENGINE.confirm(S.sid, "proceed")
            parsed = consume(currency_display_response(done_raw))
            if parsed["options"]:
                S.options = parsed["options"]
            sync_scope()

        if parsed["trace"]:
            S.last_trade_trace = parsed["trace"]
            S.flow_traces.append({"question": chosen, "trace": parsed["trace"]})

        text = "\n".join(t for t in parsed["texts"] if t).strip()
        if S.flow_run:
            finish_flow(S.flow_run.supply_answer(text, ok=bool(parsed.get("trace")) and trace_ok(parsed["trace"]), trace=parsed.get("trace")))
    except Exception as exc:
        S.flow_run = None
        push_turn("assistant", f"Error: {exc}")

def _resume_comtrade_clarification(chosen: str):
    """resume_clarification for a question asked by the COMTRADE route."""
    try:
        parsed = consume(COMTRADE.send(S.sid, chosen))
        if parsed["options"]:
            S.options = parsed["options"]

        # we pause once per node only, so a second question is taken as the answer
        if COMTRADE.clarification_pending(S.sid):
            asked_again = "\n".join(t for t in parsed["texts"] if t).strip()
            for t in parsed["texts"]:
                push_turn("assistant", t)
            if S.flow_run:
                finish_flow(S.flow_run.supply_answer(asked_again, ok=False))
            return

        if parsed["confirm"]:
            parsed = consume(COMTRADE.confirm(S.sid, "proceed"))
            if parsed["options"]:
                S.options = parsed["options"]

        if parsed["trace"]:
            S.last_trade_trace = parsed["trace"]
            S.flow_traces.append({"question": chosen, "trace": parsed["trace"]})

        text = "\n".join(t for t in parsed["texts"] if t).strip()
        if S.flow_run:
            run = S.flow_run
            trace = parsed.get("trace") or {}
            node = run.questions[run.queue[run.position]]
            if _comtrade_result_is_no_data({"executor": "COMTRADE", "data": trace}):
                # The engine-confirmed question includes the clarification; preserve
                # the original HS contract and use the exact clarified scope.
                query = trace.get("executed_question") or run.asked.get(node["id"], node["text"])
                result = _text2sql_task_handler({
                    **node, "query": query, "text": query, "resolved_query": query,
                    "trade_executor": "TEXT2SQL", "fallback_from": "COMTRADE",
                    "fallback_reason": "NO_DATA",
                })
                if result.get("needs_answer") or result.get("pending"):
                    # Preserve the clarification/picker rather than guessing.
                    return
                text = ("No matching country-level statistics were available. "
                        "The following uses available shipment records instead.\n\n"
                        + (result.get("text") or ""))
                finish_flow(run.supply_answer(text, ok=bool(result.get("ok")), trace=result.get("data")))
            else:
                finish_flow(run.supply_answer(text, ok=bool(trace) and trace_ok(trace), trace=trace))
    except Exception as exc:
        S.flow_run = None
        push_turn("assistant", f"Error: {exc}")


def start_flow(text: str, sent: str, memory: dict):
    """Build, classify, apply trade decisions, and start a flow."""
    qr.step("plan")

    # Existing Flow Builder + high-level classifier.
    flow = tag_flow(
        build_flow(sent, memory),
        memory,
    )

    # Currency conversion sits after Flow Builder/classification and before the
    # Trade Decision Layer. It runs only when this request actually contains
    # at least one TRADE node. One frozen rate is shared by the whole request.
    has_trade = any((n.get("route") or "TRADE") == "TRADE" for n in flow.get("questions", []))
    currency_ctx = (
        resolve_request_currency_context(
            current_message=text,
            resolved_query=sent,
            memory=memory,
        )
        if has_trade
        else {"active": False, "status": "no_conversion"}
    )
    S.currency_context = currency_ctx
    if currency_ctx.get("status") in {"ambiguous", "error"}:
        detail = currency_ctx.get("ambiguity") or currency_ctx.get("reason") or "Currency could not be resolved safely."
        push_turn(
            "assistant",
            f"I could not safely resolve the currency for this trade query. {detail} Please specify the currency name or ISO code.",
            {"route": "CURRENCY", "currency": currency_trace(currency_ctx)},
        )
        return
    if currency_ctx.get("active"):
        print("\n===== CURRENCY RESOLVER =====")
        print(json.dumps(currency_trace(currency_ctx), indent=2, ensure_ascii=False, default=str))
        print("================================\n")

    # HS layer: once per TRADE node, above the three trade routes.
    resolved = HS.resolve_flow(flow, S.sid)
    if resolved["picker"]:
        _ask_hs_pick(resolved, text, sent, memory)
        return

    _run_flow(resolved["flow"], text, sent, memory)


def _ask_hs_pick(resolved: dict, text: str, sent: str, memory: dict):
    """The HS layer needs the user to pick an HS domain before the flow can start."""
    pick = resolved["picker"]
    S.pending_hs_pick = {"flow": resolved["flow"], "pick": pick,
                         "text": text, "sent": sent, "memory": memory}
    S.options = list(pick["labels"])
    S.selecting = True
    push_turn("assistant", pick["question"])


def resume_hs_pick(reply: str):
    """User answered the HS layer's domain picker: record it, finish the HS layer,
    then start the flow that was waiting."""
    pending = S.get("pending_hs_pick")
    S.pending_hs_pick = None
    S.selecting = False
    if not pending:
        return
    try:
        HS.apply_picker_answer(pending["flow"], S.sid, pending["pick"], reply)
        resolved = HS.resolve_flow(pending["flow"], S.sid)
        if resolved["picker"]:
            _ask_hs_pick(resolved, pending["text"], pending["sent"], pending["memory"])
            return
        _run_flow(resolved["flow"], pending["text"], pending["sent"], pending["memory"])
    except Exception as exc:
        S.flow_run = None
        push_turn("assistant", f"Error: {exc}")


def _run_flow(flow: dict, text: str, sent: str, memory: dict):
    """Trade decisions, then walk the flow (after the HS layer)."""
    # New Trade Decision Layer.
    # PERSONAL / WEB nodes remain unchanged.
    # TRADE nodes receive trade_decision and, for DIRECT decisions,
    # trade_executor = TEXT2SQL or THINKING.
    flow = attach_trade_decisions(flow)
    qr.plan_steps(n.get("route") or "TRADE" for n in flow.get("questions", []))

    # Temporary debug output while integrating the new architecture.
    print("\n===== TRADE DECISIONS =====")
    for node in flow.get("questions", []):
        d = node.get("trade_decision")
        if not d:
            continue
        if d.get("decision_type") == "SPLIT":
            print(f"  {node['id']}: SPLIT")
            for sq in d.get("subqueries") or []:
                print(f"     {sq['subquery_id']} -> {sq['execution_route']}: {sq['query']}")
        else:
            print(f"  {node['id']}: DIRECT -> {d.get('execution_route')}")
    print("===========================\n")
   

    S.last_flow = flow
    S.last_route = (
        flow["questions"][0].get("route", "TRADE")
        if len(flow["questions"]) == 1
        else "FLOW"
    )
    S.flow_text, S.flow_sent = text, sent
    S.last_trade_trace = None
    S.last_trade_execution = None
    S.flow_traces = []
    S.thinking_hs = []
    S.thinking_results = []
    S.last_web = None

    # Existing outer connector remains unchanged at this stage.
    S.flow_run = FlowRun(
        flow,
        memory,
        FLOW_HANDLERS,
        original_question=sent,
    )
    finish_flow(S.flow_run.start())


def ensure_engine_session() -> bool:
    """Make sure this chat's engine session still exists in the store.

    If it expired (idle past the TTL) or was removed, start a new one,
    save its id on the chat session and restore the HS scope.
    Returns True when the engine session was replaced.
    """
    old = S.get("sid")
    if ENGINE.exists(old):
        return False

    S.sid = ENGINE.start()
    if S.get("session_id") is not None:
        db.save_session(S.session_id, engine_sid=S.sid)
    ENGINE.inject_memory(S.sid, build_memory())
    if S.get("hs_code"):
        try:
            ENGINE.set_hs(S.sid, S.hs_code)
        except Exception:
            pass
    else:
        ENGINE.skip_setup(S.sid)

    # whatever the old engine session was waiting for is gone with it
    S.selecting = False
    S.pending_clarify = None
    S.pending_confirm = None
    S.pending_hs_pick = None
    S.flow_run = None

    print(f"[ENGINE RECOVER] session_id={S.get('session_id')} old={old} new={S.sid}")
    return True


def handle_message(text: str, from_list: bool = False):
    text = (text or "").strip()
    if not text:
        return

    # the user turn is already on screen; drop it from the history we analyse
    history = chat_history()
    while history and history[-1]["role"] == "USER":
        history.pop()

    ensure_engine_session()
    ENGINE.inject_memory(S.sid, build_memory())

    # ---- the HS layer's domain pick, before the flow starts ----
    if S.get("pending_hs_pick"):
        pick = S.pending_hs_pick["pick"]
        if HS.read_pick_reply(pick, text) != "new_question":
            resume_hs_pick(text)            # an unclear reply is asked once more, then the first option is taken
            return
        # A new question closes the picker. It must not run with the old product.
        S.pending_hs_pick = None
        S.selecting = False
        S.options = []

    # ---- an HS domain pick, possibly in the middle of a flow ----
    if S.pending_clarify:
        resume_clarification(text)
        return
    if S.selecting:
        try:
            qr.step("trade")
            raw_resp = ENGINE.send(S.sid, currency_execution_text(text))
            apply_engine_response(currency_display_response(raw_resp))
        except Exception as exc:
            push_turn("assistant", f"Error: {exc}")
            return
        if not S.selecting and S.flow_run is not None:
            try:
                finish_flow(S.flow_run.resume())
            except Exception as exc:
                S.flow_run = None
                push_turn("assistant", f"Error: {exc}")
        return

    qr.step("understand")
    memory = build_memory()

    # ---- deterministic HS-scope recall ----
    # "Which HS code did you use for that analysis?" is not a new trade query.
    # Answer from the exact active scope/cache before Analyzer -> Flow Builder.
    hs_recall = answer_hs_scope_recall(
        text,
        current_scope=(ENGINE.current_scope(S.sid) if S.sid else {}),
        hs_cache=memory.get("hs_cache") or {},
        recent_questions=S.append_queries,
        captured_responses=S.answers,
    )
    if hs_recall is not None:
        S.last_route = "HS_SCOPE_RECALL"
        S.last_flow = None
        push_turn(
            "assistant",
            hs_recall,
            {"route": "HS_SCOPE_RECALL", "scope": ENGINE.current_scope(S.sid) if S.sid else {}},
        )
        return

    # ---- suggested question is already standalone ----
    #
    # Previously this path called ENGINE.send() directly, which bypassed
    # Flow Builder -> Classifier -> Trade Decision Layer.
    # Suggested questions now use the same orchestration path as normal queries.
    if from_list:
        S.last_resolution = None
        sent = text

        try:
            start_flow(
                text=text,
                sent=sent,
                memory=memory,
            )
        except Exception as exc:
            S.flow_run = None
            push_turn(
                "assistant",
                f"Error: {exc}",
            )

        return

    # ---- resolve, then split, tag and walk ----
    S.last_resolution = resolve_query(text, history, memory)

    if S.last_resolution["blocked"]:
        push_turn("assistant", S.last_resolution["message"],
                  {"route": "BLOCKED", "resolution": S.last_resolution})
        return

    # asking about an answer they already have: nothing downstream runs
    if S.last_resolution.get("recall"):
        S.last_route = "ANSWER_RECALL"
        S.last_flow = None
        answer = summarise_answers(text, S.answers,
                                   S.last_resolution.get("recall_scope", "last"))
        push_turn("assistant", answer,
                  {"route": "ANSWER_RECALL", "resolution": S.last_resolution})
        return

    if S.last_resolution["dropped_note"]:
        push_turn("system", S.last_resolution["dropped_note"])

    sent = S.last_resolution["resolved_query"] or text

    try:
        start_flow(text, sent, memory)
    except Exception as exc:
        S.flow_run = None
        push_turn("assistant", f"Error: {exc}")

def run_confirm(
    decision: str,
    sent: str = "",
    memory: dict = None,
    route: str = "TRADE"
):

    S.pending_confirm = None

    if ensure_engine_session():
        push_turn(
            "assistant",
            "This session was idle for too long, so the pending query was cleared. "
            "Please ask it again."
        )
        return

    try:

        apply_engine_response(
            ENGINE.confirm(
                S.sid,
                decision
            )
        )

    except Exception as exc:

        push_turn(
            "assistant",
            f"Error: {exc}"
        )

        return

    if decision == "proceed":

        attach_meta()

        if sent:

            maybe_web(
                sent,
                memory or build_memory(),
                route
            )

        last_user = next(
            (
                t["content"]
                for t in reversed(
                    S.turns
                )
                if t["role"]
                == "user"
            ),
            ""
        )

        if last_user:

            record_query(
                last_user
            )

            answer_text = last_assistant_text()
            capture(
                S.answers,
                last_user,
                answer_text
            )
            if S.session_id is not None:
                qr.persist(db.save_answer, S.session_id, last_user, answer_text, trace=(S.turns[-1].get("trace") if S.turns else None))


def remember_hs(
    code: str
):

    if any(
        c["code"] == code
        for c in S.candidates
    ):

        return

    S.candidates.append(
        {
            "code":
                code,

            "domain":
                HS2_DOMAIN_MAP.get(
                    code[:2].zfill(2),
                    "Unknown / Other"
                ),

            "source":
                "current_session",
        }
    )

    S.candidates.sort(
        key=lambda x:
            x["code"]
    )


def switch_scope(
    choice: str
):

    ensure_engine_session()

    code = re.sub(
        r"[.\-\s]",
        "",
        choice or ""
    )

    if re.fullmatch(
        r"\d{2,10}",
        code
    ):

        S.hs_code = code

        S.scope_label = (
            f"HS {code}"
        )

        remember_hs(
            code
        )

        ENGINE.set_hs(
            S.sid,
            code
        )

        S.selecting = False

        S.options = [
            f"Who are the top buyers "
            f"of HS {code} "
            f"in the last 24 months?",

            f"Which countries are showing "
            f"increasing demand for "
            f"HS {code} "
            f"in the last 24 months?",

            f"Which month does demand "
            f"for HS {code} usually peak "
            f"over the last 36 months?",
        ]

        push_turn(
            "system",
            f"Scope changed to HS {code}"
        )

    else:

        S.hs_code = None

        S.scope_label = (
            choice
        )

        push_turn(
            "user",
            choice
        )

        try:

            apply_engine_response(
                ENGINE.send(
                    S.sid,
                    choice
                )
            )

        except Exception as exc:

            push_turn(
                "assistant",
                f"Error: {exc}"
            )

    S.show_hs_panel = False


WELCOME_MESSAGE = (
    "Welcome! Ask about any product, HS code, market, buyer or supplier. "
    "There is no trade scope yet: it is set automatically from your first "
    "product question and keeps updating as you go."
)


def start_engine_session(
    opening: str
):

    S.sid = (
        ENGINE.start()
    )
    print(f"[NEW ENGINE] session_id={S.get('session_id')} engine_sid={S.sid}")

    # link the engine session to this chat so a resume can reattach to it
    if S.get("session_id") is not None:
        db.save_session(S.session_id, engine_sid=S.sid)

    ENGINE.inject_memory(
        S.sid,
        build_memory()
    )

    # no opening (new session without a scope): just greet; the first
    # product question sets the scope through the normal engine flow
    if not opening:
        ENGINE.skip_setup(S.sid)
        push_turn("assistant", WELCOME_MESSAGE)
        return

    try:

        apply_engine_response(
            ENGINE.send(
                S.sid,
                opening
            )
        )

    except Exception as exc:

        push_turn(
            "assistant",
            f"Error starting session: "
            f"{exc}"
        )


# =========================================================
# LOGIN PAGE
# =========================================================

def page_login():

    _hero(
        "Welcome to EXIRA",
        "Your trade-intelligence workspace for products, markets, buyers, "
        "suppliers and shipment analytics.",
        "Secure workspace",
    )

    left, center, right = st.columns([1.15, 1.7, 1.15])

    with center:
        with st.container(border=True):
            st.markdown("### Sign in")
            st.caption(
                "Enter your user ID to load your companies and continue."
            )

            try:
                db.init_db()
            except Exception as exc:
                st.error(f"Database init failed: {exc}")

            userid = st.text_input(
                "User ID",
                key="login_userid",
                placeholder="e.g. baxter_user_001",
            ).strip()

            if not st.button("Continue to EXIRA", type="primary",
                             use_container_width=True):
                return

            if not userid:
                st.error("User id cannot be empty.")
                return

            S.userid = userid

            try:
                db.ensure_user(userid)
                S.companies = db.list_companies(userid)
            except Exception as exc:
                st.error(f"Lookup failed: {exc}")
                return

            # a user with no company has to onboard one first
            S.stage = "company_picker" if S.companies else "onboarding"
            st.rerun()

# =========================================================
# START SCOPE
# =========================================================

def begin_with(choice: str):
    """Create a session for the chosen scope, then open the chat."""
    code = re.sub(r"[.\-\s]", "", choice)

    if re.fullmatch(r"\d{2,10}", code):
        S.hs_code = code
        S.scope_label = f"HS {code}"
        remember_hs(code)
        opening = f"HS {code}"
    else:
        S.hs_code = None
        S.scope_label = choice
        opening = choice

    if S.session_id is None:
        sid = db.create_session(
            S.company_id,
            scope_label=S.scope_label,
            hs_code=S.hs_code or "",
        )
        if sid is None:
            st.error("That company already has 10 sessions. Delete one first.")
            S.stage = "session_picker"
            return

        S.session_id = sid
        row = db.get_session(sid)
        S.session_slot = row["slot"] if row else None
        S.persona = load_persona(sid)
    else:
        db.save_session(S.session_id, scope_label=S.scope_label,
                        hs_code=S.hs_code or "")

    S.stage = "chat"
    start_engine_session(opening)
    S.scope_history = [S.scope_label] if S.scope_label else []


def begin_without_scope():
    """Create a session with no scope and open the chat straight away.

    The first product question sets the scope through the existing engine
    flow (HS picker / sync_scope), exactly like a scope change mid-chat.
    """
    S.hs_code = None
    S.scope_label = ""

    if S.session_id is None:
        sid = db.create_session(S.company_id, scope_label="", hs_code="")
        if sid is None:
            st.error("That company already has 10 sessions. Delete one first.")
            S.stage = "session_picker"
            return

        S.session_id = sid
        row = db.get_session(sid)
        S.session_slot = row["slot"] if row else None
        S.persona = load_persona(sid)

    S.stage = "chat"
    start_engine_session("")
    S.scope_history = []

# =========================================================
# COMPANY AND SESSION PICKERS
# =========================================================

def open_company(company_id: int):
    """Load a company and move to its session list."""
    company = db.get_company(company_id)
    if not company:
        st.error("That company is no longer there.")
        S.companies = db.list_companies(S.userid)
        return

    S.company_id = company_id
    S.company_slot = company["slot"]
    S.company_name = company["company_name"]
    S.user_product_info = company["company_profile"] or ""

    # a company switch resets everything below it
    S.session_id = None
    S.session_slot = None
    S.old_session = ""
    S.persona = None
    S.answers = []
    S.turns = []
    clear_question_ui()
    S.append_queries = []
    S.scope_label = ""
    S.scope_history = []
    S.hs_code = None
    S.options = []
    S.selecting = False
    S.pending_hs_pick = None
    S.candidates = collect_hs_from_memory(build_memory(), HS2_DOMAIN_MAP)

    db.touch_company(company_id)
    S.sessions = db.list_sessions(company_id)
    S.stage = "session_picker"


def resume_session(session_id: int):
    """Reopen a past session: summary, persona, scope, answers and chat."""
    row = db.get_session(session_id)
    if not row:
        st.error("That session is no longer there.")
        S.sessions = db.list_sessions(S.company_id)
        return

    S.session_id = session_id
    S.session_slot = row["slot"]
    S.old_session = row["session_summary"] or ""
    S.persona = load_persona(session_id)
    S.scope_label = row["scope_label"] or ""
    S.hs_code = row["hs_code"]
    S.scope_history = [S.scope_label] if S.scope_label else []

    # rebuild the chat window from the stored question/answer pairs
    S.answers = db.get_answers(session_id)
    S.turns = []
    clear_question_ui()
    for item in S.answers:
        if item.get("question"):
            push_turn("user", item["question"])
        push_turn("assistant", item["answer"], item.get("trace"))

    S.append_queries = [a["question"] for a in S.answers if a.get("question")][-MAX_SESSION_QUERIES:]
    S.options = []
    S.selecting = False
    S.pending_hs_pick = None
    S.pending_clarify = None
    S.pending_input = None
    S.flow_run = None
    S.candidates = collect_hs_from_memory(build_memory(), HS2_DOMAIN_MAP)

    db.touch_session(session_id)

    # reattach to the stored engine session if it hasn't expired,
    # otherwise start a fresh one and point it at the saved scope
    if ENGINE.exists(row.get("engine_sid")):
        S.sid = row["engine_sid"]
        ENGINE.inject_memory(S.sid, build_memory())
    else:
        S.sid = ENGINE.start()
        db.save_session(session_id, engine_sid=S.sid)
        ENGINE.inject_memory(S.sid, build_memory())
        if S.hs_code:
            try:
                ENGINE.set_hs(S.sid, S.hs_code)
            except Exception:
                pass
        else:
            ENGINE.skip_setup(S.sid)
    print(f"[RESUME] session_id={session_id} stored={row.get('engine_sid')} using={S.sid}")

    S.stage = "chat"


def page_company_picker():
    S.companies = db.list_companies(S.userid)
    free = db.company_slots_free(S.userid)
    limit = db.company_limit(S.userid)
    fixed = limit <= 1            # one-company users can't delete or replace it

    _hero(
        "Your company" if fixed else "Your companies",
        "Your company keeps its profile and up to 10 separate sessions."
        if fixed else
        "Each company keeps its own profile and up to 10 separate sessions. "
        "Pick one to carry on, or add another.",
        f"{len(S.companies)} of {limit} used",
    )

    if not S.companies:
        st.info("No companies yet. Add your first one to get started.")

    for company in S.companies:
        with st.container(border=True):
            left, right = st.columns([4, 1])

            with left:
                st.markdown(
                    f'<div class="exira-mini-kicker">Company {company["slot"]}</div>'
                    f'<div class="exira-mini-value">'
                    f'{html.escape(str(company["company_name"]))}</div>',
                    unsafe_allow_html=True,
                )
                used = company["session_count"]
                when = (company["last_used_at"] or company["created_at"] or "")[:10]
                st.caption(
                    f"{used} of 10 sessions · last used {when or 'never'}"
                )

            with right:
                if st.button("Open", key=f"openco_{company['company_id']}",
                             type="primary", use_container_width=True):
                    open_company(company["company_id"])
                    st.rerun()

                if not fixed and st.button("Delete", key=f"delco_{company['company_id']}",
                                           use_container_width=True):
                    db.delete_company(company["company_id"])
                    S.companies = db.list_companies(S.userid)
                    st.rerun()

            # the onboarding report is written once and lives with the company
            report = db.get_onboarding_report(company["company_id"])
            with st.expander("📋 Onboarding report"):
                if report:
                    text = json.dumps(report, indent=2, ensure_ascii=False,
                                      default=str) if isinstance(report, (dict, list)) \
                        else str(report)
                    st.markdown(
                        '<div class="exira-debug-block">'
                        f'{html.escape(text)}'
                        '</div>',
                        unsafe_allow_html=True,
                    )
                else:
                    st.caption("No report was stored for this company.")

                profile = company.get("company_profile")
                if profile:
                    st.markdown("**Company profile**")
                    st.markdown(
                        '<div class="exira-dev-content">'
                        f'{html.escape(str(profile))}'
                        '</div>',
                        unsafe_allow_html=True,
                    )

    st.divider()

    if free > 0:
        if st.button(f"+ Add a company  ·  {free} slot{'s' if free != 1 else ''} free",
                     type="primary", use_container_width=True):
            # a fresh onboarding run
            S.onb_step = "input"
            S.onb_text = ""
            S.onb_urls = ""
            S.onb_attempt = 0
            S.report = None
            onb_reset_for_retry()
            S.stage = "onboarding"
            st.rerun()
    elif not fixed:
        st.caption(f"All {limit} company slots are in use. Delete one to add another.")


def page_session_picker():
    if S.company_id is None:
        S.stage = "company_picker"
        st.rerun()
        return

    S.sessions = db.list_sessions(S.company_id)
    free = db.session_slots_free(S.company_id)

    _hero(
        S.company_name or "Sessions",
        "Each session keeps its own scope, summary, persona and the last 20 "
        "answers. Reopen one to carry on where you left off.",
        f"{len(S.sessions)} of 10 used",
    )

    if st.button("← Back to companies", use_container_width=False):
        S.stage = "company_picker"
        st.rerun()

    if not S.sessions:
        st.info("No sessions yet for this company. Start your first one below.")

    for session in S.sessions:
        with st.container(border=True):
            left, right = st.columns([4, 1])

            with left:
                st.markdown(
                    f'<div class="exira-mini-kicker">Session {session["slot"]}</div>'
                    f'<div class="exira-mini-value">'
                    f'{html.escape(str(session["scope_label"] or "no scope yet"))}'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                when = (session["last_used_at"] or session["created_at"] or "")[:10]
                st.caption(
                    f"{session['answer_count']} answers · last used {when or 'never'}"
                )

            with right:
                if st.button("Resume", key=f"opense_{session['session_id']}",
                             type="primary", use_container_width=True):
                    resume_session(session["session_id"])
                    st.rerun()

                if st.button("Delete", key=f"delse_{session['session_id']}",
                             use_container_width=True):
                    db.delete_session(session["session_id"])
                    S.sessions = db.list_sessions(S.company_id)
                    st.rerun()

    st.divider()

    if free > 0:
        if st.button(f"+ New session  ·  {free} slot{'s' if free != 1 else ''} free",
                     type="primary", use_container_width=True):
            # a new session opens straight into chat with no scope;
            # the first product question sets it (page_scope is no longer used here)
            S.session_id = None
            S.session_slot = None
            S.old_session = ""
            S.persona = None
            S.answers = []
            S.turns = []
            clear_question_ui()
            S.append_queries = []
            S.scope_label = ""
            S.scope_history = []
            S.hs_code = None
            S.options = []
            S.candidates = collect_hs_from_memory(build_memory(), HS2_DOMAIN_MAP)
            begin_without_scope()
            st.rerun()
    else:
        st.caption("All 10 session slots are in use. Delete one to start another.")


def page_scope():

    _hero(
        "Choose your trade scope",

        "Start from an HS code already "
        "associated with your profile, "
        "or enter a new HS code "
        "or product name.",

        S.userid
        or "Profile loaded",
    )

    if S.candidates:

        st.markdown(
            '<div class="exira-section-label">'
            'From your profile'
            '</div>',
            unsafe_allow_html=True
        )

        cols = st.columns(
            2
        )

        for i, c in enumerate(
            S.candidates
        ):

            with cols[
                i % 2
            ]:

                if st.button(
                    f"HS {c['code']}  ·  "
                    f"{c['domain']}",

                    key=
                        f"cand_{c['code']}",

                    use_container_width=True,
                ):

                    begin_with(
                        c["code"]
                    )

                    st.rerun()

        st.divider()

    st.markdown(
        '<div class="exira-section-label">'
        'Custom scope'
        '</div>',
        unsafe_allow_html=True
    )

    c1, c2 = st.columns(
        [4, 1]
    )

    with c1:

        typed = st.text_input(
            "HS code or product",
            label_visibility="collapsed",
            placeholder=
                "Enter an HS code "
                "or product name…",
        ).strip()

    with c2:

        if (
            st.button(
                "Start analysis",
                type="primary",
                use_container_width=True
            )
            and typed
        ):

            begin_with(
                typed
            )

            st.rerun()


# =========================================================
# SIDEBAR
# =========================================================

def sidebar():
    with st.sidebar:
        _brand_block()

        st.markdown(
            '<div class="exira-section-label">Workspace</div>',
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div class="exira-mini-card">'
            '<div class="exira-mini-kicker">User</div>'
            f'<div class="exira-mini-value">{html.escape(str(S.userid or "—"))}</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div class="exira-mini-card">'
            '<div class="exira-mini-kicker">Company</div>'
            f'<div class="exira-mini-value">'
            f'{html.escape(str(S.company_name or "—"))}</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div class="exira-mini-card">'
            '<div class="exira-mini-kicker">Session</div>'
            f'<div class="exira-mini-value">'
            f'{"s" + str(S.session_slot) if S.session_slot else "—"}'
            f'  ·  {html.escape(str(S.scope_label or "no scope"))}</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div class="exira-status-row">'
            '<span class="exira-status-pill">● Company memory</span>'
            '<span class="exira-status-pill">● Persona</span>'
            '<span class="exira-status-pill">● Session context</span>'
            '</div>',
            unsafe_allow_html=True,
        )

        if len(S.scope_history) > 1:
            with st.expander(f"Scope history · {len(S.scope_history)}"):
                for i, scope_name in enumerate(S.scope_history, 1):
                    marker = " ← current" if i == len(S.scope_history) else ""
                    st.write(f"{i}. {scope_name}{marker}")

        if st.button("⇄ Switch session", use_container_width=True, disabled=questions_busy(), help=("Wait for the running question to finish, or stop it." if questions_busy() else None)):
            S.sessions = db.list_sessions(S.company_id)
            S.stage = "session_picker"
            st.rerun()

        if st.button("⇄ Change HS / product scope", use_container_width=True, disabled=questions_busy(), help=("Wait for the running question to finish, or stop it." if questions_busy() else None)):
            S.show_hs_panel = not S.show_hs_panel

        if S.show_hs_panel:
            with st.container(border=True):
                st.caption("HS codes from your memory")

                if not S.candidates:
                    st.write("None found.")

                for c in S.candidates:
                    if st.button(
                        f"HS {c['code']} · {c['domain']}",
                        key=f"sw_{c['code']}",
                        use_container_width=True,
                        disabled=questions_busy(), help=("Wait for the running question to finish, or stop it." if questions_busy() else None),
                    ):
                        switch_scope(c["code"])
                        st.rerun()

                other = st.text_input("Other code or product", key="sw_other").strip()

                if st.button("Use this scope", key="sw_go", use_container_width=True, disabled=questions_busy(), help=("Wait for the running question to finish, or stop it." if questions_busy() else None)) and other:
                    switch_scope(other)
                    st.rerun()

        st.divider()

        st.markdown(
            '<div class="exira-section-label">Developer context</div>',
            unsafe_allow_html=True,
        )

        with st.expander("🏢 Company profile"):
            if S.user_product_info:
                st.markdown(
                    '<div class="exira-dev-content">'
                    f'{html.escape(str(S.user_product_info))}'
                    '</div>',
                    unsafe_allow_html=True,
                )
            else:
                st.caption("No company profile loaded.")

        with st.expander("🕘 Previous session"):
            if S.old_session:
                st.markdown(
                    '<div class="exira-dev-content">'
                    f'{html.escape(str(S.old_session))}'
                    '</div>',
                    unsafe_allow_html=True,
                )
            else:
                st.caption("No previous session memory.")

        with st.expander(f"💬 Current queries ({len(S.append_queries)})"):
            if S.append_queries:
                for i, query in enumerate(S.append_queries, 1):
                    st.markdown(
                        '<div class="exira-query-item">'
                        f'<span class="exira-query-num">{i}</span>'
                        f'<span>{html.escape(str(query))}</span>'
                        '</div>',
                        unsafe_allow_html=True,
                    )
            else:
                st.caption("No queries in the current session.")

        with st.expander("🧠 Persona"):
            if S.persona:
                persona_text = persona_to_text(S.persona)
                st.markdown(
                    '<div class="exira-dev-content">'
                    f'{html.escape(str(persona_text))}'
                    '</div>',
                    unsafe_allow_html=True,
                )
            else:
                st.caption("No persona loaded.")

        # the onboarding report lives on the company picker, not here

        with st.expander(f"💬 Captured responses ({len(S.answers)})"):
            if S.answers:
                for item in reversed(S.answers):
                    question = html.escape(str(item.get("question") or "(this session)"))
                    answer = html.escape(preview(item.get("answer", ""), 300))
                    st.markdown(
                        '<div class="exira-answer-card">'
                        f'<div class="exira-answer-q">{question}</div>'
                        f'<div class="exira-answer-a">{answer}</div>'
                        '</div>',
                        unsafe_allow_html=True,
                    )
            else:
                st.caption("No responses captured yet.")

        hs_cache = ENGINE.hs_cache(S.sid) if S.sid else {"company": "", "rows": []}
        with st.expander(f"🧬 HS cache ({len(hs_cache['rows'])})"):
            if hs_cache.get("company"):
                st.caption(f"Company: {hs_cache['company']}")
            if hs_cache["rows"]:
                st.dataframe(
                    pd.DataFrame(hs_cache["rows"]),
                    use_container_width=True,
                    hide_index=True,
                )
            else:
                st.caption("No products resolved to HS yet in this session.")

        st.divider()

        if st.button("End session & save", type="primary", use_container_width=True, disabled=questions_busy(), help=("Wait for the running question to finish, or stop it." if questions_busy() else None)):
            end_session()
            st.rerun()


# =========================================================
# PREMIUM CHART RENDERER
# =========================================================

def _draw_chart(spec: dict, rows: list):
    """Draw one chart from a Prompt C spec and its rows.

    The figure is built by charts.exira_charts.build_figure (no Streamlit inside),
    so the API can return the exact same chart as JSON via chart_payload().
    """
    spec = spec or {}
    rows = rows or []
    if spec.get("type", "none") == "none" or not rows:
        return

    df = pd.DataFrame(rows)
    if spec.get("title"):
        st.markdown(f"**{spec['title']}**")

    try:
        fig = build_figure(spec, rows)
    except Exception as exc:
        st.caption(f"Could not draw the chart ({exc}) — showing the data instead.")
        fig = None

    if fig is not None:
        st.plotly_chart(fig, use_container_width=True, theme=None, config=PLOTLY_CONFIG)
        return

    # Table: structured_table, missing columns, or chart failure
    cols = [c for c in (spec.get("columns") or []) if c in df.columns]
    st.dataframe(df[cols] if cols else df, use_container_width=True)


def _chartable(trace: dict) -> list:

    """[(qid, trace)] for every node that produced rows, in node order."""

    out = []

    for item in (trace or {}).get("charts") or []:

        node = item.get("trace") or {}

        if node.get("rows"):

            out.append((item.get("qid") or "?", node))

    return out





def render_visual(trace: dict):

    """One chart per TRADE node, two per row. Falls back to the single chart."""

    if not trace:

        return



    pairs = _chartable(trace)



    if pairs:

        for start in range(0, len(pairs), 2):

            row = pairs[start:start + 2]

            cols = st.columns(len(row))

            for col, (qid, node) in zip(cols, row):

                with col:

                    st.caption(qid)

                    _draw_chart(node.get("visualization"), node.get("rows"))

        return



    _draw_chart(trace.get("visualization"), trace.get("rows"))





def render_thinking(trace: dict):

    """Thinking Layer output: its charts, then a 'Thinking progress' dropdown."""

    results = (trace or {}).get("thinking") or []

    if not results:

        return

    for res in results:

        charts = res.get("charts") or []

        if charts:

            cols = st.columns(len(charts))

            for col, chart in zip(cols, charts):

                with col:

                    _draw_chart(chart.get("visualization"), chart.get("rows"))

        steps = res.get("steps") or []

        label = f"Thinking progress · {len(steps)} step{'s' if len(steps) != 1 else ''}"

        if len(results) > 1 and res.get("task_id"):

            label += f" · {res['task_id']}"

        with st.expander(label):

            if res.get("query"):

                st.markdown(f"**Question:** {res['query']}")

            for step in steps:

                st.markdown(
                    f"**Step {step.get('n')} · {step.get('tool')} · {step.get('status')}**"
                )

                st.markdown(f"Sub-question: {step.get('sub_question', '')}")

                if step.get("sql"):

                    st.code(step["sql"], language="sql")

                if step.get("response"):

                    st.write(step["response"])

                if step.get("error"):

                    st.caption(f"Error: {step['error']}")

                st.divider()

            if res.get("stopped_reason"):

                st.caption(f"Stopped: {res['stopped_reason']}")


def render_node_details(trace: dict):

    """One tab per TRADE node: its question, SQL and rows. Multi-node only."""

    pairs = _chartable(trace)

    if len(pairs) < 2:

        return



    asked = (trace or {}).get("asked") or {}



    with st.expander(f"Developer details · {len(pairs)} trade questions"):

        tabs = st.tabs([qid for qid, _ in pairs])

        for tab, (qid, node) in zip(tabs, pairs):

            with tab:

                question = asked.get(qid) or ""

                if question:

                    st.markdown("**Question sent**")

                    st.write(question)



                stage = (node.get("meta") or {}).get("stage", "")

                if stage:

                    st.caption(f"stage: {stage}")



                if node.get("sql"):

                    st.markdown("**SQL**")

                    st.code(node["sql"], language="sql")

                executed = node.get("executed_sql") or ""

                if executed and executed.strip() != (node.get("sql") or "").strip():

                    st.markdown("**VeloDB optimized + deduped SQL (executed)**")

                    st.code(executed, language="sql")



                rows = node.get("rows") or []

                if rows:

                    st.markdown(f"**Rows ({len(rows)})**")

                    st.dataframe(pd.DataFrame(rows), use_container_width=True)



                if node.get("visualization"):

                    st.markdown("**Visualization spec**")

                    st.json(node["visualization"])



                if node.get("error"):

                    st.error(node["error"])


# =========================================================
# ROUTING / CONTEXT DISPLAY
# =========================================================

ROUTE_COLOURS = {
    "PERSONAL": "#2e7d32",
    "TRADE": "#1565c0",
    "WEB": "#ef6c00",
}


def _flow_ascii(flow: dict) -> str:
    """Fallback when graphviz is unavailable: one line per level."""
    lines = []
    for level in flow.get("order") or []:
        row = "  ".join(
            f"[{qid} {next((q.get('route', '?') for q in flow['questions'] if q['id'] == qid), '?')}]"
            for qid in level
        )
        lines.append(row)
    return "\n   |\n   v\n".join(lines)


def render_flow_diagram(flow: dict):
    """Small boxes-and-arrows view of the flow. Silent when there is nothing."""
    questions = (flow or {}).get("questions") or []
    if len(questions) < 2:
        return

    dot = ["digraph {",
           "rankdir=LR;",
           "size=\"5,1.4!\";",          # inches, ! forces the scale
           "ratio=compress;",
           "nodesep=0.18;",             # gap between siblings
           "ranksep=0.35;",             # gap between levels
           "bgcolor=\"transparent\";",
           "node [shape=box, style=\"rounded,filled\", fontname=\"Helvetica\","
           " fontsize=9, fillcolor=\"#ffffff\", penwidth=1.2,"
           " width=0.9, height=0.34, margin=\"0.06,0.03\"];",
           "edge [color=\"#9aa7b4\", arrowsize=0.55, penwidth=0.9];"]

    
    for q in questions:
        colour = ROUTE_COLOURS.get(q.get("route", ""), "#607d8b")
        dot.append(
            f'{q["id"]} [label="{q["id"]}\\n{q.get("route", "?")}", '
            f'color="{colour}", fontcolor="{colour}"];'
        )

    for q in questions:
        for dep in q.get("depends_on") or []:
            dot.append(f'{dep} -> {q["id"]};')

    dot.append("}")

    try:
        st.graphviz_chart("\n".join(dot), use_container_width=False)
    except Exception:
        st.code(_flow_ascii(flow))



def render_trade_decisions(flow: dict):
    """Trade decision per TRADE node: q1 -> TEXT2SQL, or q1 -> sq1, sq2 (questions + route only)."""
    trade_nodes = [
        q for q in (flow or {}).get("questions") or []
        if isinstance(q.get("trade_decision"), dict)
    ]
    if not trade_nodes:
        return

    def tag(route) -> str:
        route = str(route or "?").upper()
        colour = {"TEXT2SQL": "#1565c0", "THINKING": "#6a1b9a"}.get(route, "#607d8b")
        return f"<span style='color:{colour};font-weight:600'>{html.escape(route)}</span>"

    def line(qid: str, route, text: str, indent: bool = False) -> str:
        pad = "margin-left:1.4rem;" if indent else ""
        return (
            f"<div style='{pad}margin-bottom:.35rem'>"
            f"<code>{html.escape(qid)}</code> &nbsp;{tag(route)}<br>"
            f"<span style='color:#5a6b7d'>{html.escape(str(text or ''))}</span></div>"
        )

    st.markdown("**Trade decision**")
    for node in trade_nodes:
        decision = node["trade_decision"]
        qid = str(node.get("id") or "q")
        question = node.get("text") or node.get("query") or ""
        subqueries = decision.get("subqueries") or []

        if str(decision.get("decision_type") or "").upper() == "SPLIT" and subqueries:
            parts = [
                f"<div style='margin-bottom:.2rem'><code>{html.escape(qid)}</code><br>"
                f"<span style='color:#5a6b7d'>{html.escape(str(question))}</span></div>"
            ]
            for sq in subqueries:
                sid = f"{qid} \u2192 {sq.get('subquery_id') or 'sq'}"
                parts.append(line(sid, sq.get("execution_route"), sq.get("query"), indent=True))
            st.markdown("".join(parts), unsafe_allow_html=True)
        else:
            st.markdown(line(qid, decision.get("execution_route"), question), unsafe_allow_html=True)


def render_resolution(trace: dict):
    """One collapsed expander under the answer: what was sent, and how it split."""
    trace = trace or {}
    res = trace.get("resolution")
    flow = trace.get("flow") or {}
    route = trace.get("route") or ""
    if not res and not flow and not route:
        return

    bits = []
    if res:
        bits.append(f"{res['relation']} ({res['confidence']})")
    shape = flow.get("flow") if flow else ""
    bits.append(shape or route or "")
    label = "details — " + " → ".join(b for b in bits if b)

    with st.expander(label):
        if res and res.get("resolved_query"):
            st.markdown("**Resolved query**")
            st.write(res["resolved_query"])

        questions = flow.get("questions") or []
        if questions:
            st.markdown(f"**Flow** &nbsp; `{shape}`", unsafe_allow_html=True)
            render_flow_diagram(flow)
            for q in questions:
                deps = q.get("depends_on") or []
                tail = f" &nbsp;·&nbsp; needs {', '.join(deps)}" if deps else ""
                st.markdown(
                    f"`{q['id']}` &nbsp;**{q.get('route', '?')}**{tail}<br>"
                    f"<span style='color:#5a6b7d'>{q['text']}</span>",
                    unsafe_allow_html=True,
                )
        elif route:
            st.caption(f"Route: {route}")

        render_trade_decisions(flow)

        if res and res.get("unresolved_slots"):
            st.warning("Still open: " + ", ".join(res["unresolved_slots"]))

        if res and res.get("dropped_note"):
            st.caption(res["dropped_note"])

# =========================================================
# DEVELOPER TRACE
# =========================================================

def _debug_html(value):
    if isinstance(value, (dict, list)):
        text_value = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    else:
        text_value = str(value or "")

    st.markdown(
        '<div class="exira-debug-block">'
        f'{html.escape(text_value)}'
        '</div>',
        unsafe_allow_html=True,
    )


HS_STEP_ICONS = {
    "HIT": "✅", "MISS": "❌", "SKIPPED": "⏭️", "ERROR": "⚠️",
    "ASKED": "❓", "IGNORED": "🚫",
}


def _render_hs_step_detail(step: dict):
    detail = step.get("detail") or {}
    if not detail:
        return
    if detail.get("sql"):
        st.code(detail["sql"], language="sql")
    if detail.get("candidates"):
        st.markdown("**Candidates from company data**")
        st.dataframe(pd.DataFrame(detail["candidates"]), use_container_width=True, hide_index=True)
    validator = detail.get("validator") or {}
    if validator:
        st.markdown(
            f"**Sonar validation** · `{validator.get('model', '')}` · status **{validator.get('status', '')}**"
            + (f" · {validator.get('elapsed_ms')} ms" if validator.get("elapsed_ms") is not None else "")
        )
        if validator.get("groups"):
            st.markdown("Meaning groups")
            st.dataframe(pd.DataFrame([
                {
                    "meaning": g.get("meaning"),
                    "records": g.get("record_count"),
                    "hs_codes (top 10)": ", ".join(g.get("hs_codes") or []),
                    "codes found": g.get("codes_total"),
                    "chosen": "yes" if g.get("meaning") == validator.get("chosen_group") else "",
                }
                for g in validator["groups"]
            ]), use_container_width=True, hide_index=True)
            st.caption(
                f"Chosen by {validator.get('choice_reason') or '—'}"
                + (f" · context pointed to: {validator['context_group']}" if validator.get("context_group") else "")
            )
        if validator.get("kept"):
            st.markdown("Kept")
            st.dataframe(pd.DataFrame(validator["kept"]), use_container_width=True, hide_index=True)
        if validator.get("rejected"):
            st.markdown("Rejected")
            st.dataframe(pd.DataFrame(validator["rejected"]), use_container_width=True, hide_index=True)
        if validator.get("error"):
            st.error(validator["error"])
    if detail.get("hs6"):
        st.markdown(f"**Sonar web lookup** · status **{detail.get('status', '')}**")
        if detail.get("interpretation"):
            st.caption(f"Interpreted as: {detail['interpretation']}")
        st.dataframe(pd.DataFrame(detail["hs6"]), use_container_width=True, hide_index=True)
    if detail.get("removed_other_product_codes"):
        st.caption("Removed (codes of other products in this question): " + ", ".join(
            f"{r['code']} → {r['belongs_to']}" for r in detail["removed_other_product_codes"]
        ))
    if step.get("step") == "WEB" and detail.get("error") and not detail.get("hs6"):
        st.error(detail["error"])
    if detail.get("domains"):
        st.markdown("**HS domains**")
        st.dataframe(pd.DataFrame(
            [d if isinstance(d, dict) else {"domain": d} for d in detail["domains"]]
        ), use_container_width=True, hide_index=True)
    if detail.get("matched_items"):
        st.caption("Profile items: " + "; ".join(detail["matched_items"]))
    if detail.get("meanings"):
        st.markdown("**Cached meanings**")
        st.dataframe(pd.DataFrame([
            {
                "meaning": m.get("meaning"),
                "hs_codes": ", ".join(m.get("hs_codes") or []),
                "records": m.get("record_count"),
                "default": "yes" if m.get("meaning") == detail.get("default") else "",
            }
            for m in detail["meanings"]
        ]), use_container_width=True, hide_index=True)
        sonar = detail.get("sonar") or {}
        if sonar:
            st.caption(f"Sonar choice: {sonar.get('choice')} — {sonar.get('reason') or sonar.get('error') or ''}")


def render_hs_resolution(trace: dict):
    """HS resolution section: how each product got its HS codes."""
    resolutions = (trace or {}).get("hs_resolutions") or []
    if not resolutions:
        return
    n_products = sum(len(r.get("products") or []) for r in resolutions)
    with st.expander(f"HS resolution · {n_products} product{'s' if n_products != 1 else ''}"):
        for idx, res in enumerate(resolutions):
            if len(resolutions) > 1:
                st.markdown(f"**Question:** {res.get('question') or res.get('query') or ''}")
            meta = [
                f"Company: {res.get('company') or '—'}",
                f"Window: {' → '.join(res.get('window') or [])}",
                "Route: " + (res.get("route") or "TEXT2SQL"),
            ]
            st.caption(" · ".join(meta))

            parse = res.get("explicit_parse") or {}
            if parse.get("items"):
                st.markdown("**Explicit HS in the question**")
                st.dataframe(pd.DataFrame([
                    {"text": i.get("text"), "codes": ", ".join(i.get("codes") or []),
                     "label": i.get("label") or "", "exact": "yes" if i.get("exact") else ""}
                    for i in parse["items"]
                ]), use_container_width=True, hide_index=True)
            notes = []
            if parse.get("hs_only"):
                notes.append("HS-only codes: " + ", ".join(parse["hs_only"]))
            if parse.get("wrappers"):
                notes.append("Ignored wrapper phrases: " + "; ".join(parse["wrappers"]))
            if res.get("dropped"):
                notes.append("Not physical goods (no HS): " + "; ".join(res["dropped"]))
            if res.get("ignored"):
                notes.append("Over the cap (word match only): " + "; ".join(res["ignored"]))
            for n in notes:
                st.caption(n)

            summary = [
                {
                    "product": p.get("product"),
                    "status": p.get("status"),
                    "meaning": p.get("meaning") or "",
                    "hs_codes": ", ".join(p.get("final_codes") or []),
                    "source": p.get("source") or "",
                }
                for p in res.get("products") or []
            ]
            if summary:
                st.dataframe(pd.DataFrame(summary), use_container_width=True, hide_index=True)

            for p in res.get("products") or []:
                st.markdown(f"**{p.get('product')}**")
                for step in p.get("steps") or []:
                    icon = HS_STEP_ICONS.get(step.get("outcome"), "•")
                    note = f" — {step['note']}" if step.get("note") else ""
                    st.markdown(f"{icon} `{step.get('step')}` {step.get('outcome')}{note}")
                    if step.get("detail"):
                        with st.container(border=True):
                            _render_hs_step_detail(step)
            if idx < len(resolutions) - 1:
                st.divider()


def render_trace(trace: dict):
    if not trace:
        return

    if len(_chartable(trace)) > 1:
        return          # each node has its own section instead

    if trace.get("route") == "WEB" and "sql" not in trace:
        return

    if trace.get("route") == "PERSONAL":
        with st.expander("Developer details · memory answer"):
            _debug_html("Route: PERSONAL\nNo database query was executed.")
        return

    stage = (trace.get("meta") or {}).get("stage", "")
    rows = trace.get("rows") or []
    label = f"Developer details · text2sql · {stage or 'n/a'}"

    with st.expander(label):
        tabs = st.tabs(["Overview", "SQL", "Rows", "Visualization", "Prompt C"])

        with tabs[0]:
            parts = trace.get("prompt_a_parts") or {}
            overview = {
                "route": trace.get("route") or "",
                "stage": stage or "",
                "rows_returned": len(rows),
                "has_error": bool(trace.get("error")),
            }
            #_debug_html(overview)

            if parts.get("interpretation_summary"):
                st.markdown('<div class="exira-debug-heading">Interpretation</div>', unsafe_allow_html=True)
                st.write(parts["interpretation_summary"])

            if parts.get("sql_plan"):
                st.markdown('<div class="exira-debug-heading">Plan</div>', unsafe_allow_html=True)
                st.write(parts["sql_plan"])

            if trace.get("error"):
                st.error(trace["error"])

        with tabs[1]:
            if trace.get("sql"):
                st.markdown('<div class="exira-debug-heading">SQL from Prompt A</div>', unsafe_allow_html=True)
                _debug_html(trace["sql"])
            else:
                st.caption("No SQL attached to this response.")

            # What VeloDB actually ran: optimizer + coverage dedupe (one copy per shipment).
            executed = trace.get("executed_sql") or ""
            if executed and executed.strip() != (trace.get("sql") or "").strip():
                st.markdown('<div class="exira-debug-heading">VeloDB optimized + deduped SQL (executed)</div>', unsafe_allow_html=True)
                _debug_html(executed)

        with tabs[2]:
            if rows:
                st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            else:
                st.caption("No rows returned.")

        with tabs[3]:
            if trace.get("visualization"):
                pass
                #_debug_html(trace["visualization"])
            else:
                st.caption("No visualization specification returned.")

        with tabs[4]:
            if trace.get("prompt_c_raw"):
                pass
                #_debug_html(str(trace["prompt_c_raw"])[:4000])
            else:
                st.caption("No Prompt C raw output attached.")


# =========================================================
# QUESTION RUNS: stop, queue, progress checklist
# =========================================================
#
# One question runs in a worker thread (question_runner.py) and QUEUE_LIMIT more
# can wait behind it. A run only lands in the chat, the queries, the captured
# answers, the persona and the database when it finishes. Stop throws it away.

STEPPER_CSS = """
<style>
.exira-steps{list-style:none;margin:.1rem 0 0;padding:0}
.exira-steps li{display:flex;align-items:center;gap:.55rem;font-size:.92rem;padding:.18rem 0;color:#9a9ca3}
.exira-steps li.done{color:#2E7D4F}
.exira-steps li.current{color:inherit;font-weight:500}
.exira-steps .ico{width:1.05rem;height:1.05rem;flex:0 0 1.05rem;display:inline-flex;align-items:center;justify-content:center;font-size:.8rem}
.exira-steps li.pending .ico{border:1.5px solid #c9cbd0;border-radius:50%}
.exira-steps li.done .ico{background:#2E7D4F;color:#fff;border-radius:50%}
.exira-steps li.current .ico{border:2px solid #d9dce1;border-top-color:#1F7A8C;border-radius:50%;animation:exira-spin .8s linear infinite}
@keyframes exira-spin{to{transform:rotate(360deg)}}
.exira-steps-meta{font-size:.75rem;color:#9a9ca3;margin-top:.35rem}
.exira-stopped-q{color:#9a9ca3;text-decoration:line-through;text-decoration-color:#c9cbd0}
.exira-stopped-note{font-size:.75rem;color:#9a9ca3;margin-top:.2rem}
.exira-queue-kicker{font-size:.72rem;text-transform:uppercase;letter-spacing:.04em;color:#9a9ca3}
[data-testid="stSidebar"] button:disabled{opacity:.4;cursor:not-allowed}
</style>
"""


def _current_job():
    return S.get("ui_job")


def _question_queue() -> list:
    return S.setdefault("ui_queue", [])


def _awaiting_user() -> bool:
    """The last answer is waiting on an HS pick, a clarification or a confirm."""
    return bool(S.selecting or S.pending_clarify or S.pending_confirm)


def questions_busy() -> bool:
    return _current_job() is not None or bool(S.get("ui_queue"))


def _run_question(job):
    """Worker-thread body: exactly what the old synchronous path did."""
    if job.push_user:
        push_turn("user", job.text)
    handle_message(job.text, from_list=job.from_list)


def _start_question(text: str, from_list: bool = False, push_user: bool = True):
    kind = "answer" if (S.selecting or S.pending_clarify) else "question"
    ensure_engine_session()          # a fresh engine session is not part of the run
    job = qr.Job(text, from_list=from_list, push_user=push_user, kind=kind)
    S.ui_job = qr.start(job, _run_question,
                        keys=APP_STATE_KEYS, shallow=SHALLOW_STATE_KEYS)


def submit_question(text: str, from_list: bool = False, push_user: bool = True) -> bool:
    """Run now, or queue behind the running question. False when the queue is full."""
    text = (text or "").strip()
    if not text:
        return False
    item = {"text": text, "from_list": from_list, "push_user": push_user}
    queue = _question_queue()

    # An HS pick / clarification answer goes straight in: it resumes the paused
    # question, and anything queued waits for that to finish.
    if _current_job() is None and (_awaiting_user() or not queue):
        _start_question(**item)
        return True

    if len(queue) >= QUEUE_LIMIT:
        st.toast("One question is already waiting. Wait for this answer or stop it.")
        return False

    queue.append(item)
    return True


def pump_questions():
    """UI thread, top of every chat run: fold in a finished run, start the next."""
    job = _current_job()
    if job is not None and job.status != "running":
        S.ui_job = None
        qr.commit(job, keys=APP_STATE_KEYS)
        if job.status == "failed":
            push_turn("assistant", f"Error: {job.error}")
        for message in job.warnings:
            st.toast(message)
        job = None

    if job is None and _question_queue() and not _awaiting_user():
        _start_question(**_question_queue().pop(0))


def stop_question():
    job = _current_job()
    if job is None:
        return
    qr.stop(job)
    S.ui_job = None
    S.setdefault("ui_stopped", []).append(
        {"session_id": S.session_id, "at": len(S.turns), "text": job.text}
    )


def clear_question_ui():
    """New or reopened chat: drop display-only stop notes and the queue."""
    S.ui_stopped = []
    S.ui_queue = []


def _stopped_notes_at(position: int) -> list:
    return [
        n for n in (S.get("ui_stopped") or [])
        if n.get("session_id") == S.session_id and n.get("at") == position
    ]


def render_stopped(note: dict):
    with st.chat_message("user", avatar="👤"):
        st.markdown(
            f'<div class="exira-stopped-q">{html.escape(note["text"])}</div>'
            '<div class="exira-stopped-note">■ Stopped · not saved</div>',
            unsafe_allow_html=True,
        )


def _stepper_html(job) -> str:
    icons = {"done": "✓", "current": "", "pending": ""}
    items = "".join(
        f'<li class="{s["state"]}"><span class="ico">{icons[s["state"]]}</span>'
        f'{html.escape(s["label"])}</li>'
        for s in job.view()
    )
    seconds = int(job.elapsed())
    return (
        STEPPER_CSS
        + f'<ol class="exira-steps">{items}</ol>'
        + f'<div class="exira-steps-meta">{seconds // 60:02d}:{seconds % 60:02d}</div>'
    )


@st.fragment(run_every=0.75)
def live_question():
    """Redraws only the running question, so the rest of the page stays usable."""
    job = _current_job()
    if job is None:
        return
    if job.status != "running":
        st.rerun()                   # whole page: commit and show the answer
        return

    with st.chat_message("user", avatar="👤"):
        st.write(job.text)

    with st.chat_message("assistant", avatar="🤖"):
        left, right = st.columns([6, 1], vertical_alignment="top")
        with left:
            st.markdown(_stepper_html(job), unsafe_allow_html=True)
        with right:
            if st.button("■ Stop", key=f"stop_{job.id}",
                         help="Stop this question. Nothing from it is saved."):
                stop_question()
                st.rerun()


def render_queue():
    queue = _question_queue()
    if not queue:
        return
    held = _awaiting_user() and _current_job() is None
    kicker = "On hold · answer the question above first" if held else "Up next"
    for i, item in enumerate(list(queue)):
        with st.container(border=True):
            left, right = st.columns([6, 1], vertical_alignment="center")
            left.markdown(
                STEPPER_CSS
                + f'<div class="exira-queue-kicker">{kicker}</div>'
                + html.escape(item["text"]),
                unsafe_allow_html=True,
            )
            if right.button("Remove", key=f"rmq_{i}_{abs(hash(item['text'])) % 10**8}"):
                if i < len(queue):
                    queue.pop(i)
                st.rerun()


# =========================================================
# CHAT PAGE
# =========================================================

def page_chat():
    pump_questions()
    sidebar()

    _hero(
        "Ask about your market",
        "Explore buyers, suppliers, countries, demand, pricing, trends and shipment activity through your existing EXIRA intelligence pipeline.",
        S.scope_label or "Trade scope",
    )

    if not PLOTLY_AVAILABLE:
        st.info(
            "Plotly is not installed, so EXIRA is using safe Streamlit chart fallbacks. "
            "Run `python -m pip install plotly` for the premium chart renderer."
        )

    for position, turn in enumerate(S.turns):
        for note in _stopped_notes_at(position):
            render_stopped(note)

        if turn["role"] == "system":
            st.markdown(
                '<div style="text-align:center;color:#808185;font-size:.73rem;margin:.45rem 0;">'
                f'— {html.escape(str(turn["content"]))} —'
                '</div>',
                unsafe_allow_html=True,
            )
            continue

        avatar = "🤖" if turn["role"] == "assistant" else "👤"

        with st.chat_message(turn["role"], avatar=avatar):
            if turn["role"] == "assistant":
                st.markdown(turn["content"])
                elapsed = (turn.get("trace") or {}).get("elapsed_s") if isinstance(turn.get("trace"), dict) else None
                if elapsed is not None:
                    st.caption(f"⏱ {int(elapsed) // 60:02d}:{int(elapsed) % 60:02d}")
                render_visual(turn.get("trace"))
                render_thinking(turn.get("trace"))
                render_node_details(turn.get("trace"))
                render_resolution(turn.get("trace"))
                render_trace(turn.get("trace"))
                render_hs_resolution(turn.get("trace"))
            else:
                st.write(turn["content"])

    for note in _stopped_notes_at(len(S.turns)):
        render_stopped(note)

    running = _current_job() is not None
    if running:
        live_question()
    render_queue()

    if S.pending_clarify and not running:
        with st.container(border=True):
            st.markdown("**Pick one, or type your own answer below**")
            st.markdown("<div class='clarify-zone'>", unsafe_allow_html=True)
            for i, opt in enumerate(S.pending_clarify["options"], 1):
                if st.button(f"{i}.  {opt}", key=f"clar_{len(S.turns)}_{i}",
                             use_container_width=True):
                    submit_question(opt, from_list=False, push_user=False)
                    st.rerun()
            st.markdown("</div>", unsafe_allow_html=True)

    if S.options and not S.pending_clarify and not running:
        st.markdown(
            '<div class="suggest-title">'
            + ("Select an HS domain" if S.selecting else "Suggested next questions")
            + '</div>',
            unsafe_allow_html=True,
        )

        # Full-width buttons intentionally avoid truncating long suggestions.
        for i, opt in enumerate(S.options):
            if st.button(
                opt,
                key=f"opt_{len(S.turns)}_{i}",
                use_container_width=True,
            ):
                submit_question(opt, from_list=not S.selecting, push_user=True)
                st.rerun()

    queue_full = running and len(_question_queue()) >= QUEUE_LIMIT
    if queue_full:
        placeholder = "One question is waiting. Wait for this answer or stop it."
    elif running:
        placeholder = "Ask your next question. It waits until this answer is done."
    elif S.selecting:
        placeholder = "Pick a domain above, or type HS codes like: HS 52, 61"
    elif S.pending_clarify:
        placeholder = "Pick an option above, or type your own answer…"
    else:
        placeholder = "Ask EXIRA a trade question…"

    typed = st.chat_input(placeholder, disabled=queue_full)

    if typed:
        submit_question(typed, from_list=False, push_user=True)
        st.rerun()

    # anything still handed over the old way
    if S.pending_input:
        text, from_list = S.pending_input
        S.pending_input = None
        submit_question(text, from_list=from_list, push_user=True)
        st.rerun()


# =========================================================
# END SESSION
# =========================================================

def end_session():
    """Write the session row, then show the done page."""
    current = ""

    if S.append_queries:
        try:
            current = query_summary(S.append_queries)[0]
        except Exception as exc:
            st.warning(f"Session summary failed: {exc}")

    notes = S.old_session

    if current:
        try:
            notes = session_summary(S.old_session, current)
        except Exception as exc:
            st.warning(f"Session merge failed: {exc}")
            notes = current

    try:
        if S.session_id is not None:
            db.save_session(
                S.session_id,
                session_summary=notes or "",
                persona=S.persona,
                scope_label=S.scope_label or "",
                hs_code=S.hs_code or "",
                ended=True,
            )
        if S.company_id is not None:
            db.touch_company(S.company_id)
    except Exception as exc:
        st.error(f"Save failed: {exc}")

    S.session_notes = notes or ""
    S.stage = "done"

# =========================================================
# DONE PAGE
# =========================================================

def page_done():

    _hero(
        "Session saved",

        "Your session summary has been "
        "persisted using the existing "
        "EXIRA memory flow.",

        S.userid
        or "Saved",
    )

    st.success(
        f"Saved for "
        f"{S.userid}."
    )

    with st.expander(
        "Session notes",
        expanded=True
    ):

        st.write(
            S.session_notes
            or "_nothing recorded_"
        )

    c1, c2 = st.columns(2)

    if c1.button("Back to my companies", type="primary",
                 use_container_width=True):
        S.companies = db.list_companies(S.userid)
        S.stage = "company_picker"
        st.rerun()

    if c2.button("Sign out", use_container_width=True):
        for k in list(st.session_state.keys()):
            del st.session_state[k]
        st.rerun()


# =========================================================
# PAGE ROUTER
# =========================================================

PAGES = {
    "login":
        page_login,

    "company_picker":
        page_company_picker,

    "session_picker":
        page_session_picker,

    "onboarding":
        page_onboarding,

    "scope":
        page_scope,

    "chat":
        page_chat,

    "done":
        page_done,
}


PAGES[
    S.stage
]()