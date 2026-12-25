"""Audio playback: real (pw-play, paplay or sounddevice, whatever the machine has) and mock
(sleeps on the clock)."""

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


def parse_pw_dump(text: str) -> list[tuple[str, str]]:
    """(node name, description) of each audio output in `pw-dump` output."""
    sinks = []
    for obj in json.loads(text):
        props = ((obj.get("info") or {}).get("props")) or {}
        is_node = obj.get("type") == "PipeWire:Interface:Node"
        if is_node and props.get("media.class") == "Audio/Sink":
            name = str(props.get("node.name", ""))
            if name:
                sinks.append((name, str(props.get("node.description") or name)))
    return sinks


def _run(cmd: list[str]) -> str:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=LIST_TIMEOUT_S, check=True
    ).stdout


def pipewire_sinks() -> list[tuple[str, str]] | None:
    """The sound server's outputs right now: from pactl (PulseAudio, or PipeWire with its
    PulseAudio layer), else from pw-dump (plain PipeWire). None when neither works. Asked fresh
    every time, so a device plugged in (or back in) is found without a restart."""
    sources = [
        (["pactl", "-f", "json", "list", "sinks"], parse_sinks),
        (["pw-dump"], parse_pw_dump),
    ]
    for cmd, parse in sources:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            return parse(_run(cmd))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
            log.warning("listing audio outputs with %s failed: %r", cmd[0], e)
    return None


def node_for(description: str, sinks: list[tuple[str, str]]) -> str | None:
    """The node name of the output with exactly this description."""
    return next((node for node, desc in sinks if desc == description), None)


def audio_backend() -> str:
    """How sound is played on this machine, best first:
    pw-play (PipeWire), paplay (PulseAudio), or sounddevice (PortAudio, anywhere else).
    The first two route to a chosen output by its server name; sounddevice by device name."""
    for tool in ("pw-play", "paplay"):
        if shutil.which(tool) is not None:
            return tool
    return "sounddevice"


BACKEND_LABELS = {
    "pw-play": "pw-play (PipeWire)",
    "paplay": "paplay (PulseAudio)",
    "sounddevice": "sounddevice (PortAudio)",
}


def _sounddevice_outputs() -> list[tuple[int, str]]:
    import sounddevice as sd  # imported lazily: needs PortAudio at runtime

    return [
        (i, str(d["name"]))
        for i, d in enumerate(sd.query_devices())  # type: ignore[arg-type]
        if int(d["max_output_channels"]) > 0  # type: ignore[index]
    ]


def list_outputs() -> list[str]:
    """The outputs to choose from: the sound server's (by the name it shows), or with the
    sounddevice backend PortAudio's output devices."""
    if audio_backend() != "sounddevice":
        return list(dict.fromkeys(desc for _, desc in pipewire_sinks() or []))
    try:
        return list(dict.fromkeys(name for _, name in _sounddevice_outputs()))
    except Exception as e:  # noqa: BLE001  no PortAudio: nothing to choose from
        log.warning("listing audio outputs failed: %r", e)
        return []


class SoundPlayer:
    """device: an output's name from list_outputs(), or None for the system default.

    Plays with the best tool this machine has (audio_backend), routed to that output only, so
    the rest of the machine keeps its default. A configured output that is not there plays on
    the system default instead, rather than not at all; missing then names it, for the GUI."""

    def __init__(self, device: str | None, volume: float) -> None:
        self.device = device
        self.volume = volume
        self.missing: str | None = None

    def duration(self, path: Path) -> float:
        return wav_duration(path)

    def _found(self, found: bool) -> None:
        if found:
            self.missing = None
            return
        if self.missing != self.device:
            log.warning("audio device %r not found: playing on the system default", self.device)
        self.missing = self.device

    async def _target(self) -> str | None:
        """The sound server's node name of the chosen output, or None for the default."""
        if not self.device:
            self.missing = None
            return None
        sinks = await asyncio.to_thread(pipewire_sinks)  # a subprocess: off the event loop
        node = node_for(self.device, sinks or [])
        self._found(node is not None)
        return node

    async def play(self, path: Path) -> None:
        backend = audio_backend()
        if backend == "sounddevice":
            await self._play_sounddevice(path)
            return
        target = await self._target()
        if backend == "pw-play":
            cmd = ["pw-play", "--volume", f"{self.volume:.3f}"]
            if target is not None:
                cmd += ["--target", target]
        else:  # paplay: volume 0..65536 is 0..100 %
            cmd = ["paplay", f"--volume={round(min(self.volume, 1.0) * 65536)}"]
            if target is not None:
                cmd += [f"--device={target}"]
        await self._run_player(cmd, path)

    async def _run_player(self, cmd: list[str], path: Path) -> None:
        proc = await asyncio.create_subprocess_exec(
            *cmd, str(path), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        try:
            _, err = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()  # stops the sound at once; the SPREKEN release runs right after this
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"{cmd[0]} failed ({proc.returncode}): {err.decode().strip()}")

    async def _play_sounddevice(self, path: Path) -> None:
        import sounddevice as sd  # imported lazily: needs PortAudio at runtime

        device: int | None = None
        if self.device:
            outputs = await asyncio.to_thread(_sounddevice_outputs)
            device = next((i for i, name in outputs if name == self.device), None)
            self._found(device is not None)
        else:
            self.missing = None
        data, samplerate = sf.read(str(path), dtype="float32")
        data = data * self.volume

        def _blocking() -> None:
            sd.play(data, samplerate, device=device)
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
