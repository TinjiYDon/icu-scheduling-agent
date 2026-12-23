"""Research workspace. All research execution stays behind the application facade."""
from pathlib import Path

import streamlit as st

from application import v1_console as api

ASSETS = Path(__file__).with_name("v1")
KEY = "icu_research_console"


@st.cache_data(show_spinner=False, ttl=600)
def _evidence():
    return api.evidence(include_pairs=True)


@st.cache_data(show_spinner=False, ttl=1200, max_entries=8)
def _snapshot(scenario, method):
    return api.solve(scenario, method, choices=_evidence()['cases'], archive=True)


def _request():
    st.session_state["icu_pending"] = st.session_state[KEY].get("task")


def render_v1():
    if not hasattr(st.components, "v2"):
        st.error("研究工作台需要新版 Streamlit，请按说明使用研究环境启动。")
        return
    ss = st.session_state
    pending = ss.pop("icu_pending", None) or {}
    if not isinstance(pending, dict):
        pending = {}
    if pending.get("action") == "legacy":
        st.switch_page(st.session_state["_icu_ops_page"])
    error = None
    book = {}
    try:
        book = _evidence()
        if pending.get("action") in ("archive", "solve"):
            scene, method = pending["scenario"], pending["method"]
            if pending["action"] == "archive":
                current = _snapshot(scene, method)
            else:
                current = api.solve(scene, method, choices=book["cases"])
            ss["icu_latest"] = current
        elif "icu_latest" not in ss:
            with st.spinner("正在校验并读取 40 床 V1 仿真记录…"):
                ss["icu_latest"] = _snapshot(api.DEFAULT, api.MAIN)
    except (ValueError, KeyError, OSError, TypeError, RuntimeError) as exc:
        error = (str(exc) if type(exc) is ValueError else
                 "本地实验材料缺失或版本不匹配。请核对研究目录与工作台运行说明。")
    if not book:
        st.warning(error or "没有可用的实验数据。")
        if st.button("打开原版工作台"):
            st.switch_page(st.session_state["_icu_ops_page"])
        return
    st.markdown("""<style>
    [data-testid="stHeader"],[data-testid="stSidebar"],[data-testid="stSidebarCollapsedControl"],
    [data-testid="stToolbar"],[data-testid="stDecoration"] {display:none!important}
    .stApp,[data-testid="stAppViewContainer"] {background:#f3f6fa!important}
    [data-testid="stMainBlockContainer"] {max-width:none!important;padding:0!important;}
    [data-testid="stMainBlockContainer"] > div > [data-testid="stVerticalBlock"] {gap:0}
    [data-testid="stSpinner"] {padding:2rem}
    [data-testid="stElementContainer"]:has(> .stMarkdown) {margin:0;}
    </style>""", unsafe_allow_html=True)
    component = st.components.v2.component(
        "icu_monitor_v1", html='<div id="icu-desk" lang="zh-CN"></div>',
        css=(ASSETS/"console.css").read_text(encoding="utf-8"),
        js=(ASSETS/"console.js").read_text(encoding="utf-8"))
    current = ss.get("icu_latest")
    # Only transmit the selected scene's metrics, not the full server-side index.
    book["single"] = book.pop("pairs")[current["scenario"] if current else api.DEFAULT]
    component(key=KEY, data={
        "book":book, "run":ss.get("icu_latest"), "error":error, "default":api.DEFAULT,
        "returnTab":pending.get("tab"), "returnTick":pending.get("tick"),
    }, on_task_change=_request)
