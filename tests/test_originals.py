"""Sun cycle and acclimatization rewrite profiles in the lamp: no original may get lost, none be dimmed twice."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.helialux.api import HeliaLuxError
from custom_components.helialux.const import DOMAIN
from custom_components.helialux.coordinator import HeliaLuxCoordinator, _profile_to_dict

from .conftest import ENTRY_ID, FakeLamp

LIGHT = "light.trigon_190_light"
ACCLIM = "switch.trigon_190_acclimatization"
SUN = "switch.trigon_190_sun_cycle"
WEEKDAY, WEEKEND = 3, 5  # slots of the two profiles


async def call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


@pytest.fixture
async def on_profile(hass: HomeAssistant, setup, lamp: FakeLamp):
    """The lamp follows its week plan (no manual color)."""
    await call(hass, "switch", "turn_off", "switch.trigon_190_manual_color_simulation")
    return setup


async def day(hass: HomeAssistant, freezer: FrozenDateTimeFactory, lamp: FakeLamp, slot: int) -> None:
    """The next day with this profile: polled after midnight, recalculated at 03:05."""
    lamp.prof_num = slot
    now = dt_util.now()
    for hour, minute in ((0, 30), (3, 5), (12, 0)):
        freezer.move_to((now + timedelta(days=1)).replace(hour=hour, minute=minute, second=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


def white(lamp: FakeLamp, slot: int) -> int:
    """Brightest white of a profile (the original has 65 %)."""
    return max(lamp.profiles[slot]["CH"][0])


async def test_two_profiles_dimmed_once_and_restored(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Weekday and weekend profile during acclimatization: each from its own original, both back at the end."""
    original = deepcopy(lamp.profiles)
    await call(hass, "number", "set_value", "number.trigon_190_acclim_weeks", value=4)
    await call(hass, "switch", "turn_on", ACCLIM)
    assert white(lamp, WEEKDAY) == 32  # 50 %
    await day(hass, freezer, lamp, WEEKEND)
    await day(hass, freezer, lamp, WEEKDAY)
    assert 32 <= white(lamp, WEEKDAY) <= 36  # not 50 % of 50 %
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


async def test_originals_survive_restart(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


async def test_clouds_on_other_profile_keep_the_original(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Clouds changed on the second profile before the night: the first original is not overwritten."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    lamp.prof_num = WEEKEND
    await on_profile.runtime_data.async_refresh()
    await call(hass, "select", "select_option", "select.trigon_190_cloud_intensity", option="light")
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles[WEEKDAY] == original[WEEKDAY]
    assert lamp.profiles[WEEKEND]["CH"] == original[WEEKEND]["CH"] and max(lamp.profiles[WEEKEND]["cI"]) == 1


async def test_selected_profile_is_dimmed_right_away(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """Another profile picked during acclimatization: not full brightness until the next night."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await call(hass, "select", "select_option", "select.trigon_190_profil", option=lamp.names[WEEKEND])
    assert lamp.prof_num == WEEKEND and white(lamp, WEEKEND) == 32
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


POINTS = [
    {"time": "08:00", "white": 0},
    {"time": "09:00", "white": 80},
    {"time": "18:00", "white": 80},
    {"time": "19:00", "white": 0},
]


async def test_set_profile_becomes_the_original(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """A profile written while acclimatization runs is dimmed like the rest and kept, not undone at night."""
    await call(hass, "switch", "turn_on", ACCLIM)
    await call(hass, DOMAIN, "set_profile", LIGHT, points=POINTS)
    assert white(lamp, WEEKDAY) == 40
    await day(hass, freezer, lamp, WEEKDAY)
    assert 40 <= white(lamp, WEEKDAY) <= 43
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles[WEEKDAY]["times"] == [0, 480, 540, 1080, 1140, 1439]
    assert white(lamp, WEEKDAY) == 80


async def test_set_profile_of_parked_slot_becomes_the_original(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """The same for a profile that is not running today."""
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    await call(hass, DOMAIN, "set_profile", LIGHT, points=POINTS, profile=f"P{WEEKDAY + 1}")
    await call(hass, "switch", "turn_off", ACCLIM)
    assert white(lamp, WEEKDAY) == 80 and white(lamp, WEEKEND) == 65


async def test_restore_retried_after_the_last_night(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """The lamp is away in the last night of the acclimatization: the original comes back as soon as it answers."""
    original = deepcopy(lamp.profiles)
    await call(hass, "number", "set_value", "number.trigon_190_acclim_weeks", value=1)
    await call(hass, "switch", "turn_on", ACCLIM)
    for _ in range(6):
        await day(hass, freezer, lamp, WEEKDAY)
    lamp.offline = True
    await day(hass, freezer, lamp, WEEKDAY)
    assert hass.states.get(ACCLIM).state in ("off", "unavailable")
    lamp.offline = False
    await day(hass, freezer, lamp, WEEKDAY)
    assert lamp.profiles == original


async def test_failed_switch_off_is_made_up_for(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Switched off while the lamp is away: an error now, the originals of all profiles later."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    lamp.offline = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "switch", "turn_off", ACCLIM)
    lamp.offline = False
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    await day(hass, freezer, lamp, WEEKEND)
    assert lamp.profiles == original
    assert on_profile.runtime_data.program.restore_due is False


async def test_week_day_of_today_is_dimmed_right_away(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    await call(hass, "switch", "turn_on", ACCLIM)
    await on_profile.runtime_data.async_set_week_day(2, WEEKEND)  # the fake lamp's day is a Wednesday
    assert lamp.prof_num == WEEKEND and white(lamp, WEEKEND) == 32


async def test_leftover_of_older_version_is_not_written_back(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """An older version could leave an original behind with both off. The profile may be repaired by now: hands off."""
    c = on_profile.runtime_data
    c.program.template = _profile_to_dict(await c.client.profile(WEEKDAY))
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    c = on_profile.runtime_data
    lamp.profiles[WEEKDAY]["CH"][0] = [round(v * 0.3) for v in lamp.profiles[WEEKDAY]["CH"][0]]  # in the app
    repaired = deepcopy(lamp.profiles)
    assert max((await c.async_get_profile(f"P{WEEKDAY + 1}")).channels[0]) == white(lamp, WEEKDAY)
    await day(hass, freezer, lamp, WEEKDAY)
    await day(hass, freezer, lamp, WEEKEND)
    await call(hass, "switch", "turn_on", SUN)
    await call(hass, "switch", "turn_off", SUN)
    assert lamp.profiles == repaired


async def test_leftover_counts_again_when_its_profile_runs(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """As in the older version: switched on and off with that profile active, the original comes back."""
    original = deepcopy(lamp.profiles)
    c = on_profile.runtime_data
    c.program.template = _profile_to_dict(await c.client.profile(WEEKDAY))
    lamp.profiles[WEEKDAY]["CH"] = [[v // 2 for v in ch] for ch in lamp.profiles[WEEKDAY]["CH"]]  # still dimmed
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    await call(hass, "switch", "turn_on", ACCLIM)
    assert white(lamp, WEEKDAY) == 32
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


@pytest.mark.parametrize("then", ["weeks", "clouds", "get"])
async def test_set_profile_replaces_a_leftover(hass: HomeAssistant, on_profile, lamp: FakeLamp, then: str):
    """Both off, a leftover of an older version, a new profile, then an edit in the app: the edit stays."""
    c = on_profile.runtime_data
    c.program.template = _profile_to_dict(await c.client.profile(WEEKDAY)) | {"stale": True}
    await call(hass, DOMAIN, "set_profile", LIGHT, points=POINTS)
    lamp.profiles[WEEKDAY]["CH"][0] = [20 if v else 0 for v in lamp.profiles[WEEKDAY]["CH"][0]]
    if then == "weeks":
        await call(hass, "number", "set_value", "number.trigon_190_acclim_weeks", value=5)
    elif then == "clouds":
        await c.async_set_clouds(1, 1)
    else:
        assert max((await c.async_get_profile(None)).channels[0]) == 20
    assert white(lamp, WEEKDAY) == 20


KEY = f"{DOMAIN}.{ENTRY_ID}"


async def later(hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def fail_to_switch_off(hass: HomeAssistant, lamp: FakeLamp) -> None:
    lamp.offline = True
    with pytest.raises(HomeAssistantError):
        await call(hass, "switch", "turn_off", ACCLIM)
    lamp.offline = False


def edit_in_app(lamp: FakeLamp, slot: int) -> dict[int, Any]:
    lamp.profiles[slot]["CH"][0] = [0, 0, 20, 45, 45, 20, 0, 0]
    return deepcopy(lamp.profiles)


async def test_originals_go_back_once_the_lamp_answers(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Not only at 03:05: with the Wi-Fi off at night that would never work."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await fail_to_switch_off(hass, lamp)
    await later(hass, freezer, 11)
    assert lamp.profiles == original
    assert on_profile.runtime_data.program.restore_due is False


async def test_failing_lamp_is_not_written_every_poll(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    await call(hass, "switch", "turn_on", ACCLIM)
    tries = 0

    def refuse(body: str) -> str:
        nonlocal tries
        tries += 1
        raise HeliaLuxError("pedit: TimeoutError")

    with patch.object(lamp, "pedit", refuse):
        with pytest.raises(HomeAssistantError):
            await call(hass, "switch", "turn_off", ACCLIM)
        for _ in range(60):
            await later(hass, freezer, 0.5)
    assert 3 <= tries <= 4  # the switch, then every 10 minutes


@pytest.mark.parametrize("answer_lost", [False, True])
async def test_edit_in_the_app_beats_a_late_restore(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory, answer_lost: bool
):
    """Switching off failed (or only its answer got lost), then the profile is changed in the app: that stays."""
    await call(hass, "switch", "turn_on", ACCLIM)
    if answer_lost:
        save = lamp.pedit

        def written_but_no_answer(body: str) -> str:
            save(body)
            raise HeliaLuxError("pedit: TimeoutError")

        with patch.object(lamp, "pedit", written_but_no_answer), pytest.raises(HomeAssistantError):
            await call(hass, "switch", "turn_off", ACCLIM)
    else:
        await fail_to_switch_off(hass, lamp)
    edited = edit_in_app(lamp, WEEKDAY)
    c = on_profile.runtime_data
    assert max((await c.async_get_profile(None)).channels[0]) == 45
    await day(hass, freezer, lamp, WEEKDAY)
    assert lamp.profiles == edited
    assert c.program.restore_due is False


async def test_lost_answer_of_a_computed_profile(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """The dimmed profile arrived, its answer did not: still known as ours, so the original goes back."""
    original = deepcopy(lamp.profiles)
    save = lamp.pedit

    def written_but_no_answer(body: str) -> str:
        save(body)
        raise HeliaLuxError("pedit: TimeoutError")

    with patch.object(lamp, "pedit", written_but_no_answer), pytest.raises(HomeAssistantError):
        await call(hass, "switch", "turn_on", ACCLIM)
    assert white(lamp, WEEKDAY) == 32
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


async def test_profile_that_cannot_be_read_back(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """The check after writing is a bonus: without it the original still goes back."""
    original = deepcopy(lamp.profiles)
    save = lamp.pedit

    def fail_after(body: str) -> str:
        lamp.fail_next = 1
        return save(body)

    with patch.object(lamp, "pedit", fail_after):
        await call(hass, "switch", "turn_on", ACCLIM)
    assert white(lamp, WEEKDAY) == 32
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


async def test_original_is_on_disk_before_the_lamp_changes(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, hass_storage: dict[str, Any]
):
    """A power cut right after the write must not leave a dimmed profile that passes for the original."""
    on_disk: list[Any] = []
    save = lamp.pedit

    def look(body: str) -> str:
        on_disk.append(deepcopy(hass_storage[KEY]["data"]["program"]["template"]))
        return save(body)

    with patch.object(lamp, "pedit", look):
        await call(hass, "switch", "turn_on", ACCLIM)
    assert on_disk[0]["index"] == WEEKDAY and max(on_disk[0]["channels"][0]) == 65


async def test_set_profile_while_switching_off(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """Both at once: the new profile stays, the old original must not end up on top of it."""
    await call(hass, "switch", "turn_on", ACCLIM)

    async def slow(*args: Any, **kwargs: Any) -> str:
        for _ in range(5):
            await asyncio.sleep(0)
        return await lamp.request(*args, **kwargs)

    points = [
        {"time": f"{t // 60:02d}:{t % 60:02d}", "white": w}
        for t, w in zip(lamp.profiles[WEEKDAY]["times"], [0, 0, 50, 90, 90, 50, 0, 0], strict=True)
    ]
    with patch.object(on_profile.runtime_data.client, "_request", slow):
        await asyncio.gather(
            call(hass, DOMAIN, "set_profile", LIGHT, points=points), call(hass, "switch", "turn_off", ACCLIM)
        )
    assert white(lamp, WEEKDAY) == 90
    assert on_profile.runtime_data.program.restore_due is False


async def test_profile_that_cannot_be_written_does_not_hold_up_the_others(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Renamed in the app to something the lamp takes from its own editor only; renamed again, it goes back too."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    lamp.names[WEEKEND] = "Sat & Sun"
    with pytest.raises(HomeAssistantError):
        await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles[WEEKDAY] == original[WEEKDAY]
    lamp.names[WEEKEND] = "Weekend"
    await later(hass, freezer, 11)
    assert lamp.profiles == original and lamp.names[WEEKEND] == "Weekend"


async def test_original_of_an_older_version_goes_back(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """Updated while acclimatization runs: what was written is unknown, so the original is not given up."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    del on_profile.runtime_data.program.template["written"]
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == original


async def test_clouds_before_the_original_is_back(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    await fail_to_switch_off(hass, lamp)
    await on_profile.runtime_data.async_set_clouds(1, 1)
    assert lamp.profiles[WEEKDAY]["CH"] == original[WEEKDAY]["CH"] and max(lamp.profiles[WEEKDAY]["cI"]) == 1


async def test_no_profile_change_after_unload(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """A call still waiting while the entry reloads must not write with the outdated originals."""
    old = on_profile.runtime_data
    assert await hass.config_entries.async_reload(on_profile.entry_id)
    await hass.async_block_till_done()
    before = deepcopy(lamp.profiles)
    with pytest.raises(HomeAssistantError):
        await old.async_set_program("acclim_on", True)
    assert lamp.profiles == before


async def restart(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def pedits(lamp: FakeLamp) -> int:
    return sum(path == "pedit" for path, _ in lamp.posts)


async def test_reload_while_the_lamp_is_slow(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Home Assistant waits 10 s for the old coordinator, the lamp takes longer: no write behind the new one's back."""
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    old, reading, answer = on_profile.runtime_data, asyncio.Event(), asyncio.Event()

    async def slow(method: str, path: str, data: Any = None) -> str:
        if path == "profeditvars.js":
            reading.set()
            await answer.wait()
        return await lamp.request(method, path, data)

    with patch.object(old.client, "_request", slow):
        off = hass.async_create_background_task(old.async_set_program("acclim_on", False), "service call")
        await reading.wait()
        reload = hass.async_create_background_task(hass.config_entries.async_reload(on_profile.entry_id), "reload")
        for _ in range(50):
            await asyncio.sleep(0)
        freezer.tick(11)  # Home Assistant gives up waiting
        for _ in range(50):
            await asyncio.sleep(0)
        waits = not reload.done()  # the new one waits for the old one's state
        before = pedits(lamp)
        answer.set()
        with suppress(HomeAssistantError):  # refused, the entry is unloaded
            await off
        assert waits and pedits(lamp) == before
    assert await reload
    await hass.async_block_till_done(wait_background_tasks=True)
    assert on_profile.runtime_data is not old
    assert on_profile.runtime_data.program.acclim_on is False
    assert white(lamp, WEEKDAY) == white(lamp, WEEKEND) == 65  # made up for by the new one


async def test_unload_before_the_store_was_read_keeps_it(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, hass_storage: dict[str, Any]
):
    await call(hass, "switch", "turn_on", ACCLIM)
    c = HeliaLuxCoordinator(hass, on_profile, on_profile.runtime_data.client)
    await c.async_shutdown()
    assert hass_storage[KEY]["data"]["program"]["template"]["index"] == WEEKDAY


async def test_update_then_failed_switch_off_then_restart(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """The original of an older version is in use at the update, so it is no leftover later on either."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    del on_profile.runtime_data.program.template["written"]  # as the older version stores it
    await restart(hass, on_profile)
    await fail_to_switch_off(hass, lamp)
    await restart(hass, on_profile)
    await later(hass, freezer, 11)
    assert lamp.profiles == original


@pytest.mark.parametrize("lost", ["nothing", "answer", "reading back"])
async def test_lamp_that_stores_something_slightly_different(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory, lost: str
):
    """Rounded by the lamp: not mistaken for a change by the user, and not written forever."""
    save = lamp.pedit

    def even(body: str) -> str:
        reply = save(body)
        stored = lamp.profiles[lamp.editor]
        stored["CH"] = [[v - v % 2 for v in ch] for ch in stored["CH"]]
        return reply

    def lossy(body: str) -> str:
        reply = even(body)
        if lost == "answer":
            raise HeliaLuxError("pedit: TimeoutError")
        lamp.fail_next = lost == "reading back"
        return reply

    with patch.object(lamp, "pedit", lossy), suppress(HomeAssistantError):
        await call(hass, "switch", "turn_on", ACCLIM)
    writes = 0

    def counted(body: str) -> str:
        nonlocal writes
        writes += 1
        return even(body)

    with patch.object(lamp, "pedit", counted):
        await call(hass, "switch", "turn_off", ACCLIM)
        assert white(lamp, WEEKDAY) == 64
        for _ in range(8):
            await later(hass, freezer, 11)
    assert writes == 3
    c = on_profile.runtime_data
    assert c.program.restore_due is False
    assert max(c.program.template["channels"][0]) == 65  # set aside, not deleted


async def test_restore_the_lamp_did_not_store(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """Answered with OK but not stored: done only once the lamp reports the original."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", ACCLIM)
    with patch.object(lamp, "pedit", lambda body: "{}"):
        await call(hass, "switch", "turn_off", ACCLIM)
    assert on_profile.runtime_data.program.restore_due is True
    await later(hass, freezer, 11)
    assert lamp.profiles == original


async def test_edit_in_the_app_sets_the_original_aside(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """The edit stays in the lamp, the original is not deleted."""
    await call(hass, "switch", "turn_on", ACCLIM)
    edited = edit_in_app(lamp, WEEKDAY)
    await call(hass, "switch", "turn_off", ACCLIM)
    assert lamp.profiles == edited
    template = on_profile.runtime_data.program.template
    assert template["stale"] is True and max(template["channels"][0]) == 65


@pytest.mark.parametrize("switch", [ACCLIM, SUN])
async def test_only_clouds_changed_in_the_app(hass: HomeAssistant, on_profile, lamp: FakeLamp, switch: str):
    """No reason to stay dimmed or shifted: the original goes back with the new clouds."""
    original = deepcopy(lamp.profiles)
    await call(hass, "switch", "turn_on", switch)
    assert lamp.profiles != original
    lamp.profiles[WEEKDAY]["cI"] = [2 if v else 0 for v in lamp.profiles[WEEKDAY]["CH"][0]]
    lamp.profiles[WEEKDAY]["cM"] = [1 if v else 0 for v in lamp.profiles[WEEKDAY]["CH"][0]]
    await call(hass, "switch", "turn_off", switch)
    now = lamp.profiles[WEEKDAY]
    assert (now["times"], now["CH"]) == (original[WEEKDAY]["times"], original[WEEKDAY]["CH"])
    assert max(now["cI"]) == 2 and max(now["cM"]) == 1


async def test_set_profile_is_on_disk_when_it_returns(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory, hass_storage: dict[str, Any]
):
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    await call(hass, DOMAIN, "set_profile", LIGHT, points=POINTS, profile=f"P{WEEKDAY + 1}")
    (parked,) = hass_storage[KEY]["data"]["program"]["parked"]
    assert parked["index"] == WEEKDAY and max(parked["channels"][0]) == 80


async def test_same_profile_is_not_written_again(hass: HomeAssistant, on_profile, lamp: FakeLamp):
    """Clouds from the weather without light in their window: nothing changes, so nothing is written."""
    c = on_profile.runtime_data
    c.program.cloud_from, c.program.cloud_to = 1300, 1380
    await c.async_set_clouds(2, 2)  # adds the points of the window once
    before = pedits(lamp)
    for _ in range(5):
        await c.async_set_clouds(2, 2)
    assert pedits(lamp) == before
    await call(hass, "switch", "turn_on", ACCLIM)
    before = pedits(lamp)
    await c._apply_program()  # same day, same brightness
    assert pedits(lamp) == before


@pytest.mark.parametrize("ends", ["switched off", "by itself"])
async def test_lamp_still_shows_the_old_profile_right_after_writing(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory, ends: str
):
    """The first answer after a write is the old profile: the dimmed one is not mistaken for a change in the app."""
    save, read, before = lamp.pedit, lamp.profeditvars, {}

    def pedit(body: Any) -> Any:
        before[lamp.editor] = deepcopy(lamp.profiles[lamp.editor])
        return save(body)

    def profeditvars() -> Any:
        if lamp.editor not in before:
            return read()
        now = lamp.profiles[lamp.editor]
        lamp.profiles[lamp.editor] = before.pop(lamp.editor)
        try:
            return read()
        finally:
            lamp.profiles[lamp.editor] = now

    with patch.object(lamp, "pedit", pedit), patch.object(lamp, "profeditvars", profeditvars):
        await call(hass, "number", "set_value", "number.trigon_190_acclim_weeks", value=1)
        await call(hass, "switch", "turn_on", ACCLIM)
        assert white(lamp, WEEKDAY) == 32
        if ends == "switched off":
            await call(hass, "switch", "turn_off", ACCLIM)
        else:
            for _ in range(9):
                await day(hass, freezer, lamp, WEEKDAY)
    assert white(lamp, WEEKDAY) == 65


async def test_remove_while_a_profile_change_runs(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory, hass_storage
):
    """HA waits 10 s at most for the unload; a slow lamp that answers later must not bring the file back."""
    await call(hass, "switch", "turn_on", ACCLIM)
    await day(hass, freezer, lamp, WEEKEND)
    coordinator, reading, answer = on_profile.runtime_data, asyncio.Event(), asyncio.Event()

    async def slow(method, path, data=None):
        if path == "profeditvars.js":
            reading.set()
            await answer.wait()
        return await lamp.request(method, path, data)

    with patch.object(coordinator.client, "_request", slow):
        change = hass.async_create_background_task(coordinator.async_set_program("acclim_on", False), "change")
        await reading.wait()
        removal = hass.async_create_background_task(hass.config_entries.async_remove(on_profile.entry_id), "remove")
        for _ in range(50):
            await asyncio.sleep(0)
        freezer.tick(11)
        for _ in range(50):
            await asyncio.sleep(0)
        assert removal.done()
        answer.set()
        with suppress(HomeAssistantError):
            await change
    await hass.async_block_till_done(wait_background_tasks=True)
    freezer.tick(60)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert KEY not in hass_storage
