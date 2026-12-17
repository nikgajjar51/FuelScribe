# Fuel history and extending FuelScribe

## The user experience

FuelScribe is used in a family Telegram group, so the history should answer familiar questions without making someone learn a dashboard:

- **Which car?** `/history` opens a large, clearly labeled button for each car if the household has more than one. With one car, it opens the report immediately.
- **How has it been doing?** Start with a short lifetime snapshot: fill-ups counted, gallons and dollars recorded, average price per gallon, and an MPG average only when the saved LubeLogger data contains MPG values.
- **What did we put in recently?** Show the latest eight fill-ups with date, mileage, gallons, cost, and station/notes when present.
- **Can I trust the number?** Say when MPG is unavailable and identify how many MPG values contribute to the average. Close by reminding readers that the report uses records saved in LubeLogger.

This keeps the first screen readable on a phone, avoids charts and unexplained abbreviations, and makes missing data visible. The next user-friendly improvement would be a **Show older fill-ups** button with paging, followed by optional period views such as this year. A later web view could offer charts, but a Telegram summary is a better first step for occasional family use.

## What the current implementation does

`/history` fetches the configured cars from LubeLogger. It either displays the only car's report or asks which car to use. The report sums recorded fuel volume and cost, derives average dollars per gallon from those totals, averages the MPG values LubeLogger supplies, and lists up to eight newest records. It does not infer MPG from unrelated odometer entries.

LubeLogger's GET APIs return locale-sensitive strings by default. FuelScribe already sends its `culture-invariant` request header, which asks for type-rich, locale-independent values. The history call uses `/api/vehicle/gasrecords?vehicleId=<id>`. LubeLogger documents API keys, invariant responses, and optional GET filters in its [API documentation](https://docs.lubelogger.com/Advanced/API/).

## Where to make changes

| File / function | Responsibility |
| --- | --- |
| `app.py:handle_message` | Routes Telegram commands and text/photo inputs. |
| `app.py:process_callback` | Handles inline button taps; checks authorization before acting. |
| `app.py:fuel_history_text` | Turns fuel records into readable lifetime stats and recent entries. |
| `app.py:show_fuel_history` | Loads the selected car and its records, then sends the report. |
| `records.py:LubeLoggerClient` | Makes authenticated LubeLogger API requests and validates their shape. |
| `records.py:parse_manual_values` | Converts family-friendly labels into canonical fields for a pending fuel draft. |
| `app.py:fuel_preview` | Controls the preview and wording shown before a record is saved. |
| `README.md` | User-facing command and setup reference. |

## Add a Telegram command

1. Add a branch in `handle_message` after the access and topic checks. `telegram_command(text)` already turns `/history@FuelScribeBot` into `history`.
2. Put the actual work in a small helper (for example, `show_fuel_history`) rather than growing the router into one large function.
3. Catch expected API or input errors at the command boundary. Log technical context, but send a short actionable message to the family. Never include API keys or exception details in a Telegram reply.
4. Add the command to the `/help` response and the README command table.

Example pattern:

```python
if command == "summary":
    try:
        send_message(chat_id, build_summary())
    except RuntimeError:
        LOG.warning("Summary lookup failed")
        send_message(chat_id, "I couldn't load the summary. Please try again shortly.")
    return
```

Keep the early `return`: it prevents a command from falling through and being treated as a correction or photo.

## Add or change accepted text input

Manual corrections are parsed in `records.py:parse_manual_values`. That function maps alternate family wording (such as `Cost` and `Amount`) to a canonical key (`total`), validates the value, and returns normalized strings. The router applies those values only to the sender's pending draft through `merge_text_into_draft`.

To support a new field:

1. Add its aliases in the parser's `aliases` dictionary.
2. Add a validation/normalization branch keyed by the canonical name. Reject invalid values instead of guessing.
3. Add the canonical value to the draft preview or missing-field prompt in `fuel_preview`.
4. If LubeLogger needs it, map the canonical value into the payload in `LubeLoggerClient.add_fuel`.
5. Document a natural-language example in the README.

For new standalone text commands (not draft corrections), add routing before the `merge_text_into_draft` check. Preserve the rule that only a reply to a user's pending draft can edit that draft.

## Change the bot's responses

Responses are ordinary strings passed to `send_message`. Change the text at the point that owns the interaction:

- Greeting and instructions: `/start` or `/help` branch in `handle_message`.
- Missing values and confirmation choices: `fuel_preview` and `show_odometer_draft`.
- History layout and wording: `fuel_history_text`.
- Save success or save uncertainty: `process_callback`.
- Common bad input: the branch that recognizes the input in `handle_message` or `merge_text_into_draft`.

Use short sentences, familiar words, and explicit next steps. For anything that writes to LubeLogger, keep the preview and confirmation button. A successful HTTP response alone may not prove a record was saved; follow the existing success/uncertain handling and never suggest an uncertain request is safe to repeat.

## Add an inline button

Telegram callback data is short text. Add a button in an `inline_keyboard`, then recognize that callback near the beginning of `process_callback`, after `authorized_callback` has approved the user. Check IDs against the allowed car/draft context before doing work. The history vehicle picker follows this pattern using `history-<vehicle-id>`; draft actions use `action:draft-id` and are validated against the stored sender and chat.

## Keep history calculations honest

- Use only the selected vehicle's records.
- Exclude missing or malformed values from the relevant total, and show record counts so readers know what the average represents.
- Average price per gallon is total recorded cost divided by total recorded gallons; it is more meaningful than averaging each stop's price equally.
- Use MPG values supplied by LubeLogger and show their count. If none exist, say MPG is unavailable.
- Sort dates as normalized ISO dates when possible. If the installed LubeLogger version returns a different shape, inspect a safe sample response locally and adapt the field normalization in one place.
- Keep the API key in environment/stack settings, and keep this command within the existing chat, sender, and topic allowlists.

## Adding another LubeLogger read

Add a method to `LubeLoggerClient` in `records.py`. Build query parameters with `urllib.parse.urlencode`, call `self.request("GET", path)`, normalize documented envelope variants, and raise a short `RuntimeError` if the response has an unexpected shape. The shared `request` method adds the API key and invariant-culture header and hides connection details. Keep endpoint-specific JSON handling out of the Telegram router.

Useful references: [LubeLogger API](https://docs.lubelogger.com/Advanced/API/) and [FuelScribe OCR workflow](ocr-workflow.md).
