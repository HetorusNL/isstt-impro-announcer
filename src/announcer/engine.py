"""The engine: schedule polling, planning, the session queue, pause, late/skip, talk."""

from __future__ import annotations

import asyncio
import json
import logging
import string
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from announcer.audio.player import Player
from announcer.audio.tts import Tts, lang_gain, with_gain
from announcer.clock import Clock
from announcer.config import JA_SUFFIX, Config, ja_key
from announcer.config import Tts as TtsConfig
from announcer.controller.base import Controller
from announcer.model import Announcement, Match, Session
from announcer.planner import (
    group_sessions,
    lead_seconds,
    plan_announcements,
    render_match,
    render_message,
)
from announcer.schedule import store
from announcer.schedule.source import ScheduleSource, SourceError
from announcer.sequencer import (
    HOLD_MARGIN_S,
    _uninterruptible,
    hold_seconds,
    run_session,
    talk_session,
)
from announcer.speech import Lang, NoSpeech, Part, spoken_parts

log = logging.getLogger(__name__)

Status = Literal["played", "skipped", "missed", "failed"]
Key = tuple[str, str]
TICK_S = 1.0  # longest clock-time sleep of the run loop
ESTOP_SETTLE_S = 5.0  # how long an emergency stop waits for cancelled desk tasks to finish
NOTHING_TO_SAY = "nothing to say: English and Japanese are off or empty"
TOO_LONG = "team names left out: the announcement would exceed controller.max_hold_s"


class Synth(Protocol):
    async def synth(self, text: str, lang: Lang) -> Path: ...


class NothingToSay(Exception):
    """A session whose announcements have no spoken part: no button is pressed."""


@dataclass(frozen=True)
class HistoryEntry:
    at: datetime
    key: Key
    status: Status
    detail: str = ""


def _kokoro_tts(tts_cfg: TtsConfig) -> Synth:
    return Tts(tts_cfg)


async def _settle(task: asyncio.Task[None]) -> None:
    """Wait for task. If cancelled meanwhile: cancel task too, still wait for it, re-raise."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
            task.cancel()
    if cancelled:
        raise asyncio.CancelledError


class Engine:
    def __init__(
        self,
        cfg: Config,
        source: ScheduleSource,
        store_path: Path,
        ctrl: Controller,
        player: Player,
        tts: Synth,
        clock: Clock,
        tts_factory: Callable[[TtsConfig], Synth] | None = None,
    ) -> None:
        """tts_factory builds a new Tts when reload_config changes cfg.tts (default: Kokoro Tts)."""
        self.cfg = cfg
        self._source = source
        self._store_path = Path(store_path)
        self._handled_path = self._store_path.parent / "handled.json"
        self._ctrl = ctrl
        self._player = player
        self._tts = tts
        self._tts_factory = tts_factory or _kokoro_tts
        self._clock = clock

        # state for the GUI
        self.paused = False
        self.estopped = False  # paused by emergency_stop, until resume
        self.upcoming: list[Session] = []
        self.history: list[HistoryEntry] = []
        self.source_ok_at: datetime | None = None
        self.source_error: str | None = None
        self.source_skipped = 0  # time blocks the source could not read in its last fetch
        self.matches_count = 0

        self._matches: list[Match] = []
        self._handled: set[Key] = set()
        self._replayable: dict[Key, tuple[Announcement, tuple[str, ...]]] = {}
        self._manual: list[Session] = []
        self._lock = asyncio.Lock()  # one desk session at a time (scheduled, manual, talk)
        self._sessions: set[asyncio.Task[None]] = set()  # in-flight desk session tasks
        self._aborted: set[asyncio.Task[None]] = set()  # cancelled by emergency_stop
        self._estop_count = 0  # waiters for the desk lock see an emergency stop by this
        self._poll_task: asyncio.Task[None] | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._talk_task: asyncio.Task[None] | None = None
        self._talk_stop: asyncio.Event | None = None
        self._stopped = False
        self.current: Session | None = None  # the desk session running now (GUI)
        # TTS synthesised ahead of start_at, so the speech follows the chime without delay
        self._audio: dict[Part, Path] = {}
        self._synth_pending: set[Part] = set()
        self._synth_failed: set[Part] = set()  # pre-synth failed: synthesise at start_at
        self._bg: set[asyncio.Task[None]] = set()  # pre-synth tasks
        self._too_long: set[Key] = set()  # team names left out: the hold would be too long
        self._render_failed: set[Key] = set()  # pre-synth could not render: logged once
        self._synth_gen = 0  # bumped on reload_config: results of older pre-synths are dropped

    @property
    def talking(self) -> bool:
        return self._talk_task is not None and not self._talk_task.done()

    # lifecycle

    async def start(self) -> None:
        self._handled = self._load_handled()
        try:
            self._set_matches(store.load(self._store_path, self.cfg.schedule.timezone))
        except SourceError:
            log.info("no stored schedule at %s", self._store_path)
        await self._fetch()
        self._mark_missed()
        self._replan()
        self._prewarm()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="engine-poll")
        self._run_task = asyncio.create_task(self._run_loop(), name="engine-run")

    async def stop(self) -> None:
        self._stopped = True
        try:
            while True:
                tasks = [
                    t
                    for t in (
                        self._poll_task,
                        self._run_task,
                        self._talk_task,
                        *self._sessions,
                        *self._bg,
                    )
                    if t is not None and not t.done()
                ]
                if not tasks:
                    break
                for t in tasks:
                    t.cancel()
                # a session may end with its own error even after being cancelled
                for result in await asyncio.gather(*tasks, return_exceptions=True):
                    if isinstance(result, Exception):
                        log.warning("task ended with %r during stop", result)
        finally:
            await self._ctrl.release_all()

    # operator actions

    def pause(self) -> None:
        self.paused = True

    def resume(self) -> None:
        self.paused = False
        self.estopped = False

    async def emergency_stop(self) -> None:
        """Pause, cancel the running session or talk, release everything, now.

        Takes no desk lock: release_all goes out while the session is still ending, and once
        more after it ended. The cancelled session's own finally releases SPREKEN as well,
        and it is recorded as failed, so it can be played again. Queued manual texts are
        dropped. Zones are not deselected.
        Runs to the end even if the caller goes away. Raises ControllerError if the last
        release_all failed (the firmware watchdog and max hold remain).
        """
        self.paused = True
        self.estopped = True
        self._estop_count += 1
        self._manual.clear()  # nothing queued goes out at Resume
        log.warning("EMERGENCY STOP")
        await _uninterruptible(self._stop_desk())

    async def _stop_desk(self) -> None:
        self._aborted.update(self._sessions)
        running = [t for t in (self._talk_task, *self._sessions) if t is not None and not t.done()]
        for task in running:
            task.cancel()
        try:
            await self._ctrl.release_all()
        except Exception:
            log.exception("release_all at emergency stop failed; trying again")
        if running:
            await asyncio.wait(running, timeout=ESTOP_SETTLE_S)
        await self._ctrl.release_all()

    @property
    def queued(self) -> list[Session]:
        """Manual texts waiting for the desk, oldest first."""
        return list(self._manual)

    def cancel_manual(self, session: Session) -> bool:
        """Drop a queued manual text. False if it is not queued (any more)."""
        for i, queued in enumerate(self._manual):
            if queued is session:
                del self._manual[i]
                return True
        return False

    async def play_now(self, key: Key) -> None:
        """Play a skipped, missed or failed announcement now, as its own session (even if paused)."""
        self._check_running()
        if key not in self._replayable:
            raise KeyError(f"{key} is not a skipped, missed or failed announcement")
        estops = self._estop_count
        async with self._lock:
            if self._estop_count != estops:  # waited for the desk through an emergency stop
                raise RuntimeError("cancelled by the emergency stop")
            entry = self._replayable.pop(key, None)
            if entry is None:  # played by a concurrent play_now meanwhile
                return
            ann, halls = entry
            recorded = False
            try:
                recorded = await self._run_desk(Session(self._clock.now(), (ann,), halls))
            finally:
                if not recorded:  # cancelled: still replayable
                    self._replayable.setdefault(key, entry)

    async def manual_text(self, halls: Sequence[str], text: str, text_ja: str = "") -> None:
        """Queue a spoken text (English, Japanese or both); it waits for running sessions
        and for resume."""
        self._check_running()
        now = self._clock.now()
        ann = Announcement(due=now, kind="manual_text", text=text, text_ja=text_ja)
        self._manual.append(Session(now, (ann,), tuple(halls)))

    async def talk_start(self, halls: Sequence[str]) -> None:
        """Select halls and hold SPREKEN until talk_stop (or the max hold). Runs even if paused."""
        self._check_running()
        if self.talking:
            raise RuntimeError("a talk is already active")
        started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()
        self._talk_stop = stop
        self._talk_task = asyncio.create_task(self._talk(tuple(halls), started, stop), name="talk")
        await asyncio.wait({started, self._talk_task}, return_when=asyncio.FIRST_COMPLETED)
        if not started.done():  # the talk ended before SPREKEN was held
            started.cancel()
            if self._talk_task.cancelled():  # by stop() while waiting for the lock
                raise RuntimeError("talk cancelled: engine stopped or emergency stop")
            await self._talk_task  # re-raises its error

    async def talk_stop(self) -> None:
        task, stop = self._talk_task, self._talk_stop
        if task is None or stop is None:
            return
        stop.set()
        try:
            await _settle(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("talk ended with an error")

    async def reload_config(self, cfg: Config) -> None:
        """Configure the controller, then swap the config (only if that succeeded); replan."""
        try:
            async with self._lock:  # configure moves servos: never during a session
                await self._ctrl.configure(cfg.actuators)
                if cfg.tts != self.cfg.tts:
                    self._tts = self._tts_factory(cfg.tts)
                self.cfg = cfg
                self._audio.clear()  # texts or voice may have changed
                self._synth_failed.clear()
                self._synth_pending.clear()
                self._render_failed.clear()
                self._synth_gen += 1
        finally:
            self._replan()
        self._prewarm()

    # schedule

    def _set_matches(self, matches: list[Match]) -> None:
        self._matches = list(matches)
        self.matches_count = len(self._matches)

    async def _fetch(self) -> None:
        try:
            matches = await self._source.fetch()
        except SourceError as e:
            self.source_error = str(e)
            log.warning("schedule source failed, keeping last schedule: %s", e)
            return
        except Exception as e:
            self.source_error = str(e) or repr(e)
            log.exception("schedule source failed unexpectedly, keeping last schedule")
            return
        try:
            store.save(matches, self._store_path)
        except OSError:
            log.exception("could not store the schedule at %s", self._store_path)
        self._set_matches(matches)
        self.source_ok_at = self._clock.now()
        self.source_error = None
        self.source_skipped = getattr(self._source, "skipped_blocks", 0)

    async def _poll_loop(self) -> None:
        while True:
            await self._clock.sleep(self.cfg.schedule.poll_seconds)
            try:
                await self._fetch()
                self._replan()
            except Exception:
                log.exception("poll/replan failed")

    def _planned(self) -> list[Announcement]:
        sched = self.cfg.schedule
        ann_cfg = self.cfg.announce
        teams_on = ann_cfg.teams_english or ann_cfg.teams_japanese
        teams = ann_cfg.teams_first_minutes if teams_on else None
        anns = plan_announcements(
            self._matches,
            sched.round_minutes,
            sched.default_match_minutes,
            sched.allstar_prefix,
            teams,
        )
        running = {a.key for a in self.current.announcements} if self.current else set()
        # drop handled (and running) before grouping: a partly handled session never replays
        return [a for a in anns if a.key not in self._handled and a.key not in running]

    def _replan(self) -> None:
        ann = self.cfg.announce
        self.upcoming = group_sessions(
            self._planned(), ann.halls, ann.merge_window_seconds, lead_seconds(self.cfg)
        )

    def _mark_missed(self) -> None:
        limit = self._clock.now() - timedelta(seconds=self.cfg.announce.late_threshold_seconds)
        missed = [a for a in self._planned() if a.due < limit]
        if missed:
            self._record(missed, tuple(self.cfg.announce.halls), "missed")

    # history and persistence

    def _record(
        self, anns: Sequence[Announcement], halls: tuple[str, ...], status: Status, detail: str = ""
    ) -> None:
        now = self._clock.now()
        for a in anns:
            self.history.append(HistoryEntry(now, a.key, status, detail))
            self._handled.add(a.key)
            if status in ("skipped", "missed", "failed"):
                self._replayable[a.key] = (a, halls)
        self._save_handled()

    def _load_handled(self) -> set[Key]:
        try:
            raw = json.loads(self._handled_path.read_text(encoding="utf-8"))
            return {(str(kind), str(due)) for kind, due in raw}
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, TypeError) as e:
            log.warning("ignoring unreadable %s: %r", self._handled_path, e)
            return set()

    def _save_handled(self) -> None:
        try:
            self._handled_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._handled_path.with_name(self._handled_path.name + ".tmp")
            tmp.write_text(json.dumps(sorted(self._handled)), encoding="utf-8")
            tmp.replace(self._handled_path)
        except OSError:
            log.exception("could not save %s", self._handled_path)

    # sessions

    def _check_running(self) -> None:
        if self._stopped:
            raise RuntimeError("engine is stopped")

    def _is_late(self, session: Session, now: datetime) -> bool:
        late_s = (now - session.announcements[0].due).total_seconds()
        return late_s > self.cfg.announce.late_threshold_seconds

    async def _run_loop(self) -> None:
        while True:
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("run loop step failed")
                await self._clock.sleep(TICK_S)

    def _skip_late(self, now: datetime) -> None:
        """Skip late scheduled sessions, also while paused or busy."""
        while self.upcoming and now >= self.upcoming[0].start_at:
            first = self.upcoming[0]
            if not self._is_late(first, now):
                break
            self.upcoming.pop(0)
            self._record(first.announcements, first.halls, "skipped", "late")

    def _pick(self, now: datetime) -> Session | None:
        """The session to run now, or None."""
        if self.paused:
            return None
        candidates = self._manual[:1]
        # disconnected: a scheduled session waits for a reconnect, until _skip_late takes it
        if self._ctrl.connected and self.upcoming and now >= self.upcoming[0].start_at:
            candidates.append(self.upcoming[0])
        return min(candidates, key=lambda s: s.start_at) if candidates else None

    async def _step(self) -> None:
        now = self._clock.now()
        self._skip_late(now)
        self._presynth_next()
        if not self._lock.locked() and self._pick(now) is not None:
            async with self._lock:
                # we may have queued behind another lock holder: decide again under the lock
                now = self._clock.now()
                self._skip_late(now)
                session = self._pick(now)
                if session is not None:
                    if self._manual and session is self._manual[0]:
                        self._manual.pop(0)
                    await self._run_desk(session)
                    self._replan()
                    return
        now = self._clock.now()
        delay = TICK_S
        if self.upcoming and now < self.upcoming[0].start_at:
            delay = min(delay, (self.upcoming[0].start_at - now).total_seconds())
        await self._clock.sleep(delay)

    async def _run_desk(self, session: Session) -> bool:
        """Run one desk session in its own task and record the result. Caller holds the lock.

        Returns False (nothing recorded) if the session was cancelled by stop().
        """
        task = asyncio.create_task(self._desk(session), name="engine-session")
        self._sessions.add(task)
        task.add_done_callback(self._sessions.discard)
        self.current = session
        if self.upcoming and self.upcoming[0] is session:
            self.upcoming.pop(0)
        try:
            await _settle(task)
        finally:
            self.current = None
        aborted = task in self._aborted
        self._aborted.discard(task)
        if task.cancelled():
            log.warning("session cancelled")
            if not aborted:
                return False
            self._record(session.announcements, session.halls, "failed", "emergency stop")
            return True
        exc = task.exception()
        if exc is None:
            silent = task.result()  # merged with others that did play
            played = [a for a in session.announcements if a not in silent]
            self._record(played, session.halls, "played")
            too_long = [a for a in silent if a.key in self._too_long]
            if too_long:
                self._record(too_long, session.halls, "skipped", TOO_LONG)
            silent = [a for a in silent if a.key not in self._too_long]
            if silent:
                self._record(silent, session.halls, "skipped", NOTHING_TO_SAY)
        elif isinstance(exc, NothingToSay):
            log.warning("session not played: %s", NOTHING_TO_SAY)
            self._record(session.announcements, session.halls, "skipped", NOTHING_TO_SAY)
        else:
            log.error("session failed: %r", exc)
            self._record(session.announcements, session.halls, "failed", str(exc) or repr(exc))
        return True

    async def _desk(self, session: Session) -> tuple[Announcement, ...]:
        """Play the session; returns its announcements that had nothing to say (or, for team
        names, did not fit in the max hold)."""
        audio: list[Path | float] = []
        silent: list[Announcement] = []
        anns = list(session.announcements)
        while True:
            audio, silent = await self._session_audio(anns)
            teams = [a for a in anns if a.kind == "teams"]
            fits = (
                hold_seconds(self._player, self.cfg, audio) + HOLD_MARGIN_S
                <= self.cfg.controller.max_hold_s
            )
            if fits or not teams:
                break
            # too long for one SPREKEN hold: leave the team names out, not the whole session
            log.warning("team names left out: the announcement would exceed the max hold")
            anns = [a for a in anns if a.kind != "teams"]
            self._too_long.update(a.key for a in teams)
        silent += [a for a in session.announcements if a not in anns]
        if not audio:
            raise NothingToSay(NOTHING_TO_SAY)
        await run_session(self._ctrl, self._player, self._clock, self.cfg, session.halls, audio)
        return tuple(silent)

    async def _session_audio(
        self, anns: list[Announcement]
    ) -> tuple[list[Path | float], list[Announcement]]:
        """The clips and pauses of these announcements, in playing order, and the ones with
        nothing to say."""
        audio: list[Path | float] = []
        silent: list[Announcement] = []
        for ann in anns:
            clips: list[Path] = []
            for lang, text in self.parts(ann):
                path = self._audio.get((lang, text))
                if path is None:
                    try:
                        path = await self._tts.synth(text, lang)
                    except NoSpeech:
                        log.warning("left out, nothing speakable: %s %r", lang, text)
                        continue
                gain = lang_gain(self.cfg.tts, lang)  # the language's own volume
                clips.append(await asyncio.to_thread(with_gain, path, gain))
            if not clips:
                silent.append(ann)
            if clips and audio:  # a second announcement in the hold: end, then ALLSTAR
                audio.append(self.cfg.announce.gap_seconds)
            for i, path in enumerate(clips):
                if i:  # between the Japanese and the English part, inside the hold
                    audio.append(self.cfg.tts.pause_seconds)
                audio.append(path)
        return audio, silent

    def parts(self, ann: Announcement) -> list[Part]:
        """What ann says, in playing order: Japanese, then English (switches applied)."""
        if ann.kind == "teams":
            return self._team_parts(ann)
        if ann.kind == "manual_text":
            en, ja = ann.text or "", ann.text_ja or ""
        else:
            en = render_message(self.cfg.messages[ann.kind], ann)
            ja = self.cfg.messages.get(ja_key(ann.kind), "")
            if ann.kind == "allstar":
                en = en if self.cfg.announce.allstar_english else ""
                ja = ja if self.cfg.announce.allstar_japanese else ""
        return spoken_parts(self.cfg.tts, en, ja)

    def _team_parts(self, ann: Announcement) -> list[Part]:
        """One short part per field and language, Japanese then English per field: short texts
        are spoken more reliably than one long one."""
        a = self.cfg.announce
        key = "teams_ref" if a.teams_referee else "teams"
        parts: list[Part] = []
        for m in ann.matches:
            en = render_match(self.cfg.messages[key], m) if a.teams_english else ""
            ja = render_match(self.cfg.messages.get(ja_key(key), ""), m) if a.teams_japanese else ""
            parts += spoken_parts(self.cfg.tts, en, ja)
        return parts

    # TTS ahead of time

    def _prewarm(self) -> None:
        """Synthesise the placeholder-free message templates in the background."""
        parts: list[Part] = []
        for name, t in self.cfg.messages.items():
            if name.endswith(JA_SUFFIX):
                if "{" not in t:  # the team-name ones have placeholders: rendered per match
                    parts += spoken_parts(self.cfg.tts, "", t)
            elif all(field is None for _, field, _, _ in string.Formatter().parse(t)):
                parts += spoken_parts(self.cfg.tts, t.format_map({}), "")
        self._spawn_synth(parts)

    def _presynth_next(self) -> None:
        if not self.upcoming:
            return
        parts: list[Part] = []
        for ann in self.upcoming[0].announcements:
            try:
                parts += self.parts(ann)
            except Exception:
                # _desk renders again at start_at, raises, and records the session failed
                if ann.key not in self._render_failed:
                    self._render_failed.add(ann.key)
                    log.exception("cannot render message for %s", ann.key)
        self._spawn_synth(parts)

    def _spawn_synth(self, parts: Sequence[Part]) -> None:
        todo = [
            p
            for p in dict.fromkeys(parts)
            if p not in self._audio and p not in self._synth_pending and p not in self._synth_failed
        ]
        if not todo or self._stopped:
            return
        self._synth_pending.update(todo)
        task = asyncio.create_task(self._synth_all(todo, self._synth_gen), name="engine-presynth")
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _synth_all(self, parts: list[Part], gen: int) -> None:
        for part in parts:
            if gen != self._synth_gen:  # config reloaded: the new pre-synthesis takes over
                return
            lang, text = part
            try:
                path = await self._tts.synth(text, lang)
                if gen == self._synth_gen:
                    self._audio[part] = path
            except Exception:
                log.exception("pre-synthesis failed; will synthesise at start_at: %r", part)
                if gen == self._synth_gen:
                    self._synth_failed.add(part)
            finally:
                if gen == self._synth_gen:
                    self._synth_pending.discard(part)

    async def _talk(
        self, halls: tuple[str, ...], started: asyncio.Future[None], stop: asyncio.Event
    ) -> None:
        async with self._lock:
            if stop.is_set():  # stopped while waiting for the lock
                return
            max_hold = self.cfg.controller.max_hold_s
            async with talk_session(self._ctrl, self._clock, self.cfg, halls):
                if not started.done():
                    started.set_result(None)
                # end at talk_stop or max hold, so the desk lock is never held forever
                waits = [
                    asyncio.create_task(stop.wait()),
                    asyncio.create_task(self._clock.sleep(max_hold)),
                ]
                try:
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waits:
                        w.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
                if not stop.is_set():
                    log.warning("talk reached max hold (%s s) without talk_stop: ended", max_hold)
