"""Version-controlled release policy shared by the worker and timer generator."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from parking_booking import MADRID

ZONE = ZoneInfo(MADRID)
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WARMUP = timedelta(seconds=60)
# Every concurrent attempt warms its own browser and session, so the wake moves
# earlier as the fan-out grows. One attempt keeps the original 60-second warm-up.
ATTEMPT_WARMUP = timedelta(seconds=12)
LATE_START = timedelta(seconds=60)
# Direct API requests all leave one warmed page, so only the browser fallback
# needs a browser per attempt and the cap that comes with it.
MAX_FANOUT = 40
MAX_BROWSER_FANOUT = 10
DEFAULT_FANOUT = 40
DEFAULT_BATCH = 7
# Slot numbers to ask for first, in this order. The rest follow ascending.
PREFERRED_SLOTS = (8, 9, 10, 11, 12)


@dataclass(frozen=True)
class Occurrence:
    release: datetime  # UTC, so elapsed time never depends on a DST fold
    warmup: timedelta = WARMUP

    @property
    def wake(self):
        return self.release - self.warmup

    @property
    def close(self):
        return self.release + LATE_START

    @property
    def target(self):
        return self.release.astimezone(ZONE).date() + timedelta(days=7)


@dataclass(frozen=True)
class Schedule:
    release_time: time | None
    parking_weekdays: tuple[int, ...]  # Monday=0, Sunday=6
    building: str | None
    floor: str | None
    fanout: int = DEFAULT_FANOUT  # total requests, one per parking slot
    direct: bool = True  # post reservations to Bookker's API instead of driving the results list
    batch: int = DEFAULT_BATCH  # requests dispatched together; batches follow with no delay
    preferred_slots: tuple[int, ...] = PREFERRED_SLOTS  # tried first, then the rest ascending

    @property
    def enabled(self):
        return bool(self.release_time is not None and self.parking_weekdays and self.building and self.floor)

    @property
    def warmup(self):
        if self.direct:
            return WARMUP  # one page resolves every identifier before release
        return max(WARMUP, ATTEMPT_WARMUP * self.fanout)

    def __post_init__(self):
        if self.release_time and (self.release_time.tzinfo or self.release_time.microsecond):
            raise ValueError("Use a Madrid wall time at whole-second precision")
        if any(day not in range(7) for day in self.parking_weekdays):
            raise ValueError("Use weekday numbers from 0 (Monday) through 6 (Sunday)")
        if self.fanout not in range(1, MAX_FANOUT + 1):
            raise ValueError(f"Use a concurrent request count from 1 through {MAX_FANOUT}")
        if not self.direct and self.fanout > MAX_BROWSER_FANOUT:
            raise ValueError(f"The browser fallback opens one browser per attempt; "
                             f"use at most {MAX_BROWSER_FANOUT}")
        if self.batch not in range(1, MAX_FANOUT + 1):
            raise ValueError(f"Use a batch size from 1 through {MAX_FANOUT}")
        if len(set(self.preferred_slots)) != len(self.preferred_slots):
            raise ValueError("List each preferred slot number once")

    def occurrence(self, release_day):
        if self.release_time is None or release_day.weekday() not in self.parking_weekdays:
            return None
        local = datetime.combine(release_day, self.release_time, ZONE).replace(fold=0)
        release = local.astimezone(timezone.utc)
        # A skipped wall time has no release. At a repeated wall time use fold 0.
        if release.astimezone(ZONE) != local:
            return None
        return Occurrence(release, self.warmup)

    def active(self, now):
        local_day = now.astimezone(ZONE).date()
        for delta in (-1, 0, 1):
            occurrence = self.occurrence(local_day + timedelta(days=delta))
            if occurrence and occurrence.wake <= now < occurrence.close:
                return occurrence
        return None

    def next_occurrence(self, now, *, horizon=15):
        """The next release at or after now, so an alert can name what is at risk."""
        local = now.astimezone(ZONE).date()
        for delta in range(horizon):
            occurrence = self.occurrence(local + timedelta(days=delta))
            if occurrence and occurrence.release >= now:
                return occurrence
        return None

    def calendars(self):
        if self.release_time is None or not self.parking_weekdays:
            return []
        reference = datetime.combine(date(2000, 1, 3), self.release_time)
        wake = reference - self.warmup
        day_delta = (wake.date() - reference.date()).days
        weekdays = sorted({(day + day_delta) % 7 for day in self.parking_weekdays})
        names = ",".join(DAY_NAMES[day] for day in weekdays)
        calendars = [f"{names} *-*-* {wake:%H:%M:%S} {MADRID}"]
        if 6 in self.parking_weekdays and day_delta == 0 and wake.time() < time(3) <= reference.time():
            # The ordinary wall wake is skipped in March and occurs one hour too
            # early in October. Add the elapsed-time wake on Madrid's transition Sundays.
            calendars.extend(f"Sun *-{month}~01..07 {wake - timedelta(hours=offset):%H:%M:%S} UTC"
                             for month, offset in (("03", 2), ("10", 1)))
        return calendars


# Production release policy. Edit parking_weekdays to the days you want parking on,
# as weekday numbers: Monday is 0 and Sunday is 6. Keep the trailing comma for a
# single day, for example (1,) for Tuesdays only. The release date and the parking
# date share the same weekday, seven days apart. Regenerate and reinstall the timer
# after any change here. fanout at DEFAULT_FANOUT asks for every slot on the floor,
# in batches of `batch`, preferring the slot numbers in preferred_slots.
PRODUCTION = Schedule(
    release_time=time(7),
    parking_weekdays=(1, 3),  # Tuesday and Thursday
    building="NEWTON",
    floor="Parking Superficie C",
)

# Fixture and timer inspection only. Worker execution always uses PRODUCTION.
EXAMPLE = Schedule(time(0, 0, 30), (0, 3), "NEWTON", "Parking Torres Quevedo", fanout=1, direct=False)
EXAMPLE_FANOUT = Schedule(time(0, 0, 30), (0, 3), "NEWTON", "Parking Torres Quevedo",
                          fanout=MAX_BROWSER_FANOUT, direct=False)


def render_timer(schedule):
    if not schedule.enabled:
        raise ValueError("Set the release time, parking weekdays, building and floor before rendering the timer")
    return "\n".join([
        "# Generated by parking_release.py timer from parking_schedule.py.",
        "[Unit]",
        "Description=Wake before Bookker parking release",
        "",
        "[Timer]",
        *(f"OnCalendar={calendar}" for calendar in schedule.calendars()),
        "AccuracySec=1us",
        "RandomizedDelaySec=0",
        "Persistent=false",
        "Unit=bookker-parking.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
