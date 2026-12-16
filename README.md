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

The starter uses local Tesseract OCR in the bot container, so it has no per-image API fee and receipt photos are not sent to a vision provider. OCR quality on receipts and dashboards varies, so extracted values must be checked. Hosted vision APIs can be considered later only if a genuinely free option is available and its privacy and usage limits are acceptable; otherwise keep processing local.

## Security and reliability

- Restrict incoming actions to the configured family group chat ID and an explicit allowlist of Telegram sender IDs.
- Keep the Telegram bot token and LubeLogger API key out of source control. Store secrets in a local environment file with restrictive permissions or Docker secrets.
- Use a scoped LubeLogger Editor API key if the installed version supports it; the bot should not have delete/manager access.
- The bot publishes no ports. It uses the host gateway to reach the already-published LubeLogger port; do not expose that LubeLogger port to the public internet.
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
2. Send `/id` in the family group (or `/id@YourBotName`) to get the chat and your sender IDs. Set `TELEGRAM_ALLOWED_CHAT_ID` and `TELEGRAM_ALLOWED_USER_IDS` in the local `.env` or Portainer stack, then redeploy.
3. In LubeLogger, create an API key with Editor permission scoped to the 2021 Honda Passport if available. Set `LUBELOGGER_API_KEY` in the local `.env` or Portainer stack.
4. Send `/status` to check whether the LubeLogger settings are present, then `/vehicles` to get the vehicle list. Set `LUBELOGGER_VEHICLE_ID` to the Passport's ID from the response and redeploy.
5. Send a receipt photo. If mileage is not legible on it, reply with `odo 82155` or send a dashboard photo captioned `odo`. Correct other values with `gallons=12.4 total=43.20 date=2026-12-11`. Choose full or partial tank to confirm.

## Telegram command and message guide

Slash commands may be sent as `/command` or, in a group, `/command@YourBotName`.

| Command / action | What it does |
| --- | --- |
| `/start` or `/help` | Shows how to submit receipt and odometer photos, correct values, and confirm a draft. |
| `/id` | Shows the current chat ID and your Telegram user ID for setup. It works before the allowlists are configured. |
| `/status` | Reports whether the LubeLogger URL, API key, and vehicle ID are configured. It checks that values are present; it does not test that the API connection succeeds. |
| `/vehicles` | Lists LubeLogger vehicles as `ID: year make model`; use the number before the colon for `LUBELOGGER_VEHICLE_ID`. Requires LubeLogger URL and API key. |
| Confirmation buttons | A fuel draft can be saved with **Confirm · full tank** or **Confirm · partial** once required values are present. An odometer-only draft has **Confirm** and **Cancel** buttons. |

### Submitting photos and correcting values

- **Fuel receipt:** Send a clear receipt photo. In a group, tag the bot in the caption or reply to one of its messages so it receives the photo. The bot reads the receipt and replies with a draft to review.
- **Mileage with a receipt:** Include it in the caption, for example `odo 82155`, or reply to the draft with that text. You can also add other corrections in the same reply.
- **Odometer/dashboard photo:** Send the photo with the exact caption `odo`, `odometer`, `odo photo`, or `odometer photo`. The bot reads a likely mileage and asks you to confirm it. If it is attached to a pending receipt draft, the detected mileage is added to that draft for review.
- **Manual corrections:** Reply to your latest pending fuel draft with one or more `key=value` fields. Recognized fields and aliases are:

  - Gallons: `gallons=12.4` (also `gal=12.4` or `fuel=12.4`)
  - Total cost: `total=43.20` (also `cost=43.20` or `amount=43.20`)
  - Odometer: `odo=82155` (also `odometer=82155` or `mileage=82155`; plain `odo 82155` also works)
  - Date: `date=2026-12-16` (YYYY-MM-DD)
  - Station: `station=Shell` (also `merchant=Shell`)
  - Tank fill: `tank=full` or `tank=partial` (plain `full tank` or `partial` also works)

Example correction reply: `gallons=12.4 total=43.20 odo=82155 date=2026-12-16 station=Shell tank=full`. The bot updates the draft preview; nothing is written to LubeLogger until you press a confirmation button. There is no `/cancel` command; cancel a draft with its **Cancel** button.

Fuel logging requires an odometer value in LubeLogger's API. Fuel records are not created until mileage is supplied and the user confirms full/partial tank status. Dashboard-only photos can be confirmed as odometer records. Receipt photos are currently processed and deleted locally but are not attached to the LubeLogger record.

## Timeline / milestones

The timeline is milestone-based rather than calendar-dated. Implementation is in progress; deployment has not been completed.

1. **Completed: setup discovery** — LubeLogger 1.7.5, Docker-published port 8080, one vehicle (2021 Honda Passport).
2. **Completed in code: bot foundation** — Long polling, allowlists, local OCR, and temporary image deletion.
3. **Completed in code: review/write flow** — Persistent expiring drafts; manual field correction; required mileage; full/partial confirmation; LubeLogger fuel and odometer API requests; one-time submission claiming to avoid double writes.
4. **Next: configure locally** — Create the Telegram bot, fill in local `.env`, discover group/user IDs using `/id`, create a scoped Editor API key, and get the Passport ID using `/vehicles`.
5. **Then: deploy and tune** — Build/run on the Pi, try representative receipt/dashboard images, refine OCR, and confirm the actual API responses.
6. **Optional follow-up** — Attach receipt images if a supported LubeLogger API flow is verified; improve OCR for repeated receipt formats.

## Existing options and references

- LubeLogger exposes API endpoints for adding and retrieving records, and supports API-key authentication: [LubeLogger API documentation](https://docs.lubelogger.com/Advanced/API/).
- LubeLogger has a separate experimental MCP server with tools for adding fuel records from receipt images and odometer records from dashboard photos. It is intended for AI-agent/MCP use, not as a ready-made Telegram bot: [LubeLogger MCP server](https://github.com/hargata/lubelog_mcp).
- n8n has a Telegram Trigger that can receive incoming Telegram messages including photos and can call APIs. It is a reasonable alternative if n8n is already part of the home setup; the proposed standalone polling bot avoids adding a workflow service for this single integration: [n8n Telegram Trigger docs](https://docs.n8n.io/integrations/builtin/trigger-nodes/n8n-nodes-base.telegramtrigger/).
- Telegram documents polling and webhooks as the two ways for bots to receive updates: [Telegram Bot API](https://core.telegram.org/bots/api#getting-updates).
- Telegram documents bot group privacy behavior: [Telegram bot features](https://core.telegram.org/bots/features#privacy-mode).

## Current status

The bot code now supports Telegram long polling, group and sender allowlists, local Tesseract OCR, temporary photo cleanup, editable persistent drafts, manual mileage from text or dashboard photo, full/partial tank confirmation, and LubeLogger fuel/odometer API calls. A draft is claimed once before submission; uncertain requests are not retried automatically. It has not been run against your Pi or actual API key. The actual OCR quality and API response should be confirmed during local deployment.

No Telegram token, group/user IDs, LubeLogger API key, or vehicle ID has been configured. For Portainer, enter values in the stack environment; for local Compose, use an untracked `.env` file. Never commit or paste populated secrets.
