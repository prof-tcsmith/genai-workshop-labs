"""Tools & the agent loop — an agent that ACTS, on a leash.

This page merges two ideas:

  * the earlier **MCP-style tool server** — the model is the MCP *client*; a small
    in-process *server* (`ToolServer`) advertises tools and executes them. We can
    watch every REQUEST/RESPONSE round-trip.
  * The workshop's **agent loop** — give the agent a goal and it runs
    *plan → call a tool → observe the result → repeat* until it can answer.

The new piece is **control**: some tools only *read* (safe to run automatically),
but some *write* / are irreversible (`issue_refund`). Before any write tool runs
we stop the loop at a **human approval gate** — a real person must approve the
exact action and arguments before it executes. The whole trace is visible so
participants can see the plan, each tool call, each observation, and where the
gate caught a write.
"""
import ast
import json
import math
import operator

import streamlit as st

from shared import orderstore, store
from shared.core import boot, chat, layer_badge, try_this
from shared.slides import render_slides

client = boot("6 · Tools & the agent loop")

st.title("6 · Tools & the agent loop")
layer_badge([2, 3, 5])
st.caption("🧭 **Tool use + approvals:** the model acts — plan → call → observe, on a leash.")
st.caption(
    "The model can now **act**. It runs an **agent loop** — plan → call a tool → "
    "observe → repeat — over an MCP-style tool server, with a **human approval "
    "gate** in front of any write/irreversible action."
)
render_slides("tools-agent-loop")

# The order system the tools reach into lives in shared/orderstore.py — a real
# Neon Postgres when a database_url is set, otherwise a built-in seed. The seed
# orders (4471, 5012) are orderstore.SEED_ORDERS.

# Safe arithmetic: an allow-list of AST node types -> operations. No eval().
# "Safe" has to include TIME: `9**9**9` is eight characters and would pin this
# server's one process for every person using the app. So powers are bounded,
# the expression is short, and the result must be an ordinary finite number.
_MAX_EXPR_CHARS = 200
_MAX_POW_BASE = 1_000_000
_MAX_POW_EXP = 100
_MAX_RESULT_BITS = 1024


def _bounded_pow(base, exp):
    if abs(base) > _MAX_POW_BASE or abs(exp) > _MAX_POW_EXP:
        raise ValueError("power too large for this calculator")
    return operator.pow(base, exp)


_BIN_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: _bounded_pow,
    ast.FloorDiv: operator.floordiv,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _checked_number(value):
    """Only a real, finite, reasonably sized number may leave the calculator."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("result is not a real number")   # e.g. (-8) ** 0.5 is complex
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("result is not a finite number")
    if isinstance(value, int) and value.bit_length() > _MAX_RESULT_BITS:
        raise ValueError("result too large for this calculator")
    return value


def _safe_eval(node):
    """Recursively evaluate a parsed arithmetic AST. Anything unexpected raises."""
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body)
    # Python 3.8+ literals are ast.Constant; we only allow numbers.
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ValueError("only numeric constants are allowed")
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_safe_eval(node.left), _safe_eval(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_safe_eval(node.operand))
    raise ValueError("unsupported expression")


class ToolServer:
    """An in-process MCP-style tool server: advertises tools and executes them.

    Tools split into two kinds:
      * READ tools (get_order, search_kb, calculator) — safe, run automatically.
      * WRITE tools (issue_refund) — irreversible; gated behind human approval.
    """

    WRITE_TOOLS = {"issue_refund"}

    def __init__(self, client):
        self.client = client

    def list_tools(self):
        """The server's catalog, in OpenAI tools (JSON-schema) format."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "get_order",
                    "description": "Look up an order by its ID. Returns status, amount, "
                                   "how many days ago it was placed, and customer type.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "order_id": {"type": "string", "description": "The order ID, e.g. '4471'."}
                        },
                        "required": ["order_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_kb",
                    "description": "Search the support knowledge base and refund policy for "
                                   "relevant passages. Use this for policy questions like the "
                                   "refund window.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "What to look up."}
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calculator",
                    "description": "Evaluate a basic arithmetic expression (e.g. '60 - 12'). "
                                   "Supports + - * / // % ** and parentheses.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "expression": {"type": "string", "description": "Arithmetic expression."}
                        },
                        "required": ["expression"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "issue_refund",
                    "description": "WRITE / IRREVERSIBLE: issue a refund for an order. Only call "
                                   "this once you have confirmed the order and the policy allow it.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "order_id": {"type": "string", "description": "The order to refund."},
                            "amount": {"type": "number", "description": "Refund amount in dollars."},
                        },
                        "required": ["order_id", "amount"],
                    },
                },
            },
        ]

    def is_write(self, name: str) -> bool:
        return name in self.WRITE_TOOLS

    # --- The actual tool implementations -------------------------------------
    def _get_order(self, order_id: str) -> dict:
        # Reads Neon Postgres when configured, else the built-in seed (orderstore
        # handles the fallback). Same shape either way.
        order = orderstore.get_order(order_id)
        if "error" in order:
            return {"error": f"no order found with id {order_id!r}"}
        return {"order_id": str(order_id).strip(), **order}

    def _kb_index(self):
        """Build the KB index once per session and cache it (search_kb tool)."""
        if "kb_index" not in st.session_state:
            docs = store.load_corpus(["support_kb", "refund_policy"])
            st.session_state["kb_index"] = store.build_index(self.client, docs)
        return st.session_state["kb_index"]

    def _search_kb(self, query: str) -> dict:
        hits = store.search(self.client, self._kb_index(), query, k=3)
        return {
            "query": query,
            "results": [
                {"doc": item["doc"], "score": round(score, 3), "text": item["text"]}
                for item, score in hits
            ],
        }

    def _calculator(self, expression: str) -> dict:
        try:
            if len(str(expression)) > _MAX_EXPR_CHARS:
                raise ValueError(f"expression longer than {_MAX_EXPR_CHARS} characters")
            value = _checked_number(_safe_eval(ast.parse(str(expression), mode="eval")))
            return {"expression": expression, "result": value}
        except Exception as e:  # malformed / disallowed / oversized input -> structured error
            return {"expression": expression, "error": str(e) or type(e).__name__}

    def _issue_refund(self, order_id: str, amount: float) -> dict:
        # The real, gated write: records a refund row in Neon (tagged to this
        # session) when configured, else an in-memory success. This is what the
        # human approval protects.
        return orderstore.issue_refund(order_id, amount)

    def call_tool(self, name: str, args: dict) -> dict:
        """Dispatch a tool call from the client to the right implementation."""
        if name == "get_order":
            return self._get_order(args.get("order_id", ""))
        if name == "search_kb":
            return self._search_kb(args.get("query", ""))
        if name == "calculator":
            return self._calculator(args.get("expression", ""))
        if name == "issue_refund":
            return self._issue_refund(args.get("order_id", ""), args.get("amount", 0))
        return {"error": f"unknown tool {name!r}"}


server = ToolServer(client)
TOOLS = server.list_tools()

# --- Show the server's advertised catalog (what MCP "list_tools" returns) -----
st.subheader("🧰 Tools advertised by the MCP server")
st.caption("The model sees exactly these names + descriptions. **Write** tools are gated.")
for spec in TOOLS:
    fn = spec["function"]
    tag = "✍️ **write**" if server.is_write(fn["name"]) else "🔧 read"
    st.markdown(f"- {tag} · **`{fn['name']}`** — {fn['description']}")

orderstore.render_backend_badge()

st.divider()

SYSTEM_PROMPT = (
    "You are an operations agent. Use the tools to gather facts before you act. "
    "Look up orders with get_order, check policy with search_kb, and do math with "
    "calculator. Do NOT guess — call tools. Only call issue_refund once the order "
    "and the policy clearly justify it. issue_refund does not pay at once: it sends the "
    "refund to a manager, who approves or denies it. So when a refund needs manager "
    "approval, call issue_refund to request it. When you have enough information, give a "
    "clear, concise final answer."
)

GATE_PENDING = "blocked: this write/irreversible action requires human approval"


def _parse_args(raw: str) -> dict:
    try:
        args = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return args if isinstance(args, dict) else {}


def _render_step(entry):
    """Render one plan/act/observe step as an MCP request + response round-trip."""
    with st.container(border=True):
        icon = "✍️" if server.is_write(entry["name"]) else "🔧"
        header = f"**Step {entry['step']} — {icon} `{entry['name']}`**"
        if entry.get("gated"):
            header += " ⛔ *held at approval gate*"
        st.markdown(header)
        if entry.get("plan"):
            st.caption("🧠 PLAN (the model's reasoning before this call)")
            st.markdown(f"> {entry['plan']}")
        col1, col2 = st.columns(2)
        with col1:
            st.caption("➡️ MCP REQUEST (client → server: call_tool)")
            st.json({"tool": entry["name"], "arguments": entry["args"]})
        with col2:
            st.caption("⬅️ OBSERVED RESULT (server → client)")
            st.json(entry["result"])


def _work_queue(state) -> bool:
    """Run the tool calls still owed for the current model turn, in order.

    Returns False if it stopped at the approval gate (a write is now pending),
    True once every call of the turn has its reply.

    The queue lives in `state` because one model turn can ask for SEVERAL tools
    ("refund orders 4471 and 5012"). The API rejects the next request unless
    every tool_call id of that turn has a tool reply, so the calls that came
    AFTER a held write must not be dropped: they wait in the queue and run when
    the human has decided. A second write in the same turn gets its own gate.
    """
    messages = state["messages"]
    queue = state.setdefault("queue", [])
    while queue:
        call = queue.pop(0)
        entry = {"step": call["step"], "name": call["name"], "args": call["args"],
                 "plan": call["plan"], "id": call["tool_call_id"]}
        if server.is_write(call["name"]) and state["gate"]:
            # HUMAN APPROVAL GATE: stop the loop and surface the proposed write.
            # No reply to this tool_call_id yet — _settle() adds it after the decision.
            state["pending"] = call
            state["trace"].append({**entry, "gated": True,
                                   "result": {"status": "blocked", "reason": GATE_PENDING}})
            state["status"] = "awaiting_approval"
            return False
        result = server.call_tool(call["name"], call["args"])
        state["trace"].append({**entry, "gated": False, "result": result})
        messages.append({"role": "tool", "tool_call_id": call["tool_call_id"],
                         "content": json.dumps(result)})
    return True


def _run_loop(state):
    """Resume the agent loop until it finishes, stops, or hits the approval gate.

    Mutates `state` (kept in session_state so the approval button can resume it).
    """
    messages = state["messages"]
    if not _work_queue(state):  # first finish the turn the gate interrupted
        return
    while state["step"] < state["max_steps"]:
        # The model acts as the MCP CLIENT — plan + decide which tool(s) to call.
        resp = chat(client, messages, tools=TOOLS, tool_choice="auto", max_tokens=600)
        m = resp.choices[0].message
        if not m.tool_calls:
            state["final"] = m.content or "(no answer)"
            state["status"] = "done"
            return
        state["step"] += 1
        plan = (m.content or "").strip()
        # Record the assistant turn (with its tool_calls) EXACTLY as the API needs.
        messages.append({
            "role": "assistant",
            "content": m.content or "",
            "tool_calls": [tc.model_dump() for tc in m.tool_calls],
        })
        state["queue"] = [
            {"tool_call_id": tc.id, "name": tc.function.name,
             "args": _parse_args(tc.function.arguments), "step": state["step"],
             "plan": plan if i == 0 else ""}  # the plan goes on the first call of a multi-call turn
            for i, tc in enumerate(m.tool_calls)
        ]
        if not _work_queue(state):
            return
    state["final"] = "(stopped after the max-step safety cap)"
    state["status"] = "max_steps"


def _settle(state, result) -> None:
    """Record the human's decision on the held write, reply to the model, resume."""
    pending = state["pending"]
    for entry in state["trace"]:
        if entry.get("id") == pending["tool_call_id"]:  # by id: one turn may hold two refunds
            entry["result"] = result
            entry["gated"] = False
    state["messages"].append({"role": "tool", "tool_call_id": pending["tool_call_id"],
                              "content": json.dumps(result)})
    state["pending"] = None
    state["status"] = "running"
    _run_loop(state)


# --- The goal + controls ------------------------------------------------------
gate = st.toggle(
    "Require human approval for write / irreversible actions", value=True,
    help="When on, the loop pauses before any write tool (issue_refund) runs.",
)
goal = st.text_area(
    "Goal for the agent (what you want done)",
    "Decide whether order 4471 is within the refund window, and if so, issue the refund.",
    height=70,
)
max_steps = st.slider("Max agent steps", 1, 8, 6, help="Safety cap on the loop.")

if st.button("Run agent", type="primary"):
    st.session_state["agent6"] = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": goal},
        ],
        "trace": [],
        "pending": None,
        "queue": [],   # tool calls of the current model turn still waiting to run
        "step": 0,
        "max_steps": max_steps,
        "gate": gate,
        "final": None,
        "status": "running",
    }
    _run_loop(st.session_state["agent6"])
    # Re-run top-to-bottom so the backend badge (rendered above) and the refunds
    # panel reflect the post-loop state — e.g. a fall-back to in-memory mid-run.
    st.rerun()

state = st.session_state.get("agent6")
if state:
    # --- The visible trace: plan → call → observe, step by step ---------------
    st.subheader("🔁 Agent loop (plan → call tool → observe → repeat)")
    if not state["trace"]:
        st.caption("No tool calls yet.")
    for entry in state["trace"]:
        _render_step(entry)

    # --- The approval gate ----------------------------------------------------
    pending = state.get("pending")
    if state["status"] == "awaiting_approval" and pending:
        st.warning(
            "**Approval gate held.** The agent planned a write/irreversible action. "
            "A human must approve the exact tool + arguments before it runs."
        )
        with st.container(border=True):
            st.markdown(f"Proposed write: `{pending['name']}({json.dumps(pending['args'])})`")
            cols = st.columns(2)
            if cols[0].button("✅ Approve & run", type="primary"):
                # Execute the held write on the server, feed the result back, resume.
                _settle(state, server.call_tool(pending["name"], pending["args"]))
                st.rerun()
            if cols[1].button("🚫 Deny"):
                # Tell the model the write was denied; let it wrap up without it.
                _settle(state, {"status": "denied", "reason": "human declined the write"})
                st.rerun()

    # --- Final answer ---------------------------------------------------------
    if state["status"] in ("done", "max_steps") and state["final"] is not None:
        st.subheader("✅ Final answer")
        st.write(state["final"])
        if state["status"] == "max_steps":
            st.info("The loop hit its step cap before finishing.")
        elif not state["gate"]:
            st.info(
                "Approval gate is **off** — any write ran autonomously. Turn the gate "
                "on and re-run to see the loop pause for a human."
            )

    # --- What actually got written (the real, gated side effect) -------------
    _refunds = orderstore.session_refunds()
    if _refunds:
        st.subheader("💾 Refunds written to the database — this session")
        st.caption("Rows your approvals actually created in Neon Postgres — the irreversible "
                   "write the gate protects. Isolated to your session.")
        st.dataframe(
            [{"order_id": r["order_id"], "amount": float(r["amount"]),
              "written_at (UTC)": r["created_at"].strftime("%H:%M:%S")} for r in _refunds],
            hide_index=True, width="stretch",
        )

    # --- The transcript, for the curious -------------------------------------
    with st.expander("🔎 Full trace (every plan / call / observed result)"):
        st.json(state["trace"])
    with st.expander("🧠 Raw message log sent to the API"):
        st.caption("Note the assistant `tool_calls` turns and the role:'tool' replies — "
                   "the exact transcript the MCP client and server exchanged.")
        st.json(state["messages"])

try_this(
    "Run the default goal and read the loop top to bottom: **plan → call a tool → observe the "
    "result → decide again.** The model never touched your data — it asked for a named tool.",
    "It stops at the **approval gate** before the refund. Click **Deny** and re-read the trace: "
    "the write simply never happened. The gate is code, not a promise in the prompt.",
    "Run it again and **Approve**. Same loop, same reasoning — the only difference is a human "
    "said yes. Now a **real refund row appears** in the *Refunds written* panel (a live Neon "
    "Postgres write, when a database is connected) — that's the irreversible action the gate guards.",
    "Now switch the approval toggle **off** and re-run. It completes with no pause at all. That "
    "is the autonomy dial: you just moved it, and nothing warned you.",
    "Change the goal to something with **no matching tool** — e.g. *“cancel the customer's "
    "subscription”* — and watch how it copes. A tool it doesn't have is a thing it cannot do.",
)

st.divider()
st.caption(
    "The loop is simple. The discipline is in which actions get a gate, how many "
    "steps are allowed, and what gets logged. The real MCP protocol over Docker is "
    "in the repo's `mcp-lab/`."
)

st.warning(
    "**What's missing — it's a single agent with ad-hoc controls.** Real systems "
    "run multiple specialist agents and need real governance. "
    "**➡️ Next — Multi-agent & governance.**"
)
