"""Sun cycle and acclimatization rewrite profiles in the lamp: no original may get lost, none be dimmed twice."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest

from custom_components.helialux.const import DOMAIN
from custom_components.helialux.coordinator import _profile_to_dict

from .conftest import FakeLamp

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
    from datetime import timedelta

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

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


async def test_restore_retried_the_next_night(
    hass: HomeAssistant, on_profile, lamp: FakeLamp, freezer: FrozenDateTimeFactory
):
    """The lamp is away in the last night of the acclimatization: the original comes back a night later."""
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
    """Switched off while the lamp is away: an error now, the originals of all profiles the next night."""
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
