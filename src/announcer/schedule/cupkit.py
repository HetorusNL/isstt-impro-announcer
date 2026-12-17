"""Scraper for the Cupkit public matches page."""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from selectolax.lexbor import LexborHTMLParser, LexborNode

from announcer.model import Match
from announcer.schedule.source import SourceError

log = logging.getLogger(__name__)

# CSS-module class names carry a hash suffix that changes per deploy, so match by substring.
MOMENT_FORMAT = "%d %B %Y at %H:%M"
REFEREE_PREFIX = "Referee:"


def _text(node: LexborNode | None) -> str:
    return node.text().strip() if node is not None else ""


def _parse_line(li: LexborNode, start: datetime, round_name: str) -> Match | None:
    # hall, field and poule: "where" in the old layout, "detail" since December 2026
    where = _text(li.css_first('[class*="__where"], [class*="__detail"]'))
    # a side is a <span> while its team is still a placeholder ("1st of poule A"), and an <a>
    # to the team's standings once the team is known. The new layout nests that <a> in a
    # side <span> of its own: keep the innermost side of each nesting, once.
    sides = [
        _text(n)
        for n in li.css('[class*="__side"]')
        if len(n.css('[class*="__side"]')) == 1  # css() on a node includes the node itself
    ]
    if not where or len(sides) != 2:
        log.warning("skipping unparseable match line: %r", _text(li))
        return None
    place, _, _poule = where.partition(" · ")
    hall, _, field = place.partition(", ")
    referee = _text(li.css_first('span[class*="referee"]')).removeprefix(REFEREE_PREFIX).strip()
    return Match(
        start=start,
        hall=hall.strip(),
        field=field.strip(),
        home=sides[0],
        away=sides[1],
        referee=referee,
        round_name=round_name,
        match_minutes=None,
    )


def parse_matches_page(html: str, tz: str) -> tuple[list[Match], int]:
    """The matches on a page, and how many time blocks were skipped (unparseable moment)."""
    zone = ZoneInfo(tz)
    tree = LexborHTMLParser(html)
    matches: list[Match] = []
    skipped = 0
    for section in tree.css("section"):
        round_name = _text(section.css_first('h2[class*="roundName"]'))
        for block in section.css('div[class*="__time"]'):
            moment = _text(block.css_first('h3[class*="moment"]'))
            try:
                start = datetime.strptime(moment, MOMENT_FORMAT).replace(tzinfo=zone)
            except ValueError:
                log.warning("skipping a block with unrecognised match time %r", moment)
                skipped += 1
                continue
            # match rows: "line" in the old layout, "MatchRow ... row" since December 2026
            for li in block.css('li[class*="__line"], li[class*="__row"]'):
                match = _parse_line(li, start, round_name)
                if match is not None:
                    matches.append(match)
    if not matches:
        if skipped:
            raise SourceError(f"could not read any of the {skipped} match times on the page")
        raise SourceError("no matches found on the page (did the site change?)")
    return matches, skipped


def parse_matches_html(html: str, tz: str) -> list[Match]:
    return parse_matches_page(html, tz)[0]


class CupkitSource:
    def __init__(
        self,
        matches_urls: list[str],
        tz: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._urls = list(matches_urls)
        self._tz = tz
        self._client = client
        self.skipped_blocks = 0  # time blocks skipped in the last successful fetch

    async def _get(self, client: httpx.AsyncClient, url: str) -> str:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise SourceError(f"cannot fetch {url}: {e!r}") from e
        return response.text

    async def fetch(self) -> list[Match]:
        if not self._urls:
            raise SourceError("no matches_urls configured")
        matches: list[Match] = []
        if self._client is not None:
            pages = [await self._get(self._client, url) for url in self._urls]
        else:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                pages = [await self._get(client, url) for url in self._urls]
        skipped = 0
        for page in pages:
            page_matches, page_skipped = parse_matches_page(page, self._tz)
            matches.extend(page_matches)
            skipped += page_skipped
        self.skipped_blocks = skipped
        return matches
