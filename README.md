# ISSTT IMPRO announcer

Presses buttons on the PA paging desk with servos and plays Kokoro TTS (Japanese and English) into its mic, at the times on the Cupkit schedule. Design: [`docs/superpowers/specs/2026-11-01-impro-announcer-design.md`](docs/superpowers/specs/2026-11-01-impro-announcer-design.md).

## First run

Needs [uv](https://docs.astral.sh/uv/), and for the firmware PlatformIO (`uv tool install platformio`). Sound plays with the best tool the machine has, logged at startup as `audio: playing with ...`: `pw-play` on PipeWire, else `paplay` on PulseAudio, else PortAudio through `sounddevice` (any other system, also Windows and macOS; install PortAudio then). The outputs for Settings → Audio output come from `pactl`, else `pw-dump`, else PortAudio's device list. With PortAudio, a device plugged in after the start shows up only after a restart.

```sh
uv sync
cp config.example.toml config.toml
mkdir -p voices
curl -L -o voices/kokoro-v1.0.onnx https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -L -o voices/voices-v1.0.bin https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

`config.toml`, `voices/`, `cache/` and `state/` are not in git. There are no secrets: the schedule comes from the public Cupkit page.

Speech is Kokoro, offline: Japanese first (voice `jf_alpha`), a short pause, then English (`af_bella` or `jf_alpha`, or a deep male voice: `am_onyx`, `am_fenrir` or `am_michael`). In `config.toml`, `[messages]` has fixed Japanese phrases `match_start_ja` and `match_end_ja` (no placeholders; empty means no Japanese), and `[tts]` has the switches `english` and `japanese`, `english_voice`, a speed per language (0.5 to 2.0), a volume per language (`english_volume`, `japanese_volume`, 0.1 to 2.0, on top of `[audio] volume`) and `pause_seconds`. All of these can also be set on the Settings page. A `config.toml` from before Kokoro (with `voice_model`) does not load: copy `config.example.toml` again. **ALLSTAR teams.** A match with a team whose name starts with `schedule.allstar_prefix` (default `ALLSTAR`, any case; empty turns it off) gets a notice in the end announcement before it, so whoever wants to play along has time to get to the hall: the end message, a pause of `announce.gap_seconds` (2 s), then the `allstar` message (Japanese `allstar_ja`, then English). Its placeholder `{places}` names hall and field, like "SC1 Field 3 and SC2 Field 6". The first matches of a day have no end before them: their notice comes with their start, before the start message. A config without these messages gets the defaults.

**Team names.** Switched on per language (Settings, or `announce.teams_english` and `teams_japanese`), the announcer names the teams per field in every hall, one short announcement per field (`teams`, or `teams_ref` with `teams_referee` on), Japanese then English per field: short texts are spoken more reliably than one long one. They come with the end announcement before the matches, after the ALLSTAR notice; when there is no end that recent (the first round of a day, or a break of more than `teams_first_minutes` between the end and the next start), they come `teams_first_minutes` (5) before the start, as an announcement of its own. Fields whose teams are not known yet ("1st of poule A, Round 1") are left out. If the names would make the announcement longer than `controller.max_hold_s`, they are left out and the rest plays; the history says so.

An announcement that would not fit in `controller.max_hold_s` (chime, speech, pauses and tail, plus 1 s) presses nothing and is recorded as failed.

Try it without hardware, with a mock servo controller:

```sh
uv run announcer --mock
```

Then open <http://127.0.0.1:8080>. Button actions are logged with timestamps. To replay a day quickly, add `--sim-start 2026-12-19T08:55 --sim-speed 60`: a simulator run keeps its state in `state/sim/`, and audio is mocked at any speed other than 1.

### Schedule from a file

`uv run announcer --source file` reads `schedule.file` from `config.toml` (default `schedule.json`) instead of Cupkit:

```json
{
  "matches": [
    {
      "start": "2026-12-19T09:00:00",
      "hall": "SC1",
      "field": "Field 1",
      "home": "A1",
      "away": "A4",
      "referee": "E1",
      "round": "Round 1"
    }
  ]
}
```

`match_minutes` is optional per match and overrides the minutes per round in the config. A `start` without an offset is in the configured timezone.

### Flashing

```sh
pio run -d firmware -e nucleo_f767zi -t upload   # or -e nucleo_f746zg for the spare board
```

Commands and failsafes: [`firmware/PROTOCOL.md`](firmware/PROTOCOL.md).

### Last bench step

Before taking the rig to the desk, set the final `rest` (45, from the bench calibration) in `config.toml` and connect once with `uv run announcer`, with the board on the servo rail. The firmware drives the servos to the rest in its flash at power-on, before the host sends any config. So the rest left over from bench tests decides what the servos do at the next power-on, and at the wrong rest a cam can hold a button down. Keep the plungers out until this connect has happened. The F746 spare board keeps rests in RAM only: after a power cycle it drives nothing until the host connects.

## On site

- [On-site checklist](docs/onsite-checklist.md): Friday setup and evening test, then the Saturday and Sunday mornings.
- [Wiring](hardware/wiring.md)
- [CAD and assembly](hardware/cad/README.md)
- [Bill of materials](hardware/BOM.md)

**Still open until done on site:** the alarm and Koppel cover checks (checklist 0.3) are unproven, and the rig does not run on the desk until they pass. Spreken release is untested on real servos (checklist 0.4).

**Accepted risk:** if the 5 V adapter fails during a hold, no failsafe can act and SPREKEN may stay down. Tim accepted this on 2026-11-02. The bench test and the manual recovery are in checklist 0.5.

## Tests

```sh
uv run pytest
```

No network and no hardware.
