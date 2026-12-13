"""Streamlit "Live Operations Cockpit". Talks to the API over HTTP only, so it needs no secrets."""

import os
import uuid

import altair as alt
import httpx
import streamlit as st

API_URL = os.getenv("API_URL", "http://localhost:8000").rstrip("/")
BAR_COLOR = "#2a78d6"


def fetch_metrics() -> dict | None:
    try:
        response = httpx.get(f"{API_URL}/metrics", timeout=5)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPError:
        return None


def send_chat(message: str, force_refresh: bool) -> dict:
    """Return the API result, or {"error": ...}."""
    payload = {"message": message, "session_id": st.session_state.session_id, "force_refresh": force_refresh}
    try:
        response = httpx.post(f"{API_URL}/api/chat", json=payload, timeout=120)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"The API returned an error ({exc.response.status_code})."}
    except httpx.HTTPError:
        return {"error": "The API is unreachable."}


def show_counters() -> None:
    metrics = fetch_metrics()
    if metrics is None:
        st.warning(f"No metrics: the API at {API_URL} is unreachable.")
        return
    columns = st.columns(4)
    columns[0].metric("Total queries", metrics["total_queries"], border=True)
    columns[1].metric("Cache hit rate", f"{metrics['cache_hit_rate_pct']:.1f}%", border=True)
    columns[2].metric("Latency saved", f"{metrics['latency_saved_seconds']:.2f} s", border=True)
    columns[3].metric("API cost saved", f"${metrics['cost_saved_usd']:.6f}", border=True)
    st.caption("Totals for all sessions since the API last started.")


def show_badge(result: dict) -> None:
    latency, cost = f"{result['latency_ms']:.0f} ms", f"${result['cost_usd']:.5f}"
    if result["cached"]:
        st.badge(f"CACHE HIT (Redis Vector Store - {latency} - {cost})", icon="⚡", color="green")
    else:
        st.badge(f"CACHE MISS (Claude API - {latency} - {cost})", icon="🤖", color="blue")

    details = []
    if result["bypassed"]:
        details.append(f"cache bypassed: {result['bypass_reason'].replace('_', ' ')}")
    if result["similarity"] is not None:
        details.append(f"similarity to nearest cached query: {result['similarity']:.4f}")
    if result["tools_used"]:
        details.append(f"tools: {', '.join(result['tools_used'])} (live data, not cached)")
    if details:
        st.caption(" · ".join(details))


def show_waterfall(spans: list[dict]) -> None:
    # Durations sit in the row labels, so they stay readable next to very short bars.
    rows = [
        {
            "label": f"{i}. {span['name']} ({span['duration_ms']:.1f} ms)",
            "name": span["name"],
            "start_ms": span["start_ms"],
            "end_ms": span["start_ms"] + span["duration_ms"],
            "duration_ms": span["duration_ms"],
        }
        for i, span in enumerate(spans, start=1)
    ]
    chart = (
        alt.Chart(alt.Data(values=rows))
        # The 2px stroke keeps sub-millisecond spans visible.
        .mark_bar(color=BAR_COLOR, stroke=BAR_COLOR, strokeWidth=2, cornerRadius=2, height=12)
        .encode(
            x=alt.X("start_ms:Q", title="ms since request start"),
            x2="end_ms:Q",
            y=alt.Y("label:N", sort=None, title=None, axis=alt.Axis(labelLimit=320)),
            tooltip=[
                alt.Tooltip("name:N", title="Span"),
                alt.Tooltip("start_ms:Q", title="Start (ms)", format=".1f"),
                alt.Tooltip("duration_ms:Q", title="Duration (ms)", format=".1f"),
            ],
        )
        .properties(height=alt.Step(30))
    )
    st.altair_chart(chart, width="stretch")


def show_trace(result: dict) -> None:
    with st.expander("Trace"):
        if result["spans"]:
            show_waterfall(result["spans"])
        if result["trace_url"]:
            st.link_button("Open trace in Langfuse", result["trace_url"])
        else:
            st.caption(f"No Langfuse link available. Trace ID: {result['trace_id']}")


st.set_page_config(page_title="LLMOps Live Operations Cockpit", page_icon="⚡", layout="wide")
st.session_state.setdefault("session_id", uuid.uuid4().hex)
st.session_state.setdefault("history", [])

st.title("LLMOps Live Operations Cockpit")
show_counters()
force_refresh = st.checkbox("Force Cache Bypass", help="Skip the semantic cache and always call the model.")

for item in st.session_state.history:
    with st.chat_message("user"):
        st.write(item["message"])
    with st.chat_message("assistant"):
        result = item["result"]
        if "error" in result:
            st.error(result["error"])
        else:
            show_badge(result)
            st.write(result["response"])
            show_trace(result)

if message := st.chat_input("Ask about access, deployments, service status, on-call or tickets", max_chars=4000):
    with st.spinner("Working..."):
        result = send_chat(message, force_refresh)
    st.session_state.history.append({"message": message, "result": result})
    st.rerun()  # redraw so the counters include this request
