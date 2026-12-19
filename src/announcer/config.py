"""Configuration loading, validation and saving (TOML)."""

from __future__ import annotations

import re
import string
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

import tomli_w

FORBIDDEN_NAME_PARTS = ("KOPPEL", "ONTRUIM", "ALARM")  # must never get an actuator
ALLOWED_PLACEHOLDERS = {"time", "count", "fields", "halls", "places"}
REQUIRED_MESSAGES = ("match_start", "match_end")
# am_onyx, am_fenrir and am_michael: deep American male voices, the "game announcer" choice
ENGLISH_VOICES = ("af_bella", "jf_alpha", "am_onyx", "am_fenrir", "am_michael")
JAPANESE_VOICES = ("jf_alpha",)
JA_SUFFIX = "_ja"  # message key of a fixed Japanese phrase: match_start -> match_start_ja
MIN_SPEED, MAX_SPEED = 0.5, 2.0  # Kokoro's speed range
MAX_PAUSE_S = 5.0
MIN_VOLUME, MAX_VOLUME = 0.1, 2.0  # per-language loudness; above 1, loud peaks are clipped
# sample values with the same types as planner.render_message, for a trial render
SAMPLE_RENDER = {
    "time": "09:00",
    "count": 1,
    "fields": "Field 1",
    "halls": "SC1",
    "places": "SC1 Field 3",
    "hall": "SC1",
    "field": "Field 1",
    "home": "Team A",
    "away": "Team B",
    "referee": "Team C",
}
# the team-name messages speak one match each: they take that match's placeholders, and
# their Japanese versions may use them too (team names are spoken as written)
MATCH_PLACEHOLDERS = {"hall", "field", "home", "away", "referee"}
MATCH_MESSAGES = ("teams", "teams_ref")
MAX_ANGLE = 180
MAX_CHANNEL = 7
# firmware limits (firmware/PROTOCOL.md): WATCHDOG and MAXHOLD caps
MAX_WATCHDOG_MS = 10_000
MAX_MAXHOLD_MS = 120_000
MIN_SPREKEN_TRAVEL_DEG = 10  # a SPREKEN rest closer to press than this may keep it pressed


class ConfigError(Exception):
    pass


@dataclass
class Actuator:
    channel: int
    rest: int
    press: int
    press_ms: int = 250
    release_ms: int = 250


@dataclass
class Controller:
    port: str = "/dev/ttyACM0"
    keepalive_ms: int = 500
    watchdog_ms: int = 2000
    max_hold_s: int = 120  # the firmware maximum: long holds (ALLSTAR, team names) fit


@dataclass
class Announce:
    halls: list[str] = field(default_factory=lambda: ["SC1", "SC2", "SC3"])
    chime_seconds: float = 3.0
    tail_seconds: float = 0.5
    deselect_zones_after: bool = False
    lead_seconds: float | None = None
    late_threshold_seconds: int = 60
    merge_window_seconds: int = 30
    gap_seconds: float = 2.0  # silence between two announcements in one hold (end, then ALLSTAR)
    allstar_japanese: bool = True  # the ALLSTAR notice's own language switches, on top of
    allstar_english: bool = True  # tts.japanese and tts.english
    # team names per field, with the end announcement before the matches; the first round of
    # a day gets them teams_first_minutes before its start. Off unless a language is on.
    teams_japanese: bool = False
    teams_english: bool = False
    teams_referee: bool = False  # also name the referee team
    teams_first_minutes: int = 5


@dataclass
class Tts:
    model: str = "voices/kokoro-v1.0.onnx"
    voices: str = "voices/voices-v1.0.bin"
    cache_dir: str = "cache/tts"
    english: bool = True
    english_voice: str = "af_bella"
    english_speed: float = 1.0
    japanese: bool = True
    japanese_voice: str = "jf_alpha"
    japanese_speed: float = 1.0
    pause_seconds: float = 0.5
    english_volume: float = 1.0  # loudness of each language's clips, on top of audio.volume
    japanese_volume: float = 1.0


@dataclass
class Audio:
    device: str | None = None
    volume: float = 1.0


def _default_round_minutes() -> dict[str, int]:
    return {"Round 1": 15, "Round 2": 15, "Round 3": 20, "Round 4": 20, "Round 5": 20}


@dataclass
class Schedule:
    kind: Literal["cupkit", "file"] = "cupkit"
    matches_urls: list[str] = field(default_factory=list)
    round_minutes: dict[str, int] = field(default_factory=_default_round_minutes)
    file: str = "schedule.json"
    poll_seconds: int = 60
    store: str = "state/schedule.json"
    default_match_minutes: int = 20
    timezone: str = "Europe/Amsterdam"
    allstar_prefix: str = "ALLSTAR"  # team names starting with this (any case); empty = off


def _default_messages() -> dict[str, str]:
    return {
        "match_start": "Referees, you may start the matches.",
        "match_end": "Referees, you may end the matches.",
        "allstar": (
            # "All-Star", not "ALLSTAR": in capitals the voice may spell it out letter by letter
            "In the next matches, All-Star plays in {places}. "
            "Anyone who would like to play along is welcome to join."
        ),
        "teams": "{hall}, {field}: {home} versus {away}.",
        "teams_ja": "{hall}、{field}、{home} 対 {away}。",
        "teams_ref": "{hall}, {field}: {home} versus {away}, refereed by {referee}.",
        "teams_ref_ja": "{hall}、{field}、{home} 対 {away}、審判は {referee}。",
        "allstar_ja": (
            "次の試合では、オールスターチームが出場します。"
            "参加したい方は、どなたでも参加できます。場所は英語でお知らせします。"
        ),
    }


@dataclass
class Config:
    controller: Controller = field(default_factory=Controller)
    actuators: dict[str, Actuator] = field(default_factory=dict)
    announce: Announce = field(default_factory=Announce)
    messages: dict[str, str] = field(default_factory=_default_messages)
    tts: Tts = field(default_factory=Tts)
    audio: Audio = field(default_factory=Audio)
    schedule: Schedule = field(default_factory=Schedule)


def _check_template(name: str, template: str) -> None:
    per_match = name.removesuffix(JA_SUFFIX) in MATCH_MESSAGES
    allowed_names = MATCH_PLACEHOLDERS if per_match else ALLOWED_PLACEHOLDERS
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as e:
        raise ConfigError(f"message {name!r} is not a valid template: {e}") from e
    for _literal, field_name, _spec, _conv in parsed:
        if field_name is not None and field_name not in allowed_names:
            allowed = ", ".join(sorted(allowed_names))
            raise ConfigError(
                f"message {name!r} uses unknown placeholder {{{field_name}}}; allowed: {allowed}"
            )
    try:
        template.format_map(SAMPLE_RENDER)
    except Exception as e:  # e.g. a format spec that does not fit the value: {fields:d}
        raise ConfigError(f"message {name!r} cannot be rendered: {e}") from e


def ja_key(kind: str) -> str:
    return kind + JA_SUFFIX


def _check_ja_phrase(name: str, phrase: str) -> None:
    if "{" in phrase or "}" in phrase:
        raise ConfigError(
            f"message {name!r}: Japanese messages are fixed phrases, without {{ or }}"
        )


def _check_tts(t: Tts) -> None:
    if t.english_voice not in ENGLISH_VOICES:
        raise ConfigError(f"tts.english_voice {t.english_voice!r} must be one of {ENGLISH_VOICES}")
    if t.japanese_voice not in JAPANESE_VOICES:
        raise ConfigError(
            f"tts.japanese_voice {t.japanese_voice!r} must be one of {JAPANESE_VOICES}"
        )
    for name in ("english_speed", "japanese_speed"):
        if not MIN_SPEED <= getattr(t, name) <= MAX_SPEED:
            raise ConfigError(f"tts.{name} must be in {MIN_SPEED}..{MAX_SPEED}")
    for name in ("english_volume", "japanese_volume"):
        if not MIN_VOLUME <= getattr(t, name) <= MAX_VOLUME:
            raise ConfigError(f"tts.{name} must be in {MIN_VOLUME}..{MAX_VOLUME}")
    if not 0 <= t.pause_seconds <= MAX_PAUSE_S:
        raise ConfigError(f"tts.pause_seconds must be in 0..{MAX_PAUSE_S:g}")


def _is_forbidden(name: str) -> bool:
    normalised = re.sub(r"[^A-Z0-9]", "", name.upper())
    return any(part in normalised for part in FORBIDDEN_NAME_PARTS)


def _check_halls(cfg: Config) -> None:
    halls = cfg.announce.halls
    if not halls:
        raise ConfigError("select at least one hall to announce in")
    if len(set(halls)) != len(halls):
        raise ConfigError(f"a hall is listed more than once: {halls}")
    for hall in halls:
        if hall == "SPREKEN":
            raise ConfigError("SPREKEN is not a hall")
        if hall not in cfg.actuators:
            raise ConfigError(f"hall {hall!r} has no actuator")


def validate(cfg: Config) -> None:
    # controller
    c = cfg.controller
    if not 1 <= c.watchdog_ms <= MAX_WATCHDOG_MS:
        raise ConfigError(f"controller.watchdog_ms={c.watchdog_ms} not in 1..{MAX_WATCHDOG_MS}")
    max_hold_s = MAX_MAXHOLD_MS // 1000
    if not 1 <= c.max_hold_s <= max_hold_s:
        raise ConfigError(f"controller.max_hold_s={c.max_hold_s} not in 1..{max_hold_s}")
    if not 1 <= c.keepalive_ms <= c.watchdog_ms // 2:  # a late ping must not trip the watchdog
        raise ConfigError(
            f"controller.keepalive_ms={c.keepalive_ms} must be in 1..watchdog_ms // 2"
        )
    # actuators
    channels: dict[int, str] = {}
    for name, act in cfg.actuators.items():
        if _is_forbidden(name):
            raise ConfigError(f"actuator {name!r} is forbidden (must never be pressed)")
        for attr in ("rest", "press"):
            value = getattr(act, attr)
            if not isinstance(value, int) or not 0 <= value <= MAX_ANGLE:
                raise ConfigError(f"actuator {name!r}: {attr}={value!r} not in 0..{MAX_ANGLE}")
        for attr in ("press_ms", "release_ms"):
            if getattr(act, attr) < 0:
                raise ConfigError(f"actuator {name!r}: {attr} must be >= 0")
        if not isinstance(act.channel, int) or not 0 <= act.channel <= MAX_CHANNEL:
            raise ConfigError(f"actuator {name!r}: channel={act.channel!r} not in 0..{MAX_CHANNEL}")
        if act.channel in channels:
            raise ConfigError(
                f"actuators {channels[act.channel]!r} and {name!r} share channel {act.channel}"
            )
        channels[act.channel] = name
    if "SPREKEN" not in cfg.actuators:
        raise ConfigError("actuator 'SPREKEN' is required")
    spreken = cfg.actuators["SPREKEN"]
    if abs(spreken.rest - spreken.press) < MIN_SPREKEN_TRAVEL_DEG:
        raise ConfigError(
            f"SPREKEN rest {spreken.rest} is within {MIN_SPREKEN_TRAVEL_DEG} degrees "
            f"of press {spreken.press}"
        )
    _check_halls(cfg)
    # messages
    for key in REQUIRED_MESSAGES:
        if key not in cfg.messages:
            raise ConfigError(f"message {key!r} is required")
    for name, template in cfg.messages.items():
        if name.endswith(JA_SUFFIX) and name.removesuffix(JA_SUFFIX) not in MATCH_MESSAGES:
            _check_ja_phrase(name, template)
        else:
            _check_template(name, template)
    _check_tts(cfg.tts)
    if not 0 <= cfg.announce.teams_first_minutes <= 60:
        raise ConfigError("announce.teams_first_minutes must be in 0..60")
    if cfg.announce.gap_seconds < 0:
        raise ConfigError("announce.gap_seconds must not be negative")
    # schedule
    for round_name, minutes in cfg.schedule.round_minutes.items():
        if not isinstance(minutes, int) or minutes <= 0:
            raise ConfigError(f"round_minutes[{round_name!r}] must be a positive integer")
    if cfg.schedule.default_match_minutes <= 0:
        raise ConfigError("default_match_minutes must be positive")
    if cfg.schedule.kind not in ("cupkit", "file"):
        raise ConfigError(f"schedule.kind {cfg.schedule.kind!r} must be 'cupkit' or 'file'")


def _section(cls: type, data: Any, name: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"[{name}] must be a table")
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"[{name}]: unknown keys {sorted(unknown)}")
    try:
        return cls(**data)
    except TypeError as e:
        raise ConfigError(f"[{name}]: {e}") from e


def _from_dict(raw: dict[str, Any]) -> Config:
    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"unknown sections {sorted(unknown)}")
    kwargs: dict[str, Any] = {}
    for name, cls in (
        ("controller", Controller),
        ("announce", Announce),
        ("tts", Tts),
        ("audio", Audio),
        ("schedule", Schedule),
    ):
        if name in raw:
            kwargs[name] = _section(cls, raw[name], name)
    if "actuators" in raw:
        acts = raw["actuators"]
        if not isinstance(acts, dict):
            raise ConfigError("[actuators] must be a table")
        kwargs["actuators"] = {n: _section(Actuator, a, f"actuators.{n}") for n, a in acts.items()}
    if "messages" in raw:
        msgs = raw["messages"]
        if not isinstance(msgs, dict) or not all(isinstance(v, str) for v in msgs.values()):
            raise ConfigError("[messages] must be a table of strings")
        # the ALLSTAR messages came later: a config without them gets the defaults
        defaults = {
            k: v for k, v in _default_messages().items() if k.startswith(("allstar", "teams"))
        }
        kwargs["messages"] = defaults | dict(msgs)
    return Config(**kwargs)


def load(path: Path) -> Config:
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    cfg = _from_dict(raw)
    validate(cfg)
    return cfg


class ConfigGuard:
    """Remembers a config file's content, to notice edits made outside the program."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._content = self._read()

    def _read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except OSError:
            return None

    def changed(self) -> bool:
        return self._read() != self._content

    def refresh(self) -> None:
        self._content = self._read()


def _strip_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_none(v) for k, v in value.items() if v is not None}
    return value


def save(cfg: Config, path: Path) -> None:
    validate(cfg)
    data = _strip_none(asdict(cfg))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(tomli_w.dumps(data))
    tmp.replace(path)
