"""Each camera's lullaby catalogue on disk (audio.CatalogueStore), and the coordinator reading it at start."""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime

import pytest
from audio import CatalogueStore, parse_catalogue

from .ha_stand_in import home_assistant_installed, load

# Two entries of a recorded reply (SCD923, 1 December 2026), with a made-up url and
# key standing for the fields the cloud also sends.
REPLY = {
    "limitNum": 17,
    "audioInfoVOList": [
        {"id": 2960760, "name": "Baa Baa Black Sheep", "audioCode": "GLOBAL_AUDIO_21", "isPreset": True,
         "url": "https://example.invalid/a.wav", "encryption": "not-a-real-key"},
        {"id": 2960761, "name": "Brahms\N{RIGHT SINGLE QUOTATION MARK} Lullaby", "audioCode": "GLOBAL_AUDIO_20",
         "isPreset": True, "url": "https://example.invalid/b.wav", "encryption": "not-a-real-key"},
    ],
}


class MemoryStore:
    def __init__(self, data=None):
        self.data = data
        self.saves = 0

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saves += 1
        self.data = data


def run(coro):
    return asyncio.run(coro)


class TestCatalogueStore:
    def test_keeps_id_code_name_and_preset_only(self):
        store = MemoryStore()
        run(CatalogueStore(store).async_save("cam", REPLY))
        assert store.data == {"cameras": {"cam": [
            {"id": 2960760, "audioCode": "GLOBAL_AUDIO_21", "name": "Baa Baa Black Sheep", "isPreset": True},
            {"id": 2960761, "audioCode": "GLOBAL_AUDIO_20", "name": "Brahms\N{RIGHT SINGLE QUOTATION MARK} Lullaby",
             "isPreset": True},
        ]}}
        assert "example.invalid" not in repr(store.data)
        assert "not-a-real-key" not in repr(store.data)

    def test_reads_back_what_it_saved(self):
        store = MemoryStore()
        run(CatalogueStore(store).async_save("cam", REPLY))
        again = CatalogueStore(store)
        run(again.async_load())
        assert again.catalogue("cam") == parse_catalogue(REPLY)
        assert again.catalogue("other") is None

    def test_an_unchanged_list_is_not_written_again(self):
        store = MemoryStore()
        catalogues = CatalogueStore(store)
        run(catalogues.async_save("cam", REPLY))
        run(catalogues.async_save("cam", REPLY))
        assert store.saves == 1

    def test_each_camera_keeps_its_own_list(self):
        store = MemoryStore()
        catalogues = CatalogueStore(store)
        run(catalogues.async_save("cam1", REPLY))
        run(catalogues.async_save("cam2", {"audioInfoVOList": [
            {"id": 7, "name": "Rain Shower", "audioCode": "GLOBAL_AUDIO_7", "isPreset": True},
        ]}))
        assert set(store.data["cameras"]) == {"cam1", "cam2"}

    @pytest.mark.parametrize("data", [None, [], {"cameras": "junk"}, {"cameras": {"cam": "junk"}}])
    def test_nothing_or_junk_on_disk_is_no_list(self, data):
        catalogues = CatalogueStore(MemoryStore(data))
        run(catalogues.async_load())
        assert catalogues.catalogue("cam") is None


class FailingApi:
    calls = 0

    async def get_audio_catalogue(self, dev_id, code):
        self.calls += 1
        raise TimeoutError


class AnsweringApi:
    async def get_audio_catalogue(self, dev_id, code):
        return REPLY


@pytest.mark.skipif(home_assistant_installed(), reason="uses a stand-in for Home Assistant")
class TestCoordinator:
    @pytest.fixture
    def module(self, monkeypatch):
        module = load(monkeypatch, "coordinator")
        monkeypatch.setattr(module, "utcnow", lambda: datetime(2026, 12, 1, 20, 0, tzinfo=UTC))
        return module

    def _store(self):
        return sys.modules["homeassistant.helpers.storage"].Store(None, 1, "philips_avent.lullaby_catalogue.e1")

    def test_the_stored_list_is_there_before_any_fetch_and_survives_a_failed_one(self, module):
        catalogues = CatalogueStore(MemoryStore({"cameras": {"cam": [
            {"id": 2960760, "audioCode": "GLOBAL_AUDIO_21", "name": "Baa Baa Black Sheep", "isPreset": True},
        ]}}))
        run(catalogues.async_load())
        api = FailingApi()
        coordinator = module.PhilipsAventCoordinator(object(), api, "cam", "Nursery", catalogue_store=catalogues)
        assert [track.id for track in coordinator.catalogue] == [2960760]
        run(coordinator.refresh_catalogue())
        assert api.calls == 1
        assert [track.id for track in coordinator.catalogue] == [2960760]

    def test_a_fetch_that_works_is_stored(self, module):
        store = self._store()
        coordinator = module.PhilipsAventCoordinator(
            object(), AnsweringApi(), "cam", "Nursery", catalogue_store=CatalogueStore(store)
        )
        run(coordinator.refresh_catalogue())
        assert [entry["id"] for entry in store.files[store.key]["cameras"]["cam"]] == [2960760, 2960761]

    def test_without_a_store_nothing_is_written(self, module):
        coordinator = module.PhilipsAventCoordinator(object(), AnsweringApi(), "cam", "Nursery")
        run(coordinator.refresh_catalogue())
        assert len(coordinator.catalogue) == 2
