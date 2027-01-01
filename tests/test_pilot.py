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
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(CALTRACK_DB=tempfile.mktemp(suffix=".db"), WHATSAPP_APP_SECRET="s3cret",
                  WHATSAPP_VERIFY_TOKEN="vt", WHATSAPP_TOKEN="x", WHATSAPP_PHONE_ID="1",
                  CALTRACK_COACHES="priya:pw1, rahul:pw2")

from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langgraph.graph import START, StateGraph  # noqa: E402

from caltrack import agent, db, llm, nutrition, pilot, tools  # noqa: E402

UID, n = "919800001234", 0
sent: list[tuple[str, str]] = []
calls: list[tuple] = []
real_send, pilot.send_text = pilot.send_text, lambda msg, body: sent.append((pilot._uid(msg), body))
graph: list[tuple] = []


def fake_graph(url, payload=None):
    graph.append((url, payload))
    return b'{"display_phone_number": "+91 98000 05678", "verified_name": "CalTrack AI"}'


pilot._graph = fake_graph
web = TestClient(pilot.app)


def fake_chat(uid, text, image=None):
    calls.append((uid, text, image, image and Path(image).exists()))
    if text == "boom":
        raise RuntimeError("both providers down")
    db.insert_meal(uid, [{"name": "<b>roti</b>", "quantity": 2, "kcal_per_unit": 104, "protein_per_unit": 3}],
                   meal_type="lunch")
    return "Logged 2 rotis, 208 kcal."


def say(text="", kind="text", mid=None, sender=None):
    global n
    n += 1
    msg = {"id": mid or f"wamid.{n}", "type": kind, **(sender or {"from": UID})}
    if kind == "text":
        msg["text"] = {"body": text}
    elif kind == "image":
        msg["image"] = {"id": "media1", "caption": text}
    elif kind == "audio":
        msg["audio"] = {"id": "media2", "mime_type": "audio/ogg; codecs=opus", "voice": True}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [msg], "contacts": [
        {"profile": {"name": "Rahul <i>"}}]}}]}]}).encode()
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

    # the model sees its past tool calls, not only the "Logged" text, which it learned to write without a call
    class Model:
        def __init__(self, *replies): self.replies, self.seen = list(replies), []
        def invoke(self, messages):
            self.seen.append(messages)
            out = self.replies.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
    log = lambda i: AIMessage(content="", tool_calls=[  # noqa: E731
        {"name": "log_meal", "args": {"items": [{"name": "roti", "quantity": 2}]}, "id": f"c{i}"}])
    real_model = agent.text_llm_with_tools
    for i in range(6):  # more turns than MAX_TOOL_LOOPS: calls from earlier turns must not count
        model = Model(log(i), AIMessage(content=f"Logged {i}."))
        agent.text_llm_with_tools = lambda _tools: model
        assert agent.chat("hist", "had 2 rotis") == f"Logged {i}."
    kinds = [type(m).__name__ for m in model.seen[0][1:]]
    assert kinds == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"] * 4 + ["HumanMessage"], kinds
    past = [m.content for m in model.seen[0] if isinstance(m, ToolMessage)]
    assert past[0] == "Logged: 2 piece roti / chapati = 208 kcal.", "no totals from an earlier moment"

    # the reply fails after the meal is saved: say so, or they send it again and it counts twice
    model = Model(log("x"), TimeoutError("no reply"))
    assert agent.chat("half", "had 2 rotis") == "Logged: 2 piece roti / chapati = 208 kcal."
    model = Model(TimeoutError("no reply"))
    try:
        agent.chat("half", "had 2 rotis")
        raise AssertionError("nothing was saved, so the error has to surface")
    except TimeoutError:
        assert db.daily_totals("half")["meals"] == 1
    agent.text_llm_with_tools = real_model

    # past days: the tools do the date arithmetic, and "that meal" is the last one recorded
    ago = lambda k: db.today_str(-k)  # noqa: E731
    monday = date.today() - timedelta(date.today().weekday() or 7)
    for said, day in (("", ago(0)), ("Yesterday", ago(1)), ("3 days ago", ago(3)), (ago(2), ago(2)),
                      ("last Monday", monday.isoformat())):
        assert tools._past_day(said) == day, said
    tools.CURRENT_USER.set("late")
    roti = [{"name": "roti", "quantity": 2}]
    tools.log_meal.invoke({"items": roti})
    out = tools.log_meal.invoke({"items": roti, "day": "yesterday"})
    assert "counts toward yesterday" in out and "TODAY'S TOTAL AFTER THIS CHANGE" in out
    kcal = lambda k: db.daily_totals("late", ago(k))["kcal"]  # noqa: E731
    assert (kcal(0), kcal(1)) == (208, 208)
    tools.scale_last_meal.invoke({"factor": 0.5})
    assert (kcal(0), kcal(1)) == (208, 104), "'only ate half' means the meal just logged, not today's last"
    tools.move_last_meal.invoke({"day": "3 days ago"})
    tools.correct_item.invoke({"food": "roti", "new_quantity": 3})
    assert (kcal(0), kcal(1), kcal(3)) == (208, 0, 312)
    tools.delete_last_meal.invoke({})
    assert (kcal(0), kcal(3)) == (208, 0)
    for bad in ("tomorrow-ish", ago(-1), ago(8)):  # goes back to the model as an error, nothing is logged
        call = AIMessage(content="", tool_calls=[{"name": "log_meal", "args": {"items": roti, "day": bad}, "id": "t2"}])
        out = run({"messages": [call], "user_id": "late", "photo_meal": False})["messages"][-1]
        assert out.status == "error" and "day" in out.content, out
    assert db.connect().execute("SELECT COUNT(*) FROM meals WHERE user_id='late'").fetchone()[0] == 2

    assert "" not in [v for t in tools.ALL_TOOLS for p in t.args.values() for v in p.get("enum", [])], \
        "Gemini rejects every request with an empty enum value, which kills the backup"

    # units: 150 g of paneer was once 39,750 kcal, and a plate of biryani one cup
    llm.quick_json = lambda prompt: {"kcal_per_100g": 180, "grams": 300}
    per = lambda food, unit: round(nutrition.portion(food, unit)["kcal_per_unit"], 2)  # noqa: E731
    assert (per("paneer", "grams"), per("milk", "ml"), per("almonds", "pieces")) == (2.65, 0.62, 7)
    assert (per("roti", "piece"), per("dal", ""), per("dal", "katori")) == (104, 180, 112.5)
    assert (per("chicken biryani", "plate"), per("chicken biryani", "g")) == (540, 1.8)
    llm.quick_json = lambda prompt: None
    assert per("chicken biryani", "plate") == 540, "worked out once, then remembered"
    assert nutrition.portion("samosa", "bucket") is None
    assert nutrition.resolve("moon cheese")["source"] == "guess" and nutrition.lookup_local("moon cheese") is None
    tools.CURRENT_USER.set("units")
    use = lambda t, **a: t.invoke(a)  # noqa: E731
    today = lambda: db.daily_totals("units")  # noqa: E731
    assert "Nothing was logged" in use(tools.log_meal, items=[{"name": "samosa", "unit": "bucket"}])
    assert "can't be right" in use(tools.log_meal, items=[{"name": "paneer", "quantity": 150}]) and not today()["meals"]
    use(tools.log_meal, items=[{"name": "protein bar", "kcal": 187, "protein_g": 12}])
    assert (today()["kcal"], today()["protein_g"]) == (187, 12), "the label beats the table"
    use(tools.delete_last_meal)
    use(tools.log_meal, meal_type="lunch", items=[{"name": "roti", "quantity": 2}, {"name": "curd"}])
    use(tools.log_meal, meal_type="dinner", items=[{"name": "paneer", "quantity": 100, "unit": "g"}])
    assert "150 g" in use(tools.correct_item, food="paneer", new_quantity=150)
    assert "lunch (roti / chapati, curd / dahi)" in use(tools.scale_last_meal, factor=0.5, meal="lunch")
    assert today()["kcal"] == 104 + 75 + 397.5
    assert "No snack was logged" in use(tools.delete_last_meal, meal="snack")
    use(tools.correct_item, food="curd", new_quantity=0)
    use(tools.correct_item, food="paneer", new_quantity=0)
    assert [[i["name"] for i in m["items"]] for m in db.get_meals("units")] == [["roti / chapati"]]
    use(tools.log_meal, items=[{"name": "roti", "quantity": 3}], day="yesterday")
    week = use(tools.week_summary)
    assert "logged 2 of 7. Average on logged days: 208 kcal" in week and "Total: 416 kcal" in week, week

    # food matching: exact, alias, near-spelling; no substring guesses
    assert nutrition.lookup_local("kaju")["name"] == "cashews"
    assert nutrition.lookup_local("samosas")["name"].startswith("samosa")
    assert nutrition.lookup_local("eggplant curry") is None

    # tool calls, memory extraction and the dashboard use the database at the same time
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: db.upsert_memory("tester", f"k{i}", "v"), range(400)))
    assert len(db.get_memories("tester", limit=1000)) == 400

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
    assert graph[-1][1]["message_id"] == "dup" and graph[-1][1]["typing_indicator"] == {"type": "text"}
    assert say("had 2 rotis", mid="dup") is None, "a retried webhook is answered once"

    photo = tempfile.mktemp(suffix=".jpg")
    pilot.download = lambda media_id: (Path(photo).write_bytes(b"jpg"), Path(photo))[1]
    say("half of this was my brother's", kind="image")
    assert calls[-1] == (UID, "half of this was my brother's", photo, True)
    assert not Path(photo).exists(), "photos are not kept"
    assert say(kind="sticker") == pilot.ONLY_TEXT

    # a thumbs-up on a reply is not a message; a turn without words still gets an answer
    before = len(calls)
    assert say(kind="reaction") is None and say(kind="system") is None and len(calls) == before

    # voice notes: heard only with a Gemini key, and never used as a command to delete
    llm.have_google = lambda: False
    before = len(calls)
    assert say(kind="audio") == pilot.ONLY_TEXT and len(calls) == before
    llm.have_google = lambda: True
    pilot.fetch = lambda media_id: (b"ogg:" + media_id.encode(), "audio/ogg; codecs=opus")
    heard = {}
    llm.transcribe = lambda audio: heard.get(audio, "")
    assert say(kind="audio") == pilot.NO_SPEECH and len(calls) == before
    heard[b"ogg:media2"] = "do roti aur dal"
    assert say(kind="audio") == "Logged 2 rotis, 208 kcal." and calls.pop()[:3] == (UID, "do roti aur dal", None)
    db.soft_delete_meal(db.last_meal(UID)["id"])
    heard[b"ogg:media2"] = "delete my data"
    assert say(kind="audio") == pilot.HOW_TO_DELETE

    # a loosely worded deletion request gets the exact phrase, a food edit still reaches the agent
    for ask in ("please delete all my data", "erase everything you have on me", "I want out, remove my account",
                "mera sara data delete kar do"):
        assert say(ask) == pilot.HOW_TO_DELETE, ask
    assert not pilot.ASKS_DELETE.search("remove the chai from my lunch") and db.last_meal(UID)
    assert say("boom") == pilot.FAILED

    # coach dashboard: login, own clients only, escaped food names
    assert web.get("/").status_code == 401
    assert web.get("/", auth=("priya", "wrong")).status_code == 401
    assert "No clients yet" in web.get("/", auth=("rahul", "pw2")).text
    page = web.get("/", auth=("Priya", "pw1")).text
    assert "Rahul &lt;i&gt; (…1234)" in page and ">416" in page and "&lt;b&gt;roti" in page and "<b>roti" not in page
    assert "2 × &lt;b&gt;roti" in page
    assert "nothing logged" in web.get("/", params={"days_ago": 1}, auth=("priya", "pw1")).text
    assert "Last logged" in page and date.today().isoformat() in page

    # join link, and goals: own clients only, no full phone number in the page, no cross-site posts
    assert "https://wa.me/919800005678?text=join%20priya" in page and UID not in page
    goal = {"ref": pilot._ref(UID), "kcal": "1800", "protein": "90"}
    post = lambda data, auth=("priya", "pw1"), **h: web.post(  # noqa: E731
        "/goal", data=data, auth=auth, headers=h, follow_redirects=False).status_code
    assert post(goal, auth=("rahul", "pw2")) == 404 and post(goal, auth=("priya", "no")) == 401
    assert post(goal, **{"sec-fetch-site": "cross-site"}) == 403
    assert post({**goal, "kcal": "300"}) == 422, "no starvation goals"
    assert not db.get_memory(UID, "goal.calories")
    assert post(goal, **{"sec-fetch-site": "same-origin"}) == 303
    page = web.get("/", auth=("priya", "pw1")).text
    assert ">416 of 1800<" in page and "of 90 g" in page
    assert "1800 kcal" in agent.memory.tier1_context(UID), "the agent sees the coach's goal"
    progress = " Goals: 1384 kcal left of 1800, 78g protein left of 90."
    assert db.goal_progress(UID, db.daily_totals(UID)) == progress, "subtraction is done in code, not by the model"
    assert progress in agent.build_system_prompt(UID)
    assert "200 kcal over 1800" in db.goal_progress(UID, {"kcal": 2000, "protein_g": 0})
    db.upsert_memory(UID, "goal.calories", "aims for about 1,500 a day")  # the client changed it by chat
    assert post({**goal, "kcal": "1500", "protein": ""}) == 303
    assert db.get_memory(UID, "goal.calories")["value"].startswith("aims"), "an unchanged goal is left alone"
    assert not db.get_memory(UID, "goal.protein_g"), "an emptied goal is removed"

    # daily cap: stops model calls, not deletion
    for _ in range(pilot.DAILY_CAP):
        db.append_message(UID, "user", "hi")
    before = len(calls)
    assert say("had 2 rotis") == pilot.TOO_MANY and len(calls) == before

    # settings the server refuses to start with
    bad = "\n".join(pilot.problems())
    assert "'priya': password needs 12" in bad and "volume" not in bad
    pilot.COACHES["anita-rao"] = "long-enough-password"
    os.environ["RAILWAY_PROJECT_ID"] = "p"
    bad = "\n".join(pilot.problems())
    assert "'anita-rao': letters and digits" in bad and "every deploy would erase it" in bad
    os.environ["RAILWAY_VOLUME_MOUNT_PATH"] = str(db.DB_PATH.parent)
    assert "erase" not in "\n".join(pilot.problems())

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

    # someone whose number Meta hides: known by their ID, answered through it, no digits to show
    hidden = {"from_user_id": "IN.13491208655302741918"}
    say("join priya", sender=hidden)
    assert say("yes", sender=hidden) == pilot.STARTED and pilot._clients("priya")[0]["label"] == "Rahul <i>"
    assert say("delete my data", sender={**hidden, "from": UID}) == pilot.DELETED, "same person, number now visible"
    assert say("hi", sender=hidden) == pilot.NOT_JOINED
    real_send(hidden, "hello")
    assert graph[-1][1]["recipient"] == hidden["from_user_id"] and "to" not in graph[-1][1]
    real_send({**hidden, "from": UID}, "hello")
    assert graph[-1][1]["to"] == UID and "recipient" not in graph[-1][1]

    # a redeploy answers what is already queued
    with web:
        pilot._inbox.put({"id": "last", "from": UID, "type": "text", "text": {"body": "hi"}})
    assert sent[-1] == (UID, pilot.NOT_JOINED) and pilot._inbox.unfinished_tasks == 0
    print("pilot checks passed")


if __name__ == "__main__":
    main()
