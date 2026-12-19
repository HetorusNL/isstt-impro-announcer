"""GUI logic without NiceGUI: formatting, history rows, config edits, the talk button."""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from announcer import config
from announcer.audio.player import Player, SoundPlayer
from announcer.audio.tts import with_gain
from announcer.config import MIN_SPREKEN_TRAVEL_DEG, Config, ConfigError, ConfigGuard
from announcer.engine import HistoryEntry, Key
from announcer.model import Session
from announcer.planner import is_allstar
from announcer.sequencer import SPREKEN, _uninterruptible
from announcer.speech import Lang, NoSpeech, Part

log = logging.getLogger(__name__)

REPLAYABLE = ("skipped", "missed", "failed")
TEST_PHRASE = "This is a test announcement."
TEST_PHRASE_JA = "これはテストのアナウンスです。"
KIND_LABELS = {
    "match_start": "start",
    "match_end": "end",
    "allstar": "ALLSTAR",
    "teams": "teams",
    "manual_text": "manual",
}
DEFAULT_OUTPUT = "System default (whatever the laptop uses)"
PREVIEW_GUARD_S = 30.0  # no preview this close before a session: it would share the audio device
QUEUED_TEXT_SHOWN = 60


def hall_choices(cfg: Config) -> list[str]:
    """Zone buttons the operator may select: every actuator except SPREKEN."""
    return [name for name in cfg.actuators if name != SPREKEN]


def fmt_countdown(seconds: float) -> str:
    if seconds <= 0:
        return "now"
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def fmt_age(now: datetime, at: datetime | None) -> str:
    if at is None:
        return "never"
    seconds = max(0, int((now - at).total_seconds()))
    return f"{seconds} s ago" if seconds < 120 else f"{seconds // 60} min ago"


def session_kinds(session: Session) -> str:
    return " + ".join(KIND_LABELS.get(a.kind, a.kind) for a in session.announcements)


def session_matches(session: Session) -> int:
    """Matches the session starts or ends. An ALLSTAR notice names matches of the next start,
    which the start announcement counts later, so they are not counted here."""
    return sum(
        len(a.matches) for a in session.announcements if a.kind not in ("allstar", "teams")
    )


def fmt_session_times(session: Session) -> str:
    """When the session starts, and when its chime is due."""
    due = session.announcements[0].due
    return f"{session.start_at:%a %H:%M:%S} (due {due:%H:%M:%S})"


def number(value: object, label: str) -> float:
    """A number field's value; a cleared field raises ValueError naming it."""
    if value is None or value == "":
        raise ValueError(f"{label} is empty")
    return float(value)  # type: ignore[arg-type]


def queued_notice(parts: Sequence[Part]) -> str:
    return "queued: " + " ".join(text for _, text in parts)


def queued_label(session: Session) -> str:
    ann = session.announcements[0]
    en, ja = (ann.text or "").strip(), (ann.text_ja or "").strip()
    text = " ".join(t for t in (f"「{ja}」" if ja else "", en) if t)
    shown = text if len(text) <= QUEUED_TEXT_SHOWN else text[: QUEUED_TEXT_SHOWN - 3] + "..."
    return f"queued: {shown} ({', '.join(session.halls) or 'no halls: SPREKEN only'})"


def cancel_queued(engine: Any, session: Session) -> str | None:
    """Cancel a queued manual text. Returns an error or None."""
    return None if engine.cancel_manual(session) else "it already started"


def fmt_key(key: Key) -> str:
    kind, due = key
    try:
        when = datetime.fromisoformat(due).strftime("%a %H:%M")
    except ValueError:
        when = due
    return f"{KIND_LABELS.get(kind, kind)} {when}"


@dataclass(frozen=True)
class HistoryRow:
    at: datetime
    key: Key
    status: str
    detail: str
    replayable: bool  # show "play now"


def history_rows(history: Sequence[HistoryEntry]) -> list[HistoryRow]:
    """Newest first; only the latest entry of a skipped/missed/failed key can be replayed."""
    seen: set[Key] = set()
    rows = []
    for entry in reversed(history):
        latest = entry.key not in seen
        seen.add(entry.key)
        rows.append(
            HistoryRow(
                entry.at,
                entry.key,
                entry.status,
                entry.detail,
                latest and entry.status in REPLAYABLE,
            )
        )
    return rows


def list_signature(engine: Any, upcoming_limit: int) -> tuple[Any, ...]:
    """Changes whenever the dashboard lists need rebuilding."""
    return (
        len(engine.history),
        tuple(engine.upcoming[:upcoming_limit]),
        engine.current,
        tuple(engine.queued),
    )


def banner_text(engine: Any) -> str | None:
    """The red dashboard banner: schedule source trouble, or None."""
    parts = []
    if engine.source_error is not None:
        parts.append(f"Schedule source error: {engine.source_error}")
    if engine.source_skipped:
        n = engine.source_skipped
        parts.append(
            f"{n} time block{'s' if n != 1 else ''} could not be read from the schedule "
            "page: those matches are NOT planned"
        )
    return " | ".join(parts) or None


def safe_spreken_rest(rest: int, press: int, saved_rest: int) -> int:
    """The rest for a SPREKEN calibration move: too close to press counts as a press.

    Calibrator.jog then returns the servo to the saved rest shortly after, instead of
    leaving SPREKEN down because a slider called that position rest.
    """
    return rest if abs(rest - press) >= MIN_SPREKEN_TRAVEL_DEG else saved_rest


def desk_busy(engine: Any) -> bool:
    """A session or talk is using the desk: calibration actions must wait."""
    return engine.current is not None or engine.talking


def preview_refusal(engine: Any, now: datetime) -> str | None:
    """Why a message preview may not play now, or None.

    It shares the audio device with the announcements: sounddevice's play would cut one off.
    """
    if desk_busy(engine):
        return "Preview refused: a session or talk is using the desk."
    if engine.upcoming:
        left = (engine.upcoming[0].start_at - now).total_seconds()
        if left < PREVIEW_GUARD_S:
            return f"Preview refused: the next session starts within {PREVIEW_GUARD_S:g} s."
    return None


class _Reloadable(Protocol):
    cfg: Config

    async def reload_config(self, cfg: Config) -> None: ...


async def apply_config(
    engine: _Reloadable,
    path: Path,
    edit: Callable[[Config], None],
    player: object | None = None,
    guard: ConfigGuard | None = None,
) -> str | None:
    """Edit a copy of the live config, save it, reload the engine. Returns an error or None."""
    if guard is not None and guard.changed():
        return f"{path} changed on disk since it was loaded: not saved. Restart the announcer."
    cfg = copy.deepcopy(engine.cfg)
    try:
        edit(cfg)
        config.save(cfg, path)
    except (ConfigError, ValueError, TypeError) as e:
        return str(e)
    except OSError as e:
        return f"cannot save {path}: {e}"
    if guard is not None:
        guard.refresh()
    try:
        await engine.reload_config(cfg)
    except Exception as e:
        log.exception("reload_config failed")
        return f"saved, but applying it failed: {e!r}"
    if isinstance(player, SoundPlayer):  # the engine does not own the player
        player.volume = cfg.audio.volume
        player.device = cfg.audio.device
    return None


class _Talker(Protocol):
    async def talk_start(self, halls: Sequence[str]) -> None: ...

    async def talk_stop(self) -> None: ...


class TalkHold:
    """Hold-to-talk button: press starts a talk in the background, release always stops it.

    talk_start waits for the desk lock, so a release can come before the talk holds
    SPREKEN; the talk is then stopped as soon as talk_start returns.
    """

    def __init__(self, engine: _Talker) -> None:
        self._engine = engine
        self._task: asyncio.Task[None] | None = None
        self._released = True
        self._owns = False  # this button started the engine's current talk
        self.error: str | None = None

    @property
    def pressed(self) -> bool:
        return self._task is not None and not self._task.done()

    def press(self, halls: Sequence[str]) -> None:
        if self.pressed:  # e.g. touchstart followed by an emulated mousedown
            return
        self._released = False
        self.error = None
        self._task = asyncio.create_task(self._run(tuple(halls)), name="gui-talk")

    async def _run(self, halls: tuple[str, ...]) -> None:
        if self._released:
            return
        # talk_start registers its talk before its first await, or raises at once if
        # another tab's talk is active: so _owns is never True for a foreign talk
        self._owns = True
        try:
            await self._engine.talk_start(halls)
        except Exception as e:
            self._owns = False
            self._released = True  # a later mouseup must not stop another tab's talk
            self.error = str(e) or repr(e)
            log.warning("talk did not start: %s", self.error)
            return
        if self._released:
            await self._stop()

    async def _stop(self) -> None:
        if self._owns:
            self._owns = False
            await self._engine.talk_stop()

    async def release(self) -> None:
        """Stop this button's talk; a no-op if this button did not start one."""
        if self._released:
            return
        self._released = True
        await self._stop()

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)


SPREKEN_RETURN_S = 1.5  # a calibration press of SPREKEN returns to rest after this idle time


class _Servos(Protocol):
    async def set_angle(self, button: str, angle: int) -> None: ...

    async def release(self, button: str) -> None: ...

    async def release_all(self) -> None: ...


class Calibrator:
    """Calibration servo moves, shared by all calibration tabs.

    Moves are serialised; a slider's latest value wins, so the servo always ends at the
    final slider value. A live SPREKEN press is temporary: it returns to rest after
    return_s without movement. `away` tracks actuators left off rest by calibration.
    Every action is refused while is_busy() (a session or talk owns the desk).
    """

    def __init__(
        self,
        ctrl: _Servos,
        is_busy: Callable[[], bool],
        return_s: float = SPREKEN_RETURN_S,
    ) -> None:
        self._ctrl = ctrl
        self._is_busy = is_busy
        self._return_s = return_s
        self.away: dict[str, int] = {}
        self.error: str | None = None
        self._pending: dict[str, tuple[int, int]] = {}  # name -> (angle, rest)
        self._worker: asyncio.Task[None] | None = None
        self._return: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def jog(self, name: str, angle: int, rest: int) -> bool:
        """Move name to angle (in the background). False if the desk is busy."""
        if self._is_busy():
            return False
        self._pending[name] = (angle, rest)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain(), name="calibration-jog")
        if name == SPREKEN:
            self._cancel_return()
            if angle != rest:
                self._return = asyncio.create_task(self._return_later(rest), name="spreken-rest")
        return True

    async def tap(
        self, name: str, press: int, rest: int, press_ms: int = 250, release_ms: int = 250
    ) -> bool:
        """Press and return using these angles, not the saved ones.

        Two ANGLEs: the firmware's RELEASE would go to its stored rest, not the slider's.
        """
        if self._is_busy():
            return False
        async with self._lock:
            try:
                await self._ctrl.set_angle(name, press)
                await asyncio.sleep(press_ms / 1000)
            finally:
                await _uninterruptible(self._back_to_rest(name, rest))
            await asyncio.sleep(release_ms / 1000)
            self.away.pop(name, None)
        return True

    async def _back_to_rest(self, name: str, rest: int) -> None:
        try:
            await self._ctrl.set_angle(name, rest)
        except Exception:
            log.exception("returning %s to %s failed; releasing it to its stored rest", name, rest)
            await self._ctrl.release(name)

    def abort(self) -> None:
        """Emergency stop: forget queued moves and the SPREKEN return. Moves nothing itself."""
        self._cancel_return()
        self._pending.clear()
        if self._worker is not None:
            self._worker.cancel()
        self.away.clear()

    async def release_all(self) -> bool:
        if self._is_busy():
            return False
        self._cancel_return()
        self._pending.clear()
        async with self._lock:
            await self._ctrl.release_all()
            self.away.clear()
        return True

    async def wait(self) -> None:
        """Wait for queued moves and a pending SPREKEN return (tests)."""
        for task in (self._return, self._worker):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        if self._worker is not None:  # the return may have queued a move
            await asyncio.gather(self._worker, return_exceptions=True)

    def _cancel_return(self) -> None:
        if self._return is not None and self._return is not asyncio.current_task():
            self._return.cancel()
        self._return = None

    async def _return_later(self, rest: int) -> None:
        await asyncio.sleep(self._return_s)
        self._return = None
        if not self.jog(SPREKEN, rest, rest):
            # a session or talk took the desk; it releases SPREKEN itself
            self.away.pop(SPREKEN, None)

    async def _drain(self) -> None:
        while self._pending:
            name = next(iter(self._pending))
            angle, rest = self._pending.pop(name)
            if self._is_busy():
                continue
            async with self._lock:
                try:
                    await self._ctrl.set_angle(name, angle)
                except Exception as e:
                    self.error = f"set_angle {name} failed: {e!r}"
                    log.warning("%s", self.error)
                    continue
            if angle == rest:
                self.away.pop(name, None)
            else:
                self.away[name] = angle


class _PartSynth(Protocol):
    async def synth(self, text: str, lang: Lang) -> Path: ...


def session_items(engine: Any, session: Session) -> list[Part | float]:
    """What a session will say, in order: its parts, with the Japanese-English pause inside
    an announcement and the gap between announcements, as the desk session plays them."""
    items: list[Part | float] = []
    for ann in session.announcements:
        parts = engine.parts(ann)
        if parts and items:
            items.append(engine.cfg.announce.gap_seconds)
        for i, part in enumerate(parts):
            if i:
                items.append(engine.cfg.tts.pause_seconds)
            items.append(part)
    return items


def allstar_lines(session: Session, prefix: str) -> list[str]:
    """One line per ALLSTAR match the session announces: hall, field and teams."""
    seen: dict[tuple[str, str, str, str], None] = {}
    for ann in session.announcements:
        if ann.kind not in ("allstar", "match_start"):
            continue
        for m in ann.matches:
            if is_allstar(m, prefix):
                seen[(f"{m.start:%H:%M}", f"{m.hall} {m.field}", m.home, m.away)] = None
    return [f"ALLSTAR {t}, {place}: {home} v {away}" for t, place, home, away in seen]


async def play_items(
    tts: _PartSynth,
    player: Player,
    items: Sequence[Part | float],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    gain: Callable[[Lang], float] = lambda _lang: 1.0,
) -> None:
    """Play a session's items (session_items) on player: parts, and pauses in seconds.

    Every clip is synthesised first, like the desk session does: synthesising a new text
    between two clips would stretch the pause by the seconds that takes."""
    ready: list[Path | float] = []
    for item in items:
        if isinstance(item, tuple):
            lang, text = item
            try:
                path = await tts.synth(text, lang)
            except NoSpeech:  # nothing speakable: the session leaves it out too
                continue
            ready.append(await asyncio.to_thread(with_gain, path, gain(lang)))
        else:
            ready.append(item)
    for entry in ready:
        if isinstance(entry, Path):
            await player.play(entry)
        else:
            await sleep(entry)


async def play_preview(
    tts: _PartSynth,
    player: Player,
    parts: Sequence[Part],
    pause: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    gain: Callable[[Lang], float] = lambda _lang: 1.0,
) -> None:
    """Play parts on player, with the pause between them. All clips are synthesised first,
    so the pause is not stretched by synthesis between them."""
    paths = [
        await asyncio.to_thread(with_gain, await tts.synth(text, lang), gain(lang))
        for lang, text in parts
    ]
    for i, path in enumerate(paths):
        if i:
            await sleep(pause)
        await player.play(path)
