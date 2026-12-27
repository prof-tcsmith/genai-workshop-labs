"""Embed a demo's interactive concept deck inside its Streamlit page.

Each demo has a self-contained React (via CDN) deck under ``decks/<topic>.html`` —
title, an architecture diagram, the key concepts, an interactive widget, and a
"what this can't do yet" slide that sets up the next demo. Shown inline in an
expander, with a link to the full-screen GitHub Pages copy.
"""
from pathlib import Path

import streamlit as st

_DECKS = Path(__file__).resolve().parents[1] / "decks"
PAGES_BASE = "https://prof-tcsmith.github.io/genai-workshop-labs/decks/live"


def render_slides(topic: str, label: str = "📊 Concept slides (interactive)",
                  expanded: bool = False, height: int = 540) -> None:
    deck = _DECKS / f"{topic}.html"
    if not deck.is_file():
        return
    with st.expander(label, expanded=expanded):
        # st.iframe replaces st.components.v1.html, which Streamlit deprecated
        # ("will be removed after 2026-06-01"). A Path to an .html file is read
        # and embedded directly; requirements.txt pins a Streamlit that has it.
        st.iframe(deck, height=height)
        st.markdown(f"[↗ Open these slides full-screen in a new tab]({PAGES_BASE}/{topic}.html)")
