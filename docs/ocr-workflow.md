# Receipt OCR workflow

This document describes and outlines the OCR pipeline for the Gas Reciepts and Odometer Images that are sent from Telegram.

In order to avoid having the user manually input mileage, fuel amount, payment totals, etc. into either LubeLogger or into Telegram, the user can send a picture and the OCR Model will extract and export the data into a field in which the FuelScribe app can write it to LubeLogger without any user intervention

## Flow

1. **Telegram intake and access checks.** The bot accepts messages only from the configured family chat, allowed sender IDs, and configured forum topic. It processes Telegram photo messages; ordinary documents are not currently handled as receipt images. The largest photo size Telegram provides is downloaded, with a 10 MB download cap.
2. **Keep an original for the eventual record.** For fuel receipts, the downloaded photo is normalized to an upright RGB JPEG and stored under `pending-receipts/` beside FuelScribe's SQLite database on the persistent `/data` volume. That is separate from the temporary OCR variants. Odometer-only photos are not attached to a fuel record.
3. **Image preparation.** EXIF orientation is applied, the image is converted to grayscale, enlarged when small (up to 3× and a 12 megapixel cap), contrast is stretched, and a median filter removes isolated speckles. Fuel OCR runs against both grayscale and thresholded versions.
4. **Local text recognition.** Tesseract runs page segmentation modes 6 and 11 on each variant, for up to four OCR results. Results are ranked by the presence of gallon, total, date, and dollar markers; text length breaks ties. This ranking is a heuristic, not a confidence score or proof that the chosen text came from the correct receipt region. The OCR images are deleted after recognition. Receipt processing stays local to the bot container.
5. **Conservative field extraction.** The parser keeps the OCR line supporting a field. It accepts gallon quantities only when a gallon unit is present; prioritizes payable-total labels; rejects obvious subtotal, tax, and per-gallon lines; and leaves conflicting totals, gallon quantities, or dates unresolved. It does not guess mileage or full/partial status from receipt numbers. A merchant name found near the top is labeled as a candidate that needs checking. An unreadable date is not replaced with today's date.
6. **Human review and correction.** The bot shows each value and its source line, labels missing values as `NEEDS INPUT`, and blocks confirmation while required values or vehicle selection are missing. Reply with labeled corrections such as `Fuel: 12.4 gallons`, `Total: $45.39`, `Odometer: 82,155`, `Date: Dec 16, 2026`, or `Station: Shell`. Corrections replace OCR provenance with “Manual correction.” Choose the vehicle and tank status, then confirm.
7. **Save with receipt attachment.** On confirmation, FuelScribe uploads the retained JPEG using LubeLogger's `/api/documents/upload` endpoint, then sends the returned attachment reference in the gas-record request. After LubeLogger confirms the save, the local pending image is removed. If the result is uncertain, FuelScribe retains the local image and will not retry the record automatically.

## Known limits

- OCR output varies with focus, glare, shadows, paper fading, camera angle, and receipt layout. Review every value and its displayed evidence.
- The heuristic selects among OCR text passes; it does not crop to receipt regions or measure recognition confidence.
- Extracted totals can still be wrong when a receipt layout places an unrelated value beside a matching label. Check the source line shown in the draft.
- Mileage is usually absent from gas receipts. Enter it in the caption/reply or send a dashboard photo captioned `odo`.
- Telegram `photo` messages are processed; Telegram document uploads are not currently parsed as receipt input.
- Attachment upload depends on JPEG being in the LubeLogger allowed-extension list. FuelScribe reads `/api/info` and reports an error if `.jpg` is not allowed. LubeLogger settings or a reverse proxy can impose additional upload restrictions.
- If LubeLogger accepts the image upload but the subsequent gas-record request has an uncertain outcome, the file might remain unlinked in LubeLogger. Check the fuel log before taking any manual retry action.

## Relevant implementation

- [`app.py`](../app.py): Telegram intake, image preprocessing, OCR ranking, review draft, pending image lifecycle, and confirmation.
- [`records.py`](../records.py): receipt parsing, LubeLogger attachment upload, and fuel-record request payload.
- [`draft_store.py`](../draft_store.py): persistent draft state and tracking of receipt files that must be retained.

## LubeLogger API references

- [LubeLogger API documentation](https://docs.lubelogger.com/Advanced/API/)
- [LubeLogger technical documentation: allowed file formats and upload limits](https://docs.lubelogger.com/Advanced/Technical%20Docs/)
- The upload route and gas-record `Files` field are implemented by LubeLogger 1.7.5. Each installation's `/api` page and `/api/info` endpoint are authoritative for the running instance's API behavior and allowed attachment extensions.
