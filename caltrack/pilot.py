"""WhatsApp pilot: clients log meals over WhatsApp, coaches see a dashboard.

    python -m caltrack.pilot           # serve on $PORT (default 8000)
    python -m caltrack.pilot check     # test the settings against Meta and Anthropic
    python -m caltrack.pilot report    # week-by-week logging per client

Deliberately separate from web.py. That demo UI reads and wipes any user named
in a query parameter, with no login: fine on localhost, unacceptable for real
clients' health data. Nothing from it is served here.

Flow
  1. A coach shares https://wa.me/<number>?text=join%20<code>.
  2. "join <code>" links the client to that coach and sends the consent notice.
     Nothing else is stored and no model is called until they reply YES.
     Numbers that never joined get one fixed reply and cost nothing.
  3. After YES, each text or photo goes through agent.chat with their WhatsApp ID
     as user_id, and the reply goes back over the WhatsApp Cloud API. With a
     Gemini key, voice notes are turned into text first.
  4. The coach sees the client's day at / and can set calorie and protein goals.
  5. "delete my data" erases the client at any time.

Environment
  WHATSAPP_TOKEN         Cloud API access token (a permanent system-user token)
  WHATSAPP_PHONE_ID      phone number ID of the number clients message
  WHATSAPP_VERIFY_TOKEN  any string; paste the same one into Meta's webhook form
  WHATSAPP_APP_SECRET    the app secret; every webhook POST must be signed with it
  CALTRACK_COACHES        "priya:long-password,rahul:another-password"
  TZ                     defaults to Asia/Kolkata, so a day ends at Indian midnight
"""

from __future__ import annotations

import os
import time

os.environ.setdefault("TZ", "Asia/Kolkata")  # before anything computes "today"
time.tzset()

import contextlib  # noqa: E402
import functools  # noqa: E402
import hashlib  # noqa: E402
import hmac  # noqa: E402
import html  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import queue  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
from datetime import date, datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

from fastapi import Depends, FastAPI, Form, HTTPException, Request  # noqa: E402
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse  # noqa: E402
from fastapi.security import HTTPBasic, HTTPBasicCredentials  # noqa: E402

from . import agent, config, db, llm  # noqa: E402  (config loads .env)

log = logging.getLogger("caltrack.pilot")

API = f"https://graph.facebook.com/{os.getenv('WHATSAPP_API_VERSION', 'v23.0')}"
TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_ID = os.getenv("WHATSAPP_PHONE_ID", "")
VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
COACHES = {code.strip().lower(): pw.strip() for code, _, pw in
           (p.partition(":") for p in os.getenv("CALTRACK_COACHES", "").split(",")) if pw.strip()}
DAILY_CAP = 60  # answered messages per client in 24 hours, so one phone can't run up the AI bill

SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot_clients (
    user_id      TEXT PRIMARY KEY,   -- see _uid(); also the agent's user_id
    label        TEXT NOT NULL DEFAULT '',  -- what the coach sees: "Rahul (…1234)"; set at YES
    coach        TEXT NOT NULL,
    joined_at    TEXT NOT NULL,
    consented_at TEXT                -- NULL until they reply YES
);
CREATE TABLE IF NOT EXISTS pilot_seen (id TEXT PRIMARY KEY);  -- Meta retries webhooks
"""
db.connect().executescript(SCHEMA)

NOT_JOINED = ("Hi! This number logs meals for clients of our pilot coaches. Open the WhatsApp "
              "link your coach sent you, or send \"join\" followed by your coach's code.")
BAD_CODE = "I don't know that coach code. Check the link your coach sent you."
CONSENT = ("Welcome to {coach}'s meal-logging pilot.\n\n"
           "You tell me what you eat, in words or photos, and I log the calories and protein. "
           "{coach} can see your WhatsApp name, your meals and daily totals, and set your goals. Your messages, photos and voice notes "
           "are processed by an AI provider (Anthropic or Google) to work out what you ate. Photos and recordings "
           "are not kept.\n\n"
           "Send \"delete my data\" at any time to erase everything.\n\n"
           "Privacy policy: https://github.com/Mohitcr7/caltrack-ai/blob/main/PRIVACY.md\n\n"
           "Reply YES to confirm you are 18 or older and to start.")
NEED_YES = "Reply YES to start, or send \"delete my data\" to leave."
MEDIA = "a photo of your plate" + (" or a voice note" if llm.have_google() else "")  # Claude takes no audio
STARTED = f"You're in! Tell me what you eat, like \"2 rotis and dal\", or send {MEDIA}."
SWITCHED = "Done, {coach} can see your meals now."
DELETED = "Done, everything I had about you is deleted. Send \"join\" and a coach code to start again."
HOW_TO_DELETE = "To erase everything I have about you, send exactly this: delete my data"
ONLY_TEXT = f"I can't read that kind of message. Tell me what you ate, or send {MEDIA}."
NO_SPEECH = "I couldn't hear any words in that voice note. Please send it again, or type what you ate."
TOO_MANY = (f"That's {DAILY_CAP} messages in 24 hours, which is the limit. Everything you logged is saved. "
            "Please carry on later.")
FAILED = "Sorry, something went wrong on my side. Please send that again in a minute."
YES = {"yes", "y", "ok", "okay", "agree", "i agree", "yes please"}
# Anything worded like a deletion request gets the exact phrase. The agent can't erase an account
# and told people to contact support, which the consent notice contradicts.
ASKS_DELETE = re.compile(r"(?=.*\b(delete|erase|remove|wipe|hata\w*|mita\w*)\b)"  # "mera data delete kar do"
                         r".*\b((my|mera|meri|mere) (\w+ )?(data|account|info|information|history)|(about|on) me)\b")


@contextlib.asynccontextmanager
async def _finish_queue(_app: FastAPI):
    """On a redeploy, answer what is queued: Meta already got a 200 and won't resend it."""
    yield
    _inbox.join()
    agent.memory.drain()


app = FastAPI(title="CalTrack AI pilot", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=_finish_queue)


# --------------------------------------------------------------------------
# WhatsApp webhook
# --------------------------------------------------------------------------

@app.get("/whatsapp")
def verify(request: Request) -> PlainTextResponse:
    """Meta's one-time handshake when the webhook URL is saved."""
    q = request.query_params
    if VERIFY_TOKEN and q.get("hub.mode") == "subscribe" and \
            hmac.compare_digest(q.get("hub.verify_token", ""), VERIFY_TOKEN):
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/whatsapp")
async def receive(request: Request) -> dict:
    """Check Meta's signature, queue the messages, answer 200 at once.

    A turn takes seconds and Meta retries webhooks that answer slowly, so the
    work happens on the worker thread, not here.
    """
    body = await request.body()
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not APP_SECRET or not hmac.compare_digest(request.headers.get("x-hub-signature-256", ""), expected):
        raise HTTPException(403)
    for entry in json.loads(body).get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            name = next((c.get("profile", {}).get("name", "") for c in value.get("contacts", [])), "")
            for msg in value.get("messages", []):  # delivery receipts have none
                if msg.get("type") not in ("reaction", "system"):  # a thumbs-up needs no answer
                    _inbox.put({**msg, "name": name})
    return {"ok": True}


# ponytail: one worker runs one agent turn at a time (3-6s each). Fine for a
# pilot of a few dozen clients, and it keeps SQLite writes and each person's
# message order trivially safe. Upgrade path: a worker pool with a lock per user.
_inbox: queue.Queue = queue.Queue()


def _worker() -> None:
    while True:
        msg = _inbox.get()
        try:
            handle(msg)
        except Exception:
            log.exception("message %s failed", msg.get("id"))
        finally:
            _inbox.task_done()


threading.Thread(target=_worker, daemon=True, name="pilot-worker").start()


def _uid(msg: dict) -> str:
    """Meta's ID for this person and our business. It comes with every message, while the phone
    number is left out for someone who has set a WhatsApp username, unless they are a known contact.
    Keyed on the number, a client whose number appears or disappears would become someone else."""
    return msg.get("from_user_id") or msg["from"]


def handle(msg: dict) -> None:
    with db.tx() as c:
        if c.execute("INSERT OR IGNORE INTO pilot_seen VALUES (?)", (msg["id"],)).rowcount == 0:
            return  # Meta re-sent a message we already answered
    try:
        show_typing(msg["id"])
        out = reply(_uid(msg), msg) or FAILED
    except Exception:
        log.exception("turn failed for message %s", msg["id"])
        out = FAILED
    send_text(msg, out)


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", text.lower()).split())


def reply(uid: str, msg: dict) -> str:
    text = ((msg.get("text") or {}).get("body") or (msg.get("image") or {}).get("caption") or "").strip()
    words = _words(text)
    client = db.connect().execute(
        "SELECT coach, consented_at FROM pilot_clients WHERE user_id=?", (uid,)).fetchone()

    if words == "delete my data":
        agent.memory.drain()  # a memory still being written would land after the delete
        db.delete_user(uid)
        with db.tx() as c:
            c.execute("DELETE FROM pilot_clients WHERE user_id=?", (uid,))
        return DELETED

    join = re.fullmatch(r"join (\w+)", words)
    if join:
        coach = join.group(1)
        if coach not in COACHES:
            return BAD_CODE
        with db.tx() as c:
            c.execute("INSERT INTO pilot_clients (user_id, coach, joined_at) VALUES (?,?,?)"
                      " ON CONFLICT(user_id) DO UPDATE SET coach=excluded.coach",
                      (uid, coach, db._now()))
        return SWITCHED.format(coach=coach.title()) if client and client["consented_at"] \
            else CONSENT.format(coach=coach.title())

    if not client:
        return NOT_JOINED
    if not client["consented_at"]:
        if words not in YES:
            return NEED_YES
        with db.tx() as c:
            c.execute("UPDATE pilot_clients SET consented_at=?, label=? WHERE user_id=?",
                      (db._now(), _label(msg), uid))
        return STARTED

    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    if db.connect().execute("SELECT COUNT(*) FROM messages WHERE user_id=? AND role='user' AND created_at>?",
                            (uid, since)).fetchone()[0] >= DAILY_CAP:
        return TOO_MANY

    if (msg.get("audio") or {}).get("voice") and llm.have_google():
        text = llm.transcribe(fetch(msg["audio"]["id"])[0])  # never written to disk
        if not text:
            return NO_SPEECH
        words = _words(text)
    if ASKS_DELETE.search(words):
        return HOW_TO_DELETE
    if msg.get("type") == "image":
        photo = download(msg["image"]["id"])
        try:
            return agent.chat(uid, text, str(photo))
        finally:
            photo.unlink(missing_ok=True)  # the consent notice promises photos are not kept
    return agent.chat(uid, text) if text else ONLY_TEXT


def _graph(url: str, payload: dict | None = None) -> bytes:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def fetch(media_id: str) -> tuple[bytes, str]:
    """A photo or voice note, and its MIME type. The media URL needs the same bearer token."""
    meta = json.loads(_graph(f"{API}/{media_id}"))
    return _graph(meta["url"]), meta.get("mime_type", "")


def download(media_id: str) -> Path:
    data, mime = fetch(media_id)
    suffix = {"image/png": ".png", "image/webp": ".webp"}.get(mime, ".jpg")
    fd, path = tempfile.mkstemp(prefix="wa-", suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return Path(path)


def send_text(msg: dict, body: str) -> None:
    """Answer the person who sent `msg`: by phone number, or by Meta's ID if the number is hidden."""
    to = {"to": msg["from"]} if msg.get("from") else {"recipient": _uid(msg)}
    _graph(f"{API}/{PHONE_ID}/messages", {"messaging_product": "whatsapp", "recipient_type": "individual", **to,
                                          "type": "text", "text": {"body": body[:4096]}})


def show_typing(message_id: str) -> None:
    """Blue ticks and "typing..." while the agent works. Cosmetic, so a failure is only logged."""
    try:
        _graph(f"{API}/{PHONE_ID}/messages", {"messaging_product": "whatsapp", "status": "read",
                                              "message_id": message_id, "typing_indicator": {"type": "text"}})
    except OSError as err:
        log.warning("typing indicator failed: %s", err)


@functools.lru_cache
def _number() -> dict:
    """The WhatsApp number behind PHONE_ID. The proof makes Meta reject a wrong app secret here."""
    proof = hmac.new(APP_SECRET.encode(), TOKEN.encode(), hashlib.sha256).hexdigest()
    return json.loads(_graph(f"{API}/{PHONE_ID}?fields=display_phone_number,verified_name,"
                             f"webhook_configuration&appsecret_proof={proof}"))


def join_link(coach: str) -> str:
    return f"https://wa.me/{re.sub(r'[^0-9]', '', _number()['display_phone_number'])}?text=join%20{coach}"


# --------------------------------------------------------------------------
# coach dashboard
# --------------------------------------------------------------------------

_basic = HTTPBasic()


def _coach(creds: HTTPBasicCredentials = Depends(_basic)) -> str:
    code = creds.username.strip().lower()
    pw = COACHES.get(code)
    if pw is None or not hmac.compare_digest(creds.password.encode(), pw.encode()):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})
    return code


def _clients(coach: str | None = None) -> list:
    q = "SELECT * FROM pilot_clients WHERE consented_at IS NOT NULL"
    args = ()
    if coach:
        q, args = q + " AND coach=?", (coach,)
    return db.connect().execute(q + " ORDER BY joined_at", args).fetchall()


def _label(msg: dict) -> str:
    """"Rahul (…1234)": their WhatsApp name, and the last digits of the number if Meta gives it."""
    number = f"(…{msg['from'][-4:]})" if msg.get("from") else ""
    return f"{msg.get('name', '').strip()[:40]} {number}".strip() or f"client {_uid(msg)[-4:]}"


def _ref(uid: str) -> str:
    """Names a client in the goal form. Coaches are promised only the number's last 4 digits."""
    return hmac.new(APP_SECRET.encode(), uid.encode(), hashlib.sha256).hexdigest()[:16]


GOALS = {"goal.calories": "Daily calorie goal: {} kcal, set by their coach",
         "goal.protein_g": "Daily protein goal: {} g, set by their coach"}


@app.post("/goal")
def set_goal(request: Request, coach: str = Depends(_coach), ref: str = Form(),
             kcal: int | None = Form(None, ge=800, le=6000),
             protein: int | None = Form(None, ge=20, le=400)) -> RedirectResponse:
    # browsers attach the saved login to forms on other sites too; refuse those
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403)
    uid = next((c["user_id"] for c in _clients(coach) if _ref(c["user_id"]) == ref), None)
    if uid is None:
        raise HTTPException(404)
    for (key, sentence), value in zip(GOALS.items(), (kcal, protein)):
        if value == db.goal_number(uid, key):
            continue
        if value:
            db.upsert_memory(uid, key, sentence.format(value), confidence=1.0)
        else:
            db.delete_memory(uid, key)
    return RedirectResponse("/", status_code=303)


def _amount(item: dict) -> str:
    """"2 × roti", but "150 g paneer" and "1 plate biryani": what they said, so a coach can check it."""
    unit = "×" if item["unit"] in ("piece", "serving") else item["unit"]
    return f"{item['quantity']:g} {unit} {item['name']}"


@app.get("/", response_class=HTMLResponse)
def dashboard(coach: str = Depends(_coach), days_ago: int = 0) -> str:
    days_ago = min(max(days_ago, 0), 6)
    day = db.today_str(-days_ago)
    e = html.escape
    rows = []
    for cl in _clients(coach):
        uid = cl["user_id"]
        logged = db.logged_days(uid, db.today_str(-6))
        t = db.daily_totals(uid, day)
        kcal_goal, protein_goal = (db.goal_number(uid, key) for key in GOALS)
        avg = f"{sum(d['kcal'] for d in logged.values()) / len(logged):.0f}" if logged else "–"
        meals = "<br>".join(
            e(f"{m['meal_type'].replace('unknown', 'meal')}: " + ", ".join(_amount(i) for i in m["items"])
              + f" ({sum(i['kcal'] for i in m['items']):.0f} kcal)")
            for m in db.get_meals(uid, day)) or "<span class=muted>nothing logged</span>"
        rows.append(f"<tr><td>{e(cl['label'])}</td>"
                    f"<td>{t['kcal']:.0f}{f' of {kcal_goal}' if kcal_goal else ''}</td>"
                    f"<td>{t['protein_g']:.0f}{f' of {protein_goal}' if protein_goal else ''} g</td>"
                    f"<td>{len(logged)} of 7</td><td>{avg}</td>"
                    f"<td>{e(max(logged, default='not in 7 days'))}</td><td>{meals}</td>"
                    f"<td><form method=post action=/goal><input type=hidden name=ref value={_ref(uid)}>"
                    f"<label>kcal <input type=number name=kcal min=800 max=6000 value='{kcal_goal or ''}'></label> "
                    f"<label>protein g <input type=number name=protein min=20 max=400 value='{protein_goal or ''}'>"
                    f"</label> <button>Save</button></form></td></tr>")
    try:
        link = join_link(coach)
        invite = f"<p>Invite a client: <a href='{e(link)}'>{e(link)}</a></p>"
    except (OSError, KeyError):
        invite = ""  # Meta unreachable; the page still works
    tabs = " · ".join(f"<a href='?days_ago={d}'{' class=on' if d == days_ago else ''}>"
                      f"{['Today', 'Yesterday'][d] if d < 2 else db.today_str(-d)}</a>" for d in range(7))
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>{e(coach.title())}'s clients</title>
<style>body{{font:15px system-ui;margin:24px}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
.muted{{color:#888}}input{{width:5em;font:inherit}}label{{white-space:nowrap}}a{{margin-right:4px}}a.on{{font-weight:700;color:inherit;text-decoration:none}}
@media(max-width:700px){{tr{{display:block;border-bottom:1px solid #ddd;padding:12px 0}}tr:has(th){{display:none}}
td{{display:block;border:0;padding:2px 0}}td:first-child{{font-weight:700}}td:nth-child(2)::before{{content:"kcal: "}}
td:nth-child(3)::before{{content:"Protein: "}}td:nth-child(4)::before{{content:"Days logged: "}}
td:nth-child(5)::before{{content:"Avg kcal on logged days: "}}td:nth-child(6)::before{{content:"Last logged: "}}td:nth-child(8)::before{{content:"Goals: "}}}}</style>
<h1>{e(coach.title())}'s clients</h1>{invite}<p>{tabs}</p>
<table><tr><th>Client</th><th>kcal {e(day)}</th><th>Protein</th><th>Days logged, last 7</th>
<th>Avg kcal on logged days</th><th>Last logged</th><th>Meals {e(day)}</th><th>Daily goals</th></tr>
{''.join(rows) or '<tr><td colspan=8 class=muted>No clients yet. Share your join link.</td></tr>'}
</table>"""


# --------------------------------------------------------------------------
# pilot report
# --------------------------------------------------------------------------

def report(today: date | None = None) -> str:
    """Days logged in each pilot week, counted from the day each client said YES.

    Week 4 is the number that decides the pilot. "Active" = logged on 3 or more
    days that week; a judgement call, printed so it can be argued with.
    """
    today = today or date.today()
    lines = [f"{'coach':10} {'client':22} w1 w2 w3 w4"]
    reached = active = 0
    for cl in _clients():
        start = datetime.fromisoformat(cl["consented_at"]).astimezone().date()
        logged = db.logged_days(cl["user_id"], start.isoformat())
        weeks = [sum((start + timedelta(7 * w + k)).isoformat() in logged for k in range(7)) for w in range(4)]
        lines.append(f"{cl['coach']:10} {cl['label'][:22]:22} " + " ".join(f"{n:2}" for n in weeks))
        if today >= start + timedelta(28):
            reached += 1
            active += weeks[3] >= 3
    lines.append(f"\nWeek-4 active (3+ days logged): {active} of {reached} clients who have reached week 4")
    return "\n".join(lines)


def problems() -> list[str]:
    """Settings that would break the pilot or lose its data. The server won't start with any."""
    out = [f"{k} is not set" for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "WHATSAPP_VERIFY_TOKEN",
                                       "WHATSAPP_APP_SECRET") if not os.getenv(k)]
    if not config.ANTHROPIC_API_KEY:
        out.append("ANTHROPIC_API_KEY is not set")
    if not COACHES:
        out.append("CALTRACK_COACHES is not set, or has no code:password pair")
    for code, pw in COACHES.items():
        if not re.fullmatch("[a-z0-9]+", code):
            out.append(f"coach code {code!r}: letters and digits only, or \"join {code}\" won't match")
        if len(pw) < 12:
            out.append(f"coach {code!r}: password needs 12 or more characters")
    volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if os.getenv("RAILWAY_PROJECT_ID") and not (volume and db.DB_PATH.is_relative_to(volume)):
        out.append(f"{db.DB_PATH} is not on a Railway volume, so every deploy would erase it")
    return out


def check() -> int:
    """Print what is wrong with the setup, or the join links if nothing is. Returns the exit code."""
    bad = problems()
    if config.ANTHROPIC_API_KEY:
        import anthropic
        try:
            anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY).models.list(limit=1)  # free; proves the key works
        except anthropic.AnthropicError as err:
            bad.append(f"Anthropic rejected ANTHROPIC_API_KEY: {err}")
    if TOKEN and PHONE_ID and APP_SECRET:
        try:
            n = _number()
            hook = n.get("webhook_configuration", {}).get("application")
            print(f"WhatsApp number: {n['display_phone_number']} ({n.get('verified_name')})")
            print(f"Webhook: {hook or 'not set yet, see PILOT.md section 1, step 4'}")
            for coach in COACHES:
                print(f"Join link for {coach}: {join_link(coach)}")
        except urllib.error.HTTPError as err:
            bad.append("Meta rejected WHATSAPP_TOKEN, WHATSAPP_PHONE_ID or WHATSAPP_APP_SECRET: "
                       + json.loads(err.read()).get("error", {}).get("message", str(err)))
        except OSError as err:
            bad.append(f"could not reach Meta: {err}")
    if config.GEMINI_API_KEY:
        print("Gemini is on: voice notes and failover. Use a paid key, because Google may train on what "
              "free keys send and PRIVACY.md says it does not.")
    else:
        print("No GEMINI_API_KEY: voice notes get a \"please type it\" reply, and there is no failover.")
    print("\n".join(f"PROBLEM  {b}" for b in bad) or "Settings OK")
    return bool(bad)


def main() -> None:
    if sys.argv[1:] == ["report"]:
        print(report())
        return
    if sys.argv[1:] == ["check"]:
        sys.exit(check())
    if bad := problems():
        sys.exit("Not starting:\n" + "\n".join(bad))
    import uvicorn
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))


if __name__ == "__main__":
    main()
