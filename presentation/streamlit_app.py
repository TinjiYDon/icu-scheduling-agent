"""ICU 床位调度 Ops 台 — Streamlit + Plotly。"""

from __future__ import annotations

import streamlit as st

from presentation.ui.accept import render_accept
from presentation.ui.h3 import render_h3
from presentation.ui.methods import render_methods
from presentation.ui.moo import render_moo
from presentation.ui.ops import render_ops
from presentation.ui.overview import render_overview
from presentation.ui.theme import apply_theme
from presentation.ui.v1_console import render_v1

st.set_page_config(
    page_title="ICU 床位调度",
    page_icon=":material/monitor_heart:",
    layout="wide",
    initial_sidebar_state="expanded",
)
research_page = st.Page(render_v1, title="V1 调度工作台", icon=":material/monitor_heart:", default=True)
overview_page = st.Page(render_overview, title="项目", icon=":material/home:")
ops_page = st.Page(render_ops, title="原版运行", icon=":material/bed:", url_path="ops")
st.session_state["_icu_ops_page"] = ops_page
moo_page = st.Page(render_moo, title="多目标", icon=":material/hub:")
h3_page = st.Page(render_h3, title="对照", icon=":material/compare:")
methods_page = st.Page(render_methods, title="方法", icon=":material/science:")
accept_page = st.Page(render_accept, title="验收", icon=":material/verified:")

nav = st.navigation([research_page, overview_page, ops_page, moo_page, h3_page, methods_page, accept_page])
if nav.url_path != research_page.url_path:
    apply_theme()
nav.run()
