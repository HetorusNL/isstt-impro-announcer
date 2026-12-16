"""GUI view helpers."""

from datetime import datetime
from zoneinfo import ZoneInfo

from announcer.gui import view
from announcer.model import Announcement, Match, Session

T = datetime(2026, 12, 19, 9, 45, tzinfo=ZoneInfo("Europe/Amsterdam"))


def _m(field: str) -> Match:
    return Match(T, "SC1", field, "A", "B", "Ref", "Round 1", None)


def test_session_matches_leaves_out_the_allstar_notice():
    end = Announcement(T, "match_end", tuple(_m(f"Field {i}") for i in range(1, 7)))
    notice = Announcement(T, "allstar", (_m("Field 3"), _m("Field 6")))
    session = Session(T, (end, notice), ("SC1",))
    assert view.session_matches(session) == 6
    assert view.session_kinds(session) == "end + ALLSTAR"


def test_allstar_lines_name_hall_field_and_teams():
    a = Match(T, "SC1", "Field 3", "Ghibli Dribbli", "ALLSTAR 2", "Ref", "Round 1", None)
    b = Match(T, "SC2", "Field 6", "ALLSTAR 1", "Blueberry Smoothies", "Ref", "Round 1", None)
    session = Session(T, (Announcement(T, "allstar", (a, b)),), ("SC1",))
    assert view.allstar_lines(session, "ALLSTAR") == [
        "ALLSTAR 09:45, SC1 Field 3: Ghibli Dribbli v ALLSTAR 2",
        "ALLSTAR 09:45, SC2 Field 6: ALLSTAR 1 v Blueberry Smoothies",
    ]
    assert view.allstar_lines(session, "") == []


class _Engine:
    def __init__(self) -> None:
        from announcer.config import Config

        self.cfg = Config()

    def parts(self, ann: Announcement) -> list[tuple[str, str]]:
        return {"match_end": [("ja", "終了"), ("en", "End.")], "allstar": [("en", "All-Star.")]}[
            ann.kind
        ]


def test_session_items_put_the_pauses_where_the_desk_does():
    end = Announcement(T, "match_end", (_m("Field 1"),))
    notice = Announcement(T, "allstar", (_m("Field 3"),))
    eng = _Engine()
    items = view.session_items(eng, Session(T, (end, notice), ("SC1",)))
    assert items == [
        ("ja", "終了"),
        eng.cfg.tts.pause_seconds,
        ("en", "End."),
        eng.cfg.announce.gap_seconds,
        ("en", "All-Star."),
    ]


async def test_play_items_synthesises_everything_before_playing():
    from pathlib import Path

    events: list[str] = []

    class Tts:
        async def synth(self, text: str, lang: str) -> Path:
            events.append(f"synth {text}")
            return Path(f"/{text}.wav")

    class Player:
        async def play(self, path: Path) -> None:
            events.append(f"play {path.stem}")

        def duration(self, path: Path) -> float:
            return 1.0

    async def sleep(s: float) -> None:
        events.append(f"pause {s}")

    await view.play_items(Tts(), Player(), [("ja", "a"), 0.5, ("en", "b")], sleep)
    assert events == ["synth a", "synth b", "play a", "pause 0.5", "play b"]
