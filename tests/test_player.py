"""Choosing the audio output: PipeWire's outputs from pactl, looked up by description."""

import asyncio
import json

import pytest

from announcer.audio.player import SoundPlayer, node_for, parse_sinks

PACTL = json.dumps(
    [
        {
            "name": "alsa_output.usb-TTGK_USB-C_Audio-00.analog-stereo",
            "description": "USB-C Audio Analog Stereo",
        },
        {"name": "alsa_output.pci-0000.HiFi__Speaker__sink", "description": "Laptop Speaker"},
        {"name": "bluez_output.40_72", "description": ""},
    ]
)


def test_parse_sinks_names_and_descriptions():
    assert parse_sinks(PACTL) == [
        ("alsa_output.usb-TTGK_USB-C_Audio-00.analog-stereo", "USB-C Audio Analog Stereo"),
        ("alsa_output.pci-0000.HiFi__Speaker__sink", "Laptop Speaker"),
        ("bluez_output.40_72", "bluez_output.40_72"),  # no description: its node name
    ]


def test_node_for_needs_the_exact_description():
    sinks = parse_sinks(PACTL)
    assert node_for("USB-C Audio Analog Stereo", sinks) == (
        "alsa_output.usb-TTGK_USB-C_Audio-00.analog-stereo"
    )
    assert node_for("USB-C Audio", sinks) is None
    assert node_for("USB-C Audio Analog Stereo", []) is None


class FakeProc:
    def __init__(self, hang: bool) -> None:
        self.hang = hang
        self.killed = False
        self.returncode: int | None = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.hang:
            await asyncio.sleep(3600)
        return b"", b""

    def kill(self) -> None:
        self.killed = True


def _fake_pw_play(monkeypatch, hang: bool = False) -> tuple[list[list[str]], list[FakeProc]]:
    calls: list[list[str]] = []
    procs: list[FakeProc] = []

    async def exec_(*cmd: str, **_: object) -> FakeProc:
        calls.append(list(cmd))
        procs.append(FakeProc(hang))
        return procs[-1]

    monkeypatch.setattr("announcer.audio.player.shutil.which", lambda _: "/usr/bin/pw-play")
    monkeypatch.setattr("announcer.audio.player.asyncio.create_subprocess_exec", exec_)
    monkeypatch.setattr("announcer.audio.player.pipewire_sinks", lambda: parse_sinks(PACTL))
    return calls, procs


async def test_plays_on_the_chosen_output(monkeypatch, tmp_path):
    calls, _ = _fake_pw_play(monkeypatch)
    player = SoundPlayer("USB-C Audio Analog Stereo", 0.5)
    await player.play(tmp_path / "a.wav")
    assert calls[0][:3] == ["pw-play", "--volume", "0.500"]
    assert calls[0][3:5] == ["--target", "alsa_output.usb-TTGK_USB-C_Audio-00.analog-stereo"]
    assert player.missing is None


async def test_missing_output_plays_on_the_default_and_says_so(monkeypatch, tmp_path):
    calls, _ = _fake_pw_play(monkeypatch)
    player = SoundPlayer("Unplugged Thing", 1.0)
    await player.play(tmp_path / "a.wav")
    assert "--target" not in calls[0]
    assert player.missing == "Unplugged Thing"


async def test_cancel_kills_pw_play(monkeypatch, tmp_path):
    _, procs = _fake_pw_play(monkeypatch, hang=True)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(SoundPlayer(None, 1.0).play(tmp_path / "a.wav"), 0.05)
    assert procs[0].killed
