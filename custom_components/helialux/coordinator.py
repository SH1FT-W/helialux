"""Abfrage der Lampe und Halten des gewünschten Zustands.

Die Lampe vergisst die manuelle Farbe bei jedem Stromausfall/Neustart und wenn die Laufzeit der
manuellen Farbsimulation abläuft – dann übernimmt wieder ihr eigenes Profil. Der Koordinator merkt
sich deshalb, was Home Assistant zuletzt eingestellt hat (`desired`), und stellt es wieder her.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify
from homeassistant.util.hass_dict import HassKey

from .api import (
    HeliaLuxClient,
    HeliaLuxDevice,
    HeliaLuxError,
    HeliaLuxProfile,
    HeliaLuxProfiles,
    HeliaLuxReply,
    HeliaLuxStatus,
)
from .const import (
    CLOCK_DRIFT_ISSUE_MIN,
    CONF_SCAN_INTERVAL,
    CONF_TANK_NAME,
    CONF_WEATHER,
    DEFAULT_COLOR_DURATION_H,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FAILURES_BEFORE_UNAVAILABLE,
    MAX_PROFILE_POINTS,
    PROFILE_REFRESH,
    RENEW_BELOW_MIN,
    STORAGE_VERSION,
    WEATHER_MIN_GAP,
)
from .weather import clouds_for

_LOGGER = logging.getLogger(__name__)

MODE_MANUAL = "manual"  # HA bestimmt die Kanäle (manuelle Farbsimulation)
MODE_AUTO = "auto"  # Profil oder Tagsimulation der Lampe
# Nach einem eigenen Befehl so lange keine abweichenden Werte der Lampe als „von außen geändert“ werten.
ADOPT_GRACE = timedelta(seconds=45)
# Höchstens so oft wiederherstellen – falls die Lampe den Befehl annimmt, aber nicht umsetzt.
RESTORE_BACKOFF = timedelta(minutes=2)
# Originals that could not be written back: next attempt after a successful poll, but not more often than this.
ORIGINALS_RETRY = timedelta(minutes=10)
# The lamp takes an original but reports something else afterwards: after so many attempts leave it alone.
RESTORE_TRIES = 3
# One lock per lamp, outlives a reload: the old and the new coordinator never write at the same time.
PROFILE_LOCKS: HassKey[dict[str, asyncio.Lock]] = HassKey(f"{DOMAIN}_profile_locks")
FADE_MIN_GAP = 2.0


@dataclass(slots=True)
class HeliaLuxData:
    status: HeliaLuxStatus
    profiles: HeliaLuxProfiles | None
    clock_offset_min: int | None
    color_remaining_min: int | None
    profile: HeliaLuxProfile | None = None  # das heute aktive Profil komplett (Kurve, Wolken)


@dataclass(slots=True)
class Desired:
    mode: str = MODE_AUTO
    levels: tuple[int, ...] | None = None
    last_on: tuple[int, ...] | None = None
    expires: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "levels": list(self.levels) if self.levels is not None else None,
            "last_on": list(self.last_on) if self.last_on is not None else None,
            "expires": self.expires.isoformat() if self.expires else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Desired:
        def tup(v: Any) -> tuple[int, ...] | None:
            return tuple(int(x) for x in v) if isinstance(v, list) else None

        return cls(
            mode=MODE_MANUAL if data.get("mode") == MODE_MANUAL else MODE_AUTO,
            levels=tup(data.get("levels")),
            last_on=tup(data.get("last_on")),
            expires=dt_util.parse_datetime(data["expires"]) if data.get("expires") else None,
        )


@dataclass(slots=True)
class ProgramSettings:
    """Was HA zusätzlich mit dem Profil der Lampe macht: Wolken-Fenster, Sonnenverlauf, Eingewöhnung."""

    cloud_from: int = 0
    cloud_to: int = 1439
    sun_on: bool = False
    sun_earliest: int = 8 * 60
    sun_latest: int = 22 * 60
    acclim_on: bool = False
    acclim_start: int = 50
    acclim_weeks: int = 4
    acclim_since: str | None = None
    template: dict[str, Any] | None = None  # Original-Profil, aus dem Sonne/Eingewöhnung täglich rechnen
    parked: list[dict[str, Any]] = field(default_factory=list)  # originals of the profiles not running today
    weather_on: bool = False  # Wolken nach echtem Wetter

    @property
    def rewrites(self) -> bool:
        """Sun cycle or acclimatization is on: the profiles in the lamp are computed from their originals."""
        return self.sun_on or self.acclim_on

    @property
    def originals(self) -> list[dict[str, Any]]:
        """Originals in use (not set aside as `stale`).

        Each is a profile plus `written`: the computed profile as the lamp reported it, None if that is not known.
        """
        return [raw for raw in (self.template, *self.parked) if raw is not None and not raw.get("stale")]

    @property
    def restore_due(self) -> bool:
        """Both are off, but the originals are not all back in the lamp yet."""
        return not self.rewrites and bool(self.originals)

    def as_dict(self) -> dict[str, Any]:
        return {s: getattr(self, s) for s in self.__slots__}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProgramSettings:
        return cls(**{k: v for k, v in data.items() if k in cls.__slots__})


def _profile_to_dict(p: HeliaLuxProfile) -> dict[str, Any]:
    return {
        "index": p.index,
        "name": p.name,
        "times": list(p.times),
        "channels": [list(c) for c in p.channels],
        "ci": list(p.cloud_intensity),
        "cm": list(p.cloud_motion),
    }


def _profile_from_dict(d: dict[str, Any]) -> HeliaLuxProfile:
    return HeliaLuxProfile(
        int(d["index"]),
        str(d["name"]),
        tuple(d["times"]),
        tuple(tuple(c) for c in d["channels"]),
        tuple(d["ci"]),
        tuple(d["cm"]),
    )


def _curve(p: HeliaLuxProfile) -> list[list[Any]]:
    """What tells whether a profile was changed; not its name, a renamed profile is still the one written here."""
    raw = _profile_to_dict(p)
    return [raw["times"], raw["channels"], raw["ci"], raw["cm"]]


def _changed(raw: dict[str, Any], current: HeliaLuxProfile) -> bool:
    """Somebody else changed the profile: the lamp has neither the original nor what Home Assistant wrote.

    If that is not known (the answer got lost, or an older version wrote it), it does not count as changed.
    """
    written = raw.get("written")
    return written is not None and _curve(current) not in (written, _curve(_profile_from_dict(raw)))


@dataclass(slots=True)
class Stats:
    restores: int = 0
    failures_in_row: int = 0
    last_error: str | None = None
    last_success: datetime | None = None
    log: list[str] = field(default_factory=list)


def clock_drift_issue_id(entry: ConfigEntry) -> str:
    return f"clock_drift_{entry.entry_id}"


class HeliaLuxCoordinator(DataUpdateCoordinator[HeliaLuxData]):
    """Fragt die Lampe ab und führt alle Schaltbefehle aus."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HeliaLuxClient) -> None:
        interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(seconds=interval),
            always_update=False,
        )
        self.client = client
        self.tank_name: str = entry.data.get(CONF_TANK_NAME) or entry.title
        self.slug = slugify(self.tank_name)
        self.device: HeliaLuxDevice | None = None
        self.desired = Desired()
        self.color_duration_h = DEFAULT_COLOR_DURATION_H
        self.daytime_position_h = 12.0
        self.daytime_duration_h = 1.0
        self.keep_manual = True
        self.program = ProgramSettings()
        self.stats = Stats()
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._profiles_at: datetime | None = None
        self._last_command: datetime | None = None
        self._fade: asyncio.Task[None] | None = None
        self._fade_goal: tuple[tuple[int, ...], datetime, tuple[int, ...]] | None = (
            None  # running transition: target, end, start
        )
        self._fade_resume = False  # a restart interrupted it: go on after the first poll
        self._maintaining = False
        self._last_restore: datetime | None = None
        self._adopt_on_first_status = False
        self._weather_written: datetime | None = None
        # Held while a profile is read, computed and written, so two changes never work on the same state. Only the
        # methods called from outside take it; `_rewrite`, `_restore_originals` and the like expect it to be held.
        self._program_lock = hass.data.setdefault(PROFILE_LOCKS, {}).setdefault(entry.entry_id, asyncio.Lock())
        self._loaded = False
        self._closing = False
        self._originals_tried: datetime | None = None

    # --- Start ---------------------------------------------------------------------------------------

    async def _async_setup(self) -> None:
        async with self._program_lock:  # after a reload the previous coordinator may still be busy: its state counts
            stored = await self._store.async_load()
        # First start: take over the lamp's current state.
        self._adopt_on_first_status = stored is None
        stored = stored or {}
        self.desired = Desired.from_dict(stored.get("desired") or {})
        self.color_duration_h = float(stored.get("color_duration_h", DEFAULT_COLOR_DURATION_H))
        self.daytime_position_h = float(stored.get("daytime_position_h", 12.0))
        self.daytime_duration_h = float(stored.get("daytime_duration_h", 1.0))
        self.keep_manual = bool(stored.get("keep_manual", True))
        self.program = prog = ProgramSettings.from_dict(stored.get("program") or {})
        if older := prog.template is not None and "written" not in prog.template:
            # From an older version. While it is in use the lamp has a computed profile, not known which. With both off
            # it is a leftover and the profile may have been repaired in the app since then: never written back
            # unprompted, it counts again when its profile runs and one of the two is switched on.
            prog.template |= {"written": None} if prog.rewrites else {"stale": True}
        self._fade_goal = self._stored_fade(stored.get("fade"))
        self._fade_resume = self._fade_goal is not None
        self._loaded = True
        if older:
            await self._async_store()
        self.config_entry.async_on_unload(async_track_time_change(self.hass, self._nightly, hour=3, minute=5, second=0))
        if weather := self.config_entry.options.get(CONF_WEATHER):
            # Rückrufe müssen @callback sein – sonst führt HA sie in einem Hilfs-Thread aus
            self.config_entry.async_on_unload(async_track_state_change_event(self.hass, weather, self._weather_event))
            self.config_entry.async_on_unload(
                async_track_time_interval(self.hass, self._weather_event, WEATHER_MIN_GAP)
            )
        try:
            self.device = await self.client.device()
        except HeliaLuxError as err:
            _LOGGER.debug("Device data not readable: %s", err)

    def _save(self) -> None:
        if self._closing:
            return  # `async_shutdown` stores the last state, later on the file belongs to the next coordinator
        self._store.async_delay_save(self._snapshot, 2)

    def _snapshot(self) -> dict[str, Any]:
        return {
            "desired": self.desired.as_dict(),
            "color_duration_h": self.color_duration_h,
            "daytime_position_h": self.daytime_position_h,
            "daytime_duration_h": self.daytime_duration_h,
            "keep_manual": self.keep_manual,
            "program": self.program.as_dict(),
            "fade": {
                "levels": list(self._fade_goal[0]),
                "until": self._fade_goal[1].isoformat(),
                "start": list(self._fade_goal[2]),
            }
            if self._fade_goal
            else None,
        }

    @staticmethod
    def _stored_fade(data: Any) -> tuple[tuple[int, ...], datetime, tuple[int, ...]] | None:
        """Target, end and start of a transition that was running when Home Assistant stopped."""
        if not isinstance(data, dict):
            return None
        levels, start = data.get("levels"), data.get("start")
        until = dt_util.parse_datetime(str(data.get("until") or ""))
        if not isinstance(levels, list) or not isinstance(start, list) or len(levels) != len(start):
            return None
        if not levels or until is None or until.tzinfo is None:
            return None
        return tuple(int(v) for v in levels), until, tuple(int(v) for v in start)

    # --- Abfrage -------------------------------------------------------------------------------------

    async def _async_update_data(self) -> HeliaLuxData:
        try:
            status = await self.client.status()
            profiles = self.data.profiles if self.data else None
            profile = self.data.profile if self.data else None
            now = dt_util.utcnow()
            stale = profiles is None or self._profiles_at is None or now - self._profiles_at > PROFILE_REFRESH
            if stale:
                profiles = await self.client.profiles()
                self._profiles_at = now
            if stale or profile is None or profile.index != status.profile_index:
                profile = await self._read_profile(status.profile_index) or profile
        except HeliaLuxError as err:
            self.stats.failures_in_row += 1
            self.stats.last_error = str(err)
            if self.data is not None and self.stats.failures_in_row < FAILURES_BEFORE_UNAVAILABLE:
                _LOGGER.debug("Poll %s failed, keeping the last state: %s", self.stats.failures_in_row, err)
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="unreachable", translation_placeholders={"error": str(err)}
            ) from err

        if self.stats.failures_in_row >= FAILURES_BEFORE_UNAVAILABLE:
            self._note(f"reachable again after {self.stats.failures_in_row} failed polls")
        self.stats.failures_in_row = 0
        self.stats.last_success = dt_util.utcnow()
        if self.desired.last_on is None and any(status.levels):
            self.desired.last_on = status.levels
        if self._adopt_on_first_status:
            self._adopt_on_first_status = False
            if status.color_simulation:
                # Läuft die manuelle Farbe schon, gehört sie ab jetzt HA (Ablauf unbekannt → wird gleich verlängert).
                self.desired.mode = MODE_MANUAL
                self.desired.levels = status.levels
                self._note(f"took over the manual color {list(status.levels)} running on the lamp")
            self._save()
        data = HeliaLuxData(status, profiles, self._clock_offset(status), self._remaining(), profile)
        self._check_clock_issue(data.clock_offset_min)
        self.hass.loop.call_soon(self._schedule_maintain, data)
        self.hass.loop.call_soon(self._schedule_originals)
        return data

    async def _read_profile(self, index: int) -> HeliaLuxProfile | None:
        """Aktives Profil lesen; scheitert das, bleibt die Abfrage trotzdem gültig."""
        if index < 0:
            return None
        try:
            return await self.client.profile(index)
        except HeliaLuxError as err:
            _LOGGER.debug("Profile P%s not readable: %s", index + 1, err)
            return None

    @staticmethod
    def _clock_offset(status: HeliaLuxStatus) -> int | None:
        """Wie viele Minuten die Uhr der Lampe vorgeht (negativ = nach). Nur ohne Tagsimulation messbar."""
        if status.daytime_simulation:
            return None
        now = dt_util.now()
        diff = status.device_minutes - (now.hour * 60 + now.minute)
        return (diff + 720) % 1440 - 720

    def _remaining(self) -> int | None:
        if self.desired.mode != MODE_MANUAL or self.desired.expires is None:
            return None
        return max(0, round((self.desired.expires - dt_util.utcnow()).total_seconds() / 60))

    @property
    def _removed(self) -> bool:
        """Entry deleted: a poll or command still running must not bring its files or repair notices back."""
        return self.hass.config_entries.async_get_entry(self.config_entry.entry_id) is None

    async def _async_store(self) -> None:
        if self._removed:
            await self._store.async_remove()  # also drops a delayed save that is still waiting
        else:
            await self._store.async_save(self._snapshot())

    def _check_clock_issue(self, offset: int | None) -> None:
        if self._removed:
            return
        issue_id = clock_drift_issue_id(self.config_entry)
        if offset is not None and abs(offset) >= CLOCK_DRIFT_ISSUE_MIN:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="clock_drift",
                translation_placeholders={"name": self.tank_name, "minutes": str(offset)},
            )
        elif offset is not None and abs(offset) < CLOCK_DRIFT_ISSUE_MIN // 2:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    # --- Zustand halten ------------------------------------------------------------------------------

    @callback
    def _schedule_maintain(self, data: HeliaLuxData) -> None:
        if self._maintaining or (self._fade and not self._fade.done()):
            return
        if self._fade_resume:
            self._resume_fade(data.status)
            if self._fade is not None and not self._fade.done():
                return
        # Schon hier belegen: zwei Abfragen kurz nacheinander starten sonst zwei Halte-Läufe, bevor einer läuft.
        self._maintaining = True
        self.config_entry.async_create_background_task(self.hass, self._maintain(data), f"{DOMAIN} maintain")

    @callback
    def _schedule_originals(self) -> None:
        """The lamp answers: write back originals that did not make it so far."""
        tried = self._originals_tried
        if self._closing or not self.program.restore_due or self._program_lock.locked():
            return
        if tried and dt_util.utcnow() - tried < ORIGINALS_RETRY:
            return
        self.config_entry.async_create_background_task(self.hass, self._retry_originals(), f"{DOMAIN} originals")

    async def _retry_originals(self) -> None:
        try:
            await self._apply_program()
        except HomeAssistantError as err:
            _LOGGER.debug("%s: original profiles not written back, trying again later: %s", self.tank_name, err)

    async def _maintain(self, data: HeliaLuxData) -> None:
        self._maintaining = True
        try:
            await self._maintain_inner(data)
        except HeliaLuxError as err:
            _LOGGER.warning("%s: could not keep the state: %s", self.tank_name, err)
        finally:
            self._maintaining = False

    async def _maintain_inner(self, data: HeliaLuxData) -> None:
        status, want = data.status, self.desired
        if want.mode != MODE_MANUAL:
            return
        if status.daytime_simulation:
            # Tagsimulation wurde an der Lampe/App gestartet – das ist eine bewusste Entscheidung.
            self._note("daytime simulation started on the lamp, HA hands over control")
            self.desired.mode = MODE_AUTO
            self._save()
            return
        if not status.color_simulation and not self.keep_manual:
            # „Manuelle Farbe halten“ ist aus: Laufzeit abgelaufen → das Profil der Lampe darf übernehmen.
            self._note("manual color ended, the lamp's profile runs again")
            self.desired.mode = MODE_AUTO
            self.desired.expires = None
            self._save()
            return
        if not status.color_simulation:
            now = dt_util.utcnow()
            if want.levels is None or (self._last_restore and now - self._last_restore < RESTORE_BACKOFF):
                return
            self._last_restore = now
            self.stats.restores += 1
            self._note(
                f"manual color lost (restart or expired), restoring {list(want.levels)}",
                logging.WARNING,  # eine Zeile im Log statt Info + Warnung mit demselben Inhalt
            )
            await self._write(want.levels, force_start=True)
            return
        recent = self._last_command and dt_util.utcnow() - self._last_command < ADOPT_GRACE
        if want.levels is not None and status.levels != want.levels and not recent:
            # Jemand hat in der Juwel-App/Weboberfläche nachgeregelt – übernehmen statt dagegen zu kämpfen.
            self._note(f"values changed on the lamp ({list(status.levels)}), taken over")
            self.desired.levels = status.levels
            if any(status.levels):
                self.desired.last_on = status.levels
            self._save()
        remaining = self._remaining()
        if self.keep_manual and (remaining is None or remaining < RENEW_BELOW_MIN):
            await self._write(want.levels or status.levels, force_start=True)

    def _note(self, text: str, level: int = logging.INFO) -> None:
        """Eintrag ins Diagnose-Protokoll (letzte 20) und ins HA-Log mit der angegebenen Stufe."""
        stamp = dt_util.now().strftime("%d.%m. %H:%M:%S")
        self.stats.log = [*self.stats.log[-19:], f"{stamp} {text}"]
        _LOGGER.log(level, "%s: %s", self.tank_name, text)

    # --- Befehle -------------------------------------------------------------------------------------

    @property
    def channels(self) -> int:
        return self.data.status.channels if self.data else 4

    def _clamp(self, levels: tuple[int, ...]) -> tuple[int, ...]:
        return tuple(max(0, min(100, round(v))) for v in levels[: self.channels])

    async def _write(self, levels: tuple[int, ...], *, force_start: bool = False, step: bool = False) -> None:
        """Set the channels. `step`: a transition step, so it does not become the mix for turn_on."""
        levels = self._clamp(levels)
        status = self.data.status if self.data else None
        remaining = self._remaining()
        start = (
            force_start
            or status is None
            or not status.color_simulation
            or self.desired.mode != MODE_MANUAL
            or remaining is None
            or (self.keep_manual and remaining < RENEW_BELOW_MIN)
        )
        duration = round(self.color_duration_h * 60)
        reply = await self.client.set_levels(levels, duration if start else None)
        self._last_command = dt_util.utcnow()
        self.desired.mode = MODE_MANUAL
        self.desired.levels = levels
        if any(levels) and not step:
            self.desired.last_on = levels
        if start or reply.color_remaining_min is not None:
            minutes = reply.color_remaining_min if reply.color_remaining_min is not None else duration
            self.desired.expires = dt_util.utcnow() + timedelta(minutes=minutes)
        self._save()
        self._apply_reply(reply, levels=levels, color=True)

    def _apply_reply(
        self, reply: HeliaLuxReply, *, levels: tuple[int, ...] | None = None, color: bool | None = None
    ) -> None:
        """Antwort der Lampe sofort übernehmen, statt auf die nächste Abfrage zu warten."""
        if self.data is None:
            return
        status = replace(
            self.data.status,
            levels=reply.levels[: self.channels] if reply.levels else (levels or self.data.status.levels),
            color_simulation=reply.color_simulation if reply.color_simulation is not None else bool(color),
            daytime_simulation=bool(reply.daytime_simulation) if reply.daytime_simulation is not None else False,
        )
        self.async_set_updated_data(replace(self.data, status=status, color_remaining_min=self._remaining()))

    def _cancel_fade(self) -> None:
        if self._fade and not self._fade.done():
            self._fade.cancel()
        self._fade = None
        self._fade_goal, self._fade_resume = None, False

    @callback
    def _resume_fade(self, status: HeliaLuxStatus) -> None:
        """Go on with a transition a restart interrupted, for the time left (none left: straight to the target)."""
        self._fade_resume = False
        want = self.desired
        if status.color_simulation:
            changed = self._fade_goal is not None and not _on_the_way(
                status.levels, self._fade_goal[2], self._fade_goal[0]
            )
        else:
            changed = status.daytime_simulation or not self.keep_manual  # the profile may run again
        if self._fade_goal is None or want.mode != MODE_MANUAL or changed:
            self._fade_goal = None  # changed on the lamp meanwhile: that stays
            return
        target, until, _ = self._fade_goal
        left = max(0.0, (until - dt_util.utcnow()).total_seconds())
        largest = max((abs(t - c) for t, c in zip(target, status.levels, strict=False)), default=0)
        steps = max(1, min(int(left / FADE_MIN_GAP), largest))
        self._fade = self.config_entry.async_create_background_task(
            self.hass, self._run_fade(status.levels, target, steps, left / steps, done=0), f"{DOMAIN} transition"
        )

    async def async_set_levels(self, levels: tuple[int, ...], transition: float | None = None) -> None:
        """Kanäle (0–100 %) setzen, optional weich über `transition` Sekunden."""
        self._cancel_fade()
        current = self.data.status.levels if self.data else None
        if not transition or transition < 1 or current is None or current == levels[: len(current)]:
            await self._command(self._write(levels))
            return
        # Erster Schritt sofort (startet ggf. die Farbsimulation und meldet Fehler direkt an den Aufrufer).
        # Höchstens alle FADE_MIN_GAP Sekunden ein Schritt – die Lampe verschluckt sonst Befehle.
        largest = max(abs(t - c) for t, c in zip(levels, current, strict=False))
        steps = max(1, min(int(transition / FADE_MIN_GAP), largest))
        first = _mix(current, levels, 1 / steps)
        # The mix for turn_on is the target, never a dim step on the way (fading out keeps the old mix).
        if any(target := self._clamp(levels)):
            self.desired.last_on = target
        await self._command(self._write(first, step=True))
        if steps > 1:
            until = dt_util.utcnow() + timedelta(seconds=transition - transition / steps)
            self._fade_goal = (target, until, current)
            self._save()
            self._fade = self.config_entry.async_create_background_task(
                self.hass, self._run_fade(current, levels, steps, transition / steps), f"{DOMAIN} transition"
            )

    async def _run_fade(
        self, start: tuple[int, ...], target: tuple[int, ...], steps: int, gap: float, done: int = 1
    ) -> None:
        last = _mix(start, target, done / steps)
        for i in range(done + 1, steps + 1):
            await self._sleep(gap)
            step = _mix(start, target, i / steps)
            if step == last:
                continue
            try:
                await self._write(step, step=True)
                last = step
            except HeliaLuxError as err:
                _LOGGER.debug("Transition step %s/%s failed: %s", i, steps, err)
        if last != target:
            try:
                await self._write(target, step=True)
            except HeliaLuxError as err:
                _LOGGER.warning("%s: target of the transition not set: %s", self.tank_name, err)
                self._fade_resume = True  # once more after the next poll
                return
        self._fade_goal = None
        self._save()

    async def async_set_channel(self, index: int, value: int) -> None:
        """Einen Kanal (0 = Weiß, 1 = Blau, 2 = Grün, 3 = Rot) setzen, die anderen bleiben."""
        levels = list(self.data.status.levels) if self.data else [0] * self.channels
        levels[index] = value
        await self.async_set_levels(tuple(levels))

    async def _sleep(self, seconds: float) -> None:
        """Warten über den HA-Zeitplaner (in Tests per Zeitsprung steuerbar)."""
        done: asyncio.Future[None] = self.hass.loop.create_future()

        @callback
        def wake(_now: datetime) -> None:
            if not done.done():
                done.set_result(None)

        cancel = async_call_later(self.hass, seconds, wake)
        try:
            await done
        finally:
            cancel()

    async def async_set_color_simulation(self, on: bool) -> None:
        self._cancel_fade()
        if on:
            levels = self.desired.levels or (self.data.status.levels if self.data else (0,) * self.channels)
            await self._command(self._write(levels, force_start=True))
            return
        reply = await self._command(self.client.stop_color_simulation())
        self._set_auto()
        self._apply_reply(reply, color=False)
        await self.async_request_refresh()

    async def async_resume_profile(self) -> None:
        """Hand the lamp back to its own profile: end a manual color or daytime simulation and stop holding it.

        Unlike the switch this also works when the manual color is already lost (lamp restart): HA would
        otherwise restore it on the next poll.
        """
        self._cancel_fade()
        status = self.data.status
        if status.daytime_simulation:
            await self._command(self.client.stop_daytime_simulation())
        elif status.color_simulation:
            await self._command(self.client.stop_color_simulation())
        self._set_auto()
        self._note("back to the lamp's profile")
        await self.async_refresh()

    async def async_reload_profiles(self) -> None:
        """Read profile names, week plan and the active profile now instead of waiting for PROFILE_REFRESH."""
        self._profiles_at = None
        await self.async_refresh()

    async def async_select_profile(self, index: int) -> None:
        if not self.data or not self.data.profiles:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_profiles")
        self._cancel_fade()
        await self._command(self.client.set_week_profile(index, self.data.profiles.names))
        if self.data.status.color_simulation:
            await self._command(self.client.stop_color_simulation())
        self._set_auto()
        self._profiles_at = None
        await self.async_refresh()
        if self.program.rewrites:
            await self._apply_program()  # not at full brightness until the next night

    async def async_set_daytime_simulation(self, on: bool, position_min: int, duration_min: int) -> None:
        self._cancel_fade()
        if on:
            reply = await self._command(self.client.start_daytime_simulation(position_min, duration_min))
        else:
            reply = await self._command(self.client.stop_daytime_simulation())
        self._set_auto()
        self._apply_reply(reply, color=False)
        await self.async_request_refresh()

    def _set_auto(self) -> None:
        self._last_command = dt_util.utcnow()
        self.desired.mode = MODE_AUTO
        self.desired.expires = None
        self._save()

    async def async_set_week_day(self, day: int, index: int) -> None:
        """Profil eines Wochentags (0 = Montag) setzen, die anderen Tage bleiben."""
        if not self.data or not self.data.profiles:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_profiles")
        profiles = self.data.profiles
        week = list(profiles.week) if len(profiles.week) == 7 else [self.data.status.profile_index] * 7
        week[day] = index
        before = self.data.status.profile_index
        await self._command(self.client.set_week(tuple(week), profiles.names))
        self._profiles_at = None
        await self.async_refresh()
        if self.program.rewrites and self.data.status.profile_index != before:
            await self._apply_program()  # today's profile changed: not at full brightness until the next night

    async def async_set_clouds(self, intensity: int | None = None, motion: int | None = None) -> None:
        """Wolken (0–3) im heute aktiven Profil – nur im Wolken-Fenster (von/bis), nur wo Licht brennt."""
        if not self.data:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_profiles")
        async with self._program_work():
            prog = self.program
            current: HeliaLuxProfile = await self._command(self.client.profile(self.data.status.profile_index))
            raw = self._use_template(current.index)
            if raw is not None and not prog.rewrites:
                current = await self._restore(raw)  # still to be written back: first that, then the clouds
                raw = None
            cur_i, cur_m = current.clouds
            i = cur_i if intensity is None else max(0, min(3, intensity))
            m = cur_m if motion is None else max(0, min(3, motion))
            if i > 0 and m == 0:
                m = 2  # Wolken ohne Zug stehen still – mittlerer Zug als sinnvoller Start
            base = current if raw is None else _profile_from_dict(raw)
            clouded = base.with_clouds(i, m, prog.cloud_from, prog.cloud_to)
            if raw is not None:
                raw.update(_profile_to_dict(clouded))
                await self._rewrite(current)
            else:
                await self._write_profile(clouded, current)
                self.async_set_updated_data(replace(self.data, profile=clouded))
            window = f"{_hhmm(prog.cloud_from)}–{_hhmm(prog.cloud_to)}"
            self._note(f"clouds in {current.name}: intensity {i}, motion {m if i else 0}, {window}")

    # --- Sonnenverlauf und Eingewöhnung (rechnen täglich aus einer Vorlage) -----------------------

    def acclimatization_factor(self, today: date | None = None) -> float:
        prog = self.program
        if not prog.acclim_on or not prog.acclim_since:
            return 1.0
        days = ((today or dt_util.now().date()) - date.fromisoformat(prog.acclim_since)).days
        share = min(1.0, max(0.0, days / max(1, prog.acclim_weeks * 7)))
        return (prog.acclim_start + (100 - prog.acclim_start) * share) / 100

    @asynccontextmanager
    async def _program_work(self) -> AsyncIterator[None]:
        async with self._program_lock:
            self._check_open()
            yield

    def _check_open(self) -> None:
        """After an unload the next coordinator is in charge of the profiles."""
        if self._closing:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": "integration is being reloaded"},
            )

    def _use_template(self, index: int) -> dict[str, Any] | None:
        """Original of this profile; one of another profile (week plan) is parked, never overwritten."""
        prog = self.program
        if prog.template is None or prog.template["index"] != index:
            others = [t for t in (*prog.parked, prog.template) if t is not None]
            prog.template = next((t for t in others if t["index"] == index), None)
            prog.parked = [t for t in others if t["index"] != index]
            self._save()
        if prog.template is not None and prog.template.get("stale"):
            if not prog.rewrites:
                return None
            prog.template = {**_profile_to_dict(_profile_from_dict(prog.template)), "written": None}
            self._save()
        return prog.template

    def _forget_original(self, index: int) -> None:
        prog = self.program
        if prog.template is not None and prog.template["index"] == index:
            prog.template = None
        prog.parked = [t for t in prog.parked if t["index"] != index]
        self._save()

    def _set_aside(self, raw: dict[str, Any]) -> None:
        """Not written back any more, but not lost: like a leftover of an older version."""
        raw["stale"] = True
        self._save()

    async def _write_profile(self, new: HeliaLuxProfile, current: HeliaLuxProfile) -> HeliaLuxProfile | None:
        """The only way a profile gets into the lamp. Returns what the lamp has afterwards, None if it does not say."""
        if _curve(new) == _curve(current) and new.name == current.name:
            return current
        self._check_open()
        await self._command(self.client.save_profile(new, expected_times=current.times))
        if self._closing:
            return None
        try:
            return await self.client.profile(new.index)
        except HeliaLuxError as err:
            _LOGGER.debug("Profile P%s not read back: %s", new.index + 1, err)
            return None

    async def _write_computed(self, raw: dict[str, Any], new: HeliaLuxProfile, current: HeliaLuxProfile) -> None:
        """Replace the profile in the lamp by a computed one; its original is on disk before that."""
        self._check_open()
        raw.pop("tries", None)
        if _curve(new) != _curve(current):
            raw["written"] = None  # until the lamp confirms it
            await self._async_store()
        stored = await self._write_profile(new, current)
        # A lamp that still shows the previous profile has not confirmed anything: unknown, not "changed" later.
        if stored is not None and _curve(stored) == _curve(current) != _curve(new):
            stored = None
        raw["written"] = _curve(stored) if stored else None
        self._save()

    async def _restore(self, raw: dict[str, Any]) -> HeliaLuxProfile:
        """Write an original back, unless the profile was changed on the lamp since; returns what the lamp has now.

        The original is dropped only once the lamp reports it back.
        """
        original = _profile_from_dict(raw)
        current: HeliaLuxProfile = await self._command(self.client.profile(original.index))
        if _changed(raw, current):
            if _curve(current)[:2] != raw["written"][:2]:
                self._note(f"profile {current.name} was changed on the lamp, that stays")
                self._set_aside(raw)
                return current
            # Only the clouds were changed: the original brightness with the new clouds.
            if current.times == original.times:
                original = replace(original, cloud_intensity=current.cloud_intensity, cloud_motion=current.cloud_motion)
            else:
                original = original.with_clouds(*current.clouds, self.program.cloud_from, self.program.cloud_to)
            raw.update(_profile_to_dict(original))
        if _curve(current) != _curve(original):
            raw["written"] = _curve(current)  # if the answer gets lost, the lamp has either this or the original
            stored = await self._write_profile(replace(original, name=current.name), current)
            if stored is None:
                self._save()
                return replace(original, name=current.name)  # most likely; the next attempt looks again
            if _curve(stored) != _curve(original):
                raw["written"], raw["tries"] = _curve(stored), raw.get("tries", 0) + 1
                self._save()
                if raw["tries"] >= RESTORE_TRIES:
                    self._note(f"the lamp does not take the original of profile {current.name}", logging.WARNING)
                    self._set_aside(raw)
                return stored
            self._note(f"profile {current.name} back to the original")
            current = stored
        self._forget_original(original.index)
        return current

    async def _restore_originals(self) -> None:
        """Write all originals back; one that fails is kept for the next attempt and does not hold up the others."""
        self._originals_tried = dt_util.utcnow()
        failed: HomeAssistantError | None = None
        for raw in self.program.originals:
            self._check_open()
            try:
                profile = await self._restore(raw)
            except HomeAssistantError as err:
                failed = failed or err
                continue
            if profile.index == self.data.status.profile_index:
                self.async_set_updated_data(replace(self.data, profile=profile))
        if failed:
            raise failed

    async def async_set_program(self, key: str, value: Any) -> None:
        """Einstellung ändern und das Profil der Lampe sofort neu rechnen."""
        prog = self.program
        if key == "acclim_on" and value and not prog.acclim_on:
            prog.acclim_since = dt_util.now().date().isoformat()
        setattr(prog, key, value)
        self._save()
        self.async_update_listeners()
        if not self.data:
            return
        if key == "weather_on":
            if value:
                self._weather_written = None
                self._weather_check()
            return
        if key in ("cloud_from", "cloud_to"):
            i, m = self.data.profile.clouds if self.data.profile else (0, 0)
            if i:
                await self.async_set_clouds(i, m)
            return
        await self._apply_program()

    async def _apply_program(self) -> None:
        """Bring the lamp in line with sun cycle and acclimatization; with both off the originals go back."""
        if not self.data:
            return
        async with self._program_work():
            if self.program.rewrites:
                await self._rewrite()
            else:
                await self._restore_originals()

    async def _rewrite(self, current: HeliaLuxProfile | None = None) -> None:
        """Aktives Profil aus der Vorlage neu rechnen (Sonne, Eingewöhnung)."""
        prog = self.program
        if current is None:
            fetched: HeliaLuxProfile = await self._command(self.client.profile(self.data.status.profile_index))
            current = fetched
        raw = self._use_template(current.index)
        if raw is None:
            raw = prog.template = {**_profile_to_dict(current), "written": None}
        result = replace(_profile_from_dict(raw), name=current.name)
        if prog.sun_on:
            today = dt_util.now().date()
            rise = get_astral_event_date(self.hass, "sunrise", today)
            dusk = get_astral_event_date(self.hass, "sunset", today)
            if rise and dusk:
                result = result.shifted_to_sun(_minutes(rise), _minutes(dusk), prog.sun_earliest, prog.sun_latest)
        if prog.acclim_on:
            result = result.scaled(self.acclimatization_factor())
        await self._write_computed(raw, result, current)
        self._note(f"profile {result.name} recalculated (sun cycle: {prog.sun_on}, acclimatization: {prog.acclim_on})")
        self.async_set_updated_data(replace(self.data, profile=result))

    # --- Wolken nach Wetter --------------------------------------------------------------------------

    def weather_clouds(self) -> tuple[int, int] | None:
        entity = self.config_entry.options.get(CONF_WEATHER)
        state = self.hass.states.get(entity) if entity else None
        if state is None:
            return None
        return clouds_for(state.state, dict(state.attributes))

    @callback
    def _weather_event(self, _event: Any) -> None:
        self._weather_check()

    @callback
    def _weather_check(self) -> None:
        """Bei Wetteränderung die Wolken im Profil anpassen – nur wenn sich die Stufe ändert, höchstens alle 30 Min."""
        if not self.program.weather_on or not self.data or self.data.status.color_simulation:
            return
        wanted = self.weather_clouds()
        current = self.data.profile.clouds if self.data.profile else None
        if wanted is None or wanted == current:
            return
        now = dt_util.utcnow()
        if self._weather_written and now - self._weather_written < WEATHER_MIN_GAP:
            return
        self._weather_written = now
        self.config_entry.async_create_background_task(
            self.hass, self._weather_apply(*wanted), f"{DOMAIN} clouds from weather"
        )

    async def _weather_apply(self, intensity: int, motion: int) -> None:
        try:
            await self.async_set_clouds(intensity, motion)
            self._note(f"clouds from weather: intensity {intensity}, motion {motion}")
        except HomeAssistantError as err:
            _LOGGER.warning("%s: clouds from weather not set: %s", self.tank_name, err)

    @callback
    def _nightly(self, _now: datetime) -> None:
        prog = self.program
        if prog.rewrites:
            finished = prog.acclim_on and self.acclimatization_factor() >= 1
            self.config_entry.async_create_background_task(self.hass, self._safe_program(finished), f"{DOMAIN} nightly")

    async def _safe_program(self, finished: bool) -> None:
        prog = self.program
        if finished:
            prog.acclim_on = False
        try:
            await self._apply_program()
        except HomeAssistantError as err:
            # Not lost: the next night tries again, originals to be written back even earlier (`_schedule_originals`).
            _LOGGER.warning("%s: profile not recalculated overnight: %s", self.tank_name, err)
        if finished:
            self._note("acclimatization finished, full brightness")
            self._save()
            self.async_update_listeners()

    def profile_index(self, profile: str | None) -> int:
        """Profil per Name („My_Profile“, „Standard (P8)“) oder Platz („P8“, „8“); leer = heute aktives."""
        if not self.data or not self.data.profiles:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_profiles")
        if not profile:
            return self.data.status.profile_index
        names = self.data.profiles.names
        text = profile.strip()
        slot = text[1:] if text[:1] in "Pp" else text
        if slot.isdigit() and 1 <= int(slot) <= len(names):
            return int(slot) - 1
        labels = [f"{n} (P{i + 1})" if names.count(n) > 1 and names.index(n) != i else n for i, n in enumerate(names)]
        for candidates in (labels, list(names)):
            if text in candidates:
                return candidates.index(text)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="unknown_profile", translation_placeholders={"profile": text}
        )

    async def async_get_profile(self, profile: str | None) -> HeliaLuxProfile:
        """The profile as written by the user, without the changes of sun cycle and acclimatization."""
        index = self.profile_index(profile)
        current: HeliaLuxProfile = await self._command(self.client.profile(index))
        raw = next((t for t in self.program.originals if t["index"] == index), None)
        if raw is None or (not self.program.rewrites and _changed(raw, current)):
            return current
        return replace(_profile_from_dict(raw), name=current.name)

    async def async_save_profile(
        self, profile: str | None, points: list[dict[str, Any]], name: str | None = None
    ) -> HeliaLuxProfile:
        """Profil komplett neu setzen. Fehlt 00:00 oder 23:59, wird der letzte Punkt dorthin fortgesetzt.

        Wolken: pro Punkt `clouds`/`cloud_motion` (0–3); fehlen sie überall, bleibt die bisherige Wolken-Einstellung
        des Profils auf allen Punkten mit Licht.
        """
        index = self.profile_index(profile)
        async with self._program_work():
            current = await self._command(self.client.profile(index))
            rows = sorted(points, key=lambda p: p["time"])
            if rows and rows[0]["time"] != 0:
                rows.insert(0, {**rows[-1], "time": 0})
            if rows and rows[-1]["time"] != 1439:
                rows.append({**rows[-1], "time": 1439})
            times = [r["time"] for r in rows]
            if len(set(times)) != len(times) or not 2 <= len(rows) <= MAX_PROFILE_POINTS:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="bad_points",
                    translation_placeholders={"max": str(MAX_PROFILE_POINTS)},
                )
            colors = ("white", "blue", "green", "red")[: len(current.channels)]
            channels = tuple(tuple(int(r.get(c, 0)) for r in rows) for c in colors)
            lit = [any(ch[n] for ch in channels) for n in range(len(rows))]
            cur_i, cur_m = current.clouds
            if any("clouds" in r or "cloud_motion" in r for r in rows):
                ci = tuple(int(r.get("clouds", 0)) for r in rows)
                cm = tuple(int(r.get("cloud_motion", 0)) if ci[n] else 0 for n, r in enumerate(rows))
            else:
                ci = tuple(cur_i if on else 0 for on in lit)
                cm = tuple(cur_m if on and cur_i else 0 for on in lit)
            new = HeliaLuxProfile(index, name or current.name, tuple(times), channels, ci, cm)
            stored = await self._write_profile(new, current)
            self._note(f'profile P{index + 1} "{new.name}" saved ({len(times)} points)')
            for raw in (self.program.template, *self.program.parked):
                if raw is not None and raw["index"] == index:
                    # Written on purpose, so it is the new original, else the next night would undo it.
                    raw.update(_profile_to_dict(new), written=_curve(stored or current))
                    raw.pop("stale", None)
                    raw.pop("tries", None)
            if not self.program.rewrites and stored and _curve(stored) == _curve(new):
                self._forget_original(index)  # nothing is computed from it, and the lamp has it
            await self._async_store()
        self._profiles_at = None
        await self.async_refresh()
        if self.program.rewrites and index == self.data.status.profile_index:
            await self._apply_program()
        return new

    def set_keep_manual(self, on: bool) -> None:
        self.keep_manual = on
        self._save()

    def set_number(self, key: str, value: float) -> None:
        setattr(self, key, value)
        self._save()

    async def _command[T](self, aw: Awaitable[T]) -> T:
        try:
            return await aw
        except HeliaLuxError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def async_shutdown(self) -> None:
        goal = self._fade_goal
        self._cancel_fade()
        self._fade_goal = goal  # stored, the transition goes on after the restart
        self._closing = True
        async with self._program_lock:  # let a running profile change finish, its original belongs into the store
            if self._loaded:  # else the file would be overwritten with defaults
                await self._async_store()
        await super().async_shutdown()


def _minutes(when: datetime) -> int:
    local = dt_util.as_local(when)
    return local.hour * 60 + local.minute


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _mix(a: tuple[int, ...], b: tuple[int, ...], f: float) -> tuple[int, ...]:
    return tuple(round(x + (y - x) * f) for x, y in zip(a, b, strict=False))


def _on_the_way(levels: tuple[int, ...], start: tuple[int, ...], target: tuple[int, ...]) -> bool:
    """These levels are a step of the transition from start to target (rounding: 1 % per channel)."""
    largest = max(range(len(target)), key=lambda i: abs(target[i] - start[i]))
    if len(levels) != len(target) or target[largest] == start[largest]:
        return levels == target
    done = (levels[largest] - start[largest]) / (target[largest] - start[largest])
    way = zip(levels, _mix(start, target, done), strict=True)
    return 0 <= done <= 1 and all(abs(have - step) <= 1 for have, step in way)
