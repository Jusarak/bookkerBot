# Scheduled parking on Debian 13

The booking worker runs as `marcos` on the `debian-server-hk` host. It follows
the finAnalyser service convention of a oneshot, a separate calendar timer and
JSON diagnostics in journald. The booking worker opens outbound connections and
systemd owns the wake-up. One run opens one browser, posts every reservation
from it and closes its Playwright context and browser before it exits. The
service has a three-minute hard limit, followed by at most five seconds for
termination of its process group. That covers the warm-up, the release window,
the Bookings readback and the deletion of any duplicate.

## Phone sign-in and session keepalive

The user timer visits Bookings every day at noon in Madrid, and 12 and 1
elapsed hours before each scheduled release, so no day goes unchecked. It saves any updated session data
that Bookker issues and closes the disposable browser after each check. A
sign-in redirect pauses further visits until a new session is saved from the
phone. Bookker and the organization's identity provider control when MFA is
required.

These units use the checkout at `~/workspace/code/bookkerBot` and the
private state directory `/var/lib/bookker-parking`, owned by the account
running them. Use the Python and Chromium installation below. This phone
setup uses a Tailscale Serve version that supports Unix socket targets. The
socket is private to the account and the service accepts connections from
the root Tailscale daemon. Each request also checks the Tailscale login.

As the account that owns the checkout, create `~/.config/bookker/phone.env`
with mode `0600`. Set `BOOKKER_RENEWAL_URL` to the host's Tailscale HTTPS
origin on port 8765, and `BOOKKER_TAILSCALE_LOGIN` to the exact Tailscale
login on the phone. If your organization uses a different Bookker origin,
set `BOOKKER_URL` in the same file. Use an untagged phone and allow its
login to reach the port in the tailnet policy.

```sh
cd ~/workspace/code/bookkerBot
mkdir -p ~/.config/systemd/user
install -m 0644 deploy/user/bookker-phone.{service,socket} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bookker-phone.socket
loginctl enable-linger "$USER"
tailscale serve --bg --https=8765 "unix:/run/user/$(id -u)/bookker-renewal.sock"
```

If Tailscale requests administrator access, run that last command with
`sudo`. With Tailscale connected on the phone, open the configured HTTPS
URL, tap **Start sign-in**, complete Bookker login and MFA, and tap
**Verify and save**. The page confirms when a fresh browser can open your
Bookings. After [installing the keepalive service](#install-and-inspect-both-timers),
you can run a check immediately and inspect its outcome.

```sh
systemctl --user start bookker-keepalive.service
journalctl --user -u bookker-keepalive.service -n 5 --no-pager -o cat
systemctl --user list-timers bookker-keepalive.timer
```

`active` and `refreshed` mean the check reached Bookings.
`awaiting_sign_in` and `sign_in_required` mean the phone needs to sign in, and
`sign_in_required` also carries an `alert` result for the mail it sent.
`check_failed` preserves the saved session and exits nonzero after three
failed attempts. Transient browser, API and timeout failures wait 60 seconds
between attempts. A successful phone renewal during a visit or wait wins.
`release_in_progress` means the check yielded to the booking window.
To stop the checks, run `systemctl --user disable --now bookker-keepalive.timer`.

### Never signing in at dawn

Keepalive sends the renewal mail when it first sees a sign-in redirect. The
mail names the next scheduled release when there is one. The daily noon visit
can send a renewal link even in weeks with no releases. The alert is claimed once
per installed session. A renewal makes the next expiry alertable again. The
journal line carries both the check outcome and the `alert` result. The review
observed a sliding ten-day Bookker cookie. Recovery via Entra after a long idle
period is unverified.

Configure and test the user timer's mail as `marcos` from the Bookker checkout.
The helper reuses a complete relay configuration in `~/.config/bookker/phone.env`
or fills its missing SMTP settings from `/etc/bookker-parking.env`. It keeps
other entries and file ownership, writes with mode `0600`, and can be run again
safely. The existing renewal URL stays in the phone environment.

```sh
cd ~/workspace/code/bookkerBot
deploy/configure-preflight-mail
```

Exit `0` means the relay settings are ready, `2` means settings are missing,
`3` means access is needed, and `1` means a setup error. If the relay source is
private to root, have the host administrator provide only the SMTP assignments
in a private, mode-`0600` file owned by `marcos`, then use
`deploy/configure-preflight-mail --relay-file /path/to/private-relay.env`.
Remove the export after the merge. Keep file contents out of shell tracing,
logs and rollout evidence.

The controller runs one test in the user manager after the helper succeeds.
It uses the same environment file and account as keepalive.

```sh
systemd-run --user --unit=bookker-preflight-notification-test --wait --pipe --collect \
  -p "EnvironmentFile=$HOME/.config/bookker/phone.env" -p RuntimeMaxSec=60s \
  "$PWD/.venv/bin/python" -B "$PWD/parking_release.py" notification-test
```

Record only the outcome. `sent` means the SMTP relay accepted the message.
Confirm inbox receipt separately. A configuration, authentication, connection
or rejection outcome identifies the blocker. `delivery_unverified` leaves
relay acceptance open. The host probe found the required SMTP host, sender
and recipient missing from the keepalive environment. The registered relay
source was empty, with no known alternate source. The controller collection
still needs to record acceptance or the actual blocker.

Use `--no-alert` with `parking_session.py` to detect expiry without mailing.

```sh
.venv/bin/python -B parking_session.py --no-alert
```

### The seven-day Microsoft sign-in

On 2026-12-07 Microsoft asked for a fresh interactive sign-in seven days after
the 2026-11-30 phone sign-in, although keepalive had used the session 31 hours
earlier and had already recovered from a 78-hour idle gap. Use does not extend
that limit, so it is most likely the tenant's sign-in frequency. The phone
renewal and `save-session` record the sign-in time in `signed-in.json`. From
six days after it, keepalive logs `renewal_due` with the expected lapse, mails
once per sign-in (`renewal_alert`), and the parking display shows the renewal
card. Renew then, before a release meets the lapsed session.

Ways to make the sign-in itself rarer or shorter, in the order worth trying:

1. Keep the keepalive timer enabled. A session that is used never goes idle,
   and this is what actually removes the dawn problem.
2. Have the saved Microsoft credential type the email and password, so only the
   second factor is manual. That is already set up below.
3. Ask whoever administers your tenant about the sign-in frequency for this app
   and about registering this host's browser profile as a known device. In
   Entra ID, a persistent browser session or a longer sign-in frequency on a
   conditional access policy is the supported way to re-prompt less often, and
   it is set by policy rather than worked around on the client.
4. If the account offers a code-based authenticator rather than only push, a
   code can be generated without reaching for the phone. Be deliberate about
   this one: a code seed stored on the same host that holds the session means
   both factors live in one place, which is no longer two-factor in any real
   sense, and many organizations' policies forbid it. It is your account, so it
   is your call, but prefer options 1 to 3 first.

Browser-local passkeys cannot help here: they are bound to the phone's own
browser, while sign-in happens in the server's Chromium. If the provider
insists on one, use another method the account offers.

### Start sign-in with a saved Microsoft work login

From your own terminal on the Debian server, enroll the account once.
Both prompts hide your typing.

The private phone preview masks login fields and email addresses while keeping
the surrounding MFA instructions and numbers visible.

```sh
cd ~/workspace/code/bookkerBot
.venv/bin/python -B bookker_signin.py
```

The helper encrypts the email and password together with the user-scoped
systemd credential service and stores the ciphertext in
`~/.config/bookker/microsoft-login.cred`. Your server account can decrypt it
to use the login. Run the same command to update the credential or remove
that file to turn off autofill. [systemd credential encryption](https://www.freedesktop.org/software/systemd/man/257/systemd-creds.html)

Tap **Start sign-in** on the private phone page. Autofill types the work
email and presses Enter, then types the password and presses Enter once on
`https://login.microsoftonline.com`. Complete the verification Microsoft
requests, then tap **Verify and save** when Bookker opens. If the provider
uses a different site or presents an unfamiliar step, the phone shows that
screen for manual sign-in. The recurring keepalive uses the saved session.

## Concurrent release attempts

Bookker exposes next week's inventory only at the release instant, so the worker
does not search for a free space and hope. It posts reservations straight to the
API the web app itself uses, one request per parking slot, every request leaving
the browser in the same turn of its event loop.

During warm-up one page resolves everything the requests need, none of it
date-dependent: the building, floor and parking subcategory from
`/api/v1/users/me/resourceswithaccess`, the validated vehicle from
`/api/v1/parkings/vehicles`, the floor's slot list from
`/api/v1/buildings/{building}/floors/{floor}/resources`, and the whole-day
window from the building's `parkingRule.shifts`. It copies the `app-version`,
`user-access-token`, `user-language` and `x-csrf-token` headers from a request
the app makes, so the calls are indistinguishable from the app's own. It also
reads the account's reservations for the target date and exits `already_booked`
without posting if one exists. The durable intent is written here, before
release, so the burst itself costs no disk.

At the release instant the worker posts
`POST /api/v1/parkings/bookings/manual` once per slot, with the body the app
sends: `buildingId`, `floorId`, `subcategoryId`, a single `bookingDays` entry
spanning the whole day, `vehicleId`, and one `slotSelected.id` per request.
There is no availability call in the path, because a slot that is gone simply
refuses. Compared with driving the results list this removes the search, the
loading wait, the list render, the row click and the review step.

Slots go out in a deliberate order: the numbers in `preferred_slots` first, in
that order, then every remaining slot ascending. Bookker returns its inventory
in an arbitrary order, so the worker always sorts it. Requests leave in batches
of `batch`, each batch dispatched in a single turn of the event loop, and
**batches follow one another with no delay at all**. The only thing that stops
the sequence early is Bookker answering one request cleanly, because every extra
acceptance is a reservation that then has to be deleted. A batch that is wholly
refused is followed immediately by the next. The per-request abort ceiling is
two seconds and is never a wait: Bookker answered a create in roughly 150 ms,
and the ceiling exists only so one hung request cannot hold up the next batch.

**Bookker signals refusal with HTTP 200 and a `"<code>-<NAME>"` message**, so a
status code never means a reservation exists. The worker classifies `4036`
(`INVALID_USER_MAX_PARKING_BOOKING`, this account's own daily cap) as
`already_booked`, and `4001` (`RESOURCE_ALREADY_HAS_BOOKING`, somebody else
holds that slot) along with `4030` and `4032`-`4035` as `unavailable`. It then
settles what actually exists by reading `/api/v2/user/bookings` and matching
slot ids. A request Bookker accepted but does not list stays `unknown`. Note
that `rangeEndDate` on that endpoint is exclusive, so the worker always asks
past the target date.

The building's `parkingRule` caps parking at `maxParkingBooking.timePeriodMs`
per day, 20 hours on NEWTON, and a whole day is 16, so a second whole-day
reservation should be refused. Posting a batch at once races that check: in the
live runs of 2026-11-30, eight of ten and then three of seven concurrent
requests were accepted and listed. That is why the worker keeps the lowest-numbered reservation and
deletes the rest with `DELETE /api/v2/bookings/{id}`, the same call the app's
own cancel button makes. `duplicates_observed` names the reservation kept and
those being deleted, and one `duplicate_released` line follows each. A duplicate
it cannot confirm as deleted appears as `duplicates_pending` on the exit line
and fails the oneshot, so remove it by hand with
`parking_release.py cancel --booking <id> --confirm`. Use
`--keep-duplicates` to leave every accepted reservation in place.

Each run writes `<target>.burst-result.json` beside the intent, mode `0600`,
holding the slot names, reservation ids, per-request latency and Bookker's own
answer for anything it refused. The journal keeps counts only, so space names
and reservation ids stay out of the log.

When every slot on the floor refuses, the worker moves to the next floor in
`fallback_floors` and posts that floor's batches the same way. The fallback is
only ever reached once the floor above it has answered every request, so a free
slot on the preferred floor always wins. `floor_exhausted` marks each fall
through, every journal line and receipt row carries its `floor`, and the exit
line lists `floors_tried` and the `floor` the kept reservation sits on.

There is no results-list fallback. Driving the visible form takes a search, a
loading wait, a list render, a row click and a review step, which cannot win a
contested release, so keeping it as a fallback would keep something that does
not do the job. If Bookker ever changes its API, `parking_release.py bookings`
and `cancel` still work against whatever answers, and the removed path is in the
git history up to `02b69e2`.

## Same-date desk reconciliation

`parking_release.py run` is the scheduled entry point. A confirmed
`live-test --confirm` follows the same path using its chosen Madrid target
date. After the parking burst, Bookings readback and duplicate cleanup, a real
run reopens the installed session and reads Bookings under the same date lock.
The retained bay or an already-held bay on a configured parking floor must
still be active. `run --dry-run` and `live-test` without `--confirm` make zero
desk submissions.

For dates that already hold parking, use the same service account,
environment and checkout as the parking worker. Run outside a scheduled
parking release window.

```sh
.venv/bin/python -B parking_release.py run --dry-run
.venv/bin/python -B parking_release.py reconcile-desks
.venv/bin/python -B parking_release.py reconcile-desks --confirm
```

`run --dry-run` previews the worker in its release window. `reconcile-desks`
previews upcoming dates and `reconcile-desks --confirm` enables submissions.
Both discover dates from active parking in Bookings, starting today in Madrid
and ending four weeks out by default. `--to-date YYYY-MM-DD` sets the inclusive
scan end. Each date is read again under its release lock. New desk bookings
use the resource's advance limit of seven Madrid calendar days. The worker
emits `desk_reconciliation` separately from the parking outcome with the
date, outcome and number of submissions.

Only a `PENDING` or `CONFIRMED` Bookings row for the exact resource, floor
and whole-day interval confirms the desk. The worker reads Bookings after
any submission, including a lost response. An unsettled submission leaves a
date-only `*.desk-cs04-13-pending.json` record in the worker state directory.
A later exact Bookings match clears it on a real run. A definite answer also
clears it: HTTP 409 reports `conflict`, and a refusal reports `refused`. Bookker
refuses with HTTP 200 and a `<code>-<NAME>` message, or with another 4xx
status other than 408 or 429. A `refused` date makes `reconcile-desks` exit
nonzero, and a later run may submit again. If it stays uncertain,
establish the original request's outcome in Bookker before clearing the guard
to retry. After making or changing a booking for today, start
`systemctl --user start bookker-parking-display-refresh.service` to refresh
the display at `http://127.0.0.1:8504/`.

### Redacted Bookker evidence

On 30 November 2026 the operator used the installed session for catalogue
and availability reads and inspected the JavaScript loaded by Bookker's
**Add a Desk booking** form.

- `ACCESS_PATH` listed `NEWTON` in `Europe/Madrid` and its `OFFICE` floor
  `Planta S Ed-C`. The floor's `subcategoryIds` linked an accessible
  `WORKSTATION` subcategory with shifts disabled. `FLOOR_RESOURCES` listed
  exactly one visible, `ACTIVATED` row named `DESK  CS04/13`, with two spaces.
  The worker matches its nested `floor.id` and `subcategory.id` to that
  scope and uses the resource ID from the catalogue.
- The resource rule had `allDayBookings: true`, `maximumAdvance: 7`,
  `startTime: 25200000` and `endTime: 82800000`, representing 07:00–23:00.
  The whole-day form sends consecutive Madrid midnights as epoch milliseconds.
  Each midnight uses the offset in effect on its date.
- The form's `findFree` makes a GET to
  `/api/v1/users/me/buildings/{building}/floors/{floor}/workstations/subcategories/{subcategory}/free`.
  It sends the URL-encoded keys `bookingDays[0].startDate`,
  `bookingDays[0].endDate` and `allDayBookings=true`. Bookker returned the
  exact resource ID in `freeResources` for an upcoming date with parking.
- `chunk-J4VA2B7T.js` calls `workstationApi.createStandard` for the selected
  desk. `chunk-5ATBFEZG.js` sends one POST to
  `/api/v1/users/me/bookings/workstations/standard` with the body
  `[{"startDate": start_ms, "endDate": end_ms, "resource": {"id": target_id}, "allDayBooking": true}]`.
  The form reads `bookings` from the create response. The worker verifies
  the reservation against account Bookings. Bookker uses `PENDING` before
  check-in and `CONFIRMED` after check-in. The nested
  `resource.subcategory.category` identifies other workstation bookings.

The earlier sandbox probes stopped at Chromium startup, including with a
writable temp directory. The operator's evidence came from authenticated
read-only calls and the form code. Create and readback verification here
used synthetic responses and made zero live reservations.

### Offline verification

`python3 -B -m unittest test_parking_release test_parking_api test_parking_display`
exercises the worker and display entry points through the production adapter.
`make offline-tests` runs the full offline suite. Fixtures use synthetic IDs
and the observed Bookker response shapes. They assert the availability query
and POST body, including 23- and 25-hour intervals on Madrid clock-change days.

| Fixture case | Simulated desk submissions |
| --- | ---: |
| New parking on the fallback floor after duplicate cleanup | 1 |
| Held parking, including an operator-chosen Saturday and existing-date reconciliation | 1 per eligible date |
| Preview, absent parking, ambiguous quota, unverified parking or missing retained bay | 0 |
| Occupied desk, overlapping account desk, exact existing match, ambiguous catalogue or eighth advance day | 0 |
| Lost response followed by exact Bookings readback | 1, then 0 on repeat |
| Lost response or success response without matching readback | 1, then 0 while unresolved |

The display fixture checks the shared Bookings read and verifies
**Desk CS04/13 booked · NEWTON, Planta S ED-C** with and without parking.
It also checks moves, cancellations, partial or wrong-date intervals, legacy
snapshots, read failures and continued parking-map rendering when the desk
catalogue read fails. Display refresh submits zero desk requests.

## Today's parking display

The display runs separately from the release worker, as `marcos` user units in
`deploy/user/`, like keepalive and phone renewal. Its state lives in
`~/.local/state/bookker-parking-display/`. Its persistent timer runs
at 00:05 and 06:30 Europe/Madrid every day, including weekends, and runs on
startup if it missed a scheduled refresh. A failed refresh retries every ten
minutes, up to twelve starts in three hours, so a Bookker or network outage at
midnight does not leave the page unavailable all day. The 06:30 run picks up a
session renewed overnight. Once the retries are spent, start the refresh by hand
after fixing the cause; `systemctl --user reset-failed` clears the start limit.
The refresh uses the existing saved session and
reads today's Bookings for NEWTON / Parking Torres Quevedo and NEWTON / Parking
Superficie C, including `PENDING` reservations.

The retained answer in the finalized receipt for today's parking date takes
priority when Bookker still lists its booking ID. The current row supplies the
lot and exact space code, including after a move. Released duplicates are
excluded. If several other active reservations remain, the earliest start
wins, with booking ID breaking ties. For changes after the morning refresh,
start the refresh service manually. The page checks the Madrid date on every
request and shows the age of same-day data if the refresh fails. An empty day
requires a readable Bookings list.

When a phone sign-in is needed, the page shows a **Bookker sign-in** card at
the top with a **Renew sign-in** button. The button links to `BOOKKER_RENEWAL_URL`
from `~/.config/bookker/phone.env`, which the server unit loads. The footer
always links there too. That covers the case where email alerts cannot be
delivered. On every request the server reads only the worker's sign-in
markers: `keepalive-sign-in.json` from the session check, and `expiry-*.json`
from a release. It also reads the session file's metadata, never its contents.
A new sign-in replaces the session file and clears the card.

The refresh shares that day's Bookings rows with the desk check. The page
shows the verified CS04/13 booking as text, even when there is no parking.
A refresh reflects a moved or cancelled desk. A failed desk check leaves the
parking map available and shows unknown desk status. A failed Bookings refresh
marks any earlier same-day desk verification stale. Older snapshots and
snapshots from before the desk field show unknown.

### Install and publish

Use the existing checkout, Python environment, Chromium and saved Bookker
session. The host inventory lists dashboards on 8501–8503. Port 8504 was
free during preparation. On the Debian host, recheck the TCP listeners and
Tailscale Serve configuration before installing. Both checks should have no
entry for 8504.

```sh
ss -ltnH 'sport = :8504'
sudo tailscale serve status
```

Install the two official plans and their bay manifests from the private job
package. The Git-ignored worktree copy at
`.cache/parking-display-evidence/verified-maps/` has the same inputs.

```sh
parking_map_source=/home/marcos/workspace/code/agent-jobs/bookker-daily-parking-display/verified-maps
display_state="$HOME/.local/state/bookker-parking-display"
install -d -m 0700 "$display_state" "$display_state/maps"
install -m 0600 \
  "$parking_map_source"/torres-quevedo.{png,json} \
  "$parking_map_source"/superficie-c.{png,json} \
  "$display_state/maps/"
```

The units need lingering for `marcos` (`loginctl enable-linger marcos`), which
keepalive already relies on.

```sh
cd /home/marcos/workspace/code/bookkerBot
units="$HOME/.config/systemd/user"
install -d -m 0700 "$units"
install -m 0644 deploy/user/bookker-parking-display.service \
  deploy/user/bookker-parking-display-refresh.{service,timer} "$units/"
systemd-analyze --user verify "$units"/bookker-parking-display.service \
  "$units"/bookker-parking-display-refresh.{service,timer}
systemctl --user daemon-reload
systemctl --user enable --now bookker-parking-display.service bookker-parking-display-refresh.timer
systemctl --user start bookker-parking-display-refresh.service
systemctl --user list-timers --all bookker-parking-display-refresh.timer
journalctl --user -u bookker-parking-display-refresh.service -n 10 --no-pager -o cat
ss -ltnH 'sport = :8504'
curl --fail --silent --show-error -o /dev/null http://127.0.0.1:8504/
```

After a code update, restart the server so it loads the new page code:
`systemctl --user restart bookker-parking-display.service`.

Confirm the only listener is `127.0.0.1:8504` before publishing. Open the HTTPS
URL printed by the helper on the phone with Tailscale connected. Tailnet
access policy controls who can reach the display. The HTTP service serves the
rendered snapshot and its single selected map from
`~/.local/state/bookker-parking-display/`. The saved session and worker receipts stay
in the private worker state directory.

```sh
cd /home/marcos/workspace/code/debian-server-hk
sudo ./scripts/25-serve-app.sh 8504 bookker-parking-display
```

Run a manual refresh after a booking change, cancellation, map update or
session renewal. Inspect the refresh result in the journal.

```sh
systemctl --user start bookker-parking-display-refresh.service
journalctl --user -u bookker-parking-display-refresh.service -n 10 --no-pager -o cat
```

### Verify the Bookker plans and markers

The authenticated Bookker floor access response (`parking_api.ACCESS_PATH`)
identified both NEWTON lots and their official PNGs. The matching
`parking_api.FLOOR_RESOURCES` inventory provided the resource IDs, exact space
codes and `mapCoordinates` rectangles in native pixels measured from the top
left. The supplied manifests cover 94 active Torres Quevedo bays on the
3000 × 4000 plan and 28 active Superficie C bays on the 2500 × 3000 plan.
Each manifest pins its PNG by SHA-256 and records each rectangle's center as
a percentage of image width and height, keyed by floor and resource ID.
Keep the PNGs and manifests together in the private job package.

In Bookker **Bookings**, open an existing reservation for the lot and select
**View map**. For the same booking and parking date, compare the exact code,
plan orientation and highlighted bay with the display on the phone. For an
identity check, `parking_release.py bookings` prints the booking ID and code.
Locate that ID in the Bookings response and compare `resource.floor.id`,
`resource.id` and `resource.name` with the manifest entry. Rotate the phone
or try a second width and confirm that the marker stays centered on the bay.
If the plan or bay cannot be verified, the page shows the exact space code
and **Map unavailable**.

### Display smoke and removal

```sh
make offline-api-tests
python3 -B -m unittest -v test_parking_display
systemd-analyze calendar --base-time='2026-12-04 18:00:00 UTC' --iterations=4 \
  '*-*-* 00:05:00 Europe/Madrid'
```

The fixture runs the refresh entry point against a synthetic Bookker account
and visits the production HTTP handler. It checks both marked bays, a Sunday
with **No parking booking today** and zero image requests, and a failed read
that retains the verification time and age of a same-day booking.

The host's offline browser exercise used the supplied PNGs and verified
`PK  TQ/01` and `PK  PKC/29` at 320, 390 and 768 pixels. Each marker was within
one rendered pixel of the corresponding Bookker rectangle center. The empty
snapshot issued zero image requests. The private evidence includes the script
and phone screenshots in the job's `map-smoke/` directory, with a worktree copy
at `.cache/parking-display-evidence/map-smoke/`. The host also verified the
systemd units and checked that the timer includes Saturday and Sunday. The
implementation smoke repeated the PNG and rectangle checks through the HTTP
handler without a listening socket. The implementation sandbox blocked a
local browser replay and `systemd-analyze verify`.

```sh
cd /home/marcos/workspace/code/debian-server-hk
sudo ./scripts/25-serve-app.sh --off 8504
systemctl --user disable --now bookker-parking-display-refresh.timer bookker-parking-display.service
systemctl --user stop bookker-parking-display-refresh.service
rm "$HOME/.config/systemd/user/bookker-parking-display.service" \
  "$HOME/.config/systemd/user/bookker-parking-display-refresh."{service,timer}
rm -rf "$HOME/.config/systemd/user/bookker-parking-display-refresh."{service,timer}.d
systemctl --user daemon-reload
display_state="$HOME/.local/state/bookker-parking-display"
rm -f "$display_state"/{today.json,refresh.lock} \
  "$display_state"/maps/{torres-quevedo,superficie-c}.{png,json}
rmdir "$display_state/maps" "$display_state"
```

Keep the verified map inputs private if you plan to reinstall the display.

## Schedule and settings

Edit `PRODUCTION` in [`parking_schedule.py`](../parking_schedule.py). Set all
four choices before installation.

- `release_time` is a `time(hour, minute, second)` in Europe/Madrid.
- `parking_weekdays` is a tuple of weekday numbers. Monday is `0` and Sunday
  is `6`. For a single day, include the trailing comma. The release date and
  the parking date share the same weekday.
- `building` and `floor` are the exact labels for the recurring reservation.
  Confirm those preferences on the account. `NEWTON` and `Parking Torres
  Quevedo` are example labels.
- `fanout` is the total number of reservation requests, from `1` through `40`.
  It defaults to `40`, which means every slot on the floor; Parking Superficie C
  has 28, numbered `08` through `35`. The `resolved` journal line reports
  `floor_slots` for the floor you configured.
- `batch` is how many go out together, default `7`. Batches follow with no
  delay and stop as soon as one is accepted, so this is the blast radius of one
  release, not a throttle. A larger batch improves the odds of winning the race
  and produces more duplicates to delete.
- `preferred_slots` are the slot numbers to ask for first, in that order,
  default `(8, 9, 10, 11, 12)`. Everything else follows ascending.
- `fallback_floors` are the floors to try, in order, once every slot on the
  floor above has refused. It defaults to `("Parking Torres Quevedo",)`. Use an
  empty tuple to stay on one floor. A floor may not list itself.

The checked-in policy books **Tuesdays, Wednesdays and Thursdays** with a `07:00:00` Madrid
release. Change `parking_weekdays` for other days and regenerate both timers.

The worker takes the target date from the intended Madrid release date plus seven calendar days,
including when the timer wakes on the previous day. Bookker's own
`parkingRule.maximumAdvance` is exactly seven days, which this matches.

The wake is 60 elapsed seconds before release whatever the fan-out, because one
page resolves everything and one browser posts every request. Warm-up took under
four seconds in the live runs, including resolving both floors. One headless
Chromium needs roughly 300-400 MB.

Two seconds before release the worker primes the create URL with one GET. Each
create carries the app's custom headers, so the browser would otherwise ask
Bookker for permission with an extra OPTIONS round trip (about 40 ms) before the
first POST could leave. Bookker caches that answer for 30 minutes and lists every
method, but echoes only the headers asked for. A GET with the burst's own headers
therefore covers its POSTs. The GET also reopens the HTTP/2 connection if it
closed during the idle warm-up wait, which would otherwise add a TCP and TLS
handshake (about 85 ms) to the burst. Bookker answers the GET itself with an
error and creates nothing. The journal records it as `primed` with that status
and its latency. A failed prime is recorded and the burst still fires on time.
Firing from inside the page instead of waking Python measured about 1 ms faster,
so the worker keeps its simpler Python wait. Check a dry run on the host first: it warms
up and reads release-time availability for every floor without posting
anything.

```sh
sudo -u marcos .venv/bin/python -B parking_release.py run --dry-run
```

The window for starting and dispatching a submission
closes 60 elapsed seconds after release. A stale wake exits before starting
Playwright. The timer uses a 1 µs accuracy setting, zero randomized delay and
no persistence. The worker also checks the wall clock before each dispatch.

A release in the spring DST gap has no occurrence. The autumn repeated hour
uses the first occurrence. For a Sunday release just after 03:00, the generator
adds the elapsed-time wakes for the current Madrid spring and autumn transition
rules. The ordinary calendar wake can also fire an hour early on that autumn
Sunday, when the worker exits as `missed` before browser startup. If Madrid's
DST rules change, recheck the generated transition calendars against host tzdata.

## Prepare the host

Run installation and activation on the Debian host. The unit expects the
checkout at `/home/marcos/workspace/code/bookkerBot`. Adjust `User`, `Group`,
and both checkout paths in `deploy/bookker-parking.service` together if the
host differs. Install with the unprivileged user that owns the checkout.

```sh
sudo apt install python3-venv ca-certificates nftables curl
cd /home/marcos/workspace/code/bookkerBot
python3 -m venv .venv
.venv/bin/pip install 'playwright>=1.51' python-dotenv
sudo .venv/bin/playwright install-deps chromium
.venv/bin/playwright install chromium
timedatectl show -p NTPSynchronized --value
```

Confirm the last command prints `yes`. The unit orders startup after
`time-sync.target`. Configure the host's time synchronization service to wait
for that target to represent a synchronized clock.

The services default to bundled Chromium and the Bookker web application. If
you need a different browser channel or Bookker base URL, use matching
`PLAYWRIGHT_CHANNEL` and `BOOKKER_URL` values in both service environment files.
Use the Bookker origin reached after signing in. The existing CLI's
`parking_release.py save-session` can capture an initial session through
ordinary sign-in and MFA on a machine with a display. Move that state through a private channel and
install it under `/var/lib/bookker-parking/session.json` with mode `0600`, or
create the initial session using the phone flow below.

```sh
sudo install -d -m 0700 -o marcos -g marcos /var/lib/bookker-parking
sudo install -m 0600 -o marcos -g marcos /secure/path/session.json /var/lib/bookker-parking/session.json
```

To preview from the worker with operator-selected settings, use the following
command during the warm-up or release window, while the timer is disabled. The
preview uses the release gate and exact target, then stops at the reviewed form.
Check that the deployed Bookker UI shows and clears an availability loading
indicator on the Search button or inside `app-resources`. If the worker cannot
observe that sequence after activating Search, it exits before selecting
inventory.
To see what the account already holds, use `parking_release.py bookings`.

```sh
sudo -u marcos .venv/bin/python -B parking_release.py run --dry-run
```

## Phone renewal and notifications

The worker checks the installed session during warm-up of each selected
occurrence. A missing session or a Bookker sign-in redirect produces
`auth_required`. It attempts one email per installed session generation,
including one for a missing session. The alert names the target date and
release window. The worker records a durable claim before attempting delivery
to prevent duplicate mail even if the SMTP outcome is ambiguous. The journal
shows `expiry_alert` with `sent`, `suppressed`, `unconfigured`,
`delivery_unverified`, `session_replaced` or `state_error`. For an ambiguous
delivery, check Gmail and the SMTP relay, then use the test command below if
needed. A verified phone renewal gives the next worker a new generation. Each
worker opens fresh state from disk. The optional user keepalive timer can
refresh that same state between runs.

Choose the intended Tailscale user login and its untagged Android device. The
examples use `https://debian-server.tail431acd.ts.net:8765/` and reserve port
`8765` for renewal on that host. Restrict access to that port in the tailnet
policy to the intended user. Tailscale Serve sets the backend identity header.
The service checks the exact identity on every page, action and viewer request.
The local nftables rule permits only root, which runs `tailscaled`, to connect
to the backend listener. Keep the rule loaded for the life of the socket.
[Tailscale Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

Create the two environment files as root with mode `0600`. Replace the example
values with the Serve URL, the Tailscale login and the relay settings. The mail
transport uses SMTP over implicit TLS, with certificate verification. If the
relay uses a login, set both `BOOKKER_SMTP_USER` and `BOOKKER_SMTP_PASSWORD`.

```sh
sudo touch /etc/bookker-parking.env /etc/bookker-renewal.env
sudo chmod 0600 /etc/bookker-parking.env /etc/bookker-renewal.env
sudoedit /etc/bookker-parking.env /etc/bookker-renewal.env
```

`/etc/bookker-parking.env` settings for email delivery:

```ini
BOOKKER_RENEWAL_URL=https://debian-server.tail431acd.ts.net:8765/
BOOKKER_SMTP_HOST=smtp.example.net
BOOKKER_SMTP_PORT=465
BOOKKER_SMTP_FROM=parking@example.net
BOOKKER_SMTP_TO=your-inbox@gmail.com
```

`/etc/bookker-renewal.env` settings for the private page:

```ini
BOOKKER_RENEWAL_URL=https://debian-server.tail431acd.ts.net:8765/
BOOKKER_TAILSCALE_LOGIN=your-tailnet-login@example.net
```

Install the renewal units and loopback rules. Keep the `include` directive in
the host firewall configuration so firewall reloads also load this rule.
Review the existing configuration before editing it and place the include after
any `flush ruleset`. An existing include for `/etc/nftables.d/*.nft` covers this
file. Keep the host's other firewall rules when editing the configuration.

```sh
sudo install -d -m 0755 /etc/nftables.d
sudo install -m 0644 deploy/bookker-renewal.nft /etc/nftables.d/bookker-renewal.nft
sudoedit /etc/nftables.conf
```

```nft
include "/etc/nftables.d/bookker-renewal.nft"
```

```sh
sudo nft --check -f /etc/nftables.conf
sudo systemctl enable --now nftables.service
sudo install -m 0644 deploy/bookker-renewal.{service,socket} /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/bookker-renewal.{service,socket}
sudo systemctl daemon-reload
sudo systemctl enable --now bookker-renewal.socket
sudo nft list table inet bookker_renewal
ss -ltn '( sport = :8765 )'
curl --max-time 3 -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/
```

Run that `curl` as the normal unprivileged user. The connection should fail.
From the host's `debian-server-hk` checkout, publish the loopback listener with
the existing Tailscale Serve script. Check the URL in `tailscale serve status`
and use it in both environment files.

```sh
sudo ./scripts/25-serve-app.sh 8765 bookker-renewal
tailscale serve status
```

Use the [user-manager notification test](#never-signing-in-at-dawn) to verify
the relay with the keepalive environment. Check the inbox or spam separately.

### Android smoke test

1. On the Android phone with Tailscale connected, open the Gmail message and
   follow its link in the phone browser. Opening the page should leave the
   browser helpers stopped. Check that a different tailnet login gets 403 or
   is denied by tailnet policy. With Tailscale disconnected the link should be
   unreachable.
2. Tap **Start sign-in**. Tap fields on the streamed Bookker screen, enter text
   in the phone field and tap **Type**. Swipe the streamed screen to scroll.
   Use the account's actual MFA method and return to the phone browser after
   approving a push or retrieving a code. Browser-local Android passkeys are
   tied to the phone's browser, while Bookker is running in server Chromium.
   If the IdP requests one, use an approved method the account offers for
   signing in to a remote browser. Verify this with the actual account before
   enabling booking.
3. Tap **Verify and save** once Bookker opens. A separate headless browser
   verifies that the candidate opens authenticated Bookings, then atomically
   replaces the saved state with a mode-`0600` file. Check the success message,
   journal, and file mode without reading its contents. Preview the next
   eligible run through the worker and verify it uses the renewed session.
4. Start another attempt and cancel it. Start a third and let it expire after
   five minutes. The session file's inode and timestamp should remain the same
   on these two attempts. The browser closes on each exit. After 15 seconds
   without an authorized request the HTTP service exits, leaving the systemd
   socket and Tailscale Serve to receive the next visit.

```sh
sudo stat -c '%a %U %i %y' /var/lib/bookker-parking/session.json
systemctl show bookker-renewal.service -p ActiveState -p Result -p MainPID
systemctl show bookker-renewal.socket -p ActiveState
journalctl -u bookker-renewal.service -n 20 --no-pager -o cat
```

### Replace the viewer

Set `BOOKKER_RENEWAL_VIEWER=module:factory` in the renewal environment file.
The default is `parking_viewer:BrowserViewer`. Stop the renewal service after a
configuration change so the next request starts it with the new setting.
The factory receives the Bookker base URL. The service awaits `start()` on an
explicit **Start sign-in**, `frame()` for JPEG bytes at 420 × 690, and
`input(action)` for a tap, scroll, text or permitted key. It awaits
`candidate()` for Playwright storage state on **Verify and save** and
`close()` after every attempt, including partial startup. The implementation
can raise `SignInIncomplete` for incomplete sign-in or a generic exception
for runtime failure. Its cleanup should be safe after task cancellation.
The service owns user authentication, the five-minute deadline, fresh-browser
validation and file installation. The built-in viewer uses in-memory browser
frames and page input. It has no exposed debugging port, operating-system
desktop or persistent browser profile.

## Install and inspect both timers

Run these commands from the deployed checkout as `marcos`, outside the release
window. Save the previous checkout revision and installed units before
replacing them. On every edit to `PRODUCTION`, regenerate both calendars from
that same checkout. The checked-in user timer is generated from the current
policy. If releases are disabled, stop the booking timer for that policy and
leave the daily noon check scheduled. The booking generator requires an enabled
policy.

```sh
release_units=$(mktemp -d)
.venv/bin/python -B parking_release.py timer > "$release_units/bookker-parking.timer"
.venv/bin/python -B parking_release.py timer --preflight > "$release_units/bookker-keepalive.timer"
sed -n 's/^OnCalendar=//p' "$release_units/"*.timer |
  while IFS= read -r calendar; do TZ=Europe/Madrid systemd-analyze calendar --iterations=3 "$calendar"; done
```

Bookker's web app logs a saved session out on load once it has been idle for
its `sessionTimeout`, 3 hours in production, before it makes any API call. A
routine visit does not reset that idle clock, so every session check and every
release after a quiet spell starts on Bookker's login page. The checker and the
worker then enter the saved account's email on that page, and Bookker
re-establishes the session from the same Microsoft sign-in. On 30 November this
completed without any Microsoft page. They never type a password or act on a
Microsoft page. Once the web app's 24-hour Microsoft refresh token lapses, the
app bounces through Microsoft's authorize page and back with no prompt, using
the persistent Microsoft sign-in. This was verified on 1 December. The check
follows such a bounce for up to 15 seconds. Only a visible Microsoft field or
account list, or a bounce that does not return, means a person must sign in.
The check then reports `sign_in_required`, sends the renewal email and shows
the sign-in card on the display.

Install the guarded booking service and the retry-capable keepalive service
before switching the keepalive calendar. The keepalive timeout is six minutes.
Three 45-second visits and two 60-second waits total 255 seconds, leaving
105 seconds for startup, mail and teardown.

```sh
backup=$(mktemp -d "$HOME/.config/bookker/preflight-unit-backup.XXXXXX")
install -d -m 0700 "$backup/system" "$backup/user" "$HOME/.config/systemd/user"
for unit in bookker-parking.service bookker-parking.timer; do
  if [ -f "/etc/systemd/system/$unit" ]; then
    install -m 0644 "/etc/systemd/system/$unit" "$backup/system/$unit"
  fi
done
for unit in bookker-keepalive.service bookker-keepalive.timer; do
  if [ -f "$HOME/.config/systemd/user/$unit" ]; then
    install -m 0644 "$HOME/.config/systemd/user/$unit" "$backup/user/$unit"
  fi
done
sudo install -m 0644 deploy/bookker-parking.service /etc/systemd/system/bookker-parking.service
sudo install -m 0644 "$release_units/bookker-parking.timer" /etc/systemd/system/bookker-parking.timer
install -m 0644 deploy/user/bookker-keepalive.service "$HOME/.config/systemd/user/"
sudo systemd-analyze verify /etc/systemd/system/bookker-parking.{service,timer}
systemd-analyze --user verify "$HOME/.config/systemd/user/bookker-keepalive.service"
sudo systemctl daemon-reload
systemctl --user daemon-reload
sudo systemctl try-restart bookker-parking.timer
```

The production system unit runs as `marcos`. Its start hook connects to
`/run/user/$(id -u)/bus`, remembers whether the user timer was active, then
stops the timer and any running keepalive service. The user unit gives
termination two seconds before the manager kills the control group. The
runtime directory fences out new visits through release cleanup. The worker
holds the keepalive lock and the session-write lock while it warms up and
books. Phone renewal can install a verified session once the write lock is
free, within its existing deadline. If another process holds either lock, the
worker waits for it for up to 30 seconds, and never past 15 seconds before
release. A surviving keepalive check yields at its next checkpoint, and a phone
renewal holds the write lock only while saving. If the lock is still held, the
worker reports a guard error and exits before opening its browser. The
stop hook restores prior timer activity on success or failure. These hooks
preserve timer enablement.

Verify the user bus from a transient system service running as `marcos`.

```sh
marcos_runtime="/run/user/$(id -u marcos)"
sudo systemd-run --wait --pipe --collect -p User=marcos -p Group=marcos -p NoNewPrivileges=yes \
  /usr/bin/env "XDG_RUNTIME_DIR=$marcos_runtime" "DBUS_SESSION_BUS_ADDRESS=unix:path=$marcos_runtime/bus" \
  /usr/bin/systemctl --user show -p LoadState -p ActiveState bookker-keepalive.{service,timer}
```

After [the notification test](#never-signing-in-at-dawn) records relay
acceptance, install the slower calendar. The retry service, matching timeout
and release guard must already be in place. `try-restart` reapplies each timer
only if active. For a first installation, explicitly enable and start the user
timer with `systemctl --user enable --now bookker-keepalive.timer` after
these gates. The production booking timer's enablement is an operator setting.

```sh
install -m 0644 "$release_units/bookker-keepalive.timer" "$HOME/.config/systemd/user/"
systemd-analyze --user verify "$HOME/.config/systemd/user"/bookker-keepalive.{service,timer}
systemctl --user daemon-reload
systemctl --user try-restart bookker-keepalive.timer
rm "$release_units/"bookker-{parking,keepalive}.timer
rmdir "$release_units"
```

The generated timer has five starts in a normal week. systemd 257.13 reported
these next fires from midnight Monday 2026-11-30 in Madrid:

| Madrid | UTC |
| --- | --- |
| Mon 2026-11-30 19:00 CET | 18:00 |
| Tue 2026-12-01 06:00 CET | 05:00 |
| Wed 2026-12-02 19:00 CET | 18:00 |
| Thu 2026-12-03 06:00 CET | 05:00 |
| Sun 2026-12-06 12:00 CET | 11:00 |

The generator subtracts each offset from the UTC release instant and handles
Madrid's last-Sunday spring and autumn transitions. A skipped release time has
no preflights. The timer shares one oneshot across all calendar entries, so
coincident checks produce one visit. It skips timer downtime. A wake delayed
by system suspend can run after resume. Keepalive skips a visit if it could
overlap the warm-up or if the production service still owns the release.
Regenerate both schedules and recheck transition dates if Madrid's DST rules
change.

Inspect the next fires, release hook outcomes and last check.

```sh
systemctl list-timers --all bookker-parking.timer
systemctl --user list-timers --all bookker-keepalive.timer
systemctl show bookker-parking.service -p ActiveState -p Result -p ExecMainStatus -p MainPID
systemctl --user show bookker-keepalive.service -p ActiveState -p Result -p TimeoutStartUSec
journalctl -u bookker-parking.service -n 40 --no-pager -o cat
journalctl --user -u bookker-keepalive.service -n 20 --no-pager -o cat
pgrep -af '[p]arking_release.py run'
```

Between runs `MainPID=0` and `pgrep` produces no matches. `wake` records actual
process entry, the number of requests and the `mode`. In direct mode `resolved`
records the identifiers found during warm-up, `prepared` marks the end of
warm-up, `release_open` the release instant, `burst_dispatch` the instant every
reservation was posted, `burst_returned` the answers with `dispatch_spread_ms`
and `burst_ms`, and `readback` how many Bookker then listed. In the browser
fallback every line carries its `attempt` number instead, with `date_dispatch`
and `refresh_dispatch` per attempt. `form_refresh_dispatch` appears if the warmed calendar still has a
stale horizon and the worker reloads it once in the same browser context.
The exit line adds the request count, a count of `outcomes`, `floors_tried`,
the `confirmed` requests, the one `kept`, the `released` duplicates and the
`receipt` filename. Read `batch_spread_ms` to see how tightly each batch left
the host: it was 11.8 ms for a batch of seven in the live run, and a much larger
spread means the host was starved at the release instant. Subtract the planned
wake offset of −60000 ms from the `wake` offset to measure worker startup
delay, and compare `burst_dispatch` with `burst_returned` for Bookker's own
answer time. Which slot any particular request wins depends on Bookker.

A cutoff before the first request reports `missed`. The per-request abort ceiling
is two seconds, so a request that never answers cannot hold up the next batch,
and anything it may have created is still found by the readback.

For `uncertain`, keep `<target>.burst.json` and `<target>.burst-result.json`
under `/var/lib/bookker-parking/` and check that target with
`parking_release.py bookings`. The worker exits `uncertain` when Bookker accepted
a request but does not list the reservation, and keeps both files for review.
`error` and `uncertain` produce a failed oneshot result.
If Bookker asks for sign-in during readback, the worker also logs
`expiry_alert` and uses the normal one-alert-per-session policy.

## Live test on one chosen release

`live-test` runs the same worker against one operator-chosen release instant
without touching `PRODUCTION`, so the recurring timer stays disabled. The target
parking date is still the release date plus seven calendar days. Pick a release
the floor is likely to be empty for, so every attempt can win a space and the
duplicate reconciliation actually runs. Without `--confirm` the attempts stop at
the reviewed form and submit nothing.

`--state-dir` must be the directory that holds `session.json`, normally the
production state directory. This test's intents are keyed by its own target
date, so they do not collide with a production run.

`live-test` refuses an instant whose parking date falls on a Saturday or
Sunday unless `--allow-weekend` is passed: the 2026-12-05 test below parked
on Saturday 2026-12-12, and the desk follow-up added afterwards booked a desk
for that Saturday too. Every real run also books the desk, so cancel both
afterwards if the date is not wanted.

The worked example below is that Saturday 2026-12-05 test: a 07:00:00
Madrid release on NEWTON / Parking Superficie C, targeting Saturday 2026-12-12,
submitting for real and keeping one reservation. Replace the instant and
location for any other release, and add `--allow-weekend` only on purpose.

Print the instants first and check them against Bookker's real release time.

```sh
cd /home/marcos/workspace/code/bookkerBot
sudo -u marcos .venv/bin/python -B parking_release.py live-test --plan --confirm \
  --at 2026-12-05T07:00:00 --building NEWTON --floor 'Parking Superficie C' \
  --fallback-floor 'Parking Torres Quevedo' \
  --state-dir /var/lib/bookker-parking
```

```json
{"event": "live_test_plan", "requests": 10, "mode": "direct",
 "wake_at": "2026-12-05T06:59:00+01:00", "release_at": "2026-12-05T07:00:00+01:00",
 "close_at": "2026-12-05T07:01:00+01:00", "target_date": "2026-12-12",
 "submits": true, "keep_duplicates": false}
```

Confirm the saved session is valid first, because an expired session exits as
`auth_required` without posting anything.

```sh
systemctl --user start bookker-keepalive.service
journalctl --user -u bookker-keepalive.service -n 5 --no-pager -o cat
```

The worker has to be running before the release instant, so a one-shot user
timer wakes it a few seconds after the printed `wake_at`. Starting before the
warm-up window opens exits `missed`, so the timer fires at 06:59:05 for a
06:59:00 wake.
[`bookker-livetest.service`](user/bookker-livetest.service) carries the instant
and location in its `ExecStart`, and
[`bookker-livetest.timer`](user/bookker-livetest.timer) carries the matching
`OnCalendar`. Edit both together for a different release. The service stops the
keepalive timer while it runs, so the session check cannot open an eleventh
browser at the release instant, and starts it again on exit. It reads no
`/etc/bookker-parking.env`, so an expired session logs `expiry_alert` with
`unconfigured` instead of sending mail. Lingering is already enabled, so the
timer fires without an active login.

```sh
cd /home/marcos/workspace/code/bookkerBot
systemd-analyze verify deploy/user/bookker-livetest.service
systemd-analyze calendar --iterations=1 'Sat 2026-12-05 06:59:05 Europe/Madrid'
install -m 0644 deploy/user/bookker-livetest.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bookker-livetest.timer
systemctl --user list-timers --all bookker-livetest.timer
```

Starting the service by hand outside its window checks the unit's paths and
arguments without opening a browser: it exits `missed` with status 0.

```sh
systemctl --user start bookker-livetest.service
journalctl --user -u bookker-livetest.service -n 10 --no-pager -o cat
```

To call the test off, disable the timer before the release instant.

```sh
systemctl --user disable --now bookker-livetest.timer
```

Read the result afterwards and check the kept reservation in Bookker. Read
`dispatch_spread_ms` for how tightly the requests left the host and
`burst_ms` for Bookker's own answer time. `duplicates_observed` and each
`duplicate_released` line show what the worker deleted, and
`<target>.burst-result.json` holds the per-request detail including the slot
names and Bookker's answer for anything refused. Add `--keep-duplicates`
instead if you would rather inspect every accepted reservation and remove the
extras yourself with `parking_release.py cancel --booking <id> --confirm`.

```sh
journalctl --user -u bookker-livetest.service -n 200 --no-pager -o cat
ls -l /var/lib/bookker-parking/
systemctl --user disable bookker-livetest.timer
```

Remove this test's intents and cancellation claims once Bookings matches the
expected single reservation. Superficie C offered 07:00-14:00 and 14:00-23:00 on
2026-11-21, and this test is the first check of what it offers on another
Saturday. If Bookker shows a different shift layout, the attempts exit as
`unavailable` without submitting rather than booking a partial day.

## Disable and roll back

To roll back preflights, use the saved unit directory and the prior deployed
checkout revision. Do this outside the release window. The commands below
apply when both timers and services existed before the change. Set `backup`
to the directory created during installation.

```sh
systemctl --user stop bookker-keepalive.service
sudo install -m 0644 "$backup/system"/bookker-parking.{service,timer} /etc/systemd/system/
install -m 0644 "$backup/user"/bookker-keepalive.{service,timer} "$HOME/.config/systemd/user/"
sudo systemctl daemon-reload
systemctl --user daemon-reload
sudo systemctl try-restart bookker-parking.timer
systemctl --user try-restart bookker-keepalive.timer
```

For a first installation, remove the newly added files in place of restoring
a backup. If you enabled the new user timer, stop and disable it first with
`systemctl --user disable --now bookker-keepalive.timer`. Keep the phone's mail
settings available for the restored service.

To decommission scheduled parking, use these commands.

```sh
sudo systemctl disable --now bookker-parking.timer
sudo systemctl stop bookker-parking.service
sudo rm /etc/systemd/system/bookker-parking.{timer,service}
sudo systemctl daemon-reload
```

To unpublish renewal, run `sudo ./scripts/25-serve-app.sh --off 8765` in the
server configuration checkout. Then remove its socket and service. Remove the
explicit nftables include if you added one for this service. A wildcard include
can stay in place.

```sh
sudo systemctl disable --now bookker-renewal.socket
sudo systemctl stop bookker-renewal.service
sudo rm /etc/systemd/system/bookker-renewal.{socket,service}
sudo systemctl daemon-reload
sudoedit /etc/nftables.conf
sudo rm /etc/nftables.d/bookker-renewal.nft
sudo nft delete table inet bookker_renewal
```

Keep `/var/lib/bookker-parking/` private so a later install can reconcile old
intents and pick up the existing session. Use `parking_release.py bookings` and
`cancel --booking <id> --confirm` for a separately authorized cancellation.

## Offline evidence

```sh
make offline-tests offline-release-trace
python3 -B parking_release.py timer --preflight
python3 -B parking_release.py timer --example
python3 -B parking_release.py live-test --plan --at 2026-12-05T07:00:00 \
  --building NEWTON --floor 'Parking Superficie C' \
  --fallback-floor 'Parking Torres Quevedo' --state-dir /var/lib/bookker-parking
systemd-analyze calendar --base-time='2026-11-22 22:00:00 UTC' \
  'Wed,Sun *-*-* 23:59:30 Europe/Madrid'
```

The example policy schedules Monday and Thursday at 00:00:30 Madrid. The
calendar's next wake in that example is Sunday 2026-11-22 at 23:59:30 CET
(22:59:30 UTC), for Monday's release and a target of 2026-11-30.

The preflight fixtures ask systemd for elapsed times across both transitions,
including spring's skipped release and autumn's repeated hour. They also
exercise calendar regeneration, the previous-week anchor, coincident checks
and Sunday maintenance with releases disabled. An offline sweep at 15-minute
release intervals matched all 384 cases across the 2026 and 2027 transitions.
The release guard fixture
executes the production hooks with a fake user manager and interrupts a
disposable keepalive process during a visit and during backoff. It confirms
the release can warm up within five seconds, rejects competing check and
session-write lock acquisitions, and restores timer activity after both
worker outcomes. The retry fixture advances a fake clock through two
60-second waits and checks renewal, interruption and redacted exhaustion.
The role sandbox blocked the user bus and offline unit verification. The host
verifier accepted the candidate production service and the candidate user
service and timer. The host user manager responded to the status probe. A
transient system-service probe as `marcos` requires administrator
authentication, so live hook verification remains open. The existing
production booking timer is enabled and active, and the candidate units have
yet to be installed.

`test_parking_api` covers the direct path offline with a synthetic Bookker: the
whole-day window reproduces the exact millisecond pair Bookker's own web app
sent for 2026-12-07 and holds 07:00-23:00 local across both Madrid transitions;
the create body is asserted field by field against the app's `createManual`
shape; refusals arriving as HTTP 200 with `4036` or `4030` are classified
without ever being mistaken for success; a clean answer that Bookker does not
then list stays `unknown`; the `rangeEndDate` exclusivity is asserted on every
readback. Orchestration cases cover ten requests posted in one turn with four
accepted and three deleted, an existing reservation stopping the run before any
post, every request refused by quota, a failed deletion reporting
`duplicates_pending`, `--keep-duplicates`, a dry run that reads availability on
every floor and posts nothing, and a wake outside the window. Two cases cover
the floor fallback: a full floor falling through to the next one, and a won slot
never reaching it. Three more drive the real `run` entry point for an expired
session, a kept reservation and a second worker standing down on the same target
date, and three cover the `bookings` and `cancel` commands, including that a
preview never opens Bookker. The fixture asserts the journal never contains the
access token, the CSRF token or a space name.

Live findings from 2026-11-30 on this account, which fixtures cannot show.
Warm-up resolved all 28 slots and every identifier in under four seconds, and
`release_open` landed 0.28-0.31 ms after the release instant. An unbatched run
of ten left the host within 15.8 ms with all answers back in 262.8 ms, and eight
were accepted and listed despite the 20-hour daily cap. A batched run of seven,
preferring slots `08`-`12`, left within 11.8 ms with all answers back in
192.4 ms: `08`, `09` and `14` were accepted, `10`-`13` came back
`4001-RESOURCE_ALREADY_HAS_BOOKING` because other people held them, no further
batch was needed, `08` was kept and the other two deleted in about 420 ms each.
A single create answers in roughly 150 ms. The worker exited `confirmed` 1.2 s
after the release instant.

The phone fixture runs the renewal entry point, dispatches HTTP requests
through the production handler and substitutes a local identity provider and
synthetic browser contexts. It verifies link previews, identity checks on the
viewer, cancellation, timeout, invalid candidates, mode-`0600` replacement,
viewer substitution and browser cleanup. The candidate session is validated by
the API call the app itself makes rather than by a rendered view: a state that
can still authenticate one is good, a state that cannot is sent back for
sign-in. The scheduled entry point sends a
synthetic Gmail message once per expired state, suppresses the second alert,
and picks up the newly installed state on its next run. Real relay delivery,
Android MFA, host activation and live Bookker submission are operator checks.

The Debian 13 `systemd-analyze calendar` check ran offline. The controller
recorded both required checks passing with exit code 0 at
`654fb940e51553f7637ff41c1e86a8a22791ba29`.

- `offline-tests` ran `/usr/bin/python3 -B -m unittest discover`.
- `offline-systemd-units` ran `systemd-analyze verify` for
  `bookker-parking.service`, `bookker-renewal.socket`, `bookker-renewal.service`
  and the worker-generated example timer in a disposable Debian 13 root.
  The fixture supplied the host unit dependencies and executables at the
  configured paths, including `/usr/sbin/nft` and
  `/home/marcos/workspace/code/bookkerBot/.venv/bin/python`.

The earlier disposable-root verification used systemd 257.13. A separate
attempt in the implementation sandbox stopped during working-directory setup
with `Read-only file system`. Installation, startup and the unit, firewall and
Tailscale checks on the target host are operator steps.
