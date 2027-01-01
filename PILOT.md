# WhatsApp pilot

Clients log meals by messaging a WhatsApp number. Their coach sees each client's
day on a password-protected page. The server is `caltrack/pilot.py`; the agent is
the same one the rest of this repo tests.

    python -m caltrack.pilot           # run the server
    python -m caltrack.pilot check     # test your settings, print the join links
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

   Put the values in your local `.env` and run `python -m caltrack.pilot check`.
   It asks Meta and Anthropic whether they are right and says which one is not.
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

These steps are for Railway, around $5 a month. Any other host works if it runs
the `Dockerfile`, gives it HTTPS, mounts a persistent disk at `/data` and does
not sleep: a sleeping host answers webhooks late and Meta retries or drops them.

1. New project, deploy from the GitHub repo. Railway finds the `Dockerfile`.
2. Add a **volume** to the service with mount path `/data`. The database lives
   there. The server refuses to start on Railway without it.
3. Add the variables:
   - `ANTHROPIC_API_KEY`. Set a monthly spend limit in the Anthropic console too.
   - `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`
   - `CALTRACK_COACHES=priya:<password>,rahul:<password>`. Codes are letters and
     digits only, passwords 12 characters or more with no comma.
   - `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30`, so a deploy finishes answering
     messages it already accepted.
   - `GEMINI_API_KEY` turns on voice notes, and a backup for when Anthropic is
     down. Use a key with billing on: Google may train on what free keys send,
     and PRIVACY.md says it does not. Without the key everything else works.
4. Settings, Networking: generate a domain. That is `<your-host>`.
5. Backups tab: turn on **Daily** (kept 6 days) and **Weekly** (kept 27 days).
   Leave Monthly off: it keeps copies 89 days and PRIVACY.md promises 30 at most.

Leave `CALTRACK_VISION_MODEL` unset so photos go to Sonnet. The Haiku override
in the local `.env` misread the sample plate (idli instead of roti and dal).
`TZ` defaults to `Asia/Kolkata`, so a day ends at Indian midnight.

To run a command on the server: `railway ssh -- python -m caltrack.pilot check`.

## 3. Test before inviting clients

From one of the 5 registered phones, message the test number:

1. `join priya`: the consent notice arrives.
2. `yes`, then `had 2 rotis and dal`, then a plate photo with a caption, then
   a voice note, then `had 2 dosas for dinner last night`, then
   `had 150 g paneer`, then `the paneer was only 100 g`.
3. Open `https://<your-host>/` and log in as `priya` with her password. The
   meals should be there, the dosas under Yesterday. Set a calorie goal, then ask the bot `how much do I
   have left?`.
4. `delete my data`: the client disappears from the page.

## 4. Running the pilot

- Coaches open `https://<your-host>/`: username is their code. Today, yesterday
  and the last 7 days are one click away.
- Their join link is at the top of that page. Tapping it opens WhatsApp with
  the join message typed.
- Clients can log late: "had 2 dosas last night" or "that was yesterday" goes on
  the right day, up to 7 days back.
- Coaches see each client as their WhatsApp name and the last 4 digits of their
  number. Someone who hides their number behind a WhatsApp username shows by name.
- Meals show in the client's own units ("150 g paneer"), so a wrong amount is easy
  to spot. The client fixes it by telling the bot: "the paneer was 100 g", "I didn't
  have the curd", "only half of my lunch", "the label says 187 kcal".
- Coaches set each client's calorie and protein goals there. The bot counts
  down to them. Clients can change a goal by telling the bot.
- Numbers that never joined get one fixed reply and cost nothing. Only their
  message IDs are stored, and no model runs until a client replies YES.
- When the pilot ends, delete the Railway volume and its backups within 30 days,
  as [PRIVACY.md](PRIVACY.md) promises.
- Once a week, run `railway ssh -- python -m caltrack.pilot report`. It shows days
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
- Each client gets 60 answered messages in 24 hours (`DAILY_CAP`).
- Calories for grams, plates and foods outside the 193-food table are AI estimates.
- A client who changes their phone number becomes a new client to WhatsApp and has
  to join again.
- Replies to clients who hide their number follow Meta's documentation but have not
  been tried with a real one.
- Voice notes need `GEMINI_API_KEY`. They were tested only with computer-made
  voices in English and Hindi, not with real recordings in a noisy kitchen.
- If the server crashes while answering, that message is lost and the client has
  to send it again. A normal deploy finishes its queue first.
