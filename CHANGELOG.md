# Changelog

## Unreleased

## 26.12.5 – 22.12.2026

- **Fix:** removing the lamp left the notice about its wrong clock under Repairs until the next restart. It now goes with it.

## 26.12.4 – 22.12.2026

- **Fix: different profiles per weekday with sun cycle or acclimatization.** Home Assistant kept only one original profile. When the week plan switched to another profile, the first original was lost: that profile stayed changed in the lamp for good, and acclimatization dimmed it again every time it came back (50 % of 50 %). Now every profile has its own original, and all of them are written back when both switches are off. If one of your profiles is already too dark, write it again in the Juwel app or with `helialux.set_profile` while both switches are off.
- **Fix:** a profile written with `helialux.set_profile` while sun cycle or acclimatization runs was undone the next night. It is now the new original and gets shifted and dimmed like the rest. `helialux.get_profile` returns the original.
- Picking another profile (also for today in the week plan) during acclimatization dims it right away instead of running it at full brightness until the next night.
- **Fix:** if the lamp is unreachable when you switch sun cycle or acclimatization off, or in the last night of the acclimatization, the original profiles are written back once the lamp answers again. Before, they stayed changed. A profile that cannot be written no longer holds up the others.
- When sun cycle and acclimatization are switched off, a profile that was changed in the Juwel app since Home Assistant last wrote it stays as it is, instead of being replaced by the original. If only its clouds were changed, the original goes back with the new clouds. The original is not deleted: it is used again when sun cycle or acclimatization is switched on while that profile runs. To replace it for good, write the profile with `helialux.set_profile`.
- An original counts as written back only once the lamp reports it. If the lamp does not take it, Home Assistant stops after three attempts and logs a warning.
- A lamp that still reports the previous profile right after writing no longer makes Home Assistant take its own dimmed
  profile for a change made in the app.
- **Fix:** reloading the integration while the lamp is slow to answer could leave a profile dimmed: the previous instance still wrote after the new one had started.
- A profile the lamp already has is not written again. Before, clouds from the weather wrote it every 30 minutes if there was no light in the cloud window.
- **Fix:** the original is stored before the lamp gets the changed profile. A power cut of the Home Assistant machine right after that could turn the dimmed profile into the original.
- **Fix:** profile changes at the same moment (for example `helialux.set_profile` while acclimatization is switched off) run one after the other, so none of them gets lost.
- A profile renamed in the Juwel app keeps its new name while sun cycle or acclimatization runs.
- Smaller database: the curve attribute of the profile sensor and `last_success` of the reachable sensor are no longer written to the recorder history (about a tenth of the previous attribute data). They still show on the entities.
- The acclimatization duration says "(weeks)" in its name instead of showing the bare unit "w". The entity ID stays the same.
- **Transitions survive a restart:** if Home Assistant restarted during a long transition, for example a 60 minute sunset, the light stayed at the half dimmed step. The transition now goes on for the time left, or goes straight to its target if the time is over. If the lamp was changed in the Juwel app meanwhile, that change stays.

## 26.12.3 – 20.12.2026

- `helialux.set_channels` without any channel (for example only `transition`) is refused with a clear message.
  Before, it wrote the current values, which started the manual colour and froze the profile.
- `helialux.set_profile`: a new name with a character the lamp cannot store (`& = [ ] ;` or quotes) names those
  characters in the error, instead of "does not match the expected pattern".
- Action descriptions explain the cloud values 0 to 3 of `set_profile` and that `set_channels` needs one channel,
  in all four languages.
- README and project page: what is new in 26.12, the daytime simulation start is given in hours (14.5 = 14:30).

## 26.12.2 – 20.12.2026

- New button **Back to profile** (`button.<tank>_resume_profile`): ends the manual colour or daytime simulation and
  hands the lamp back to its own profile in one press. It also works after a lamp restart lost the manual colour,
  where Home Assistant would otherwise bring it back.
- New button **Reload profiles** (`button.<tank>_reload_profiles`, diagnostic): reads profile names, week plan and
  the active profile right away instead of within 10 minutes, handy after changes in the Juwel app.
- Dutch and French translations.

## 26.12.1 – 20.12.2026

- Setup and "Reconfigure" accept an address copied from the browser (`http://192.0.2.10/`): only host and port are
  stored, and `https://` sets the protocol. Before, the lamp was not found.
- The aquarium name needs at least one letter or digit. A name of only emoji or punctuation gave entity IDs like
  `light.unknown_light`; spaces around the name are trimmed.
- The setup forms explain each field (address, name, protocol), in English and German.

## 26.11.5 – 20.11.2026

- Turning the light off with a transition no longer remembers the last dim step of the fade: turning it on
  again without values brings back the mix from before, not a barely lit one.
- Error messages from the lamp, warnings in the log and the diagnostics log are in English now (were German).

## 26.11.4 – 05.11.2026

- README and project page: new layout, shorter and easier to scan, with one table at the core.

## 26.11.3 – 04.11.2026

- **Own domain `helialux`** (was `juwel_helialux`, the domain of MrSleeps' integration). HeliaLux can now be
  installed next to it and no longer takes over its entries, unique IDs or stored values.
- **Breaking:** existing installations of HeliaLux are not moved over automatically. The update installs into the
  new folder `custom_components/helialux` and leaves `custom_components/juwel_helialux` in place, so the old entry
  keeps running: switch off sun cycle and acclimatization, delete the old entry, delete the old folder by hand,
  restart and set the lamp up again with the same aquarium name. Entity IDs and history stay; device automations,
  area, names and labels are set again. While the old version is still installed, setting up a lamp is refused and a repair notice explains the steps.
- Actions are now `helialux.set_channels`, `helialux.get_profile` and `helialux.set_profile`.
- unique_ids and the device identifier are based on the entry instead of the aquarium name, so two lamps with the
  same name no longer collide. Steps in the README under "Moving over".

## 26.11.2 – 02.11.2026

- **DHCP discovery:** Home Assistant recognises the lamp by its MAC address (prefix registered to JUWEL Aquarium)
  and offers it under "Discovered"; only the aquarium name is asked for. A lamp that is already set up is not
  offered again.
- **New IP address picked up by itself:** when a known lamp shows up under a new address, its entry is updated and
  reloaded. Entries taken over from the old integration (lamp URL as unique_id) are found through the MAC of their
  device. Addresses entered as host names stay as they are.
- Entries with the lamp URL as unique_id switch to the lamp's MAC address, when that is unambiguous (the device
  reported exactly one MAC and no other entry uses it). Entity IDs, unique_ids of the entities, history and device
  stay unchanged.

## 26.11.1 – 02.11.2026

- "Reconfigure" only accepts the lamp that belongs to the entry: another HeliaLux lamp at the new address is
  rejected instead of taking the entry over. Entries created by this integration compare the MAC (unique_id),
  entries taken over from the old integration (lamp URL as unique_id) compare with the MAC of their device.
- `docs/ha-annahmen.md`: what the integration relies on in Home Assistant and which test covers it.
- Prepared for public release: Apache 2.0 license and NOTICE, English README with pictures in the project theme,
  project website (`docs/index.html`), issue template, HACS validation workflow, this changelog.
- Tests, examples and service descriptions use fictitious addresses, MAC and profile names.

## 26.10.2 – 19.10.2026

- Clouds from weather: wind speed in knots and feet per second is now converted correctly.
- "Hold state" starts only one run even for two polls in quick succession, instead of addressing the lamp twice.
- Quieter log: losing the manual colour is logged as a single warning instead of twice; the other diagnostic log
  entries use fitting log levels.
- **Fix:** Before the first point of a profile, channel values were extrapolated incorrectly. The value of the first
  point now applies there, as on the lamp.
- **Fix:** Profile names with characters the lamp cannot store (`& = [ ] ;` and quotes) are now also rejected when
  saving, instead of mangling the profile on the lamp.
- **Fix:** Unexpected responses from the lamp (broken weekly schedule, unusual reply when switching) no longer cause an
  unclear error but are treated as "unreadable".
- Tooling: GitHub checks (ruff, mypy, translations, pytest with a coverage threshold, hassfest, weekly against the
  latest Home Assistant), `tools/pruefe-uebersetzungen.py` and `tools/next-version` from the shared template.

## 26.10.1 – 16.10.2026

- **New version numbers:** From now on the version counts **year.month.number of the release in that month**:
  `26.10.1` is the first release in October 2026, next month starts again at `.1` (for example `26.11.1`). The jump
  from `1.0.1` to `26.10.1` is intentional: Home Assistant recognises `26.10.1` as newer, and the update shows up as
  usual. No other changes.

## 1.0.1 – 13.10.2026

- Checked against the Integration Quality Scale (self-assessed silver, see `quality_scale.yaml`).
- Diagnostics also hide the IP address in error texts and events.
- Deleting the entry also removes the stored desired state.
- Type checking with `mypy --strict`, code owner `@SH1FT-W`.
- README: all entities, setup and options, supported devices, data updates, troubleshooting, removal.

## 1.0.0 – 07.10.2026

- First version: a rewrite replacing MrSleeps' Juwel HeliaLux integration with the same domain and the same unique
  IDs (entity IDs, history, device and automations stay).
- Light as an RGBW lamp with absolute channel values, real transitions, switching on brings back the last mix.
- A slider per channel (white, blue, green, red, 0 to 100 %); on the first start a running manual colour is taken over.
- Holds what Home Assistant set: restores the colour after a power cut or lamp restart, extends the manual colour
  simulation before it runs out, takes over changes made in the Juwel app, steps back when the daytime simulation runs.
- Service `set_channels`, services `get_profile` and `set_profile` (profiles saved permanently in the lamp).
- Profile for all days or per weekday, profile curve as attributes, cloud intensity and motion.
- Cloud window, sun cycle (morning and evening follow sunrise and sunset), acclimatization over weeks, clouds from a
  weather entity.
- Diagnostics: reachable, lamp clock offset with a repair issue from 10 minutes, remaining colour simulation time,
  diagnostics download.
