"""WhatsApp pilot, driven with signed fake webhook payloads. No model or Meta calls.

    .venv/bin/python -m tests.test_pilot
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(CALTRACK_DB=tempfile.mktemp(suffix=".db"), WHATSAPP_APP_SECRET="s3cret",
                  WHATSAPP_VERIFY_TOKEN="vt", WHATSAPP_TOKEN="x", WHATSAPP_PHONE_ID="1",
                  CALTRACK_COACHES="priya:pw1, rahul:pw2")

from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.graph import START, StateGraph  # noqa: E402

from caltrack import agent, db, nutrition, pilot  # noqa: E402

UID, n = "919800001234", 0
sent: list[tuple[str, str]] = []
calls: list[tuple] = []
pilot.send_text = lambda to, body: sent.append((to, body))
web = TestClient(pilot.app)


def fake_chat(uid, text, image=None):
    calls.append((uid, text, image, image and Path(image).exists()))
    if text == "boom":
        raise RuntimeError("both providers down")
    db.insert_meal(uid, [{"name": "<b>roti</b>", "quantity": 2, "kcal_per_unit": 104, "protein_per_unit": 3}],
                   meal_type="lunch")
    return "Logged 2 rotis, 208 kcal."


def say(text="", kind="text", mid=None, uid=UID):
    global n
    n += 1
    msg = {"id": mid or f"wamid.{n}", "from": uid, "type": kind}
    if kind == "text":
        msg["text"] = {"body": text}
    elif kind == "image":
        msg["image"] = {"id": "media1", "caption": text}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [msg]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    before = len(sent)
    r = web.post("/whatsapp", content=body, headers={"x-hub-signature-256": sig})
    assert r.status_code == 200, r.status_code
    pilot._inbox.join()
    return sent[before][1] if len(sent) > before else None


def main() -> None:
    # agent.chat must store what the USER said, not the reply (it used to store the reply twice)
    class Graph:
        def invoke(self, state):
            return {"messages": [*state["messages"], AIMessage(content="Logged it.")]}
    real_graph, agent.graph = agent.graph, lambda: Graph()
    agent.memory.extract_async = lambda *a: None
    agent.chat("tester", "had 2 rotis")
    agent.graph = real_graph
    assert [m["content"] for m in db.recent_messages("tester")] == ["had 2 rotis", "Logged it."]

    # a photo turn can only add a meal: an edit tool the model calls anyway is refused
    db.insert_meal("tester", [{"name": "paratha", "quantity": 3, "kcal_per_unit": 210}])
    call = AIMessage(content="", tool_calls=[{"name": "scale_last_meal", "args": {"factor": 0.5}, "id": "t1"}])
    g = StateGraph(agent.AgentState)
    g.add_node("tools", agent._tools)
    g.add_edge(START, "tools")
    run = g.compile().invoke
    out = run({"messages": [call], "user_id": "tester", "photo_meal": True})
    assert "not a valid tool" in out["messages"][-1].content and db.daily_totals("tester")["kcal"] == 630
    run({"messages": [call], "user_id": "tester", "photo_meal": False})
    assert db.daily_totals("tester")["kcal"] == 315, "outside photo turns the tool still works"

    # food matching: exact, alias, near-spelling; no substring guesses
    assert nutrition.lookup_local("kaju")["name"] == "cashews"
    assert nutrition.lookup_local("samosas")["name"].startswith("samosa")
    assert nutrition.lookup_local("eggplant curry") is None

    # webhook handshake and signature
    assert web.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "vt",
                                        "hub.challenge": "42"}).text == "42"
    assert web.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no"}).status_code == 403
    assert web.post("/whatsapp", content=b"{}", headers={"x-hub-signature-256": "sha256=0"}).status_code == 403

    agent.chat = fake_chat
    assert say("hi") == pilot.NOT_JOINED and not calls
    assert say("join nobody") == pilot.BAD_CODE
    assert "Priya" in say("Join Priya") and "YES" in sent[-1][1]
    assert say("had 2 rotis") == pilot.NEED_YES and not calls
    assert not db.recent_messages(UID), "nothing stored before consent"
    assert say("Yes!") == pilot.STARTED

    assert say("had 2 rotis", mid="dup") == "Logged 2 rotis, 208 kcal."
    assert calls[-1][:3] == (UID, "had 2 rotis", None)
    assert say("had 2 rotis", mid="dup") is None, "a retried webhook is answered once"

    photo = tempfile.mktemp(suffix=".jpg")
    pilot.download = lambda media_id: (Path(photo).write_bytes(b"jpg"), Path(photo))[1]
    say("half of this was my brother's", kind="image")
    assert calls[-1] == (UID, "half of this was my brother's", photo, True)
    assert not Path(photo).exists(), "photos are not kept"
    assert say(kind="sticker") == pilot.ONLY_TEXT
    assert say("boom") == pilot.FAILED

    # coach dashboard: login, own clients only, escaped food names
    assert web.get("/").status_code == 401
    assert web.get("/", auth=("priya", "wrong")).status_code == 401
    assert "No clients yet" in web.get("/", auth=("rahul", "pw2")).text
    page = web.get("/", auth=("Priya", "pw1")).text
    assert "…1234" in page and ">416" in page and "&lt;b&gt;roti" in page and "<b>roti" not in page
    assert "2 × &lt;b&gt;roti" in page
    assert "nothing logged" in web.get("/", params={"days_ago": 1}, auth=("priya", "pw1")).text
    assert "Last logged" in page and date.today().isoformat() in page

    # switching coach keeps consent; report counts week 4 only once it has passed
    assert say("join rahul") == pilot.SWITCHED.format(coach="Rahul")
    assert "…1234" in web.get("/", auth=("rahul", "pw2")).text
    assert "0 of 0" in pilot.report()
    later = pilot.report(today=date.today() + timedelta(28))
    assert "rahul" in later and " 1  0  0  0" in later and "0 of 1" in later, later

    # deletion erases meals, items, transcript and membership
    assert say("Delete my data.") == pilot.DELETED
    c = db.connect()
    for table in ("meals", "messages", "memories", "pilot_clients"):
        assert not c.execute(f"SELECT 1 FROM {table} WHERE user_id=?", (UID,)).fetchone(), table
    assert not c.execute("SELECT 1 FROM meal_items WHERE meal_id NOT IN (SELECT id FROM meals)").fetchone()
    assert say("had 2 rotis") == pilot.NOT_JOINED
    print("pilot checks passed")


if __name__ == "__main__":
    main()
