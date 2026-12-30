"""CronSchedule wraps cronsim; these tests pin the behaviors that are easy to
get silently wrong — at-or-before boundary semantics, and DST transitions.

The DST cases assert exact instants on purpose. If a future cronsim upgrade
changes any of them, this suite fails in CI rather than at 2am.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from thump.schedule import CronSchedule, ScheduleError

UTC = ZoneInfo("UTC")
NY = ZoneInfo("America/New_York")


def test_parse_rejects_a_malformed_expression():
    with pytest.raises(ScheduleError):
        CronSchedule.parse("not a cron", UTC)


def test_parse_rejects_an_impossible_date():
    # February 30th never occurs; cronsim rejects it at parse time.
    with pytest.raises(ScheduleError):
        CronSchedule.parse("0 0 30 2 *", UTC)


def test_parse_accepts_a_valid_expression():
    s = CronSchedule.parse("0 2 * * *", UTC)
    assert s.expr == "0 2 * * *"
    assert s.tz is UTC


def test_prev_includes_an_instant_exactly_on_an_occurrence():
    # THE boundary case: cronsim's reverse iterator is strictly-before, so a
    # naive implementation returns the PREVIOUS day here.
    s = CronSchedule.parse("0 2 * * *", UTC)
    got = s.prev_at_or_before(datetime(2026, 7, 15, 2, 0, tzinfo=UTC))
    assert got == datetime(2026, 7, 15, 2, 0, tzinfo=UTC)


def test_prev_returns_the_same_days_occurrence_just_after_it():
    s = CronSchedule.parse("0 2 * * *", UTC)
    got = s.prev_at_or_before(datetime(2026, 7, 15, 2, 0, 30, tzinfo=UTC))
    assert got == datetime(2026, 7, 15, 2, 0, tzinfo=UTC)


def test_prev_returns_the_previous_days_occurrence_just_before_it():
    s = CronSchedule.parse("0 2 * * *", UTC)
    got = s.prev_at_or_before(datetime(2026, 7, 15, 1, 59, tzinfo=UTC))
    assert got == datetime(2026, 7, 14, 2, 0, tzinfo=UTC)


def test_prev_returns_none_when_no_occurrence_precedes_the_instant():
    # Walking backwards from the dawn of the calendar, cronsim runs off the
    # end of datetime and raises OverflowError (NOT StopIteration). The
    # wrapper must absorb it and return None rather than let it reach the
    # evaluator. Unreachable with real timestamps; guarded because the
    # evaluator's purity contract forbids surprise exceptions.
    s = CronSchedule.parse("0 2 * * *", UTC)
    assert s.prev_at_or_before(datetime(1, 1, 1, 0, 1, tzinfo=UTC)) is None


def test_prev_returns_tz_aware_utc_even_for_a_local_schedule():
    s = CronSchedule.parse("0 2 * * *", NY)
    got = s.prev_at_or_before(datetime(2026, 7, 15, 12, 0, tzinfo=UTC))
    assert got is not None
    assert got.tzinfo is UTC
    # 02:00 EDT on 2026-07-15 is 06:00 UTC.
    assert got == datetime(2026, 7, 15, 6, 0, tzinfo=UTC)


def test_prev_skips_the_weekend_for_a_weekday_only_schedule():
    # Sunday 2026-07-19; the last weekday occurrence is Friday the 17th.
    s = CronSchedule.parse("0 2 * * 1-5", UTC)
    got = s.prev_at_or_before(datetime(2026, 7, 19, 12, 0, tzinfo=UTC))
    assert got == datetime(2026, 7, 17, 2, 0, tzinfo=UTC)


# --- DST pinning ----------------------------------------------------------

def test_spring_forward_shifts_the_missing_0200_to_0300():
    # 2025-03-09 02:00 does not exist in New York. cronsim does not skip the
    # day; it yields 03:00 -04:00 == 07:00 UTC.
    s = CronSchedule.parse("0 2 * * *", NY)
    got = s.prev_at_or_before(datetime(2025, 3, 9, 12, 0, tzinfo=UTC))
    assert got == datetime(2025, 3, 9, 7, 0, tzinfo=UTC)


def test_fall_back_0200_is_unambiguous_and_occurs_once():
    # 02:00 is NOT in the repeated hour: at 02:00 EDT the clock jumps back to
    # 01:00 EST, so 01:00-01:59 repeats and 02:00 happens exactly once.
    s = CronSchedule.parse("0 2 * * *", NY)
    got = s.prev_at_or_before(datetime(2025, 11, 2, 12, 0, tzinfo=UTC))
    assert got == datetime(2025, 11, 2, 7, 0, tzinfo=UTC)


def test_fall_back_repeated_hour_fires_once_at_the_first_instant():
    # 01:00 IS in the repeated hour. cronsim fires it once, at the first
    # (pre-transition, EDT) instant — matching Vixie cron.
    s = CronSchedule.parse("0 1 * * *", NY)
    got = s.prev_at_or_before(datetime(2025, 11, 2, 12, 0, tzinfo=UTC))
    assert got == datetime(2025, 11, 2, 5, 0, tzinfo=UTC)


def test_both_repeated_hours_count_for_an_hourly_job():
    # A 25-hour day has 25 occurrences. cronsim's reverse iterator resolves both
    # 01:00 to the first one, which once hid a missed ping for up to an hour.
    s = CronSchedule.parse("0 * * * *", NY)
    for minute, hour in ((5, 5), (59, 5), (0, 6), (30, 6), (0, 7)):
        at = datetime(2025, 11, 2, hour, minute, tzinfo=UTC)
        assert s.prev_at_or_before(at) == at.replace(minute=0)


def test_a_job_in_the_repeated_hour_is_found_during_the_second_one():
    # 01:30 fired at 05:30 UTC. At 06:10 the clock says 01:10 again.
    s = CronSchedule.parse("30 1 * * *", NY)
    got = s.prev_at_or_before(datetime(2025, 11, 2, 6, 10, tzinfo=UTC))
    assert got == datetime(2025, 11, 2, 5, 30, tzinfo=UTC)


@pytest.mark.parametrize("expr", ["*/20 * * * *", "*/20 1 * * *", "15 */2 * * *"])
@pytest.mark.parametrize("zone", ["America/New_York", "Europe/London", "America/Havana", "Australia/Lord_Howe"])
def test_prev_agrees_with_reading_the_clock_every_minute(zone, expr):
    # The last second of the first hour used to name an occurrence yet to come.
    s = CronSchedule.parse(expr, ZoneInfo(zone))
    minutes, hours = expr.split()[:2]

    def due(at):
        local = at.astimezone(s.tz)
        hour = {"*": True, "1": local.hour == 1, "*/2": local.hour % 2 == 0}[hours]
        return hour and (local.minute % 20 == 0 if minutes == "*/20" else local.minute == 15)

    for start in (datetime(2026, 3, 8), datetime(2026, 3, 29), datetime(2026, 4, 4),
                  datetime(2026, 10, 3), datetime(2026, 10, 25), datetime(2026, 11, 1)):
        last = None
        at = start.replace(tzinfo=UTC) - timedelta(days=1)
        for _ in range(2 * 24 * 60):
            if due(at):
                last = at
            if last is not None and at >= start.replace(tzinfo=UTC):
                assert s.prev_at_or_before(at) == last
                assert s.prev_at_or_before(at + timedelta(seconds=59.5)) == last
            at += timedelta(minutes=1)


def test_prev_rejects_a_naive_datetime():
    # The interval path raises TypeError on a naive `now`; the cron path must
    # not be quieter about it. Without this guard, astimezone() silently
    # reinterprets a naive datetime as system-local time and the check reports
    # `up` off a wrong instant — a fail-OPEN in a project that fails loud.
    s = CronSchedule.parse("0 2 * * *", UTC)
    with pytest.raises(ValueError):
        s.prev_at_or_before(datetime(2026, 7, 15, 2, 0))
