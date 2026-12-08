"""Version-controlled release policy shared by the worker and timer generator."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from bookker_common import MADRID

ZONE = ZoneInfo(MADRID)
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WARMUP = timedelta(seconds=60)
LATE_START = timedelta(seconds=60)
PREFLIGHT_OFFSETS = (timedelta(hours=12), timedelta(hours=1))
MAINTENANCE = time(12)
# Every request leaves one warmed page, so the fan-out costs no extra warm-up.
MAX_FANOUT = 40
DEFAULT_FANOUT = 40
DEFAULT_BATCH = 7
# Slot numbers to ask for first, in this order. The rest follow ascending.
PREFERRED_SLOTS = (8, 9, 10, 11, 12)
# Floors to fall back to, in order, when every slot on the floor above is taken.
FALLBACK_FLOORS = ("Parking Torres Quevedo",)


@dataclass(frozen=True)
class Occurrence:
    release: datetime  # UTC, so elapsed time never depends on a DST fold

    @property
    def wake(self):
        return self.release - WARMUP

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
    batch: int = DEFAULT_BATCH  # requests dispatched together; batches follow with no delay
    preferred_slots: tuple[int, ...] = PREFERRED_SLOTS  # tried first, then the rest ascending
    fallback_floors: tuple[str, ...] = FALLBACK_FLOORS  # tried only once the floor above is full

    @property
    def floors(self):
        """Every floor to try, best first."""
        return (self.floor, *self.fallback_floors) if self.floor else ()

    @property
    def enabled(self):
        return bool(self.release_time is not None and self.parking_weekdays and self.building and self.floor)

    def __post_init__(self):
        if self.release_time and (self.release_time.tzinfo or self.release_time.microsecond):
            raise ValueError("Use a Madrid wall time at whole-second precision")
        if any(day not in range(7) for day in self.parking_weekdays):
            raise ValueError("Use weekday numbers from 0 (Monday) through 6 (Sunday)")
        if self.fanout not in range(1, MAX_FANOUT + 1):
            raise ValueError(f"Use a concurrent request count from 1 through {MAX_FANOUT}")
        if self.batch not in range(1, MAX_FANOUT + 1):
            raise ValueError(f"Use a batch size from 1 through {MAX_FANOUT}")
        if len(set(self.preferred_slots)) != len(self.preferred_slots):
            raise ValueError("List each preferred slot number once")
        if len(set(self.floors)) != len(self.floors):
            raise ValueError("List each floor once, and not the primary floor as its own fallback")

    def occurrence(self, release_day):
        if self.release_time is None or release_day.weekday() not in self.parking_weekdays:
            return None
        local = datetime.combine(release_day, self.release_time, ZONE).replace(fold=0)
        release = local.astimezone(timezone.utc)
        # A skipped wall time has no release. At a repeated wall time use fold 0.
        if release.astimezone(ZONE) != local:
            return None
        return Occurrence(release)

    def active(self, now):
        local_day = now.astimezone(ZONE).date()
        for delta in (-1, 0, 1):
            occurrence = self.occurrence(local_day + timedelta(days=delta))
            if occurrence and occurrence.wake <= now < occurrence.close:
                return occurrence
        return None

    def next_occurrence(self, now, *, horizon=15):
        """The next release at or after now, so an alert can name what is at risk."""
        if not self.enabled:
            return None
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
        wake = reference - WARMUP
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

    def preflight_calendars(self):
        # Every day, release or not: a session left alone for several days died
        # unnoticed (2026-12-07), so check daily and alert as early as possible.
        calendars = {f"*-*-* {MAINTENANCE:%H:%M:%S} {MADRID}"}
        if not self.enabled:
            return sorted(calendars)
        monday = date(2026, 1, 5)  # Reference week away from DST changes.
        for day in set(self.parking_weekdays):
            ordinary = self.occurrence(monday + timedelta(days=day))
            for offset in PREFLIGHT_OFFSETS:
                local = (ordinary.release - offset).astimezone(ZONE)
                exceptions = self._sunday_preflight_exceptions(local, offset) if day == 6 else []
                if exceptions:
                    calendars.update(exceptions)
                elif local.time() != MAINTENANCE:  # The daily check already fires then.
                    calendars.add(f"{DAY_NAMES[local.weekday()]} *-*-* {local:%H:%M:%S} {MADRID}")
        return sorted(calendars)

    def _sunday_preflight_exceptions(self, ordinary, offset):
        # The transition rules put the last Sunday of March and October in
        # 25..31, and the Saturday before it in 24..30. Use UTC for exceptional
        # instants to select one side of the repeated hour.
        exceptional = []
        needs_exceptions = False
        for sunday in (date(2026, 3, 29), date(2026, 10, 25)):
            occurrence = self.occurrence(sunday)
            if occurrence is None:
                needs_exceptions = True
                continue
            check = occurrence.release - offset
            local = check.astimezone(ZONE)
            if (local.weekday(), local.time()) != (ordinary.weekday(), ordinary.time()) or (
                local.replace(fold=1).utcoffset() != local.replace(fold=0).utcoffset()
            ):
                needs_exceptions = True
            days = "25..31" if check.weekday() == 6 else "24..30"
            exceptional.append(f"{DAY_NAMES[check.weekday()]} *-{sunday:%m}-{days} {check:%H:%M:%S} UTC")
        if not needs_exceptions:
            return []
        weekday = DAY_NAMES[ordinary.weekday()]
        clock = f"{ordinary:%H:%M:%S} {MADRID}"
        ordinary_days = "01..24" if ordinary.weekday() == 6 else "01..23,31"
        return [
            f"{weekday} *-01,02,04..09,11,12-* {clock}",
            f"{weekday} *-03,10-{ordinary_days} {clock}",
            *exceptional,
        ]


# Production release policy. Edit parking_weekdays to the days you want parking on,
# as weekday numbers: Monday is 0 and Sunday is 6. Keep the trailing comma for a
# single day, for example (1,) for Tuesdays only. The release date and the parking
# date share the same weekday, seven days apart. Regenerate and reinstall the timer
# after any change here. fanout at DEFAULT_FANOUT asks for every slot on the floor,
# in batches of `batch`, preferring the slot numbers in preferred_slots.
PRODUCTION = Schedule(
    release_time=time(7),
    parking_weekdays=(1, 2, 3),  # Tuesday, Wednesday and Thursday
    building="NEWTON",
    floor="Parking Superficie C",
)

# Fixture and timer inspection only. Worker execution always uses PRODUCTION.
EXAMPLE = Schedule(time(0, 0, 30), (0, 3), "NEWTON", "Parking Torres Quevedo",
                   fanout=1, fallback_floors=())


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


def render_preflight_timer(schedule):
    return "\n".join([
        "# Generated by parking_release.py timer --preflight from parking_schedule.py.",
        "[Unit]",
        "Description=Check the Bookker session daily and before releases",
        "",
        "[Timer]",
        *(f"OnCalendar={calendar}" for calendar in schedule.preflight_calendars()),
        "AccuracySec=1s",
        "Persistent=false",
        "DeferReactivation=yes",
        "Unit=bookker-keepalive.service",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
