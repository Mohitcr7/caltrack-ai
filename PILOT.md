# WhatsApp pilot

Clients log meals by messaging a WhatsApp number. Their coach sees each client's
day on a password-protected page. The server is `caltrack/pilot.py`; the agent is
the same one the rest of this repo tests.

    python -m caltrack.pilot           # run the server
    python -m caltrack.pilot report    # days logged per client, week by week
    .venv/bin/python -m tests.test_pilot

## 1. Meta setup (you)

Menu names on Meta's side move around; the values you need do not.

1. At developers.facebook.com, create an app with the use case **Connect with
   customers through WhatsApp** and attach a business portfolio (create one if
   asked). You get a test number that can message up to 5 phone numbers you
   add under API setup. That is enough for section 3.
2. Note the **Phone number ID** (WhatsApp, API setup) and the **App secret**
   (App settings, Basic).
3. The token on the API setup page expires within a day. For the pilot, create
   a **system user** in Business settings, assign it both the app and the
   WhatsApp account with full control, and generate a token with
   `business_management`, `whatsapp_business_messaging` and
   `whatsapp_business_management`.
4. Once the server is up (section 2), set the webhook under WhatsApp,
   Configuration: callback URL `https://<your-host>/whatsapp`, verify token
   = your `WHATSAPP_VERIFY_TOKEN`. Subscribe to the **messages** field.
5. Add the privacy policy URL
   `https://github.com/Mohitcr7/caltrack-ai/blob/main/PRIVACY.md`
   (App settings, Basic) and switch the app to
   **Live**. In development mode the dashboard's test payloads arrive, but
   Meta can hold back webhooks for real messages.
6. Before real clients: add a real number that is not already on WhatsApp
   (a new SIM works), verify it by SMS, and set a display name. Meta reviews
   the name. Swap `WHATSAPP_PHONE_ID` to the new number's ID.

## 2. Server

Any host that keeps one Python process running, gives it HTTPS, and has a
persistent disk. Around $5 a month, for example Railway with a volume. Avoid
free tiers that sleep: they answer webhooks late and Meta retries or drops them.

- Start command: `python -m caltrack.pilot` (it reads `PORT` if the host sets one).
- Settings, all listed in `.env.example`:
  - `ANTHROPIC_API_KEY`, and `GEMINI_API_KEY` if you want failover
  - `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`
  - `CALTRACK_COACHES=priya:<long password>,rahul:<long password>`
  - `CALTRACK_DB=/data/caltrack.db`, on the persistent disk
- Leave `CALTRACK_VISION_MODEL` unset so photos go to Sonnet. The Haiku
  override in the local `.env` misread the sample plate (idli instead of roti
  and dal).
- The server refuses to start with a setting missing, and rejects any webhook
  call not signed with the app secret.
- `TZ` defaults to `Asia/Kolkata`, so a day ends at Indian midnight.
- Back up the database weekly: `sqlite3 /data/caltrack.db ".backup /data/backup.db"`,
  then download the copy.

## 3. Test before inviting clients

From one of the 5 registered phones, message the test number:

1. `join priya`: the consent notice arrives.
2. `yes`, then `had 2 rotis and dal`, then a plate photo with a caption.
3. Open `https://<your-host>/` and log in as `priya` with her password. Both
   meals should be there.
4. `delete my data`: the client disappears from the page.

## 4. Running the pilot

- Each coach shares `https://wa.me/<number, digits only>?text=join%20<code>`.
  Tapping it opens WhatsApp with the join message typed.
- Coaches open `https://<your-host>/`: username is their code. Today, yesterday
  and the last 7 days are one click away.
- Numbers that never joined get one fixed reply and cost nothing. Only their
  message IDs are stored, and no model runs until a client replies YES.
- Keep the promises in [PRIVACY.md](PRIVACY.md): delete all pilot data within
  30 days of the pilot ending, keep backups at most 30 days, and use a paid
  Gemini key (or none) so Google does not train on clients' messages.
- Once a week, run `python -m caltrack.pilot report` on the server. It shows days
  logged in each client's weeks 1 to 4. The line that decides the pilot is
  "Week-4 active (3+ days logged)".

## What it costs

- Server: about $5 a month.
- WhatsApp: replies sent within 24 hours of a client's message are free on
  Meta's side. The pilot never messages anyone first.
- AI: a rough guess, not measured. 20 clients at 5 messages a day for 4 weeks is
  about 2,800 turns, likely tens of dollars, with photos the most expensive.

## Known limits

- One message is processed at a time, 3 to 8 seconds each. Fine for a few
  dozen clients; see the `ponytail:` note in `pilot.py` for the upgrade.
- Coaches see totals and meals only. Clients' goals show if the client told the
  bot; coaches cannot set them yet.
