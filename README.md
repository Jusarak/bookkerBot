# Bookker parking CLI

Use a saved Bookker session with the configured Playwright browser. The booking and
cancellation commands use Europe/Madrid for dates and times.

## Book a whole day

Preview the Saturday request for NEWTON / Parking Superficie C.

```sh
python3 run_bookker.py book --building NEWTON --floor "Parking Superficie C" \
  --on-date 2026-11-21 --whole-day
```

Submit the same request with a fresh intent file in an existing directory.

```sh
python3 run_bookker.py book --building NEWTON --floor "Parking Superficie C" \
  --on-date 2026-11-21 --whole-day --confirm \
  --submission-state superficie-2026-11-21.intent.json \
  --result-file superficie-2026-11-21.result.json
```

That date requires Bookker to offer 07:00–14:00 and 14:00–23:00. For other dates
on this floor, the CLI checks the shifts displayed for the requested date. It
checks existing parking bookings and requires a named space for the full
interval. Reuse the same intent path if the result is uncertain. The CLI reloads
Bookings and checks the original reservation before reporting the outcome.
For Superficie C, confirmation requires matching details linked from the
reloaded card, including when the card itself shows a confirmed status.

## Cancel one reservation

Preview with a reference, or replace the example space with the exact space
displayed in Bookings. A reference lookup without a date requires an all-dates
Bookings filter. Add `--on-date` if the account offers only bounded periods.

```sh
python3 run_bookker.py cancel --reference EXAMPLE-123 --on-date 2026-11-26

python3 run_bookker.py cancel --on-date 2026-11-26 --building NEWTON \
  --floor "Parking Torres Quevedo" --spot-name EXAMPLE-SPACE
```

Once the preview identifies the intended row, explicitly confirm with a separate
cancellation intent path. The selected reservation prints to standard error
before the action. The final JSON outcome prints to standard output.

```sh
python3 run_bookker.py cancel --on-date 2026-11-26 --building NEWTON \
  --floor "Parking Torres Quevedo" --spot-name EXAMPLE-SPACE --confirm \
  --submission-state cancellation.intent.json
```

The CLI reads linked details when a possible match omits identifying fields.
For a location match with no reference on the card, it also checks any details
link for a reference to save in the intent. Recurring rows require an explicit
single-occurrence action or choice.

Reuse that intent path after an interruption. A rerun checks for removal in a
reloaded Bookings period that covers the saved date. Verification uses the saved
reference when available and checks the original location and space if the
reference is absent. It includes inactive rows and verifies cancellation when
the exact reservation is absent or explicitly marked cancelled. The result
stays uncertain if the period cannot be verified, the reservation remains
visible with another status such as Expired or Rejected, or the saved reference
appears with a different date.

## Offline verification

```sh
make offline-parking-tests
```

The fixtures exercise the normal CLI using synthetic bookings and browser
controls. The Bookings DOM callback test also uses Node.js when available.

## Scheduled parking on Debian

At the release instant the worker asks for parking slots directly instead of
searching for a free one. It posts to the same API Bookker's own web app uses,
one `POST /api/v1/parkings/bookings/manual` per slot, in batches that each leave
the browser in a single turn of its event loop and follow one another with no
delay, preferring the slot numbers you choose and then ascending. No
availability search and no DOM in the path. Bookker can accept more than one,
so the worker keeps the first and deletes the rest. When every slot on the floor
is taken it falls through to the next floor and asks there.

[Concurrent release attempts](deploy/README.md#concurrent-release-attempts)
covers the direct calls, how refusals arrive as HTTP 200, the daily cap the
burst races, and the duplicate policy.

[Phone sign-in and session keepalive](deploy/README.md#phone-sign-in-and-session-keepalive)
covers saving a Bookker login from a phone and keeping it active between uses.

[Scheduled parking deployment and verification](deploy/README.md) covers the
Debian oneshot, the generated calendar timer, offline traces and operator checks.

[Live test on one chosen release](deploy/README.md#live-test-on-one-chosen-release)
runs the fan-out against a single operator-chosen release instant with the
recurring timer still disabled.
