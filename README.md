# FuelScribe

FuelScribe is a planned Telegram-to-LubeLogger bridge for logging family vehicle fuel-ups from receipt photos. The project is intended to run at home alongside LubeLogger on a Raspberry Pi 4B+ using Docker.

## Goals

- Let an authorized family member send a gas receipt photo in the family Telegram group.
- Include the vehicle's odometer in the receipt caption/reply or send a separate dashboard photo.
- Extract the useful fuel-up fields and show them for review before writing anything.
- On explicit confirmation, create the fuel record in the household's LubeLogger instance.
- Report success or a clear error back to Telegram and avoid creating duplicate records when Telegram retries an update.
- Keep the integration small, understandable, and maintainable on a Raspberry Pi.

## Proposed architecture

```text
Family Telegram group
        |
        | receipt photo and typed or photographed odometer
        v
Telegram bot container on Raspberry Pi (long polling)
        |
        +--> receipt image extraction
        +--> editable preview with full / partial confirmation
        |
        | confirmed structured record
        v
LubeLogger API via the Docker host gateway
        |
        v
Confirmation or error reply in Telegram
```

The bot uses Telegram long polling, so the Pi initiates the connection and does not need an inbound public webhook port. Given the supplied LubeLogger Compose file publishes `8080:8080`, the bot reaches it at `http://host.docker.internal:8080` using Docker's host-gateway mapping. The bot publishes no ports. Do not expose the LubeLogger port to the public internet.

### Receipt fields

The first version should extract and preview, when present:

- Transaction date
- Fuel station / merchant
- Fuel volume (gallons)
- Price per gallon
- Total amount
- Odometer reading, if supplied in the caption or readable on the receipt
- Vehicle, if multiple vehicles are configured (otherwise use the configured default)

If a required value is missing or ambiguous, ask the sender to supply or correct it. Never silently guess a critical number. Keep confirmation as a required step before any write to LubeLogger.

### Processing choice

The starter uses local Tesseract OCR in the bot container, so it has no per-image API fee and receipt photos are not sent to a vision provider. The OCR path corrects image orientation, enlarges small images, creates grayscale/high-contrast copies, and tries multiple Tesseract page layouts. The review draft shows the OCR text line used for each extracted field; ambiguous amounts or dates are left for the sender to correct, and an unreadable date is never silently replaced with today's date. OCR quality still varies by receipt, lighting, focus, and layout, so check every extracted value in the draft. Hosted vision APIs can be considered later only if a genuinely free option is available and its privacy and usage limits are acceptable; otherwise keep processing local.

See [`docs/ocr-workflow.md`](docs/ocr-workflow.md) for the full OCR, evidence, correction, and receipt-attachment workflow.

### Code map: where to read and edit the OCR

The Python code is split by responsibility so the receipt-reading path is easy to follow:

- [`app.py`](app.py) loads settings and runs the Telegram polling loop.
- [`ocr.py`](ocr.py) prepares receipt images and runs Tesseract. Tune image resizing, contrast, thresholding, page modes, and OCR candidate ranking here.
- [`records.py`](records.py) turns OCR text into fields such as date, gallons, total, and odometer. Edit its receipt parsing rules when OCR reads text correctly but assigns the wrong value to a field.
- [`drafts.py`](drafts.py) shows the extracted value with its receipt evidence and applies your manual corrections before saving.
- [`telegram_api.py`](telegram_api.py) handles Telegram requests, access checks, and the local receipt image lifecycle.
- [`handlers.py`](handlers.py) routes messages, photos, and confirmation buttons; [`history.py`](history.py) formats fuel history.
- [`config.py`](config.py) contains process-wide settings shared by these modules.

For an OCR change, start in `ocr.py` if the text itself is misread, or in `records.py` if the text is right but the extracted field is wrong. The review flow in `drafts.py` is where evidence is displayed and a person can correct the result. Comments in these modules mark the image-processing choices, OCR ranking signals, and the boundary between recognition and saving.

## Security and reliability

- Restrict incoming actions to the configured family group chat ID and an explicit allowlist of Telegram sender IDs.
- Restrict the bot to one configured Telegram forum topic; replies and confirmation messages stay in that topic.
- Keep the Telegram bot token and LubeLogger API key out of source control. Store secrets in a local environment file with restrictive permissions or Docker secrets.
- Use a scoped LubeLogger Editor API key if the installed version supports it; the bot should not have delete/manager access.
- The bot publishes no ports. It uses the host gateway to reach the already-published LubeLogger port; do not expose that LubeLogger port to the public internet.
- Receipt images are stored in the bot's persistent `/data` volume while a fuel draft is pending or its submission result is uncertain. They are removed after cancellation or a verified save; include this volume in backups and protect it like the SQLite draft database.
- Bind confirmation buttons to the originating draft, group, and authorized user; expire pending drafts after a short configurable period.
- Persist Telegram update IDs and claim each confirmation once, so replayed Telegram updates and repeated button taps do not create a second write.
- Provide clear responses for invalid images, low-confidence extraction, expired confirmations, API errors, and successful writes.
- Minimize image retention. If images are stored temporarily, define a short cleanup period and ensure they are not committed to the repository.
- Back up LubeLogger data using its supported backup process; the integration should not edit LubeLogger's database files directly.

Telegram bots have group privacy settings. The intended interaction is to tag the bot or reply to it with the receipt so it need not read ordinary family conversation. Verify the bot's group behavior during setup. Telegram Bot API supports both long polling and webhooks; this project prefers polling to avoid hosting a public webhook endpoint.

## Setup

For a local Docker Compose deployment, copy `.env.example` to `.env` and fill in the values there. Do not add the populated `.env` to Git.

For Portainer, deploy `compose.yaml` as a stack and add the variables from `.env.example` under the stack's **Environment variables**. The Compose file passes these values into the container and does not require an `.env` file. `TELEGRAM_BOT_TOKEN` is required to start; you can initially leave the chat/user allowlists and LubeLogger settings blank to retrieve IDs with `/id`.

1. Set `TELEGRAM_BOT_TOKEN` and start the bot.
2. In the dedicated Telegram forum topic, send `/id` (or `/id@YourBotName`) to get the chat, sender, and topic IDs. Set `TELEGRAM_ALLOWED_CHAT_ID`, `TELEGRAM_ALLOWED_USER_IDS`, and `TELEGRAM_ALLOWED_THREAD_ID` in the local `.env` or Portainer stack, then redeploy. Until the topic ID is configured, only `/id` is answered; afterward the bot ignores messages outside that topic.
3. In LubeLogger, create an API key with Editor permission scoped to the 2021 Honda Passport if available. Set `LUBELOGGER_API_KEY` in the local `.env` or Portainer stack.
4. Send `/status` to check whether the LubeLogger settings are present, then `/vehicles` to check the vehicle list. Fuel and odometer drafts automatically use the only vehicle or show a vehicle picker when there are multiple; `LUBELOGGER_VEHICLE_ID` is only an optional fallback.
5. Send a receipt photo. If mileage is not legible on it, reply with `Odometer: 82,155` or send a dashboard photo captioned `odo`. Correct other values using readable labels, such as `Fuel: 12.4 gallons` and `Total: $43.20`. Choose full or partial tank to confirm.

## Telegram command and message guide

Slash commands may be sent as `/command` or, in a group, `/command@YourBotName`.

| Command / action | What it does |
| --- | --- |
| `/start` or `/help` | Shows how to submit receipt and odometer photos, correct values, and confirm a draft. |
| `/id` | Shows the current chat ID, your Telegram user ID, and the current forum topic ID. Run it inside the one topic the bot should use. |
| `/status` | Reports whether the LubeLogger URL, API key, and optional fallback vehicle ID are configured. It checks that values are present; it does not test that the API connection succeeds. |
| `/vehicles` | Lists LubeLogger vehicles as `ID: year make model`. Requires LubeLogger URL and API key. The bot chooses the only car automatically or presents a picker for each draft when several cars exist. |
| `/history` | Shows the selected car's lifetime fuel totals, average price per gallon, available MPG average, and latest eight fill-ups. With several cars, choose one from the buttons. |
| Confirmation buttons | A fuel draft can be saved with **Confirm · full tank** or **Confirm · partial** once required values are present. An odometer-only draft has **Confirm** and **Cancel** buttons. |

### Submitting photos and correcting values

- **Fuel receipt:** Send a clear receipt photo. In a group, tag the bot in the caption or reply to one of its messages so it receives the photo. The bot reads the receipt and replies with a draft to review.
- **Mileage with a receipt:** Include it in the caption, for example `odo 82155`, or reply to the draft with that text. You can also add other corrections in the same reply.
- **Odometer/dashboard photo:** Send the photo with the exact caption `odo`, `odometer`, `odo photo`, or `odometer photo`. The bot reads a likely mileage and asks you to confirm it. If it is attached to a pending receipt draft, the detected mileage is added to that draft for review.
- **Manual corrections:** Reply to your latest pending fuel draft with readable `Label: value` lines. The old `key=value` format remains accepted. Recognized fields and aliases are:

  - Fuel amount: `Fuel: 12.4 gallons` (also `Gallons: 12.4`)
  - Total paid: `Total: $43.20` (also `Cost: $43.20` or `Amount: $43.20`)
  - Odometer: `Odometer: 82,155` (also `Mileage: 82,155`; plain `odo 82155` also works)
  - Date: `Date: Dec 16, 2026`, `Date: 12/16/2026`, or `Date: 2026-12-16`
  - Station: `Station: Shell` (also `Merchant: Shell`)
  - Tank fill: `Tank: Full` or `Tank: Partial` (plain `full tank` or `partial` also works)

Example correction reply, using one field per line:

```text
Fuel: 12.4 gallons
Total: $43.20
Odometer: 82,155
Date: Dec 16, 2026
Station: Shell
Tank: Full
```

The bot updates the draft preview; nothing is written to LubeLogger until you select a vehicle if needed and press a confirmation button. There is no `/cancel` command; cancel a draft with its **Cancel** button.

Fuel logging requires an odometer value in LubeLogger's API. Fuel records are not created until mileage is supplied and the user confirms full/partial tank status. Dashboard-only photos can be confirmed as odometer records. Receipt photos are currently processed and deleted locally but are not attached to the LubeLogger record.

## Timeline / milestones

The timeline is milestone-based rather than calendar-dated. The existing bot is running on the Pi; the improvements currently in this branch still need to be pushed and redeployed.

1. **Completed: setup discovery** — LubeLogger 1.7.5, Docker-published port 8080, initially one vehicle (2021 Honda Passport).
2. **Completed in code: bot foundation** — Long polling, allowlists, local OCR, and temporary image deletion.
3. **Completed in code: review/write flow** — Persistent expiring drafts; readable manual field corrections; required mileage; vehicle picker for multi-car households; full/partial confirmation; LubeLogger fuel and odometer API requests; one-time submission claiming to avoid double writes.
4. **Next: configure locally** — Create the Telegram bot, fill in local `.env` or Portainer stack settings, discover group/user/topic IDs using `/id`, and create a scoped Editor API key.
5. **In progress: deploy and tune** — The Telegram draft and confirmation flow is running on the Pi. Deploy the OCR and receipt-attachment changes, then verify representative receipts, topic locking, multi-vehicle selection, and the LubeLogger API responses.
6. **Completed in code: fuel history** — `/history` reads a car's LubeLogger fuel records and presents a lifetime summary with the eight latest fill-ups.
7. **Follow-up** — Improve OCR for repeated receipt formats based on receipts that users report as problematic.

## Existing options and references

- LubeLogger exposes API endpoints for adding and retrieving records, and supports API-key authentication: [LubeLogger API documentation](https://docs.lubelogger.com/Advanced/API/).
- LubeLogger has a separate experimental MCP server with tools for adding fuel records from receipt images and odometer records from dashboard photos. It is intended for AI-agent/MCP use, not as a ready-made Telegram bot: [LubeLogger MCP server](https://github.com/hargata/lubelog_mcp).
- n8n has a Telegram Trigger that can receive incoming Telegram messages including photos and can call APIs. It is a reasonable alternative if n8n is already part of the home setup; the proposed standalone polling bot avoids adding a workflow service for this single integration: [n8n Telegram Trigger docs](https://docs.n8n.io/integrations/builtin/trigger-nodes/n8n-nodes-base.telegramtrigger/).
- Telegram documents polling and webhooks as the two ways for bots to receive updates: [Telegram Bot API](https://core.telegram.org/bots/api#getting-updates).
- Telegram documents bot group privacy behavior: [Telegram bot features](https://core.telegram.org/bots/features#privacy-mode).

## Current status

The bot code supports Telegram long polling, group/sender/topic allowlists, local Tesseract OCR with image preprocessing and multiple page-layout passes, editable persistent drafts, per-draft vehicle selection, manual mileage from text or dashboard photo, full/partial tank confirmation, receipt attachment upload, and LubeLogger fuel/odometer API calls. The Telegram draft/confirmation flow is confirmed running on the Pi. The OCR and attachment changes in this branch need deployment and verification against the live LubeLogger instance. A draft is claimed once before submission; uncertain record requests are not retried automatically.

The existing deployment settings are stored in Portainer. Add `TELEGRAM_ALLOWED_THREAD_ID` from `/id` in the desired topic when deploying this version. `LUBELOGGER_VEHICLE_ID` is optional. Keep tokens and API keys in Portainer or an untracked local `.env`; never commit or paste populated secrets.

For the feature plan and a hands-on guide to extending Python inputs, responses, commands, and callbacks, see [`docs/fuel-history-and-python-guide.md`](docs/fuel-history-and-python-guide.md).
