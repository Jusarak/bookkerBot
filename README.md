# Bookker parking

A worker that claims a whole-day parking slot the instant Bookker opens next
week, plus the operator commands around it. Everything talks to the same API
Bookker's own web application uses. Dates and times are Europe/Madrid.

## How the release works

The release instant is the only moment next week's inventory can be claimed, so
the worker does not search for a free space. It posts reservations directly,
one `POST /api/v1/parkings/bookings/manual` per slot, in batches that each leave
the browser in a single turn of its event loop and follow one another with no
delay. Slots go out preferring the numbers you choose and then ascending, and
when every slot on a floor refuses it falls through to the next floor. Bookker
can accept more than one, so the worker keeps the first and deletes the rest.

[Concurrent release attempts](deploy/README.md#concurrent-release-attempts)
documents the calls, the identifiers resolved during warm-up, how refusals
arrive as HTTP 200, the daily cap the burst races and the duplicate policy.

## Operator commands

All of these read the saved session from the state directory, which defaults to
`/var/lib/bookker-parking`.

```sh
python3 parking_release.py bookings
python3 parking_release.py cancel --booking <id>
python3 parking_release.py cancel --booking <id> --confirm
```

`bookings` prints one JSON line per reservation, including the id that `cancel`
takes. `cancel` previews by default and does not open Bookker at all without
`--confirm`.

```sh
python3 parking_release.py book --date 2026-12-15 --floor 'Parking Torres Quevedo'
python3 parking_release.py book --date 2026-12-15 --floor 'Parking Torres Quevedo' --confirm
```

`book` recovers a missed release: for a date from today through seven days
ahead, it tries the given floors in order (default: the production floors), asks
only for spaces Bookker lists as free, one request at a time, confirms the
result in Bookings, and then books desk CS04/13 as a release would. It refuses
weekend dates unless `--allow-weekend` is passed. Without `--confirm`, it only
reports how many spaces are free.

```sh
python3 parking_release.py save-session
python3 parking_release.py timer
python3 parking_release.py notification-test
python3 parking_release.py run --dry-run
```

`save-session` opens a visible browser for an ordinary sign-in on a machine with
a display; the phone flow in the deployment guide does the same thing remotely.
`timer` renders the systemd calendar timer from the checked-in policy. `run`
is what the timer starts, and `--dry-run` warms up and reads release-time
availability for every floor without posting anything.

The parking worker checks confirmed parking dates for DESK CS04/13 at NEWTON,
Planta S ED-C. See the [desk reconciliation and activation guide](deploy/README.md#same-date-desk-reconciliation)
for preview, reconciliation of existing parking dates and display refresh.

## Offline verification

```sh
make offline-tests
```

## Scheduled parking on Debian

[Scheduled parking deployment and verification](deploy/README.md) covers the
Debian oneshot, the generated calendar timer, offline traces and operator checks.

[Phone sign-in and session keepalive](deploy/README.md#phone-sign-in-and-session-keepalive)
covers saving a Bookker login from a phone and keeping it active between uses,
and [never signing in at dawn](deploy/README.md#never-signing-in-at-dawn) covers
how expiry reaches you before a release rather than during one.

[Live test on one chosen release](deploy/README.md#live-test-on-one-chosen-release)
runs the real worker against a single operator-chosen release instant with the
recurring timer still disabled.

## History

Earlier versions drove Bookker's visible booking form with Playwright, because
the API was unknown. That path and its verification rules are in the git history
up to `02b69e2`; it was removed once the API was mapped, because a search, a
loading wait, a list render, a row click and a review step cannot win a
contested release. The findings that outlived it are in the deployment guide.
