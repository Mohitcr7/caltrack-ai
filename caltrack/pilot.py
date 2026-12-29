"""WhatsApp pilot: clients log meals over WhatsApp, coaches see a dashboard.

    python -m caltrack.pilot           # serve on $PORT (default 8000)
    python -m caltrack.pilot report    # week-by-week logging per client

Deliberately separate from web.py. That demo UI reads and wipes any user named
in a query parameter, with no login: fine on localhost, unacceptable for real
clients' health data. Nothing from it is served here.

Flow
  1. A coach shares https://wa.me/<number>?text=join%20<code>.
  2. "join <code>" links the client to that coach and sends the consent notice.
     Nothing else is stored and no model is called until they reply YES.
     Numbers that never joined get one fixed reply and cost nothing.
  3. After YES, each text or photo goes through agent.chat with the phone number
     as user_id, and the reply goes back over the WhatsApp Cloud API.
  4. "delete my data" erases the client at any time.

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
import urllib.request  # noqa: E402
from datetime import date, datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402

from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import HTMLResponse, PlainTextResponse  # noqa: E402
from fastapi.security import HTTPBasic, HTTPBasicCredentials  # noqa: E402

from . import agent, db  # noqa: E402  (db import loads .env via config)

log = logging.getLogger("caltrack.pilot")

API = f"https://graph.facebook.com/{os.getenv('WHATSAPP_API_VERSION', 'v23.0')}"
TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_ID = os.getenv("WHATSAPP_PHONE_ID", "")
VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
COACHES = {code.strip().lower(): pw.strip() for code, _, pw in
           (p.partition(":") for p in os.getenv("CALTRACK_COACHES", "").split(",")) if pw.strip()}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot_clients (
    user_id      TEXT PRIMARY KEY,   -- WhatsApp number; also the agent's user_id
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
           "{coach} can see your meals and daily totals. Your messages and photos are processed "
           "by an AI provider (Anthropic or Google) to work out what you ate. Photos are not kept.\n\n"
           "Send \"delete my data\" at any time to erase everything.\n\n"
           "Privacy policy: https://github.com/Mohitcr7/caltrack-ai/blob/main/PRIVACY.md\n\n"
           "Reply YES to confirm you are 18 or older and to start.")
NEED_YES = "Reply YES to start, or send \"delete my data\" to leave."
STARTED = "You're in! Tell me what you eat, like \"2 rotis and dal\", or send a photo of your plate."
SWITCHED = "Done, {coach} can see your meals now."
DELETED = "Done, everything I had about you is deleted. Send \"join\" and a coach code to start again."
ONLY_TEXT = "I can read text and photos. Tell me what you ate, or send a photo of your plate."
FAILED = "Sorry, something went wrong on my side. Please send that again in a minute."
YES = {"yes", "y", "ok", "okay", "agree", "i agree", "yes please"}

app = FastAPI(title="CalTrack AI pilot", docs_url=None, redoc_url=None, openapi_url=None)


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
            for msg in change.get("value", {}).get("messages", []):  # delivery receipts have none
                _inbox.put(msg)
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


def handle(msg: dict) -> None:
    with db.tx() as c:
        if c.execute("INSERT OR IGNORE INTO pilot_seen VALUES (?)", (msg["id"],)).rowcount == 0:
            return  # Meta re-sent a message we already answered
    uid = msg["from"]
    try:
        out = reply(uid, msg)
    except Exception:
        log.exception("turn failed for message %s", msg["id"])
        out = FAILED
    send_text(uid, out)


def reply(uid: str, msg: dict) -> str:
    text = ((msg.get("text") or {}).get("body") or (msg.get("image") or {}).get("caption") or "").strip()
    words = " ".join(re.sub(r"[^a-z0-9 ]", " ", text.lower()).split())
    client = db.connect().execute(
        "SELECT coach, consented_at FROM pilot_clients WHERE user_id=?", (uid,)).fetchone()

    if words == "delete my data":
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
            c.execute("UPDATE pilot_clients SET consented_at=? WHERE user_id=?", (db._now(), uid))
        return STARTED

    if msg.get("type") == "text":
        return agent.chat(uid, text)
    if msg.get("type") == "image":
        photo = download(msg["image"]["id"])
        try:
            return agent.chat(uid, text, str(photo))
        finally:
            photo.unlink(missing_ok=True)  # the consent notice promises photos are not kept
    return ONLY_TEXT


def _graph(url: str, payload: dict | None = None) -> bytes:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def download(media_id: str) -> Path:
    meta = json.loads(_graph(f"{API}/{media_id}"))
    suffix = {"image/png": ".png", "image/webp": ".webp"}.get(meta.get("mime_type"), ".jpg")
    fd, path = tempfile.mkstemp(prefix="wa-", suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(_graph(meta["url"]))  # the media URL needs the same bearer token
    return Path(path)


def send_text(to: str, body: str) -> None:
    _graph(f"{API}/{PHONE_ID}/messages", {"messaging_product": "whatsapp", "to": to,
                                          "type": "text", "text": {"body": body[:4096]}})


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


def _logged_days(uid: str, since: str) -> dict[str, float]:
    """kcal per day with at least one meal, from `since` to today."""
    rows = db.connect().execute(
        "SELECT m.meal_date d, SUM(i.quantity * i.kcal_per_unit) kcal FROM meals m"
        " JOIN meal_items i ON i.meal_id = m.id WHERE m.user_id=? AND m.deleted=0"
        " AND m.meal_date >= ? GROUP BY m.meal_date", (uid, since)).fetchall()
    return {r["d"]: r["kcal"] for r in rows}


def _label(uid: str) -> str:
    name = db.get_memory(uid, "profile.name")
    return f"{name['value']} (…{uid[-4:]})" if name else f"…{uid[-4:]}"


@app.get("/", response_class=HTMLResponse)
def dashboard(coach: str = Depends(_coach), days_ago: int = 0) -> str:
    days_ago = min(max(days_ago, 0), 6)
    day = db.today_str(-days_ago)
    e = html.escape
    rows = []
    for cl in _clients(coach):
        uid = cl["user_id"]
        logged = _logged_days(uid, db.today_str(-6))
        t = db.daily_totals(uid, day)
        goal = db.get_memory(uid, "goal.calories")
        target = e(" of " + goal["value"]) if goal else ""
        avg = f"{sum(logged.values()) / len(logged):.0f}" if logged else "–"
        meals = "<br>".join(
            e(f"{m['meal_type'].replace('unknown', 'meal')}: " + ", ".join(f"{i['quantity']:g} × {i['name']}" for i in m["items"])
              + f" ({sum(i['kcal'] for i in m['items']):.0f} kcal)")
            for m in db.get_meals(uid, day)) or "<span class=muted>nothing logged</span>"
        rows.append(f"<tr><td>{e(_label(uid))}</td><td>{t['kcal']:.0f}{target}</td>"
                    f"<td>{t['protein_g']:.0f} g</td><td>{len(logged)} of 7</td><td>{avg}</td>"
                    f"<td>{e(max(logged, default='not in 7 days'))}</td><td>{meals}</td></tr>")
    tabs = " · ".join(f"<a href='?days_ago={d}'{' class=on' if d == days_ago else ''}>"
                      f"{['Today', 'Yesterday'][d] if d < 2 else db.today_str(-d)}</a>" for d in range(7))
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>{e(coach.title())}'s clients</title>
<style>body{{font:15px system-ui;margin:24px}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
.muted{{color:#888}}a{{margin-right:4px}}a.on{{font-weight:700;color:inherit;text-decoration:none}}</style>
<h1>{e(coach.title())}'s clients</h1><p>{tabs}</p>
<table><tr><th>Client</th><th>kcal {e(day)}</th><th>Protein</th><th>Days logged, last 7</th>
<th>Avg kcal on logged days</th><th>Last logged</th><th>Meals {e(day)}</th></tr>
{''.join(rows) or '<tr><td colspan=7 class=muted>No clients yet. Share your join link.</td></tr>'}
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
        logged = _logged_days(cl["user_id"], start.isoformat())
        weeks = [sum((start + timedelta(7 * w + k)).isoformat() in logged for k in range(7)) for w in range(4)]
        lines.append(f"{cl['coach']:10} {_label(cl['user_id'])[:22]:22} " + " ".join(f"{n:2}" for n in weeks))
        if today >= start + timedelta(28):
            reached += 1
            active += weeks[3] >= 3
    lines.append(f"\nWeek-4 active (3+ days logged): {active} of {reached} clients who have reached week 4")
    return "\n".join(lines)


def main() -> None:
    if sys.argv[1:] == ["report"]:
        print(report())
        return
    missing = [k for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "WHATSAPP_VERIFY_TOKEN",
                           "WHATSAPP_APP_SECRET", "CALTRACK_COACHES") if not os.getenv(k)]
    if missing:
        sys.exit("Missing settings: " + ", ".join(missing))
    import uvicorn
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))


if __name__ == "__main__":
    main()
