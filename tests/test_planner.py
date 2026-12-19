from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from announcer.config import Actuator, Config
from announcer.model import Match
from announcer.planner import group_sessions, lead_seconds, plan_announcements, render_message
from announcer.schedule.cupkit import parse_matches_html

FIXTURE = Path(__file__).parent.parent / "docs" / "reference" / "cupkit-public-matches.html"
TZ = "Europe/Amsterdam"
ROUND_MINUTES = {"Round 1": 15, "Round 2": 15, "Round 3": 20, "Round 4": 20, "Round 5": 20}


def fixture_matches() -> list[Match]:
    return parse_matches_html(FIXTURE.read_text(encoding="utf-8"), TZ)


def _match(**kw) -> Match:
    base = dict(
        start=datetime(2026, 12, 18, 9, 0, tzinfo=ZoneInfo(TZ)),
        hall="SC1",
        field="Field 1",
        home="A1",
        away="A2",
        referee="E1",
        round_name="Round 1",
        match_minutes=None,
    )
    base.update(kw)
    return Match(**base)


def _cfg(**announce) -> Config:
    cfg = Config(
        actuators={
            n: Actuator(channel=i, rest=0, press=90, press_ms=250, release_ms=250)
            for i, n in enumerate(["SC1", "SC2", "SC3", "SPREKEN"])
        }
    )
    for k, v in announce.items():
        setattr(cfg.announce, k, v)
    return cfg


def test_fixture_counts():
    anns = plan_announcements(fixture_matches(), ROUND_MINUTES, 20)
    assert sum(a.kind == "match_start" for a in anns) == 39
    assert sum(a.kind == "match_end" for a in anns) == 39
    first_end = min(a.due for a in anns if a.kind == "match_end")
    assert first_end.strftime("%d %H:%M") == "18 09:15"


def test_collisions_merge_end_first():
    sessions = group_sessions(
        plan_announcements(fixture_matches(), ROUND_MINUTES, 20), ["SC1", "SC2", "SC3"], 30, 5
    )
    assert len(sessions) == 76
    merged = [s for s in sessions if len(s.announcements) == 2]
    assert [s.announcements[0].due.strftime("%d %H:%M") for s in merged] == ["19 14:55", "19 16:30"]
    assert all([a.kind for a in s.announcements] == ["match_end", "match_start"] for s in merged)


def test_unknown_round_uses_default_minutes():
    anns = plan_announcements([_match(round_name="Round 6")], ROUND_MINUTES, 20)
    end = next(a for a in anns if a.kind == "match_end")
    assert end.due.strftime("%H:%M") == "09:20"


def test_match_minutes_overrides_round():
    anns = plan_announcements([_match(match_minutes=10)], ROUND_MINUTES, 20)
    end = next(a for a in anns if a.kind == "match_end")
    assert end.due.strftime("%H:%M") == "09:10"


def test_render_plain_and_placeholders():
    ms = [_match(hall="SC1", field=f"Field {i}") for i in range(7)]
    ann = next(a for a in plan_announcements(ms, ROUND_MINUTES, 20) if a.kind == "match_start")
    plain = "Referees, you may start the matches."
    assert render_message(plain, ann) == plain
    assert render_message("{count} matches at {time}", ann) == "7 matches at 09:00"
    assert render_message("{fields} / {halls}", ann).endswith("/ SC1")


def test_lead_seconds_computed():
    assert lead_seconds(_cfg()) == 1.75  # 3 halls x (250 + 250 ms) + SPREKEN 250 ms


def test_lead_seconds_override():
    assert lead_seconds(_cfg(lead_seconds=7)) == 7


def test_session_start_at_is_due_minus_lead():
    anns = plan_announcements([_match()], ROUND_MINUTES, 20)
    s = group_sessions(anns, ["SC1"], 30, 5)[0]
    assert s.start_at == anns[0].due - timedelta(seconds=5)
    assert s.halls == ("SC1",)



# ALLSTAR notice: in the end announcement before an ALLSTAR match


def _at(h: int, m: int) -> datetime:
    return datetime(2026, 12, 19, h, m, tzinfo=ZoneInfo(TZ))


def test_allstar_notice_comes_with_the_end_before_it():
    ms = [
        _match(start=_at(9, 0), field="Field 1"),
        _match(start=_at(9, 25), hall="SC1", field="Field 3", away="ALLSTAR 2"),
        _match(start=_at(9, 25), hall="SC2", field="Field 6", home="Allstar 1"),
        _match(start=_at(9, 25), hall="SC2", field="Field 5"),
    ]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "ALLSTAR")
    notice = next(a for a in anns if a.kind == "allstar")
    assert notice.due == _at(9, 15)  # the 09:00 matches end at 09:15 (Round 1: 15 min)
    assert [m.field for m in notice.matches] == ["Field 3", "Field 6"]  # not Field 5
    at_915 = [a.kind for a in anns if a.due == _at(9, 15)]
    assert at_915 == ["match_end", "allstar"]
    assert render_message("{places}", notice) == "SC1 Field 3 and SC2 Field 6"


def test_allstar_first_of_the_day_comes_with_its_start():
    ms = [_match(start=_at(9, 0), away="ALLSTAR 1")]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "ALLSTAR")
    assert [(a.kind, a.due) for a in anns if a.due == _at(9, 0)] == [
        ("allstar", _at(9, 0)),
        ("match_start", _at(9, 0)),
    ]


def test_allstar_off_without_a_prefix():
    ms = [_match(start=_at(9, 0)), _match(start=_at(9, 25), away="ALLSTAR 1")]
    assert not [a for a in plan_announcements(ms, ROUND_MINUTES, 20, "") if a.kind == "allstar"]


def test_allstar_notice_lands_in_the_end_session():
    ms = [_match(start=_at(9, 0)), _match(start=_at(9, 25), away="ALLSTAR 1")]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "ALLSTAR")
    sessions = group_sessions(anns, ["SC1"], 30, 5)
    assert [a.kind for a in sessions[1].announcements] == ["match_end", "allstar"]


# team names per field


def test_team_names_come_with_the_end_before_in_field_order():
    ms = [
        _match(start=_at(9, 0), field="Field 1"),
        _match(start=_at(9, 20), hall="SC2", field="Field 4", home="Rhino", away="Tiger"),
        _match(start=_at(9, 20), hall="SC1", field="Field 2", home="Owl", away="Fox"),
        _match(start=_at(9, 20), hall="SC1", field="Field 3", home="1st of poule A, Round 1", away="X"),
    ]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "", 5)
    teams = [a for a in anns if a.kind == "teams" and a.due == _at(9, 15)]
    assert len(teams) == 1
    # SC1 Field 3 has a team that is not known yet: left out
    assert [(m.hall, m.field) for m in teams[0].matches] == [("SC1", "Field 2"), ("SC2", "Field 4")]
    assert [a.kind for a in anns if a.due == _at(9, 15)] == ["match_end", "teams"]


def test_team_names_of_the_first_round_come_minutes_before():
    ms = [_match(start=_at(9, 0), home="Owl", away="Fox")]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "", 5)
    assert [(a.kind, a.due) for a in anns if a.kind == "teams"] == [("teams", _at(8, 55))]


def test_team_names_off_by_default():
    ms = [_match(start=_at(9, 0), home="Owl", away="Fox")]
    assert not [a for a in plan_announcements(ms, ROUND_MINUTES, 20) if a.kind == "teams"]


def test_team_known():
    from announcer.planner import team_known

    assert team_known("Ghibli Dribbli")
    assert team_known("ALLSTAR 1")
    for unknown in ("1st of poule A, Round 1", "2nd of poule D, Round 2", "Winner of match 3", ""):
        assert not team_known(unknown)


def test_team_names_after_a_long_break_come_minutes_before_the_start():
    # the 09:00 matches end at 09:15 (Round 1: 15 min); the next start is at 09:40
    ms = [
        _match(start=_at(9, 0), home="Owl", away="Fox"),
        _match(start=_at(9, 40), home="Hare", away="Lynx"),
    ]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "", 5)
    assert [a.due for a in anns if a.kind == "teams"] == [_at(8, 55), _at(9, 35)]


def test_team_names_exactly_five_minutes_after_the_end_stay_with_the_end():
    ms = [
        _match(start=_at(9, 0), home="Owl", away="Fox"),
        _match(start=_at(9, 20), home="Hare", away="Lynx"),  # end 09:15, start 09:20
    ]
    anns = plan_announcements(ms, ROUND_MINUTES, 20, "", 5)
    assert [a.due for a in anns if a.kind == "teams"] == [_at(8, 55), _at(9, 15)]
