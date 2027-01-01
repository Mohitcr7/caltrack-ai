"""The LangGraph agent.

Graph shape is deliberately small:

    perceive -> assistant -> tools -> assistant -> ...

`perceive` is the image branch. It runs the vision model when the turn carries a
photo and rewrites the user's message into something the text model can act on
in one shot. Everything after that is the standard tool-calling loop.

Why the vision result is folded into the text turn rather than being its own
agent: a photo with the caption "half of this was my brother's" has to become
ONE meal. If the image and the caption are handled by two independent passes you
get two meals, or one meal plus a correction, and the day's totals are wrong or
the user gets two replies. Vision produces a description; the text model does
all the reasoning and makes exactly one tool call.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

from . import db, memory, tools, vision
from .config import PORTION_AMBIGUITY_THRESHOLD
from .llm import have_anthropic, text_llm_with_tools
from .prompts import build_system_blocks, build_system_prompt


class AgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    user_id: str
    image_path: str | None
    vision_note: str
    photo_meal: bool    # vision found a clear plate: this turn may only add a meal


MAX_TOOL_LOOPS = 4

# Stand-in text for a turn that is nothing but a photo, since the API needs some
# user content alongside the image.
#
# The wording matters more than it looks. An earlier bracketed version --
# "[sent a photo of their food]" -- read to the model as a system annotation
# rather than a person talking, and it would intermittently reply "I can see the
# photo but I need the vision details", refusing to log roughly one turn in two.
# Phrasing it as something a person would actually send fixed that.
#
# It is never passed to the vision model as a caption (it is not a caption), and
# it is not what gets written to the stored transcript -- that records the real
# photo path.
PHOTO_ONLY_TEXT = "Here's a photo of what I ate."


def _this_turn(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Everything after the user's latest message. What comes before it is history."""
    last = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
    return messages[last + 1:]


def _perceive(state: AgentState) -> dict:
    """Image branch. Skipped entirely -- zero cost -- for text-only turns."""
    tools.CURRENT_USER.set(state["user_id"])
    path = state.get("image_path")
    if not path:
        return {"vision_note": ""}

    caption = ""
    for m in reversed(state["messages"]):
        if isinstance(m, HumanMessage) and isinstance(m.content, str):
            caption = "" if m.content == PHOTO_ONLY_TEXT else m.content
            break

    result = vision.analyse_image(path, caption=caption)

    if result.error:
        note = (
            f"[VISION] Could not read the image ({result.error}). Ask the user "
            "what was in the photo. Do not log anything."
        )
    elif not result.is_food:
        note = "[VISION] That image does not appear to be food. Say so briefly. Do not log."
    elif result.needs_clarification:
        q = result.question or "what the dish was"
        note = (
            f"[VISION] Uncertain read (confidence {result.overall_confidence:.2f}): "
            f"{result.summary() or 'nothing identifiable'}. Ask one short question about {q}. "
            "Do not log until they answer."
        )
    else:
        note = (
            f"[VISION] The photo shows: {result.summary()} "
            f"(confidence {result.overall_confidence:.2f}).\n"
            "Log this NOW as ONE meal with a single log_meal call, using those "
            "items and quantities. Sending a photo IS the request to log it -- do "
            "not describe the plate back to the user, and do not ask whether they "
            "ate it. Reply only with what you logged and the calories."
        )
        if caption:
            note += (
                "\nThe user's message this turn is a caption on THIS photo. It is "
                "not a correction to anything logged earlier, even if it is worded "
                "like one. 'half of this was my brother's', 'only ate two thirds', "
                "'I shared it' all mean: multiply the quantities above and log the "
                "result ONCE. Do NOT call scale_last_meal or correct_item -- there "
                "is nothing earlier to correct, and do NOT log the full plate and "
                "then adjust it. One log_meal call with the adjusted numbers."
            )
    photo_meal = not (result.error or not result.is_food or result.needs_clarification)
    if not photo_meal:
        return {"vision_note": note, "photo_meal": False}
    # Put the plate into the user's own message, replacing it by id. With the
    # plate only in the system prompt, "half of this was my brother's" after a
    # logged breakfast read as "halve breakfast" in 5 of 5 live runs.
    said = f"Here's a photo of what I just ate: {result.summary()}." + (f" {caption}" if caption else "")
    turn = HumanMessage(content=said, id=state["messages"][-1].id)
    return {"vision_note": note, "photo_meal": True, "messages": [turn]}


def _assistant(state: AgentState) -> dict:
    uid = state["user_id"]
    tools.CURRENT_USER.set(uid)   # see _tools() -- identity travels with state

    extra = ""
    if state.get("vision_note"):
        extra = "\n\n" + state["vision_note"] + (
            f"\n(Ambiguity rule: only ask if a portion guess would change the "
            f"meal's calories by more than {int(PORTION_AMBIGUITY_THRESHOLD * 100)}%.)"
        )

    # Block form on Anthropic so the static prefix and tool schemas are cached;
    # flat string on the Gemini failover, which has no equivalent knob. The
    # content is identical either way.
    if have_anthropic():
        blocks = build_system_blocks(uid)
        if extra:
            blocks[-1]["text"] += extra
        system: object = blocks
    else:
        system = build_system_prompt(uid) + extra

    # A caption like "half of this was my brother's" reads like a correction to
    # the previous meal, and live runs showed the model scaling breakfast instead
    # of logging the photo, despite the note above saying not to. So on a photo
    # turn the tools that edit earlier meals are simply not offered.
    llm = text_llm_with_tools(tools.PHOTO_TOOLS if state.get("photo_meal") else tools.ALL_TOOLS)
    try:
        resp = llm.invoke([SystemMessage(content=system), *state["messages"]])
    except Exception:
        # The meal is already saved. An error now would make them send it again and log it twice.
        done = _changes_made(state["messages"])
        if not done:
            raise
        logging.getLogger(__name__).exception("no reply after a change; sending the tool's own words")
        resp = AIMessage(content=done)
    return {"messages": [resp]}


def _changes_made(messages: list[BaseMessage]) -> str:
    """What this turn has already changed in the database, in words fit for the user."""
    names = {t.name for t in (tools.log_meal, *tools.EDIT_TOOLS)}
    return "\n".join(m.content.split("\n")[0] for m in _this_turn(messages)
                     if isinstance(m, ToolMessage) and m.name in names and "\n" in m.content)


def _route(state: AgentState) -> str:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        # Hard stop on runaway loops; a stuck agent is worse than a short answer.
        if sum(isinstance(m, AIMessage) and bool(m.tool_calls)
               for m in _this_turn(state["messages"])) > MAX_TOOL_LOOPS:
            return END
        return "tools"
    return END


_ALL_TOOLS_NODE, _PHOTO_TOOLS_NODE = ToolNode(tools.ALL_TOOLS), ToolNode(tools.PHOTO_TOOLS)


def _tools(state: AgentState) -> dict:
    """Run the tool calls, enforcing the photo-turn restriction here as well.

    Not offering a tool is not enough: live runs showed the model calling
    scale_last_meal on a photo turn anyway, a name it knows from the
    instructions. Here an edit tool on a photo turn comes back as an error and
    the model has to log the photo instead.
    """
    tools.CURRENT_USER.set(state["user_id"])
    return (_PHOTO_TOOLS_NODE if state.get("photo_meal") else _ALL_TOOLS_NODE).invoke(state)


def build_graph():
    g = StateGraph(AgentState)
    g.add_node("perceive", _perceive)
    g.add_node("assistant", _assistant)
    g.add_node("tools", _tools)
    g.add_edge(START, "perceive")
    g.add_edge("perceive", "assistant")
    g.add_conditional_edges("assistant", _route, {"tools": "tools", END: END})
    g.add_edge("tools", "assistant")
    return g.compile()


_GRAPH = None


def graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


def _text_of(content) -> str:
    """Pull plain text out of a message's content.

    Anthropic returns a LIST of typed blocks (text blocks interleaved with
    tool_use blocks); Gemini returns a plain string. Assuming the string form --
    which is what a Gemini-only implementation naturally does -- silently yields
    nothing on Anthropic, so streaming looks like it works and prints an empty
    reply. Handle both shapes.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for block in content:
            if isinstance(block, str):
                out.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                out.append(block.get("text", ""))
        return "".join(out)
    return ""


def _history(user_id: str, limit: int = 12) -> list[BaseMessage]:
    """Rehydrate the thread from SQLite so a fresh process continues mid-conversation.

    Past tool calls are part of it. With only the replies ("Logged: 1 chai = 100 kcal"),
    the model learns to write that sentence without calling log_meal: from the fifth
    message on, 48 of 48 meals were confirmed to the user and never saved.
    """
    out: list[BaseMessage] = []
    for m in db.recent_messages(user_id, limit=limit):
        if m["role"] == "user":
            out.append(HumanMessage(content=m["content"]))
        elif not out:
            continue  # the limit cut a turn in half; a thread starts with the user
        elif m["role"] == "tools":
            calls = json.loads(m["content"])
            out.append(AIMessage(content="", tool_calls=[{k: c[k] for k in ("name", "args", "id")} for c in calls]))
            out += [ToolMessage(content=c["result"], tool_call_id=c["id"], name=c["name"]) for c in calls]
        elif m["content"]:
            out.append(AIMessage(content=m["content"]))
    return out


def _tool_record(messages: list[BaseMessage]) -> list[dict]:
    """This turn's successful tool calls, for the transcript. Only the first line of each result:
    the rest is that moment's totals, which would be wrong by the next message."""
    turn = _this_turn(messages)
    done = {m.tool_call_id: m.content.split("\n")[0] for m in turn
            if isinstance(m, ToolMessage) and m.status != "error"}
    return [{"name": c["name"], "args": c["args"], "id": c["id"], "result": done[c["id"]]}
            for m in turn if isinstance(m, AIMessage) for c in m.tool_calls if c["id"] in done]


def _turn_state(user_id: str, text: str, image_path: str | None) -> AgentState:
    tools.CURRENT_USER.set(user_id)
    user_text = text or (PHOTO_ONLY_TEXT if image_path else "")
    return {
        "messages": [*_history(user_id), HumanMessage(content=user_text)],
        "user_id": user_id,
        "image_path": image_path,
        "vision_note": "",
        "photo_meal": False,
    }


def _finish(user_id: str, user_text: str, reply: str, image_path: str | None,
            messages: list[BaseMessage]) -> None:
    """Persist the turn, then kick memory extraction off the critical path."""
    logged = user_text or f"[photo: {image_path}]"
    db.append_message(user_id, "user", logged)
    if calls := _tool_record(messages):
        db.append_message(user_id, "tools", json.dumps(calls))
    db.append_message(user_id, "assistant", reply)
    memory.extract_async(user_id, logged, reply)


def chat(user_id: str, text: str, image_path: str | None = None) -> str:
    """Blocking single turn. Used by the eval harness and the latency benchmark."""
    state = _turn_state(user_id, text, image_path)
    result = graph().invoke(state)
    reply = ""
    for m in reversed(_this_turn(result["messages"])):
        if isinstance(m, AIMessage):
            piece = _text_of(m.content).strip()
            if piece:
                reply = piece
                break
    reply = reply or _changes_made(result["messages"])
    _finish(user_id, text, reply, image_path, result["messages"])
    return reply


def chat_stream(user_id: str, text: str, image_path: str | None = None):
    """Token-by-token generator. The CLI uses this so the user sees words as
    soon as the model produces them rather than after the whole turn."""
    state = _turn_state(user_id, text, image_path)
    emitted: list[str] = []
    messages: list[BaseMessage] = []
    for mode, part in graph().stream(state, stream_mode=["messages", "values"]):
        if mode == "values":
            messages = part["messages"]
            continue
        chunk, meta = part
        if meta.get("langgraph_node") != "assistant":
            continue
        if not isinstance(chunk, AIMessage):
            continue
        piece = _text_of(chunk.content)
        if piece:
            emitted.append(piece)
            yield piece
    _finish(user_id, text, "".join(emitted).strip(), image_path, messages)


def chat_stream_events(user_id: str, text: str, image_path: str | None = None):
    """Like chat_stream, but yields structured events instead of bare tokens.

    Event shapes:
        {"type": "tool",  "name": str, "args": dict}
        {"type": "token", "text": str}
        {"type": "done",  "reply": str}

    The web UI uses this to show which tools ran. Seeing "correct_item" fire
    rather than "log_meal" is the clearest possible demonstration that a
    correction edits rather than appends, so it is worth surfacing.
    """
    state = _turn_state(user_id, text, image_path)
    emitted: list[str] = []
    messages: list[BaseMessage] = []

    for mode, chunk in graph().stream(state, stream_mode=["messages", "updates", "values"]):
        if mode == "values":
            messages = chunk["messages"]
        elif mode == "updates":
            for node, payload in (chunk or {}).items():
                if node != "assistant":
                    continue
                for msg in payload.get("messages", []):
                    for call in getattr(msg, "tool_calls", None) or []:
                        yield {"type": "tool", "name": call["name"], "args": call.get("args", {})}
        elif mode == "messages":
            msg, meta = chunk
            if meta.get("langgraph_node") != "assistant":
                continue
            if isinstance(msg, AIMessage):
                piece = _text_of(msg.content)
                if piece:
                    emitted.append(piece)
                    yield {"type": "token", "text": piece}

    reply = "".join(emitted).strip()
    _finish(user_id, text, reply, image_path, messages)
    yield {"type": "done", "reply": reply}
