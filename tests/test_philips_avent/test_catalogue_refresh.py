"""When the coordinator fetches the lullaby catalogue again.

On a schedule, also behind a paused cloud poll; sooner when the camera plays a
track id the catalogue lacks; and again after a fetch that failed or listed
nothing, backing off from CATALOGUE_RETRY to the schedule.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from .ha_stand_in import home_assistant_installed, load

pytestmark = pytest.mark.skipif(home_assistant_installed(), reason="uses a stand-in for Home Assistant")

# DPS 212 has reported an alarm before, so a 3.4+ session can pause the poll.
STATE = {"138": False, "207": 2345, "212": "eyJjbWQiOiJpcGNfbW90aW9uIn0="}
PRESETS = [{"id": 2960760 + index, "name": f"Track {index}", "isPreset": True} for index in range(15)]
EMPTY = {"limitNum": 17, "audioInfoVOList": []}


def playing(track_id: int) -> dict:
    return {**STATE, "248": json.dumps({"bizcode": "phi-no-bm", "id": track_id, "errcode": 0})}


class FakeLan:
    def __init__(self, version: float):
        self.connected = self.proven = True
        self.session_version = version
        self.protocol = ""
        self.ip = "10.0.0.7"


class CatalogueApi:
    def __init__(self, *replies):
        # Each call takes the next reply, the last one for good; an exception is raised instead.
        self.replies = list(replies)
        self.catalogue_calls = 0
        self.device_calls = 0

    async def get_audio_catalogue(self, dev_id, code):
        self.catalogue_calls += 1
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def get_device(self, dev_id):
        self.device_calls += 1
        return {"dps": dict(STATE)}

    async def get_rssi(self, dev_id):
        return {"value": -61}

    async def get_sleep_day(self, dev_id, date):
        return []


def reply(*custom_ids: int) -> dict:
    custom = [{"id": audio_id, "name": f"Rec {audio_id}", "isPreset": False} for audio_id in custom_ids]
    return {"limitNum": 17, "audioInfoVOList": PRESETS + custom}


@pytest.fixture
def make(monkeypatch):
    module = load(monkeypatch, "coordinator")
    clock = [datetime(2026, 12, 1, 20, 0, tzinfo=UTC)]
    monkeypatch.setattr(module, "utcnow", lambda: clock[0])

    def _make(api, *, version: float | None = 3.5, data: dict | None = STATE):
        coordinator = module.PhilipsAventCoordinator(object(), api, "cam", "Nursery")
        coordinator.data = dict(data) if data is not None else None
        coordinator._lan_client = FakeLan(version) if version is not None else None
        return coordinator

    def tick(coordinator, minutes: float = 0):
        clock[0] += timedelta(minutes=minutes)
        asyncio.run(coordinator._async_update_data())

    _make.tick = tick
    _make.module = module
    return _make


@pytest.fixture(params=[3.5, None], ids=["paused", "cloud-poll"])
def version(request):
    """Behind a 3.4+ session that pauses the cloud poll, and on the cloud poll."""
    return request.param


def ids(coordinator) -> set[int]:
    return {track.id for track in coordinator.catalogue or ()}


def calls_per_hour(make, api, coordinator, hours: int = 2) -> list[int]:
    """Catalogue calls in each simulated hour of 30 s ticks."""
    counts = []
    for _ in range(hours):
        before = api.catalogue_calls
        for _ in range(120):
            make.tick(coordinator, minutes=0.5)
        counts.append(api.catalogue_calls - before)
    return counts


class TestBehindAPausedPoll:
    def test_the_first_fetch_happens_without_the_cloud_poll(self, make):
        api = CatalogueApi(reply())
        coordinator = make(api)
        assert coordinator.cloud_poll_pausable
        make.tick(coordinator)
        assert api.device_calls == 0
        assert api.catalogue_calls == 1
        assert len(coordinator.catalogue) == 15

    def test_the_schedule_still_runs(self, make):
        api = CatalogueApi(reply(), reply(777))
        coordinator = make(api)
        make.tick(coordinator)
        make.tick(coordinator, minutes=29)
        assert api.catalogue_calls == 1
        make.tick(coordinator, minutes=1)
        assert api.catalogue_calls == 2
        assert 777 in ids(coordinator)


class TestUnknownTrackId:
    def test_a_recording_made_in_the_app_shows_up_when_it_plays(self, make, version):
        api = CatalogueApi(reply(), reply(777))
        coordinator = make(api, version=version)
        make.tick(coordinator)
        coordinator.data = playing(777)
        make.tick(coordinator, minutes=6)
        assert api.catalogue_calls == 2
        assert 777 in ids(coordinator)

    def test_a_known_id_fetches_nothing_extra(self, make, version):
        api = CatalogueApi(reply())
        coordinator = make(api, version=version)
        make.tick(coordinator)
        coordinator.data = playing(2960765)
        make.tick(coordinator, minutes=6)
        assert api.catalogue_calls == 1

    def test_an_unknown_id_waits_for_the_retry_interval(self, make, version):
        api = CatalogueApi(reply(), reply(777))
        coordinator = make(api, version=version)
        make.tick(coordinator)
        coordinator.data = playing(777)
        make.tick(coordinator, minutes=1)
        assert api.catalogue_calls == 1
        make.tick(coordinator, minutes=4)
        assert api.catalogue_calls == 2

    def test_an_id_the_new_list_still_lacks_is_not_asked_for_again(self, make, version):
        # A deleted recording can stay in DPS 248; one fetch for it is enough.
        api = CatalogueApi(reply())
        coordinator = make(api, version=version)
        make.tick(coordinator)
        coordinator.data = playing(999)
        make.tick(coordinator, minutes=5)
        make.tick(coordinator, minutes=5)
        make.tick(coordinator, minutes=5)
        assert api.catalogue_calls == 2


class TestFailedFetch:
    @pytest.mark.parametrize(
        "error", [TimeoutError(), ValueError("HTML error page"), EMPTY], ids=["timeout", "html", "empty"]
    )
    def test_a_failed_first_fetch_is_tried_again_after_the_retry_interval(self, make, version, error):
        api = CatalogueApi(error, reply())
        coordinator = make(api, version=version)
        make.tick(coordinator)
        assert coordinator.catalogue is None
        make.tick(coordinator, minutes=4)
        assert api.catalogue_calls == 1
        make.tick(coordinator, minutes=1)
        assert api.catalogue_calls == 2
        assert len(coordinator.catalogue) == 15

    def test_each_further_failure_waits_twice_as_long_up_to_the_interval(self, make, version):
        api = CatalogueApi(TimeoutError())
        coordinator = make(api, version=version)
        make.tick(coordinator)
        calls = []
        for minutes in (5, 10, 20, 30, 30):
            make.tick(coordinator, minutes=minutes - 0.5)
            calls.append(api.catalogue_calls)
            make.tick(coordinator, minutes=0.5)
        # One short of each wait: no call yet; on it: the next call.
        assert calls == [1, 2, 3, 4, 5]
        assert api.catalogue_calls == 6

    def test_a_fetch_that_works_resets_the_wait(self, make, version):
        api = CatalogueApi(TimeoutError(), TimeoutError(), reply(), TimeoutError(), reply(777))
        coordinator = make(api, version=version)
        make.tick(coordinator)
        make.tick(coordinator, minutes=5)
        make.tick(coordinator, minutes=10)
        assert len(coordinator.catalogue) == 15
        make.tick(coordinator, minutes=30)
        assert api.catalogue_calls == 4
        make.tick(coordinator, minutes=5)
        assert api.catalogue_calls == 5
        assert 777 in ids(coordinator)

    def test_a_failure_keeps_the_last_list(self, make, version):
        api = CatalogueApi(reply(777), TimeoutError())
        coordinator = make(api, version=version)
        make.tick(coordinator)
        make.tick(coordinator, minutes=30)
        assert api.catalogue_calls == 2
        assert 777 in ids(coordinator)

    def test_force_ignores_the_intervals(self, make, version):
        api = CatalogueApi(reply(), reply(777))
        coordinator = make(api, version=version)
        make.tick(coordinator)
        asyncio.run(coordinator.refresh_catalogue(force=True))
        assert api.catalogue_calls == 2
        assert 777 in ids(coordinator)


class TestCallsPerHour:
    """What one camera costs in catalogue calls."""

    def test_a_working_catalogue_is_fetched_twice_an_hour(self, make, version):
        api = CatalogueApi(reply())
        assert calls_per_hour(make, api, make(api, version=version)) == [2, 2]

    @pytest.mark.parametrize(
        "error", [TimeoutError(), ValueError("HTML error page"), EMPTY], ids=["timeout", "html", "empty"]
    )
    def test_a_call_that_keeps_failing_backs_off_to_twice_an_hour(self, make, version, error):
        # At 0, 5, 15 and 35 minutes, then every 30.
        api = CatalogueApi(error)
        assert calls_per_hour(make, api, make(api, version=version)) == [4, 2]

    def test_a_new_unknown_id_on_every_tick_is_fetched_once_per_retry_interval(self, make, version):
        # The worst case: an id the catalogue lacks, a different one on every tick.
        api = CatalogueApi(reply())
        coordinator = make(api, version=version)
        played = iter(range(900000, 901000))
        counts = []
        for _ in range(2):
            before = api.catalogue_calls
            for _ in range(120):
                coordinator.data = playing(next(played))
                make.tick(coordinator, minutes=0.5)
            counts.append(api.catalogue_calls - before)
        assert counts == [12, 12]

    def test_unknown_ids_do_not_cut_the_wait_after_failures(self, make, version):
        api = CatalogueApi(TimeoutError())
        coordinator = make(api, version=version)
        coordinator.data = playing(777)
        assert calls_per_hour(make, api, coordinator) == [4, 2]
