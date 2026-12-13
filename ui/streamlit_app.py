"""RetiQ Streamlit UI - a thin client over the FastAPI service.

No business logic, guardrails or database access here: everything goes through the API,
so this UI can be restyled or replaced (e.g. by React) without touching the backend.

Run:  streamlit run ui/streamlit_app.py      (API_BASE_URL defaults to http://localhost:8000)
"""

from __future__ import annotations

import os

import json

import httpx
import streamlit as st
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as ws_connect

API = os.getenv("API_BASE_URL", "http://localhost:8000").rstrip("/")
TIMEOUT = 60.0
WS_URL = os.getenv("WS_URL") or API.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws/chat"

st.set_page_config(page_title="RetiQ - Retail CX Assistant", page_icon="🛍️", layout="wide")


# ---------------------------------------------------------------- API helpers
def api(method: str, path: str, **kw):
    headers = kw.pop("headers", {})
    if st.session_state.get("token"):
        headers["Authorization"] = f"Bearer {st.session_state.token}"
    try:
        r = httpx.request(method, f"{API}{path}", headers=headers, timeout=TIMEOUT, **kw)
    except httpx.HTTPError as exc:
        st.error(f"API not reachable at {API} ({type(exc).__name__}). Is the backend running?")
        st.stop()
    if r.status_code == 401:
        st.session_state.clear()
        st.warning("Session expired - please sign in again.")
        st.stop()
    return r


def ws_chat(prompt: str) -> dict | None:
    """Send one message over the chat WebSocket; reuse the open connection, reconnect once if it dropped.

    The token travels in the first frame (never in the URL). Returns the answer body, or ``None`` so the
    caller can fall back to the REST endpoint.
    """
    for _ in range(2):
        try:
            conn = st.session_state.get("ws")
            if conn is None:
                conn = ws_connect(WS_URL, open_timeout=5, close_timeout=2)
                conn.send(json.dumps({"type": "auth", "token": st.session_state.token}))
                if json.loads(conn.recv(timeout=10)).get("type") != "ready":
                    conn.close()
                    return None
                st.session_state.ws = conn
            conn.send(json.dumps({"type": "message", "text": prompt}))
            body = json.loads(conn.recv(timeout=TIMEOUT))
            return body if body.get("type") == "answer" else None
        except (OSError, TimeoutError, WebSocketException, ValueError):
            conn = st.session_state.pop("ws", None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    return None


def badge(text: str, color: str) -> str:
    return f"<span style='background:{color};color:white;padding:2px 8px;border-radius:10px;font-size:0.75em'>{text}</span>"


# ---------------------------------------------------------------- login
def login_view() -> None:
    st.title("🛍️ RetiQ - Retail CX Assistant")
    st.caption("Local sign-in (AUTH_MODE=demo or oidc_local). All users are synthetic.")
    r = api("GET", "/api/v1/auth/demo-users")
    if r.status_code != 200:
        st.info("Demo login is disabled on this server (AUTH_MODE=oidc). Sign in through your identity provider.")
        return
    users = r.json()
    # Stands in for the Slack supervisor connector: pick the role first, then the person.
    role = st.radio("Sign in as", ["customer", "supervisor"], horizontal=True,
                    format_func=str.capitalize, key="login_role")
    labels = {f"{u['display_name']} - {u['user_id']}": u["user_id"] for u in users if u["role"] == role}
    if not labels:
        st.warning(f"No {role} accounts are available.")
        return
    choice = st.selectbox(f"Select {role} account", list(labels), key=f"login_user_{role}")
    if st.button("Sign in", type="primary"):
        res = api("POST", "/api/v1/auth/demo-login", json={"user_id": labels[choice]})
        if res.status_code == 200:
            body = res.json()
            st.session_state.update(token=body["access_token"], user_id=body["user_id"], role=body["role"],
                                    name=body["display_name"], history=[])
            st.rerun()
        st.error("Sign-in failed.")


# ---------------------------------------------------------------- customer chat
LABEL_SEP = "\n\n---\n"  # the API appends the AI-disclosure label (control 23) after this separator
STARTERS = ["Where is my order?", "I want to return an item", "Is the Desk Lamp in stock?", "What can you do?"]


def render_answer(answer: str) -> tuple[str, str]:
    """Split the API answer into (reply HTML, AI label). The answer is already HTML-encoded by the API."""
    text, _, label = answer.rpartition(LABEL_SEP) if LABEL_SEP in answer else (answer, "", "")
    lines = [("&bull; " + ln[2:]) if ln.startswith("- ") else ln for ln in text.split("\n")]
    return "<br>".join(lines), label


def meta_badges(body: dict) -> str:
    tags = []
    if body["blocked"]:
        tags.append(badge(f"BLOCKED {body['blocked_layer']}: {body['reason']}", "#c0392b"))
    else:
        tags.append(badge(f"answered by {body['provider'] or 'template'}", "#2d3436"))
        if body.get("intent"):
            tags.append(badge(body["intent"], "#0984e3"))
    refund = body.get("refund")
    if refund:
        color = {"auto_approved": "#27ae60", "needs_hitl": "#e67e22", "denied": "#7f8c8d"}[refund["outcome"]]
        tags.append(badge(f"refund: {refund['outcome']}", color))
    for action in body.get("rail_actions", []):
        tags.append(badge(f"output rail: {action}", "#d35400"))
    tags.append(badge(f"{body['latency_ms']} ms", "#636e72"))
    return " ".join(tags)


def show_assistant(turn: dict) -> None:
    st.markdown(turn["content"], unsafe_allow_html=True)
    small = " &middot; ".join(filter(None, [turn.get("label", ""), turn.get("sources", "")]))
    if small or turn.get("meta"):
        st.markdown(f"<div style='font-size:0.75em;color:#888;margin-top:4px'>{turn.get('meta', '')}"
                    f"{'<br>' if turn.get('meta') and small else ''}{small}</div>", unsafe_allow_html=True)


def quick_replies(options: list[str], key: str) -> None:
    cols = st.columns(min(len(options), 4))
    for i, text in enumerate(options):
        if cols[i % len(cols)].button(text, key=f"{key}-{i}", use_container_width=True):
            st.session_state.queued = text
            st.rerun()


def send(prompt: str) -> None:
    st.session_state.history.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.text(prompt)
    with st.chat_message("assistant"), st.spinner("Thinking…"):
        body = ws_chat(prompt)
        if body is None:  # WebSocket unavailable: fall back to the REST endpoint
            res = api("POST", "/api/v1/chat", json={"message": prompt})
            if res.status_code != 200:
                st.error(f"Request failed ({res.status_code}).")
                return
            body = res.json()
        html_text, label = render_answer(body["answer"])
        turn = {
            "role": "assistant", "content": html_text, "label": label, "meta": meta_badges(body),
            "sources": f"Sources: {', '.join(body['citations'])}" if body.get("citations") else "",
            "suggestions": body.get("suggestions", []),
        }
        show_assistant(turn)
        st.session_state.history.append(turn)


def chat_view() -> None:
    st.header("💬 Chat with RetiQ")
    first_name = st.session_state.name.split()[0]
    with st.chat_message("assistant"):
        st.markdown(f"Hi {first_name}! 👋 I'm RetiQ, your shopping assistant. I can **track your orders**, "
                    "**check stock** and help you **return an item**. How can I help today?")
    if not st.session_state.history:
        quick_replies(STARTERS, "starter")
    for turn in st.session_state.history:
        with st.chat_message(turn["role"]):
            if turn["role"] == "assistant":
                show_assistant(turn)
            else:
                st.text(turn["content"])
    last = st.session_state.history[-1] if st.session_state.history else None
    if last and last["role"] == "assistant" and last.get("suggestions"):
        quick_replies(last["suggestions"], f"pick-{len(st.session_state.history)}")

    prompt = st.chat_input("Ask about an order, a return or stock…") or st.session_state.pop("queued", None)
    if prompt:
        send(prompt)
        st.rerun()  # redraw: hide the starter buttons, show order buttons under the new reply


def orders_view() -> None:
    st.header("📦 My orders")
    st.dataframe(api("GET", "/api/v1/orders").json(), use_container_width=True, hide_index=True)
    st.subheader("My refund requests")
    refunds = api("GET", "/api/v1/refunds").json()
    if refunds:
        st.dataframe(refunds, use_container_width=True, hide_index=True,
                     column_order=["request_id", "order_id", "amount", "reason", "policy_decision", "status", "decided_by", "created_at"])
    else:
        st.caption("No refund requests yet.")
    with st.expander("Privacy"):
        st.write("Erase what the assistant remembers about you (GDPR / DPDP right to erasure).")
        if st.button("Forget me"):
            n = api("DELETE", "/api/v1/privacy/me").json()["erased_memory_items"]
            st.success(f"Erased {n} memory item(s).")


# ---------------------------------------------------------------- supervisor
def hitl_view() -> None:
    st.header("🧑‍⚖️ Supervisor review queue (refunds above $50)")
    if st.button("🔄 Refresh"):
        st.rerun()
    pending = api("GET", "/api/v1/hitl/pending").json()
    if not pending:
        st.success("No refunds waiting for review.")
    for req in pending:
        with st.container(border=True):
            c1, c2 = st.columns([3, 2])
            c1.markdown(f"**{req['request_id']}** · order **{req['order_id']}** · customer `{req['user_id']}`")
            c1.markdown(f"Amount **${req['amount']:,.2f}** · reason *{req['reason']}* · "
                        f"policy: `{req['policy_decision']}` ({', '.join(req['policy_reasons'])})")
            note = c2.text_input("Note", key=f"note-{req['request_id']}", max_chars=500)
            a, b = c2.columns(2)
            for col, decision, kind in ((a, "approve", "primary"), (b, "reject", "secondary")):
                if col.button(decision.title(), key=f"{decision}-{req['request_id']}", type=kind):
                    res = api("POST", f"/api/v1/hitl/{req['request_id']}/decision", json={"decision": decision, "note": note})
                    (st.success if res.status_code == 200 else st.error)(f"{decision}: {res.status_code}")
                    st.rerun()
    st.subheader("Recently decided")
    history = api("GET", "/api/v1/hitl/history").json()
    if history:
        st.dataframe(history, use_container_width=True, hide_index=True,
                     column_order=["request_id", "order_id", "amount", "policy_decision", "status", "decided_by", "decided_at"])


def ops_view() -> None:
    st.header("🛡️ Guardrails, failover & audit")
    health = api("GET", "/healthz").json()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Status", health["status"])
    c2.metric("Cedar policy", "loaded" if health["policy_engine"] else "FAILED")
    c3.metric("RAG backend", health["rag_backend"])
    c4.metric("Circuit breaker", health["llm"]["circuit_breaker"])
    outage = st.toggle("Simulate Claude outage (route everything to local Ollama)", value=health["llm"]["simulated_outage"])
    if outage != health["llm"]["simulated_outage"]:
        api("POST", "/api/v1/ops/simulate-outage", json={"enabled": outage})
        st.rerun()
    st.subheader("Recent audit events")
    st.caption("Hash-chained; contains metadata only - no prompts, answers or raw user ids.")
    events = api("GET", "/api/v1/audit/recent").json()
    blocks = [e for e in events if e["decision"] == "block"]
    st.metric("Blocked in recent window", len(blocks))
    st.dataframe(
        [{"layer": e["layer"], "decision": e["decision"], "request": e["request_id"][:8],
          "details": str(e["details"])[:120]} for e in events],
        use_container_width=True, hide_index=True,
    )


# ---------------------------------------------------------------- shell
if not st.session_state.get("token"):
    login_view()
    st.stop()

with st.sidebar:
    st.markdown(f"**{st.session_state.name}**  \n`{st.session_state.user_id}` · {st.session_state.role}")
    pages = {"Chat": chat_view, "My orders": orders_view} if st.session_state.role == "customer" else \
            {"Review queue": hitl_view, "Guardrails & audit": ops_view, "Chat": chat_view}
    page = st.radio("Go to", list(pages))
    if page == "Chat" and st.button("🧹 New conversation"):
        api("DELETE", "/api/v1/chat/history")
        st.session_state.history = []
        st.rerun()
    if st.button("Sign out"):
        conn = st.session_state.get("ws")
        if conn is not None:
            conn.close()
        st.session_state.clear()
        st.rerun()
    st.caption(f"API: {API}")

pages[page]()
