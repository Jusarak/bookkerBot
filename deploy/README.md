# Scheduled parking on Debian 13

The booking worker runs as `marcos` on the `debian-server-hk` host. It follows
the finAnalyser service convention of a oneshot, a separate calendar timer and
JSON diagnostics in journald. The booking worker opens outbound connections and
systemd owns the wake-up. One run opens one browser per concurrent attempt and
closes every Playwright context and browser before it exits. The service has a
six-minute hard limit, followed by at most five seconds for termination of its
process group. That covers the warm-up, the release window, bounded Bookings
readback after each submission and the cancellation of any duplicate.

## Phone sign-in and session keepalive

The user timer visits Bookings every 30 minutes and saves any updated session
data that Bookker issues. The browser closes after each check. A sign-in
redirect pauses further visits until a new session is saved from the phone.
The timer works independently of the parking schedule. Bookker and the
organization's identity provider control when MFA is required.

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
install -m 0644 deploy/user/bookker-* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bookker-phone.socket bookker-keepalive.timer
loginctl enable-linger "$USER"
tailscale serve --bg --https=8765 "unix:/run/user/$(id -u)/bookker-renewal.sock"
```

If Tailscale requests administrator access, run that last command with
`sudo`. With Tailscale connected on the phone, open the configured HTTPS
URL, tap **Start sign-in**, complete Bookker login and MFA, and tap
**Verify and save**. The page confirms when a fresh browser can open your
Bookings. You can run a check immediately and inspect its outcome.

```sh
systemctl --user start bookker-keepalive.service
journalctl --user -u bookker-keepalive.service -n 5 --no-pager -o cat
systemctl --user list-timers bookker-keepalive.timer
```

`active` and `refreshed` mean the check reached Bookings.
`awaiting_sign_in` and `sign_in_required` mean the phone needs to sign in, and
`sign_in_required` also carries an `alert` result for the mail it sent.
`check_failed` preserves the saved session and retries on the next timer.
To stop the checks, run `systemctl --user disable --now bookker-keepalive.timer`.

### Never signing in at dawn

Nothing has to happen at the release instant by hand. The release worker uses
the saved session, and the keepalive timer visits Bookings every 30 minutes and
stores whatever refreshed session data Bookker returns, so an actively used
session normally stays valid on its own.

The part that used to be a trap was *when* you found out it had expired. The
keepalive now sends the renewal mail the moment it first sees a sign-in
redirect, naming the next scheduled release, so the alert arrives hours or days
ahead of a 07:00 release instead of at 07:00. The alert is claimed once per
installed session, so a session that stays expired does not mail you every 30
minutes, and a renewal makes the next expiry alertable again. The journal line
carries both the check outcome and the `alert` result.

For the user timer to send mail, put the SMTP settings in
`~/.config/bookker/phone.env` alongside the renewal URL, because that unit does
not read the root-owned `/etc/bookker-parking.env`. Use
`--no-alert` to detect expiry without mailing.

```sh
systemctl --user start bookker-keepalive.service
journalctl --user -u bookker-keepalive.service -n 5 --no-pager -o cat
```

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
and fails the oneshot, so remove it by hand with `run_bookker.py cancel`. Use
`--keep-duplicates` to leave every accepted reservation in place.

Each run writes `<target>.burst-result.json` beside the intent, mode `0600`,
holding the slot names, reservation ids, per-request latency and Bookker's own
answer for anything it refused. The journal keeps counts only, so space names
and reservation ids stay out of the log.

`--browser` on `live-test`, or `direct=False` in the schedule, selects the older
path that drives the results list with one browser per attempt. It is slower and
needs far more memory; keep it only as a fallback if Bookker changes its API.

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
- `direct` stays `True` to post to Bookker's API. Set it to `False` only to fall
  back to driving the results list, which also caps `fanout` at `10`.

The checked-in policy books **Tuesdays and Thursdays** with a `07:00:00` Madrid
release. Change `parking_weekdays` for other days and regenerate the timer.
Installing and enabling the timer is still a separate, operator-run step: until
you do, nothing fires on its own.

The worker takes the target date from the intended Madrid release date plus seven calendar days,
including when the timer wakes on the previous day. Bookker's own
`parkingRule.maximumAdvance` is exactly seven days, which this matches.

In direct mode the wake is 60 elapsed seconds before release whatever the
fan-out, because one page resolves everything and one browser posts every
request. Warm-up took under four seconds in the live runs. The browser fallback
instead wakes 12 elapsed seconds per attempt, never less than 60, and needs
roughly 300-400 MB per attempt. Regenerate and reinstall the timer whenever the
wake changes, and check a dry run on the host first: it warms up and reads
release-time availability without posting anything.

```sh
sudo -u marcos .venv/bin/python -B parking_release.py run --dry-run
``` The window for starting and dispatching a submission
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
`save-session` can capture an initial session through ordinary sign-in and MFA
on a machine with a display. Move that state through a private channel and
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
For an arbitrary offered date, use the existing `run_bookker.py book` preview.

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

From the Bookker checkout, use an operator-triggered transient unit to send a
real test to Gmail. Check the notification result and Gmail inbox or spam.

```sh
sudo systemd-run --unit=bookker-notification-test --wait --pipe --collect \
  -p User=marcos -p EnvironmentFile=/etc/bookker-parking.env \
  -p RuntimeMaxSec=60s \
  /home/marcos/workspace/code/bookkerBot/.venv/bin/python -B \
  /home/marcos/workspace/code/bookkerBot/parking_release.py notification-test
journalctl -u bookker-notification-test.service -u bookker-renewal.service -n 40 --no-pager -o cat
```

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

## Install and inspect the booking timer

After editing `PRODUCTION`, generate the timer from that checkout again on each
schedule change. Review the timer and check every printed `OnCalendar` line.
With the units installed, `systemd-analyze verify` checks the actual paths and
dependencies on the host.

```sh
release_units=$(mktemp -d)
.venv/bin/python -B parking_release.py timer > "$release_units/bookker-parking.timer"
cat "$release_units/bookker-parking.timer"
sed -n 's/^OnCalendar=//p' "$release_units/bookker-parking.timer" |
  while IFS= read -r calendar; do systemd-analyze calendar --iterations=3 "$calendar"; done
sudo install -m 0644 deploy/bookker-parking.service /etc/systemd/system/bookker-parking.service
sudo install -m 0644 "$release_units/bookker-parking.timer" /etc/systemd/system/bookker-parking.timer
rm "$release_units/bookker-parking.timer"
rmdir "$release_units"
sudo systemd-analyze verify /etc/systemd/system/bookker-parking.{service,timer}
sudo systemctl daemon-reload
sudo systemctl enable --now bookker-parking.timer
sudo systemctl restart bookker-parking.timer
systemctl list-timers --all bookker-parking.timer
```

Inspect the last result and check for idle workers after the run.

```sh
systemctl show bookker-parking.service -p ActiveState -p Result -p ExecMainStatus -p MainPID
journalctl -u bookker-parking.service -n 40 --no-pager -o cat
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
`submit_dispatch` and any `final_submit_dispatch` are timestamps at the local
Playwright call in the browser fallback, where `confirmation_observed` records
the observation from reloaded Bookings and `attempt_exit` each attempt's
outcome. The exit line adds the request count, a count of `outcomes`, the
`confirmed` requests, the one `kept`, the `released` duplicates and the
`receipt` filename. In direct mode read `dispatch_spread_ms` to see how tightly
the requests left the host: it was 15.8 ms for ten requests in the live run, and
a much larger spread means the host was starved at the release instant. Subtract
the planned wake offset, −60000 ms in direct mode, from the `wake` offset to
measure worker startup delay. Subtract `submit_dispatch` from
`confirmation_observed` to measure the elapsed time to local verification,
including Bookker and UI/readback latency. The remote confirmation time and
availability of any particular space depend on Bookker.

The worker caps browser waits by the remaining release window before submission.
A cutoff before any click reports `missed`. If Bookker offers a separate
confirmation after the first click, the worker waits for its verified control
to become enabled within the same release window. Once any click could have
reached Bookker, the worker gives the Bookings readback a separate 20-second
budget, including when the release window has closed.

For `uncertain`, keep the date-keyed intent and sidecars under
`/var/lib/bookker-parking/` and check that target in Bookings. A repeated trigger
within its release window reloads Bookings to reconcile the saved selection. The
worker exits `uncertain` when the readback is inconclusive and retains the same
intent for review. `error` and `uncertain` produce a failed oneshot result.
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

The worked example below is the planned Saturday 2026-12-05 test: a 07:00:00
Madrid release on NEWTON / Parking Superficie C, targeting Saturday 2026-12-12,
submitting for real and keeping one reservation. Replace the instant and
location for any other release.

Print the instants first and check them against Bookker's real release time.

```sh
cd /home/marcos/workspace/code/bookkerBot
sudo -u marcos .venv/bin/python -B parking_release.py live-test --plan --confirm \
  --at 2026-12-05T07:00:00 --building NEWTON --floor 'Parking Superficie C' \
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
extras yourself with `run_bookker.py cancel`.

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
intents and pick up the existing session. Use the existing CLI cancellation
workflow for a separately authorized cancellation in Bookker.

## Offline evidence

```sh
make offline-parking-tests offline-release-tests offline-renewal-tests offline-release-trace
python3 -B parking_release.py timer --example
python3 -B parking_release.py live-test --plan --at 2026-12-05T00:00:30 \
  --building NEWTON --floor 'Parking Torres Quevedo' --state-dir /var/lib/bookker-parking
systemd-analyze calendar --base-time='2026-11-22 22:00:00 UTC' \
  'Wed,Sun *-*-* 23:59:30 Europe/Madrid'
```

The example schedules Monday and Thursday at 00:00:30 Madrid. The calendar's
next wake in this example is Sunday 2026-11-22 at 23:59:30 CET
(22:59:30 UTC), for Monday's release and a target of 2026-11-30. The fixture
runs `parking_release.py run` with a synthetic clock and one browser context.
The production date, shift, search and review methods wait for fixture
controls. Warm-up finished at −57000 ms. The exact-date action ran at 0 ms,
fresh search at +18 ms, and submission at +60 ms, the instant the fixture
enabled the verified control. Confirmation from reloaded Bookings and worker
exit followed at +80 ms. The fixture rejects any post-release network-idle
wait and checks that the intent exists at the click. The offsets are synthetic
and exclude real Playwright, disk and network overhead. Use journal offsets
to measure the host after deployment.

In the delayed search fixture, Bookker recreates the cached rows with identical
contents while the fresh search is in flight. The worker uses the warmed browser
to wait for the loading cycle triggered by Search for the verified date,
location and shifts. The fixture returns fresh inventory 150 ms after Search.
Submission follows at +175 ms, when the verified form becomes ready. A cached
empty message also stays gated until search completion. Reloaded Bookings
confirms the saved 07:00–23:00 selection when the record lists 07:00–14:00 and
14:00–23:00 separately.

A search dispatched 40 ms before cutoff exits as `missed` at cutoff without
an intent. A separate confirmation fixture dispatches at +70 ms, 10 ms after
the first click, when its control becomes enabled. The durable final
confirmation claim exists at the click. The expiry-on-readback fixture keeps
the intent and returns `uncertain` with a failing exit status, sending one
synthetic alert across two attempts.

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
`duplicates_pending`, `--keep-duplicates`, a dry run that reads availability and
posts nothing, and a wake outside the window. The fixture also asserts the
journal never contains the access token, the CSRF token or a space name.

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

The concurrent fixture runs `parking_release.py run` with a ten-attempt example
schedule, one synthetic browser and clock per attempt, and a synthetic
cancellation transport. Each attempt blocks at a barrier after its release gate,
so the fixture fails unless all ten reach the release instant at the same time.
Replacing the coordinator with a sequential loop fails six of its seven cases
and takes 120 seconds instead of 0.5. In the fixture all ten attempts recorded `date_dispatch` at 0 ms
and `submit_dispatch` at +58 ms, saved ten distinct spaces to ten
`attempt-NN.intent.json` files, and verified their own reservation from a
reloaded Bookings list that also contained the other nine. The worker then kept
attempt `0` and released the other nine. Other cases cover a floor with fewer
spaces than attempts, Bookker accepting only one attempt, a duplicate whose
cancellation stays unverified and fails the oneshot, `--keep-duplicates`, and an
expired session that alerts once for the whole fan-out. The offsets are
synthetic; real browser, disk and network overhead and the actual spread between
attempts can only be read from the host journal.

The phone fixture runs the renewal entry point, dispatches HTTP requests
through the production handler and substitutes a local identity provider and
synthetic browser contexts. It verifies link previews, identity checks on the
viewer, cancellation, timeout, invalid candidates, mode-`0600` replacement,
viewer substitution and browser cleanup. The scheduled entry point sends a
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
