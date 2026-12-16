"""Pure planning: matches -> announcements -> sessions -> message text."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from announcer.config import Config
from announcer.model import Announcement, Match, Session


def _match_minutes(m: Match, round_minutes: dict[str, int], default_minutes: int) -> int:
    if m.match_minutes is not None:
        return m.match_minutes
    return round_minutes.get(m.round_name, default_minutes)


# at equal due: the end of the matches, then the ALLSTAR notice, then the next start
KIND_ORDER = {"match_end": 0, "allstar": 1, "match_start": 2}


def is_allstar(m: Match, prefix: str) -> bool:
    """A match with an ALLSTAR team: one side's name starts with the prefix (any case)."""
    p = prefix.strip().casefold()
    return bool(p) and any(side.strip().casefold().startswith(p) for side in (m.home, m.away))


def plan_announcements(
    matches: list[Match],
    round_minutes: dict[str, int],
    default_minutes: int,
    allstar_prefix: str = "",
) -> list[Announcement]:
    starts: dict[datetime, list[Match]] = {}
    ends: dict[datetime, list[Match]] = {}
    for m in matches:
        starts.setdefault(m.start, []).append(m)
        end = m.start + timedelta(minutes=_match_minutes(m, round_minutes, default_minutes))
        ends.setdefault(end, []).append(m)
    anns = [Announcement(due, "match_start", tuple(ms)) for due, ms in starts.items()]
    anns += [Announcement(due, "match_end", tuple(ms)) for due, ms in ends.items()]
    anns += _allstar_notices(starts, sorted(ends), allstar_prefix)
    anns.sort(key=lambda a: (a.due, KIND_ORDER.get(a.kind, 9)))
    return anns


def _allstar_notices(
    starts: dict[datetime, list[Match]], end_times: list[datetime], prefix: str
) -> list[Announcement]:
    """For each start with ALLSTAR matches, a notice in the end announcement before it, so
    whoever wants to join has time to get to the hall. With no end before it (the first
    matches of the day), the notice comes with that start itself."""
    notices = []
    for start, ms in starts.items():
        allstar = tuple(m for m in ms if is_allstar(m, prefix))
        if not allstar:
            continue
        before = [t for t in end_times if t <= start and t.date() == start.date()]
        notices.append(Announcement(before[-1] if before else start, "allstar", allstar))
    return notices


def group_sessions(
    anns: list[Announcement], halls: Sequence[str], merge_window_s: float, lead_s: float
) -> list[Session]:
    groups: list[list[Announcement]] = []
    for a in anns:
        if groups and (a.due - groups[-1][0].due).total_seconds() <= merge_window_s:
            groups[-1].append(a)
        else:
            groups.append([a])
    return [
        Session(g[0].due - timedelta(seconds=lead_s), tuple(g), tuple(halls)) for g in groups
    ]


def _distinct(values: list[str]) -> str:
    return ", ".join(dict.fromkeys(values))


def _places(matches: Sequence[Match]) -> str:
    """Hall and field of each match, as spoken: "SC1 Field 3 and SC2 Field 6"."""
    places = list(dict.fromkeys(f"{m.hall} {m.field}" for m in matches))
    return " and ".join([", ".join(places[:-1]), places[-1]] if len(places) > 1 else places)


def render_message(template: str, ann: Announcement) -> str:
    return template.format_map(
        {
            "time": ann.due.strftime("%H:%M"),
            "count": len(ann.matches),
            "fields": _distinct([m.field for m in ann.matches]),
            "halls": _distinct([m.hall for m in ann.matches]),
            "places": _places(ann.matches),
        }
    )


def lead_seconds(cfg: Config) -> float:
    """How long before the due time a session starts: the zone taps and the SPREKEN press,
    so the desk chime starts on the due time. The speech follows after chime_seconds."""
    if cfg.announce.lead_seconds is not None:
        return cfg.announce.lead_seconds
    acts = cfg.actuators
    halls_ms = sum(acts[h].press_ms + acts[h].release_ms for h in cfg.announce.halls)
    return halls_ms / 1000 + acts["SPREKEN"].press_ms / 1000
