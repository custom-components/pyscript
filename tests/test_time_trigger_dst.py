"""Test @time_trigger timing across a daylight saving time change."""

import asyncio
import datetime as dt
from itertools import pairwise
from types import SimpleNamespace

import pytest

from custom_components.pyscript import decorator_abc
from custom_components.pyscript.decorator_abc import DecoratorManagerStatus
from custom_components.pyscript.decorators import timing
from custom_components.pyscript.decorators.timing import TimeTriggerDecorator, TrigTime
from custom_components.pyscript.function import Function
from homeassistant.const import SUN_EVENT_SUNSET
from homeassistant.helpers import sun
from homeassistant.util import dt as dt_util


class FakeClock:
    """A UTC clock whose naive local reading repeats an hour when the clocks go back."""

    def __init__(self, utc: dt.datetime) -> None:
        """Start the clock at the given aware UTC time."""
        self.utc = utc

    def utcnow(self) -> dt.datetime:
        """Return the current UTC time."""
        return self.utc

    def now(self) -> dt.datetime:
        """Return naive local time, like datetime.now()."""
        return dt_util.as_local(self.utc).replace(tzinfo=None)

    async def sleep(self, seconds: float) -> None:
        """Advance the clock instead of sleeping."""
        self.utc += dt.timedelta(seconds=max(0, seconds))


async def run_time_trigger(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    spec: str,
    count: int,
    startup_time: dt.datetime | None = None,
) -> list[dt.datetime]:
    """Run a time trigger's cycle and return the UTC time of each of its first count dispatches."""
    monkeypatch.setattr(decorator_abc, "dt_now", clock.now)
    monkeypatch.setattr(timing, "dt_now", clock.now)
    monkeypatch.setattr(timing, "dt_utcnow", clock.utcnow)
    monkeypatch.setattr(
        timing, "asyncio", SimpleNamespace(sleep=clock.sleep, CancelledError=asyncio.CancelledError)
    )

    decorator = TimeTriggerDecorator(None)  # type: ignore[arg-type]  # not validated, so no spec
    decorator.timespec = [spec]
    decorator.dm = SimpleNamespace(  # type: ignore[assignment]  # a stand-in for the manager
        name="dst_test",
        status=DecoratorManagerStatus.RUNNING,
        # Started a day earlier: a period() that started inside the repeated hour
        # would wait for its start time to come round again.
        startup_time=startup_time or clock.now() - dt.timedelta(days=1),
    )

    fired = []

    async def dispatch(data):
        fired.append(clock.utcnow())
        if len(fired) >= count:
            decorator.dm.status = DecoratorManagerStatus.STOPPED

    decorator.dispatch = dispatch  # type: ignore[method-assign]
    await decorator._cycle()  # pylint: disable=protected-access
    return fired


@pytest.fixture
async def los_angeles(hass):
    """Use a time zone whose clocks go back at 2:00 on 2019-11-03."""
    await hass.config.async_set_time_zone("America/Los_Angeles")
    Function.init(hass)
    TrigTime.init(hass)
    yield
    await Function.waiter_sync()
    await Function.waiter_stop()
    await Function.reaper_stop()


@pytest.mark.asyncio
async def test_period_keeps_running_when_clocks_go_back(hass, los_angeles, monkeypatch):
    """A period() trigger keeps its interval through the repeated hour (issue #649)."""
    # 01:59:40 PDT; the clocks go back to 01:00 PST at 09:00 UTC.
    clock = FakeClock(dt.datetime(2019, 11, 3, 8, 59, 40, tzinfo=dt.UTC))
    fired = await run_time_trigger(monkeypatch, clock, "period(now, 5s)", 8)
    gaps = [(b - a).total_seconds() for a, b in pairwise(fired)]
    assert gaps == [5.0] * 7
    assert fired[0] < dt.datetime(2019, 11, 3, 9, 0, tzinfo=dt.UTC) < fired[-1]


@pytest.mark.asyncio
async def test_cron_waits_once_when_clocks_go_back(hass, los_angeles, monkeypatch):
    """A cron() trigger crossing the change waits the computed time, not an extra hour."""
    # 01:50 PDT. 01:55 PDT is 08:55 UTC; the next match, 02:00 PST, is 10:00 UTC.
    clock = FakeClock(dt.datetime(2019, 11, 3, 8, 50, tzinfo=dt.UTC))
    fired = await run_time_trigger(monkeypatch, clock, "cron(*/5 * * * *)", 3)
    assert fired == [
        dt.datetime(2019, 11, 3, 8, 55, tzinfo=dt.UTC),
        dt.datetime(2019, 11, 3, 10, 0, tzinfo=dt.UTC),
        dt.datetime(2019, 11, 3, 10, 5, tzinfo=dt.UTC),
    ]


@pytest.mark.asyncio
async def test_period_keeps_running_when_clocks_go_forward(hass, los_angeles, monkeypatch):
    """A period() trigger keeps its interval when the clocks go forward."""
    # 01:59:50 PST on 2020-03-08; the clocks go forward to 03:00 PDT at 10:00 UTC.
    clock = FakeClock(dt.datetime(2020, 3, 8, 9, 59, 50, tzinfo=dt.UTC))
    fired = await run_time_trigger(monkeypatch, clock, "period(now, 5s)", 6)
    gaps = [(b - a).total_seconds() for a, b in pairwise(fired)]
    assert gaps == [5.0] * 5


def local_times(fired: list[dt.datetime]) -> list[str]:
    """Return the day and local time of each dispatch."""
    return [f"{dt_util.as_local(utc):%a %H:%M}" for utc in fired]


async def run_from(
    monkeypatch: pytest.MonkeyPatch, start: dt.datetime, spec: str, count: int
) -> list[dt.datetime]:
    """Run a time trigger that is loaded at the given UTC time."""
    clock = FakeClock(start)
    return await run_time_trigger(monkeypatch, clock, spec, count, startup_time=clock.now())


# noon on the Saturday before the clocks go back, and before they go forward
BEFORE_CLOCKS_GO_BACK = dt.datetime(2019, 11, 2, 19, 0, tzinfo=dt.UTC)
BEFORE_CLOCKS_GO_FORWARD = dt.datetime(2020, 3, 7, 20, 0, tzinfo=dt.UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [BEFORE_CLOCKS_GO_BACK, BEFORE_CLOCKS_GO_FORWARD])
@pytest.mark.parametrize("spec", ["cron(0 22 * * *)", "once(22:00)"])
async def test_daily_time_when_clocks_change(hass, los_angeles, monkeypatch, start, spec):
    """A daily trigger runs once a day at 22:00, also on the day the clocks change (issue #1013)."""
    fired = await run_from(monkeypatch, start, spec, 3)
    assert local_times(fired) == ["Sat 22:00", "Sun 22:00", "Mon 22:00"]


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["cron(30 1 * * *)", "once(1:30)"])
async def test_daily_time_that_comes_twice(hass, los_angeles, monkeypatch, spec):
    """A daily trigger runs at the first of the two 1:30s, and at 1:30 the next day."""
    fired = await run_from(monkeypatch, BEFORE_CLOCKS_GO_BACK, spec, 2)
    assert fired == [
        dt.datetime(2019, 11, 3, 8, 30, tzinfo=dt.UTC),  # 01:30 PDT
        dt.datetime(2019, 11, 4, 9, 30, tzinfo=dt.UTC),  # 01:30 PST
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["cron(30 1 * * *)", "once(1:30)"])
async def test_daily_time_that_came_before_the_clocks_went_back(hass, los_angeles, monkeypatch, spec):
    """A trigger loaded in the second pass of the repeated hour waits for the next day."""
    start = dt.datetime(2019, 11, 3, 9, 10, tzinfo=dt.UTC)  # 01:10 PST
    fired = await run_from(monkeypatch, start, spec, 1)
    assert fired == [dt.datetime(2019, 11, 4, 9, 30, tzinfo=dt.UTC)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec", ["once(2019/11/3 1:30)", "once(11/3 1:30)", "once(today 1:30)", "once(sun 1:30)"]
)
async def test_once_with_a_date_after_the_clocks_went_back(hass, los_angeles, monkeypatch, spec):
    """A once() with a date that is set after the first 1:30 runs at the second one."""
    start = dt.datetime(2019, 11, 3, 9, 10, tzinfo=dt.UTC)  # 01:10 PST
    fired = await run_from(monkeypatch, start, spec, 1)
    assert fired == [dt.datetime(2019, 11, 3, 9, 30, tzinfo=dt.UTC)]  # 01:30 PST


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [BEFORE_CLOCKS_GO_BACK, dt.datetime(2019, 11, 3, 9, 10, tzinfo=dt.UTC)])
async def test_once_with_a_date_that_comes_twice_runs_once(hass, los_angeles, monkeypatch, start):
    """A once() with a full date runs at only one of the two 1:30s."""
    fired = await run_from(monkeypatch, start, "once(2019/11/3 1:30)", 2)
    assert len(fired) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["cron(30 2 * * *)", "once(2:30)"])
async def test_daily_time_that_is_skipped(hass, los_angeles, monkeypatch, spec):
    """once() treats a time that the clocks skip like cron() does."""
    fired = await run_from(monkeypatch, BEFORE_CLOCKS_GO_FORWARD, spec, 2)
    assert local_times(fired) == ["Sun 03:30", "Mon 02:30"]


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", ["once(sun 9:00)", "once(2019/11/3 9:00)", "once(tomorrow 9:00)"])
async def test_once_with_a_date_when_clocks_go_back(hass, los_angeles, monkeypatch, spec):
    """A once() for a day runs at its local time when the clocks change before it."""
    fired = await run_from(monkeypatch, BEFORE_CLOCKS_GO_BACK, spec, 1)
    assert local_times(fired) == ["Sun 09:00"]


@pytest.mark.asyncio
async def test_yearly_date_after_the_clocks_went_back(hass, los_angeles, monkeypatch):
    """A once() without a year runs once on its date, months after the clocks changed."""
    start = dt.datetime(2019, 10, 1, 19, 0, tzinfo=dt.UTC)
    fired = await run_from(monkeypatch, start, "once(12/25 18:00)", 2)
    assert [f"{dt_util.as_local(utc):%Y-%m-%d %H:%M}" for utc in fired] == [
        "2019-12-25 18:00",
        "2020-12-25 18:00",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [BEFORE_CLOCKS_GO_BACK, BEFORE_CLOCKS_GO_FORWARD])
async def test_offset_from_sunset_when_clocks_change(hass, los_angeles, monkeypatch, start):
    """A once() 30 minutes before sunset stays 30 minutes before it."""
    fired = await run_from(monkeypatch, start, "once(sunset - 30min)", 3)
    for days, utc in enumerate(fired):
        date = dt_util.as_local(start).date() + dt.timedelta(days=days)
        sunset = sun.get_astral_event_date(hass, SUN_EVENT_SUNSET, date)
        assert abs(sunset - utc - dt.timedelta(minutes=30)) < dt.timedelta(seconds=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "offset"),
    [
        (BEFORE_CLOCKS_GO_BACK, "20h"),
        (BEFORE_CLOCKS_GO_FORWARD, "20h"),
        # 01:15 PST, in the hour that comes twice
        (BEFORE_CLOCKS_GO_BACK, "14.25h"),
    ],
)
async def test_offset_from_now_when_clocks_change(hass, los_angeles, monkeypatch, start, offset):
    """A once() with an offset from now runs one time, after that duration."""
    fired = await run_from(monkeypatch, start, f"once(now + {offset})", 2)
    assert fired == [start + dt.timedelta(hours=float(offset.removesuffix("h")))]
