"""Choosing the audio output: PipeWire's outputs from pactl, looked up by description."""

import asyncio
import json

import pytest

from announcer.audio.player import (
    SoundPlayer,
    audio_backend,
    list_outputs,
    node_for,
    parse_pw_dump,
    parse_sinks,
    pipewire_sinks,
)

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


def test_with_gain_makes_a_louder_or_softer_copy(tmp_path):
    import numpy as np
    import soundfile as sf

    from announcer.audio.tts import with_gain

    clip = tmp_path / "clip.wav"
    sf.write(clip, np.full(100, 0.4, dtype="float32"), 24000, subtype="PCM_16")
    assert with_gain(clip, 1.0) == clip  # gain 1: the clip itself
    soft = with_gain(clip, 0.5)
    assert soft != clip and soft.exists()
    assert abs(sf.read(soft)[0].max() - 0.2) < 0.01
    loud = with_gain(clip, 2.0)  # 0.8: still below full scale
    assert abs(sf.read(loud)[0].max() - 0.8) < 0.01
    louder = with_gain(with_gain(clip, 2.0), 2.0)  # 1.6 is clipped to full scale
    assert sf.read(louder)[0].max() <= 1.0


def test_lang_gain_picks_the_language():
    from announcer.audio.tts import lang_gain
    from announcer.config import Tts

    t = Tts(english_volume=0.8, japanese_volume=1.3)
    assert (lang_gain(t, "en"), lang_gain(t, "ja")) == (0.8, 1.3)


# other machines: no PipeWire, or not even PulseAudio

PW_DUMP = json.dumps(
    [
        {"type": "PipeWire:Interface:Core", "info": {}},
        {
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "usb.out",
                    "node.description": "USB Out",
                }
            },
        },
        {
            "type": "PipeWire:Interface:Node",
            "info": {"props": {"media.class": "Audio/Source", "node.name": "mic"}},
        },
    ]
)


def test_parse_pw_dump_keeps_audio_outputs():
    assert parse_pw_dump(PW_DUMP) == [("usb.out", "USB Out")]


def _which(*present: str):
    return lambda tool: f"/usr/bin/{tool}" if tool in present else None


def test_audio_backend_best_available(monkeypatch):
    for present, expected in [
        (("pw-play", "paplay"), "pw-play"),
        (("paplay",), "paplay"),
        ((), "sounddevice"),
    ]:
        monkeypatch.setattr("announcer.audio.player.shutil.which", _which(*present))
        assert audio_backend() == expected


def test_sinks_from_pw_dump_without_pactl(monkeypatch):
    monkeypatch.setattr("announcer.audio.player.shutil.which", _which("pw-dump"))
    monkeypatch.setattr("announcer.audio.player._run", lambda cmd: PW_DUMP)
    assert pipewire_sinks() == [("usb.out", "USB Out")]


def test_no_sound_server_tools_means_no_sinks(monkeypatch):
    monkeypatch.setattr("announcer.audio.player.shutil.which", _which())
    assert pipewire_sinks() is None


async def test_paplay_routes_by_sink_name(monkeypatch, tmp_path):
    calls: list[list[str]] = []

    async def exec_(*cmd: str, **_: object) -> FakeProc:
        calls.append(list(cmd))
        return FakeProc(False)

    monkeypatch.setattr("announcer.audio.player.shutil.which", _which("paplay", "pactl"))
    monkeypatch.setattr("announcer.audio.player.asyncio.create_subprocess_exec", exec_)
    monkeypatch.setattr("announcer.audio.player.pipewire_sinks", lambda: parse_sinks(PACTL))
    await SoundPlayer("USB-C Audio Analog Stereo", 0.5).play(tmp_path / "a.wav")
    assert calls[0][:3] == [
        "paplay",
        "--volume=32768",
        "--device=alsa_output.usb-TTGK_USB-C_Audio-00.analog-stereo",
    ]


class FakeSd:
    def __init__(self) -> None:
        self.devices = [
            {"name": "Built-in Mic", "max_output_channels": 0},
            {"name": "Speakers", "max_output_channels": 2},
            {"name": "USB Audio", "max_output_channels": 2},
        ]
        self.played_on: list[object] = []

    def query_devices(self):
        return self.devices

    def play(self, data, rate, device=None):
        self.played_on.append(device)

    def wait(self):
        pass

    def stop(self):
        pass


async def test_sounddevice_fallback_routes_by_device_name(monkeypatch, tmp_path):
    import sys

    import numpy as np
    import soundfile as sf

    sd = FakeSd()
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr("announcer.audio.player.shutil.which", _which())
    clip = tmp_path / "a.wav"
    sf.write(clip, np.zeros(100, dtype="float32"), 24000)
    assert list_outputs() == ["Speakers", "USB Audio"]
    player = SoundPlayer("USB Audio", 1.0)
    await player.play(clip)
    gone = SoundPlayer("Unplugged", 1.0)
    await gone.play(clip)
    assert sd.played_on == [2, None]
    assert player.missing is None and gone.missing == "Unplugged"
