"""Zone-rule probes for the quota reset time.

tests/test_quota_rollover.py pins the reset for a handful of instants. These
probes sweep a whole year over zones with awkward rules (DST at midnight,
half-hour offsets, 30-minute DST) and pin the 23/25-hour DST days, so a reset
computed from a fixed UTC offset instead of the system zone rules fails.
"""

import time
from datetime import UTC, datetime, timedelta

import pytest

from lisan.tools.enrichment import next_quota_reset

ZONES = [
    "America/Los_Angeles",
    "UTC",
    "America/Havana",
    "Pacific/Auckland",
    "Australia/Lord_Howe",
    "Asia/Kolkata",
    "Europe/London",
    "America/St_Johns",
]


@pytest.fixture
def use_zone(monkeypatch):
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.delenv("TZ", raising=False)
    time.tzset()


@pytest.mark.parametrize("zone", ZONES)
def test_reset_is_the_next_local_day_just_after_midnight_all_year(zone, use_zone):
    use_zone(zone)
    start = datetime(2026, 1, 1, 0, 0).astimezone()
    for day in range(365):
        for hour in (0, 3, 12, 23):
            decision = (start + timedelta(days=day, hours=hour)).astimezone()
            reset = next_quota_reset(decision)
            local = reset.astimezone()
            assert reset > decision.astimezone(UTC), (zone, decision)
            assert reset - decision.astimezone(UTC) <= timedelta(hours=26, minutes=2), (zone, decision, reset)
            midnight = datetime.combine(decision.date() + timedelta(days=1), datetime.min.time())
            if midnight.astimezone().replace(tzinfo=None) != midnight:
                # Local midnight does not exist (DST starts at 00:00, e.g. Havana).
                # Which side of the gap the platform picks differs by Python
                # version, so only the bounds above are asserted for that day.
                continue
            assert local.date() == decision.date() + timedelta(days=1), (zone, decision, local)
            assert local.hour in (0, 1), (zone, decision, local)


def test_dst_days_wait_23_and_25_hours_not_24(use_zone):
    use_zone("America/Los_Angeles")
    spring = datetime(2026, 3, 8, 0, 30).astimezone()  # 23-hour local day
    fall = datetime(2026, 11, 1, 0, 30).astimezone()  # 25-hour local day
    assert next_quota_reset(spring) - spring.astimezone(UTC) == timedelta(hours=22, minutes=31)
    assert next_quota_reset(fall) - fall.astimezone(UTC) == timedelta(hours=24, minutes=31)


def test_the_local_decision_day_decides_not_the_utc_day(use_zone):
    use_zone("America/Los_Angeles")
    late = datetime(2026, 12, 31, 23, 59, 59).astimezone()  # already Jan 1 in UTC
    assert next_quota_reset(late).astimezone().strftime("%Y-%m-%d %H:%M") == "2027-01-01 00:01"
