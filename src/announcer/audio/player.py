"""Audio playback: real (PipeWire's pw-play, else sounddevice) and mock (sleeps on the clock)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Protocol

import soundfile as sf

from announcer.clock import Clock

log = logging.getLogger(__name__)

LIST_TIMEOUT_S = 3.0


def wav_duration(path: Path) -> float:
    info = sf.info(str(path))
    return info.frames / info.samplerate


class Player(Protocol):
    async def play(self, path: Path) -> None: ...

    def duration(self, path: Path) -> float: ...


def parse_sinks(text: str) -> list[tuple[str, str]]:
    """(node name, description) of each output in `pactl -f json list sinks` output."""
    return [(str(s["name"]), str(s.get("description") or s["name"])) for s in json.loads(text)]


def pipewire_sinks() -> list[tuple[str, str]] | None:
    """PipeWire's outputs right now, or None when pactl is not there or fails. Asked fresh
    every time, so a device plugged in (or back in) is found without a restart."""
    try:
        out = subprocess.run(
            ["pactl", "-f", "json", "list", "sinks"],
            capture_output=True,
            text=True,
            timeout=LIST_TIMEOUT_S,
            check=True,
        ).stdout
        return parse_sinks(out)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        log.warning("listing audio outputs failed: %r", e)
        return None


def node_for(description: str, sinks: list[tuple[str, str]]) -> str | None:
    """The node name of the output with exactly this description."""
    return next((node for node, desc in sinks if desc == description), None)


def list_outputs() -> list[str]:
    """The outputs to choose from, by the name PipeWire shows (its description)."""
    return list(dict.fromkeys(desc for _, desc in pipewire_sinks() or []))


class SoundPlayer:
    """device: an output's name from list_outputs(), or None for the system default.

    Plays with pw-play, routed to that output only: the rest of the laptop keeps its default.
    A configured output that is not there plays on the system default instead, rather than
    not at all; missing then names it, for the GUI. Without pw-play (not PipeWire) it falls
    back to sounddevice on the default output."""

    def __init__(self, device: str | None, volume: float) -> None:
        self.device = device
        self.volume = volume
        self.missing: str | None = None

    def duration(self, path: Path) -> float:
        return wav_duration(path)

    async def _target(self) -> str | None:
        if not self.device:
            self.missing = None
            return None
        sinks = await asyncio.to_thread(pipewire_sinks)  # a subprocess: off the event loop
        node = node_for(self.device, sinks or [])
        if node is None:
            if self.missing != self.device:
                log.warning("audio device %r not found: playing on the system default", self.device)
            self.missing = self.device
        else:
            self.missing = None
        return node

    async def play(self, path: Path) -> None:
        if shutil.which("pw-play") is None:
            await self._play_sounddevice(path)
            return
        target = await self._target()
        cmd = ["pw-play", "--volume", f"{self.volume:.3f}"]
        if target is not None:
            cmd += ["--target", target]
        proc = await asyncio.create_subprocess_exec(
            *cmd, str(path), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        try:
            _, err = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()  # stops the sound at once; the SPREKEN release runs right after this
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"pw-play failed ({proc.returncode}): {err.decode().strip()}")

    async def _play_sounddevice(self, path: Path) -> None:
        import sounddevice as sd  # imported lazily: needs PortAudio at runtime

        if self.device and self.missing != self.device:
            log.warning("no pw-play: ignoring audio device %r, playing on the default", self.device)
        self.missing = self.device or None
        data, samplerate = sf.read(str(path), dtype="float32")
        data = data * self.volume

        def _blocking() -> None:
            sd.play(data, samplerate)
            sd.wait()

        try:
            await asyncio.to_thread(_blocking)
        except asyncio.CancelledError:
            # in its own thread: a hung PortAudio must not block the event loop (the SPREKEN
            # release runs on it right after this). Daemon: it cannot keep the process alive.
            threading.Thread(target=sd.stop, name="audio-stop", daemon=True).start()
            raise


class MockPlayer:
    def __init__(self, clock: Clock, fail: bool = False) -> None:
        self._clock = clock
        self.fail = fail
        self.played: list[Path] = []
        self.played_at: list[datetime] = []

    def duration(self, path: Path) -> float:
        return wav_duration(path)

    async def play(self, path: Path) -> None:
        if self.fail:
            raise RuntimeError(f"mock playback failure: {path}")
        self.played_at.append(self._clock.now())
        self.played.append(path)
        await self._clock.sleep(self.duration(path))
