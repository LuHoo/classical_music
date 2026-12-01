#!/usr/bin/env python3
"""Register one earmarked TIDAL album as candidate recording; comparison playlist per already-recommended work.

Default is apply: it writes the proposed ``data/recordings/`` YAML file and, for
works that already have a recommendation, creates a TIDAL comparison playlist
(current recommendation first — as its complete recording, every track of the
anchor album matched to the same work — then the new candidate). Use ``--dry-run``
to preview the full YAML and playlist plan without writing anything. The script
performs no mutating TIDAL calls other than playlist creation, and only in
apply mode. GitHub is only touched behind explicit flags (#435): ``--comment``
mirrors the report as a comment on the ``--issue`` and
``--create-parking-issue`` opens a separate issue for tracks without a
canonical work; both go through the local ``gh`` CLI and fall back to the
terminal report when it is unavailable.

Playlists are created with ``--issue <nr>`` (one run per curator comparison
issue) and are named ``Curator <date> Issue #<nr>``. Without ``--work`` the
comparison work is resolved from the album itself: a unique candidate work
with an anchored recommendation is selected automatically, several candidates
ask the curator interactively, and works without a recommendation are reported
as a direct-adoption route (never written by this script).

With --canonize, tracks without a canonical work are canonized as part of the
registration (#327): a new ``data/works/`` definition is written when the ISRC
chain (ISRC -> MusicBrainz recording -> work, advisory) yields exactly one
work whose composer is the unique canonical person evidenced around the track.
An accompanying singleton ``data/work-groups/`` definition is written for that
new work. Without --canonize such proposals stay advisory in the report.

Matching evidence per track (never guessing): canonical work title or alias
contained in title/version text, or a shared catalogue token (D, BWV, RV, Op,
Hob, Sz, K, ...) with composer evidence from album artists, track artists or
composer credits. Variant takes marked 'with ... from <catalogue>' in a parenthetical
(e.g. 'II. Largo (with original ornamentation from RV 581)', #350) are skipped
entirely: never a candidate, binding or playlist track; they are reported as
SKIPPED VARIANT. Existing recommendations are read from the published
``docs/*.md`` pages (via their TIDAL track anchors), from performances marked
``recommended: true``, from ``data/recordings/`` entries with status
``recommended``, and from the existence of a canonical performance (#444): a
work with exactly one performance carries that performance as its current
recommendation, in line with the publication site. A work with several
performances and no ``recommended: true`` flag stays ambiguous and gets no
comparison playlist until the curator marks the chosen performance.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ruamel.yaml import YAML

from classical_music.tidal_auth import access_token, user_access_token
from classical_music.tidal_user import Client as UserClient

ALBUM_URL = re.compile(
    r'https://(?:listen\.)?tidal\.com/(?:browse/)?album/([0-9]+)(/u)?$')
COUNTRY = 'NL'
BATCH_SIZE = 50
# The TIDAL v2 API rejects playlist descriptions over 500 chars
# (INVALID_REQUEST_BODY, #438); comparison descriptions must stay within it.
MAX_PLAYLIST_DESCRIPTION = 500
TRACK_URL = re.compile(r'(?:https?://)?(?:www\.)?tidal\.com/track/([0-9]+)/?$')
DOC_TRACK_LINK = re.compile(
    r'\[[^\]]*\]\(\s*(?:https?://)?(?:www\.)?tidal\.com/track/([0-9]+)/?[^\)]*\)')
CATALOGUE = re.compile(
    r'\b(D|Op|BWV|RV|Hob|KV|K|Sz|AV|TrV|L|S|M|WWV|MWV|Anh)\.?\s*'
    r'([IVXLC]+[a-z]?)?\s*([0-9]+[a-z]?)(?:\s*:\s*([0-9]+[a-z]?))?',
    re.IGNORECASE)

MUSICBRAINZ_WORK = 'https://musicbrainz.org/ws/2/work'
MUSICBRAINZ_RECORDING = 'https://musicbrainz.org/ws/2/recording'
MAX_SUGGESTION_BYTES = 400_000
SUGGESTION_HEADERS = {
    'User-Agent': 'LuHoo/classical_music register_earmarked_recording (curator tool; '
                  'read-only MusicBrainz work lookups)'}

yaml = YAML()
yaml.default_flow_style = False


def require(condition, message):
    if not condition:
        raise ValueError(message)


class NoSuggestionRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('MusicBrainz endpoint redirected; request refused')


def suggestion_search_text(title):
    """Work-level search text for external lookups: drop movement numbers and
    parenthesized arrangement notes, keep the work title itself."""
    text = re.sub(r'\([^)]*\)', ' ', title or '')
    text = text.split(':')[0]
    text = re.sub(r'\s+', ' ', text).strip(' ,.-')
    return text or (title or '').strip()


def attach_external_suggestions(report, *, suggest_client=None):
    """Fill advisory MusicBrainz suggestions into the per-track report of a
    zero-match album. Fail-open: lookups never block the dry-run, and the
    suggestions never touch the recording document."""
    suggest = suggest_client if suggest_client is not None else SuggestionClient()
    seen = {}
    for entry in report['unmatched_track_details']:
        # The version attribute usually carries the work title when the track
        # title is a bare movement; search the work-level text.
        text = suggestion_search_text(entry['version'] or entry['title'])
        if text not in seen:
            try:
                seen[text] = suggest.work_suggestions(text)
            except (ValueError, OSError):
                seen[text] = None
        entry['external_suggestions'] = seen[text]
        # ISRC-chain work evidence (#327): advisory, per track, fail-open.
        if entry.get('isrc'):
            try:
                entry['isrc_work_suggestions'] = suggest.recording_work_suggestions(entry['isrc'])
            except (ValueError, OSError):
                entry['isrc_work_suggestions'] = None
    report['external_suggestions_unavailable'] = any(value is None for value in seen.values())
    return report


class SuggestionClient:
    """Read-only MusicBrainz work lookups for the zero-match dry-run report.

    Advisory evidence only: suggestions appear in the report and never in the
    recording document, and they never create or determine canonical identities
    (identifier policy: external identifiers are evidence, not identity).
    Anonymous MusicBrainz access is paced to one request per second.
    """

    def __init__(self, timeout=20, min_interval=1.0):
        self.timeout = timeout
        self.min_interval = min_interval
        self._last_request = None

    def fetch(self, url, _attempt=0, _max_attempts=3):
        if self._last_request is not None:
            waited = time.monotonic() - self._last_request
            if waited < self.min_interval:
                time.sleep(self.min_interval - waited)
        request = Request(url, headers=dict(SUGGESTION_HEADERS))
        try:
            with build_opener(NoSuggestionRedirects()).open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_SUGGESTION_BYTES + 1)
                if len(raw) > MAX_SUGGESTION_BYTES:
                    raise ValueError('Oversized MusicBrainz response')
        except HTTPError as exc:
            # MusicBrainz answers 429/503 under load; paced exponential backoff,
            # then fail (fail-open: the dry-run report simply continues without
            # suggestions for this search text).
            if exc.code in (429, 503) and _attempt + 1 < _max_attempts:
                time.sleep(2 * (2 ** _attempt))
                return self.fetch(url, _attempt=_attempt + 1, _max_attempts=_max_attempts)
            raise ValueError(f'MusicBrainz lookup failed (HTTP {exc.code})') from None
        finally:
            self._last_request = time.monotonic()
        try:
            return json.loads(raw)
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError('Invalid MusicBrainz response') from None

    def work_detail(self, work_id):
        """Composer and Wikidata relations of one MusicBrainz work (advisory
        evidence; external identifiers are evidence, not identity)."""
        detail = self.fetch(
            f'{MUSICBRAINZ_WORK}/{work_id}?inc=artist-rels+url-rels&fmt=json')
        composers = [{'name': (rel.get('artist') or {}).get('name'),
                      'musicbrainz_artist_id': (rel.get('artist') or {}).get('id')}
                     for rel in (detail.get('relations') or [])
                     if rel.get('type') == 'composer' and (rel.get('artist') or {}).get('name')]
        wikidata = None
        for rel in detail.get('relations') or []:
            if rel.get('type') == 'wikidata':
                resource = ((rel.get('url') or {}).get('resource') or '')
                if resource.startswith(('http://www.wikidata.org/entity/',
                                         'https://www.wikidata.org/entity/')):
                    wikidata = resource
        return {'composers': composers, 'wikidata_url': wikidata}

    def work_suggestions(self, text, limit=3):
        """Up to `limit` MusicBrainz works matching the work text, with composer
        relations where the work states them. Exact title matches rank first."""
        query = urlencode({'query': f'work:"{text}"', 'fmt': 'json', 'limit': 5})
        document = self.fetch(f'{MUSICBRAINZ_WORK}?{query}')
        candidates = [work for work in (document.get('works') or [])
                      if isinstance(work, dict) and work.get('id') and work.get('title')]
        target = norm(text)

        def rank(work):
            title = norm(work['title'])
            if title == target:
                return (0, len(title))
            if title in target or target in title:
                return (1, len(title))
            return (2, len(title))

        suggestions = []
        for work in sorted(candidates, key=rank)[:limit]:
            # Drop movement-level duplicates: MusicBrainz lists both the work
            # ("Prelude, Aria and Finale, op. 25") and its movement parts
            # ("... op. 25: III. Finale"); the parts add no new evidence.
            prefix = norm(work['title'].split(':')[0]).strip()
            if any(prefix and (norm(kept['title']) == prefix or norm(kept['title']) in prefix)
                   for kept in suggestions):
                continue
            detail = self.work_detail(work['id'])
            suggestions.append({'title': work['title'],
                                'musicbrainz_work_id': work['id'],
                                'composers': detail['composers'],
                                'wikidata_url': detail['wikidata_url'],
                                'source': 'musicbrainz'})
        return suggestions

    def recording_work_suggestions(self, isrc, limit=3):
        """Work evidence via the ISRC chain (#327): ISRC -> MusicBrainz
        recording -> works. Advisory only; the ISRC identifies a recording,
        never a work — the chain provides evidence, not identity."""
        require(isinstance(isrc, str) and isrc.strip(), 'Expected a non-empty ISRC')
        query = urlencode({'query': f'isrc:{isrc.strip()}', 'fmt': 'json', 'limit': 5})
        document = self.fetch(f'{MUSICBRAINZ_RECORDING}?{query}')
        recording_ids = [rec.get('id') for rec in (document.get('recordings') or [])
                         if isinstance(rec, dict) and rec.get('id')]
        works, seen = [], set()
        for recording_id in recording_ids:
            detail = self.fetch(
                f'{MUSICBRAINZ_RECORDING}/{recording_id}?inc=work-rels&fmt=json')
            for rel in detail.get('relations') or []:
                work = rel.get('work') or {}
                if rel.get('type') != 'work' or not work.get('id') or not work.get('title'):
                    continue
                if work['id'] in seen:
                    continue
                seen.add(work['id'])
                info = self.work_detail(work['id'])
                works.append({'title': work['title'],
                              'musicbrainz_work_id': work['id'],
                              'musicbrainz_recording_id': recording_id,
                              'composers': info['composers'],
                              'wikidata_url': info['wikidata_url'],
                              'source': 'musicbrainz-isrc'})
            if len(works) >= limit:
                break
        return works[:limit]


class NullSuggestionClient:
    """Explicit opt-out: --no-external-lookups keeps the dry-run fully offline."""

    def work_suggestions(self, text, limit=3):
        raise OSError('External lookups disabled')

    def recording_work_suggestions(self, isrc, limit=3):
        raise OSError('External lookups disabled')


def norm(value):
    """Casefold, drop punctuation, collapse whitespace: robust containment matching."""
    value = unicodedata.normalize('NFKD', value or '').casefold()
    value = ''.join(c for c in value if c.isalnum() or c.isspace())
    return re.sub(r'\s+', ' ', value).strip()


def slugify(value, max_length=64):
    value = unicodedata.normalize('NFKD', value or '').encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^a-z0-9]+', '-', value.casefold()).strip('-')
    require(slug, 'Could not derive a recording ID from the album title')
    return slug[:max_length].strip('-')


def album_id(url):
    """Accept the exact TIDAL album URL forms; fail closed on anything else."""
    match = ALBUM_URL.fullmatch(url.strip()) if isinstance(url, str) else None
    require(match, 'Expected a TIDAL album URL: https://tidal.com/browse/album/<id> '
                   '(or https://tidal.com/album/<id>, optionally with the /u share suffix)')
    return match.group(1)


def comparison_description(album_identifier, sources, issue):
    """Comparison-playlist description within the TIDAL field limit.

    The v2 API rejects descriptions over 500 chars with INVALID_REQUEST_BODY
    (#438), and a whole-recording plan (#450 route A) lists the sources of
    every bound work, which overflows the limit quickly. A long source list
    collapses to its count; the full provenance stays in the run report.
    """
    prefix = (f'https://github.com/LuHoo/classical_music/issues/{issue}\n'
              if issue is not None else '')
    body = (f'Candidate comparison for {album_url(album_identifier)} '
            f'(current recommendations: {", ".join(sources)})')
    if len(prefix + body) <= MAX_PLAYLIST_DESCRIPTION:
        return prefix + body
    description = (prefix + f'Candidate comparison for {album_url(album_identifier)} '
                  f'({len(sources)} current recommendations)')
    require(len(description) <= MAX_PLAYLIST_DESCRIPTION,
            'Comparison description exceeds the TIDAL limit even without the source list')
    return description


def album_url(identifier):
    return f'https://tidal.com/browse/album/{identifier}'


def catalogue_tokens(text):
    """Stable catalogue identifiers in a text: D. 940 -> d940, Hob. Ia:7 -> hobia7."""
    tokens = set()
    for match in CATALOGUE.finditer(text or ''):
        prefix, section, number, sub = match.groups()
        token = prefix.casefold() + (section or '').casefold() + number.casefold()
        if sub:
            token += ':' + sub.casefold()
        tokens.add(token)
    return tokens


NUMBERED_CATALOGUE = re.compile(
    r'\b(D|Op|BWV|RV|Hob|KV|K|Sz|AV|TrV|L|S|M|WWV|MWV|Anh)\.?\s*'
    r'(?:posth\.?\s*)?'
    r'([IVXLC]+[a-z]?)?\s*([0-9]+[a-z]?)'
    r'(?:\s*:\s*(?:(?:(?:No|Nr)\.?\s*)?([0-9]+[a-z]?)'
    r'|(?-i:([IVXLC]{1,8}))(?=[\s.,;:)\]]|$)))?'
    r'(?:\s*:?\s*(?:No|Nr)\.?\s*([0-9]+[a-z]?))?',
    re.IGNORECASE)

_ROMAN_VALUES = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100}
_STRICT_ROMAN = re.compile(
    r'(?=[IVXLC])(?:C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})\Z')


def roman_to_int(text):
    """Convert an uppercase Roman numeral to its integer value, or None when
    the text is not a well-formed numeral. Fail-closed by design: a movement
    title like 'Larghetto' is not a numeral, and a stray invalid form yields
    None instead of a wrong movement number."""
    if not _STRICT_ROMAN.match(text or ''):
        return None
    total = 0
    for index, letter in enumerate(text):
        value = _ROMAN_VALUES[letter]
        if index + 1 < len(text) and _ROMAN_VALUES[text[index + 1]] > value:
            total -= value
        else:
            total += value
    return total


def track_catalogue_tokens(text):
    """Catalogue tokens for track-to-work matching (#442): the number inside
    the opus is decisive evidence, 'Op. 37 No. 1' -> 'op37:1', and an optional
    'posth.' between prefix and number is tolerated, 'Op. posth. 72 No. 1' ->
    'op72:1'. Without the sub-number every sibling within one opus shares the
    bare opus token and tracks become spuriously ambiguous. A cycle number
    before the opus ('Nocturne No. 11 in G Minor, Op. 37 No. 1') is never
    captured: it does not follow a catalogue prefix. Roman movement numerals
    after a colon ('Nocturnes, Op. 9: I. Larghetto') are converted and emitted
    as bare plus combined token (#446), because a multi-movement work can
    carry no sub of its own. Only work_matches uses
    these finer tokens; catalogue_tokens itself stays untouched because the
    docs attribution (existing_recommendations) relies on its opus-level
    intersection semantics (slash forms like 'Op. 34/14', fail-closed pools)."""
    tokens = set()
    for match in NUMBERED_CATALOGUE.finditer(text or ''):
        prefix, section, number, colon_sub, roman_sub, number_sub = match.groups()
        base = prefix.casefold() + (section or '').casefold() + number.casefold()
        sub = colon_sub or number_sub
        if sub:
            # 'Op. 37 No. 1' and 'Op. 9: No. 1' are decisive: only the combined
            # token is emitted so siblings within one opus stay disjoint.
            tokens.add(base + ':' + sub.casefold())
        elif roman_sub:
            # 'Nocturnes, Op. 9: I. Larghetto in B-Flat Minor' (#446): the Roman
            # numeral is movement evidence, but multi-movement works such as
            # 'Symphonie fantastique, Op. 14: I.' carry no sub in their title,
            # so the bare opus token must survive. Emit bare plus, when the
            # numeral is well-formed, the converted combined token.
            value = roman_to_int(roman_sub)
            tokens.add(base)
            if value is not None:
                tokens.add(base + ':' + str(value))
        else:
            tokens.add(base)
    return tokens


class CatalogClient(UserClient):
    """GET-only catalogue client restricted to one album and its related catalogue reads."""

    def __init__(self, token, album):
        super().__init__(token)
        self.album = album

    def request(self, path, method='GET', body=None, *, idempotency_key=None):
        require(method == 'GET', 'The album fetcher cannot make write requests')
        require(not body and not idempotency_key, 'The album fetcher cannot carry a request body')
        if path.startswith('https://'):
            parsed = urlsplit(path)
            require(parsed.scheme == 'https' and parsed.netloc == 'openapi.tidal.com', 'Unexpected album URL host')
            path = parsed.path
        require(path.startswith('/v2/albums/' + self.album) or
                path.startswith('/v2/tracks/') or
                (path.startswith('/v2/artists?') and 'filter[id]' in path),
                'Unexpected catalogue request path')
        # The shared wrapper already prefixes its base URL with /v2, so the
        # /v2-prefixed catalogue path must not be passed through verbatim.
        return super().request(path.removeprefix('/v2'), 'GET')

    def try_request(self, path):
        """Return the document, or None when the endpoint answers HTTP 404."""
        try:
            return self.request(path)
        except ValueError as exc:
            if 'HTTP 404' in str(exc):
                return None
            raise


def album_document(client, identifier):
    # The album document itself accepts no include parameter; artists are read
    # separately via the documented artists relationship endpoint.
    document = client.request(f'/v2/albums/{identifier}?countryCode={COUNTRY}')
    data = document.get('data')
    require(isinstance(data, dict) and data.get('id') == identifier and data.get('type') == 'albums',
            'Album response does not identify the requested album')
    attributes = data.get('attributes') or {}
    title = attributes.get('title')
    require(isinstance(title, str) and title.strip(), 'Album response has no title')
    release = attributes.get('releaseDate')
    year = int(str(release)[:4]) if re.match(r'\d{4}', str(release or '')) else None
    artist_ids = [row.get('id') for row in (data.get('relationships', {}).get('artists', {}).get('data') or [])]
    copyright = attributes.get('copyright')
    # TIDAL may return the copyright as an object ({'text': ...}); the recording
    # schema stores a plain label string.
    if isinstance(copyright, dict):
        copyright = copyright.get('text')
    if not isinstance(copyright, str):
        copyright = None
    return {'id': identifier, 'title': title.strip(), 'year': year,
            'label': copyright.strip() if copyright and copyright.strip() else None,
            'artists': artist_names(client, identifier, artist_ids)}


def artist_names(client, identifier, artist_ids):
    """Album artists via the artists relationship, with a catalogue filter fallback."""
    artist_ids = [aid for aid in artist_ids if isinstance(aid, str) and aid]
    if not artist_ids:
        return []
    document = client.try_request(
        f'/v2/albums/{identifier}/relationships/artists?countryCode={COUNTRY}&include=artists')
    if document is not None:
        included = {(r.get('type'), r.get('id')): r for r in document.get('included', []) if isinstance(r, dict)}
        names = []
        for aid in artist_ids:
            name = (included.get(('artists', aid)) or {}).get('attributes', {}).get('name')
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
        if names:
            return names
    document = client.try_request('/v2/artists?' +
                                  urlencode({'countryCode': COUNTRY, 'filter[id]': ','.join(artist_ids)}))
    require(document is not None, 'Album artists are unavailable through both catalogue routes')
    names = {}
    for row in document.get('data') or []:
        if isinstance(row, dict) and row.get('type') == 'artists':
            name = (row.get('attributes') or {}).get('name')
            if isinstance(name, str) and name.strip():
                names[str(row.get('id'))] = name.strip()
    return [names[aid] for aid in artist_ids if aid in names]


def _track_row(row, included):
    """Collect title, version, artist names and credit names (role -> names) for one item."""
    track_id = row.get('id')
    merged = included.get(('tracks', track_id)) or {}
    attributes = dict(row.get('attributes') or {})
    attributes.update(merged.get('attributes') or {})
    title = attributes.get('title')
    require(isinstance(title, str) and title.strip(), f'Album item {track_id} has no title')
    version = attributes.get('version')
    names = []
    for link in ((row.get('relationships') or {}).get('artists', {}).get('data') or
                 (merged.get('relationships') or {}).get('artists', {}).get('data') or []):
        resource = included.get(('artists', link.get('id')))
        name = (resource or {}).get('attributes', {}).get('name')
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    credits = {}
    for link in ((row.get('relationships') or {}).get('credits', {}).get('data') or
                 (merged.get('relationships') or {}).get('credits', {}).get('data') or []):
        resource = included.get(('credits', link.get('id'))) or {}
        credit = resource.get('attributes') or {}
        role = credit.get('type') or credit.get('role')
        name = credit.get('name') or credit.get('artist')
        if isinstance(role, str) and isinstance(name, str) and name.strip():
            credits.setdefault(role.strip(), []).append(name.strip())
    isrc = attributes.get('isrc')
    return {'id': str(track_id), 'title': title.strip(),
            'version': version.strip() if isinstance(version, str) and version.strip() else None,
            'isrc': isrc.strip() if isinstance(isrc, str) and isrc.strip() else None,
            'artists': names, 'credits': credits}


ITEMS_INCLUDES = ('items,items.artists,items.credits', 'items,items.artists')


def album_tracks(client, identifier):
    """Follow bounded album item pages; collect track resources with artists and credits."""
    base = f'/v2/albums/{identifier}/relationships/items'
    for include in ITEMS_INCLUDES:
        document = client.try_request(f'{base}?countryCode={COUNTRY}&include={include}')
        if document is not None:
            return _collect_items(client, base, document, include)
    raise ValueError('Album items are unavailable with the documented include combinations')


def _collect_items(client, base, document, include):
    tracks, seen = [], set()
    for _ in range(50):
        page = document.get('data')
        require(isinstance(page, list), 'Invalid album items response')
        included = {(r.get('type'), r.get('id')): r for r in document.get('included', []) if isinstance(r, dict)}
        for row in page:
            require(isinstance(row, dict) and row.get('type') == 'tracks', 'Unexpected non-track album item')
            tracks.append(_track_row(row, included))
        following = document.get('links', {}).get('next')
        if isinstance(following, dict):
            following = following.get('href')
        if not following:
            require(tracks, 'Album has no tracks')
            return tracks
        require(following not in seen, 'Repeated album pagination link')
        seen.add(following)
        following_path = urlsplit(following)
        # TIDAL v2 returns the next href either absolute on openapi.tidal.com
        # or relative without scheme, host and /v2 prefix (#340); either form
        # must still point at this album's own items endpoint.
        require(following_path.netloc in ('', 'openapi.tidal.com') and
                (following_path.path == base or following_path.path == base.removeprefix('/v2')),
                'Unexpected album pagination target')
        query = dict(parse_qsl(following_path.query))
        query.setdefault('countryCode', COUNTRY)
        query['include'] = include
        document = client.request(f'{base}?{urlencode(query)}')
    raise ValueError('Album pagination limit exceeded')


def read_yaml(path):
    return yaml.load(Path(path).read_text(encoding='utf-8'))


def load_works(root):
    """Canonical works: id, title, aliases, composer_id and catalogue values.

    The catalogue map (e.g. ``bwv: BWV 1046.2``) is carried as string values:
    published docs lines carry catalogue numbers that often live only in this
    field, not in the work title (#323).
    """
    works = []
    for path in sorted((Path(root) / 'data/works').glob('*.yaml')):
        data = read_yaml(path)
        if not isinstance(data, dict):
            continue
        wid, title = data.get('id'), data.get('title')
        if not wid or not title:
            continue
        aliases = [a for a in (data.get('aliases') or []) if isinstance(a, str)]
        catalogue = data.get('catalogue')
        if isinstance(catalogue, dict):
            catalogue_values = [str(v) for v in catalogue.values() if v is not None]
        elif catalogue:
            catalogue_values = [str(catalogue)]
        else:
            catalogue_values = []
        works.append({'id': wid, 'title': title, 'aliases': aliases,
                      'composer_id': data.get('composer_id'),
                      'catalogue_values': catalogue_values})
    return works


def page_composer_index(docs_dir, persons):
    """docs page name -> canonical person IDs implied by its '# Name' heading.

    Every docs/*.md page is a composer page; the heading is the composer
    evidence for its recommendation lines (#323). Heading matching (#329): the
    heading's family name (last name token) must equal the person's family
    name and, when the heading states given names, at least one given-name
    token must be shared ('Niels Gade' -> 'Niels Wilhelm Gade'). Headings that
    match nobody this strictly fall back to full-name containment. Pages whose
    heading matches no canonical person yield an empty set: fail-closed, the
    attribution then only accepts unambiguous catalogue-token matches.
    """
    index = {}
    for path in sorted(Path(docs_dir).glob('*.md')):
        heading = ''
        for line in path.read_text(encoding='utf-8').splitlines():
            if line.startswith('# '):
                heading = line[2:].strip()
                break
        composers = set()
        if heading:
            heading_tokens = norm(heading).lower().split()
            for pid, name in persons.items():
                person_tokens = norm(name).lower().split()
                if not heading_tokens or not person_tokens:
                    continue
                given = set(heading_tokens[:-1]) & set(person_tokens[:-1])
                if heading_tokens[-1] == person_tokens[-1] and (
                        len(heading_tokens) == 1 or given):
                    composers.add(pid)
            if not composers:
                normalized = norm(heading).lower()
                for pid, name in persons.items():
                    candidate = norm(name).lower()
                    if candidate and (candidate in normalized or normalized in candidate):
                        composers.add(pid)
        index[path.name] = composers
    return index


def work_match_pool(works, composers):
    """Works narrowed by composer evidence; without evidence all works."""
    if not composers:
        return list(works)
    return [w for w in works if w.get('composer_id') in composers]


def work_catalogue_tokens(work):
    """Catalogue tokens of a work: title, aliases and catalogue-field values."""
    tokens = catalogue_tokens(work['title'])
    tokens |= {token for alias in work['aliases'] for token in catalogue_tokens(alias)}
    for value in work.get('catalogue_values') or []:
        tokens |= catalogue_tokens(value)
    return tokens



def load_persons(root):
    """Composer/person names keyed by canonical person ID."""
    persons = {}
    for path in sorted((Path(root) / 'data/persons').glob('*.yaml')):
        data = read_yaml(path)
        if isinstance(data, dict) and data.get('id') and data.get('name'):
            persons[data['id']] = data['name']
    return persons


def load_performers(root):
    """Canonical performing artists: id -> (canonical_name, role)."""
    performers = {}
    for path in sorted((Path(root) / 'data/artists').glob('*.yaml')):
        data = read_yaml(path)
        for entry in (data.get('artists') or []) if isinstance(data, dict) else []:
            if isinstance(entry, dict) and entry.get('id') and entry.get('canonical_name'):
                role = entry.get('type')
                performers[entry['id']] = (entry['canonical_name'], role)
    return performers


def role_for(artist_type):
    return {'conductor': 'conductor', 'orchestra': 'orchestra', 'choir': 'choir',
            'soloist': 'soloists', 'singer': 'soloists', 'ensemble': 'orchestra'}.get(artist_type, 'artists')


def track_id_from_url(url):
    match = TRACK_URL.fullmatch((url or '').strip())
    return match.group(1) if match else None


def tidal_track_of(data):
    """Safely read links.tidal.url from a hand-maintained document."""
    links = data.get('links') if isinstance(data, dict) else None
    tidal = links.get('tidal') if isinstance(links, dict) else None
    url = tidal.get('url') if isinstance(tidal, dict) else None
    return track_id_from_url(url)


def composer_evidence(track, album_artists, persons, album_title=''):
    """Canonical composer IDs suggested by names around the track, or by the
    album title (family-name token, e.g. "Schubert: Four Hands")."""
    names = list(album_artists) + list(track['artists'])
    for role_names in track.get('credits', {}).values():
        names.extend(role_names)
    normalized = {norm(name) for name in names}
    evidence = {pid for pid, name in persons.items() if norm(name) in normalized}
    title_tokens = set(norm(album_title or '').split())
    for pid, name in persons.items():
        family = norm(name).split()[-1] if norm(name).split() else ''
        if family and len(family) > 3 and family in title_tokens:
            evidence.add(pid)
    return evidence


def work_matches(track, work, composers):
    """Match evidence: title/alias containment, or a shared catalogue token."""
    if work['composer_id'] not in composers:
        return False
    text = ' '.join(filter(None, [track['title'], track['version']]))
    normalized = norm(text)
    if norm(work['title']) in normalized or any(norm(a) in normalized for a in work['aliases']):
        return True
    work_tokens = track_catalogue_tokens(work['title'])
    work_tokens |= {token for alias in work['aliases'] for token in track_catalogue_tokens(alias)}
    return bool(track_catalogue_tokens(text) & work_tokens)


def variant_provenance(text):
    """A parenthetical variant marker naming another work's catalogue number,
    e.g. 'II. Largo (with original ornementation from RV 581)': the track is a
    variant take of one movement carrying material from another work (#350).
    Curator-approved skip: a variant take is not part of the work's canonical
    track sequence. Detection is explicit and conservative -- the parenthesis
    must contain the words 'with' and 'from' plus a catalogue number; movement
    numbers, arrangements and version qualifiers are never guessed at."""
    for paren in re.findall(r'\(([^()]*)\)', text or ''):
        lowered = paren.casefold()
        if (re.search(r'\bwith\b', lowered) and re.search(r'\bfrom\b', lowered)
                and catalogue_tokens(paren)):
            return paren
    return None


def match_works(tracks, works, persons, album_artists, album_title=''):
    """Map every track to exactly one canonical work, or mark it ambiguous/unknown.
    Variant takes (a parenthetical 'with ... from <catalogue>' marker, #350) are
    skipped: state 'variant', never a candidate, binding or playlist track."""
    matches = []
    for position, track in enumerate(tracks, 1):
        variant_text = ' '.join(filter(None, [track['title'], track.get('version')]))
        marker = variant_provenance(variant_text)
        if marker:
            matches.append({'track': track, 'position': position, 'work': None,
                            'state': 'variant', 'variant': marker, 'composers': set()})
            continue
        composers = composer_evidence(track, album_artists, persons, album_title)
        hits = [w for w in works if work_matches(track, w, composers)]
        entry = {'track': track, 'position': position, 'work': None, 'state': 'unknown',
                 'composers': composers}
        if len(hits) == 1:
            entry.update(work=hits[0], state='matched')
        elif hits:
            entry.update(state='ambiguous', candidates=sorted(h['id'] for h in hits))
        matches.append(entry)
    return matches


def assign_artists(tracks, album_artists, performers):
    """Map performer names to canonical IDs by exact normalized name; keep the rest as raw text."""
    roles = {}
    unmatched = []
    seen = set()
    for name in list(album_artists) + [n for track in tracks for n in track['artists']]:
        if name in seen:
            continue
        seen.add(name)
        hits = [pid for pid, (canonical, _role) in performers.items() if norm(canonical) == norm(name)]
        if len(hits) == 1:
            roles.setdefault(role_for(performers[hits[0]][1]), []).append(hits[0])
        else:
            unmatched.append(name)
    return roles, unmatched


def build_recording(root, album, matches, roles, unmatched_artists, today, recording_id=None):
    """Assemble the recording document: candidates per work, unevaluated entries otherwise."""
    works = []
    for entry in matches:
        if entry['state'] != 'matched':
            continue
        work = entry['work']
        if works and works[-1]['work_id'] == work['id']:
            works[-1]['tracks'].append(entry)
            continue
        works.append({'work_id': work['id'], 'tracks': [entry]})
    entries = []
    for work in works:
        first = work['tracks'][0]
        entry = {'work_id': work['work_id'], 'status': 'candidate',
                 'track': {'number': first['position'], 'title': first['track']['title']}}
        if len(work['tracks']) > 1:
            entry['notes'] = ('Spans album tracks ' +
                              ', '.join(str(t['position']) for t in work['tracks']) + '.')
        entries.append(entry)
    ambiguous, unknown, variants = [], [], []
    for entry in matches:
        if entry['state'] == 'ambiguous':
            for wid in entry['candidates']:
                entries.append({'work_id': wid,
                                'track': {'number': entry['position'], 'title': entry['track']['title']},
                                'notes': 'Unmatched (ambiguous track): no status assigned.'})
            ambiguous.append(entry)
        elif entry['state'] == 'variant':
            variants.append(entry)
        elif entry['state'] == 'unknown':
            unknown.append(entry)
    recording = {'id': recording_id or slugify(album['title']),
                 'title': album['title'], 'label': album['label'], 'year': album['year'],
                 'artists': roles or None, 'works': entries,
                 'links': {'tidal': {'url': album_url(album['id']),
                                     'status': 'active', 'last_checked': today}}}
    notes = []
    if unmatched_artists:
        notes.append('Unmatched artists: ' + ', '.join(unmatched_artists))
    if unknown:
        notes.append('Unmatched tracks without canonical work: ' +
                     ', '.join(f"{e['position']}. {e['track']['title']}" for e in unknown))
    if variants:
        notes.append('Skipped variant tracks: ' +
                     ', '.join(f"{e['position']}. {e['track']['title']}" for e in variants))
    if notes:
        recording['notes'] = ' | '.join(notes)
    unmatched = [{'track': e['track'], 'state': e['state'], 'candidates': e.get('candidates', []),
                  'variant': e.get('variant')}
                 for e in ambiguous + unknown + variants]
    return recording, unmatched


def unmatched_track_details(matches, persons):
    """Per unmatched track: title, version, catalogue tokens and composer evidence.

    This is evidence for the curator, not a match: the tokens and composer names
    show which ``data/works/`` definitions are missing; no canonical IDs are
    invented here.
    """
    details = []
    for entry in matches:
        if entry['state'] == 'matched':
            continue
        track = entry['track']
        text = ' '.join(filter(None, [track['title'], track['version']]))
        details.append({'position': entry['position'], 'title': track['title'],
                        'version': track['version'], 'isrc': track.get('isrc'),
                        'catalogue_tokens': sorted(catalogue_tokens(text)),
                        'composers': sorted(persons.get(pid, pid) for pid in entry['composers']),
                        'state': entry['state'],
                        'candidates': entry.get('candidates', [])})
    return details


def catalogue_labels(text):
    """Catalogue map for a proposed work: raw numbers from the track text,
    keyed by normalized prefix (D. 940 -> {'d': 'D. 940'}, BWV 1046.2 -> ...)."""
    labels = {}
    for match in CATALOGUE.finditer(text or ''):
        prefix, section, number, sub = match.groups()
        key = prefix.casefold().rstrip('.')
        labels.setdefault(key, match.group(0).strip())
    return labels


def build_work_proposals(matches, persons, album, suggest_client):
    """Fail-closed canonization proposals for tracks without a canonical work
    (#327): one MusicBrainz work from the ISRC chain, whose composer is the
    unique canonical person evidenced around the track. No proposal when the
    composer is not canonical yet (persons are never invented), when several
    composers remain, or when the chain yields no single-matching work.
    Proposals are drafts for curator approval via --canonize; nothing is
    written without it, and canonical work IDs are always derived slugs."""
    proposals = []
    for entry in matches:
        if entry['state'] != 'unknown':
            continue
        track = entry['track']
        isrc = track.get('isrc')
        composer_ids = entry['composers']
        if not isrc or len(composer_ids) != 1:
            continue
        pid = next(iter(composer_ids))
        name = persons.get(pid)
        if not name:
            continue
        try:
            suggestions = suggest_client.recording_work_suggestions(isrc)
        except (ValueError, OSError):
            continue
        matching = [s for s in suggestions
                    if s.get('composers')
                    and {norm(c['name']) for c in s['composers']} == {norm(name)}]
        if len(matching) != 1:
            continue
        suggestion = matching[0]
        text = ' '.join(filter(None, [track['title'], track['version']]))
        proposal = {'work_id': slugify(f'{name} {suggestion["title"]}', max_length=96),
                    'title': suggestion['title'],
                    'composer_id': pid,
                    'catalogue': catalogue_labels(text) or None,
                    'evidence': {'isrc': isrc,
                                 'musicbrainz_work_id': suggestion['musicbrainz_work_id'],
                                 'musicbrainz_recording_id': suggestion.get('musicbrainz_recording_id'),
                                 'wikidata_url': suggestion.get('wikidata_url'),
                                 'track_title': track['title'],
                                 'label': album.get('label')}}
        proposal['work_group_id'] = proposal['work_id'] + '-group'
        proposals.append(proposal)
    return proposals


def validate_run_options(url, *, recording_id, issue, work, whole_recording,
                         comment, recover_operation):
    """Reject invalid combinations before catalogue calls or local side effects."""
    album_id(url)
    require(recording_id is None or
            (isinstance(recording_id, str)
             and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,255}', recording_id)),
            '--recording-id must be a lowercase slug containing only letters, numbers, and hyphens')
    require(issue is None or (type(issue) is int and issue > 0),
            'Issue number must be a positive integer')
    require(work is None or (isinstance(work, str) and work.strip()),
            '--work must be a non-empty canonical Work ID')
    require(work is None or issue is not None,
            '--work is only meaningful together with --issue: the issue number names '
            'the comparison playlist, the work ID binds it to this issue')
    require(not whole_recording or issue is not None,
            '--whole-recording is only meaningful together with --issue (route A, #450)')
    require(not (whole_recording and work is not None),
            '--whole-recording and --work cannot be combined: route A (#450) binds '
            'every comparison-eligible work to the issue')
    require(not comment or issue is not None, '--comment requires --issue')
    require(recover_operation is None or
            (isinstance(recover_operation, str)
             and re.fullmatch(r'[0-9a-f]{32}', recover_operation)),
            '--recover-operation must be a 32-character operation ID')


def proposed_work_rows(proposals):
    """Return proposal records in the shape used by canonical Work matching."""
    rows = []
    for proposal in proposals:
        catalogue = proposal.get('catalogue')
        rows.append({
            'id': proposal['work_id'],
            'title': proposal['title'],
            'aliases': [],
            'composer_id': proposal['composer_id'],
            'catalogue_values': ([str(value) for value in catalogue.values()
                                 if value is not None]
                                if isinstance(catalogue, dict) else []),
        })
    return rows


def validation_error_counts(report):
    return Counter((finding.rule_id, finding.file, finding.message,
                    finding.entity_type, finding.entity_id, finding.field)
                   for finding in report.findings if finding.severity == 'error')


def stage_registration_changes(root, proposals, recording, update_existing, persons,
                               canonical_work_ids):
    """Build and validate all local output in a temporary data tree."""
    from classical_music.validation.validator import DataValidator

    root = Path(root)
    with tempfile.TemporaryDirectory(prefix='earmarked-registration-') as temporary:
        stage_root = Path(temporary) / 'repository'
        original_recording_path = recording_path(root, recording)
        existing_recording = (
            read_yaml(original_recording_path)
            if update_existing and original_recording_path.exists() else None)
        shutil.copytree(root / 'data', stage_root / 'data')
        if proposals:
            validate_work_proposals(stage_root, proposals, persons)
            for proposal in proposals:
                write_work_group(stage_root, proposal)
                write_work(stage_root, proposal)
        if recording['works']:
            staged_recording_path = write_recording(
                stage_root, recording, update_existing=update_existing,
                existing_document=existing_recording)
            staged_recording = read_yaml(staged_recording_path)
            require(isinstance(staged_recording, dict)
                    and staged_recording.get('id') == recording['id']
                    and staged_recording.get('links', {}).get('tidal', {}).get('url')
                    == recording['links']['tidal']['url'],
                    'Staged recording failed identity and TIDAL-link validation')
            require(all(entry.get('work_id') in canonical_work_ids
                        for entry in staged_recording.get('works', [])),
                    'Staged recording references a Work that is not canonical')

        baseline = validation_error_counts(DataValidator(root).run())
        staged = DataValidator(stage_root).run()
        staged_counts = validation_error_counts(staged)
        added_errors = staged_counts - baseline
        require(not added_errors,
                'Staged canonical data failed validation: '
                + '; '.join(f'{rule} {file}: {message}'
                            for rule, file, message, *_ in list(added_errors)[:5]))

        changes, expected = {}, {}
        relative_paths = {
            path.relative_to(stage_root).as_posix()
            for path in (stage_root / 'data').rglob('*') if path.is_file()
        } | {
            path.relative_to(root).as_posix()
            for path in (root / 'data').rglob('*') if path.is_file()
        }
        for relative in sorted(relative_paths):
            staged_path, original_path = stage_root / relative, root / relative
            staged_bytes = staged_path.read_bytes() if staged_path.exists() else None
            original_bytes = original_path.read_bytes() if original_path.exists() else None
            if staged_bytes != original_bytes:
                changes[relative] = staged_bytes
                expected[relative] = original_bytes
        return changes, expected


def registration_operation_id(album_identifier, recording, plans, *, issue, whole,
                              comment_requested, parking_requested):
    """Stable identity for the same album/issue mutation, independent of date."""
    identity = {
        'album_id': album_identifier,
        'recording_id': recording['id'],
        'issue': issue,
        'whole_recording': whole,
        'playlist_plans': [{
            'work_id': plan['work_id'],
            'work_ids': plan.get('work_ids'),
            'current_track_ids': plan['current_track_ids'],
            'candidate_track_ids': plan['candidate_track_ids'],
        } for plan in plans],
        'comment': comment_requested,
        'parking_issue': parking_requested,
    }
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()[:32]


def registration_plan_hash(recording, proposals, plans, *, issue, whole,
                           canonize, update_existing, comment_requested,
                           parking_requested):
    stable_recording = json.loads(json.dumps(recording))
    stable_recording.get('links', {}).get('tidal', {}).pop('last_checked', None)
    plan = {
        'recording': stable_recording,
        'proposals': [{key: value for key, value in proposal.items() if key != 'evidence'}
                      for proposal in proposals],
        'playlist_plans': [{key: value for key, value in plan.items() if key != 'name'}
                           for plan in plans],
        'issue': issue,
        'whole_recording': whole,
        'canonize': canonize,
        'update_existing': update_existing,
        'comment': comment_requested,
        'parking_issue': parking_requested,
    }
    encoded = json.dumps(plan, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def save_registration_journal(path, journal):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(journal, indent=2, sort_keys=True,
                                    ensure_ascii=False).encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def registration_journal_bytes(journal):
    return json.dumps(journal, indent=2, sort_keys=True,
                      ensure_ascii=False).encode('utf-8')


def work_group_document(proposal):
    """A new canonized Work starts in its own group; no family is inferred."""
    document = {'id': proposal['work_group_id'],
                'composer_id': proposal['composer_id'],
                'title': proposal['title']}
    if proposal.get('catalogue') is not None:
        document['catalogue'] = proposal['catalogue']
    return document


def validate_work_proposals(root, proposals, persons):
    """Preflight every proposed Work and singleton group before writing any."""
    work_ids, group_ids = set(), set()
    for entity_type, ids in (('works', work_ids), ('work-groups', group_ids)):
        for path in sorted((Path(root) / 'data' / entity_type).rglob('*.yaml')):
            data = read_yaml(path)
            if isinstance(data, dict) and isinstance(data.get('id'), str):
                ids.add(data['id'])

    proposed_work_ids, proposed_group_ids = set(), set()
    for proposal in proposals:
        work_id = proposal.get('work_id')
        group_id = proposal.get('work_group_id')
        composer_id = proposal.get('composer_id')
        title = proposal.get('title')
        require(isinstance(work_id, str) and work_id,
                'Cannot canonize Work without a valid id')
        require(isinstance(group_id, str) and group_id,
                f'Cannot canonize {work_id}: no Work Group id was proposed')
        require(isinstance(title, str) and title,
                f'Cannot canonize {work_id}: no title was proposed')
        require(isinstance(composer_id, str) and composer_id in persons,
                f'Cannot canonize {work_id}: composer {composer_id!r} is not canonical')
        require(work_id not in work_ids and work_id not in proposed_work_ids,
                f'Work id already exists: {work_id}; refusing to overwrite or duplicate it')
        require(group_id not in group_ids and group_id not in proposed_group_ids,
                f'Work Group id already exists: {group_id}; refusing to overwrite or duplicate it')
        require(not (Path(root) / 'data/works' / (work_id + '.yaml')).exists(),
                f'Work file already exists: {work_id}.yaml; refusing to overwrite it')
        require(not (Path(root) / 'data/work-groups' / (group_id + '.yaml')).exists(),
                f'Work Group file already exists: {group_id}.yaml; refusing to overwrite it')
        proposed_work_ids.add(work_id)
        proposed_group_ids.add(group_id)


def write_work_group(root, proposal):
    """Write the singleton group paired with a proposed Work."""
    document = work_group_document(proposal)
    path = Path(root) / 'data/work-groups' / (proposal['work_group_id'] + '.yaml')
    require(not path.exists(),
            f'Work Group file already exists: {path.name}; refusing to overwrite it')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as handle:
        yaml.dump(document, handle)
    return path


def work_document(proposal):
    document = {'id': proposal['work_id']}
    document.update({key: value for key, value in proposal.items()
                     if key not in ('work_id', 'work_group_id', 'evidence')
                     and value is not None})
    document['work_group_id'] = proposal['work_group_id']
    return document


def write_work(root, proposal):
    """Write one proposed work definition; refuse to overwrite anything."""
    path = Path(root) / 'data/works' / (proposal['work_id'] + '.yaml')
    require(not path.exists(),
            f'Work file already exists: {path.name}; refusing to overwrite it')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as handle:
        yaml.dump(work_document(proposal), handle)
    return path


def performance_track_index(root):
    """TIDAL track ID -> work_id from canonical performances."""
    index = {}
    for path in sorted((Path(root) / 'data/performances').glob('*.yaml')):
        data = read_yaml(path)
        if not isinstance(data, dict):
            continue
        track = tidal_track_of(data)
        wid = data.get('work_id')
        if track and wid:
            index[track] = wid
    return index


def containment_hits(pool, text):
    """Works whose title or an alias is contained in the text."""
    normalized = norm(text)
    return [w for w in pool
            if norm(w['title']) in normalized
            or any(norm(alias) in normalized for alias in w['aliases'])]


def most_specific(hits):
    """Drop works whose title lies fully inside another hit's title (#329):
    a generic title contained in a more specific candidate is not evidence
    ('Concerto' inside 'Piano Concerto'). Fail-closed: if every hit would be
    dropped, the original set is returned."""
    if len(hits) > 1:
        specific = [w for w in hits
                    if not any(other is not w
                                and norm(other['title']) != norm(w['title'])
                                and norm(w['title']) in norm(other['title'])
                                for other in hits)]
        if specific:
            return specific
    return hits


VERSION_STOPWORDS = {'version', 'arrangement', 'original', 'revised', 'edition',
                     'for', 'and', 'or', 'the', 'in', 'of', 'with', 'a', 'no'}


def version_qualifier_words(title):
    """Content words a docs line must contain to support a titled version.

    Parenthetical qualifiers in a work title name the version, arrangement or
    instrumentation ('version for cello and orchestra', 'Steuermann piano
    trio arrangement', 'string sextet'). Lowercase content words are required
    evidence; capitalized proper names and generic version words are not."""
    required = set()
    for qualifier in re.findall(r'\(([^()]*)\)', title or ''):
        for word in qualifier.split():
            if word.islower() and word not in VERSION_STOPWORDS:
                required.add(norm(word))
    return required


def qualifier_consistent(hits, text):
    """Version-qualifier consistency (#329): versions are separate canonical
    works and not interchangeable, so among remaining candidates a work is
    dropped when its titled version is contradicted: every required qualifier
    word must appear in the line (or the anchor's own segment). Fail-closed:
    if every candidate is excluded, the original set is returned."""
    if len(hits) <= 1:
        return hits
    words = set(norm(text).split())
    consistent = [w for w in hits if version_qualifier_words(w['title']) <= words]
    return consistent or hits


def doc_recommendations(root, works, performance_index, page_composers=None):
    """Published recommendations from docs/*.md: TIDAL track anchors with work
    attribution, with a per-category breakdown for unattributed lines (#323).

    Attribution order, per anchor (#329): (1) canonical performance with the
    track; (2) a unique catalogue-token match (title, aliases and the work's
    catalogue field) among the composer's works implied by the page heading;
    (3) a unique title/alias containment match in the anchor's own segment of
    the line, then in the whole line. Candidates left ambiguous by (2)/(3) are
    narrowed by most-specific-title and version-qualifier consistency. Lines
    with several anchors attribute each anchor against the text segment that
    introduces it, so versioned recordings on one line (original first, then
    arrangements) get their own evidence. Anything else is unattributed and
    classified as 'no-canonical-work' (no candidate at all) or 'ambiguous-match'
    (several candidates remain).
    """
    recommendations, unattributed = {}, []
    breakdown = {}
    for path in sorted((Path(root) / 'docs').glob('*.md')):
        composers = (page_composers or {}).get(path.name, set())
        pool = work_match_pool(works, composers)
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            anchors = list(DOC_TRACK_LINK.finditer(line))
            line_tokens = catalogue_tokens(line)
            token_hits = [w for w in pool if line_tokens & work_catalogue_tokens(w)]
            line_containment = qualifier_consistent(
                most_specific(containment_hits(pool, line)), line)
            segment_start = 0
            for anchor in anchors:
                track = anchor.group(1)
                # The anchor's evidence segment runs up to and including its
                # own markdown label: '[string sextet: …](url)' carries the
                # version label inside the anchor itself.
                segment = line[segment_start:anchor.end()]
                segment_start = anchor.end()
                wid = performance_index.get(track)
                if not wid:
                    hits = [w['id'] for w in token_hits]
                    if len(hits) != 1:
                        narrowed = qualifier_consistent(token_hits, segment)
                        if len(narrowed) == 1:
                            hits = [narrowed[0]['id']]
                    if len(hits) != 1:
                        segment_hits = qualifier_consistent(
                            most_specific(containment_hits(pool, segment)), segment)
                        if len(segment_hits) == 1:
                            hits = [segment_hits[0]['id']]
                        elif len(hits) != 1:
                            if len(line_containment) == 1:
                                hits = [line_containment[0]['id']]
                    if len(hits) != 1:
                        any_candidate = (token_hits or line_containment
                                        or containment_hits(pool, segment))
                        category = 'no-canonical-work' if not any_candidate else 'ambiguous-match'
                        entry = breakdown.setdefault(category, [])
                        entry.append(f'{path.name}:{number} (track {track})')
                        unattributed.append(f'{path.name}:{number} (track {track})')
                        continue
                    wid = hits[0]
                entry = recommendations.setdefault(wid, {'track_ids': [], 'sources': []})
                if track not in entry['track_ids']:
                    entry['track_ids'].append(track)
                entry['sources'].append(f'{path.name}:{number}')
    ordered = [{'category': category, 'count': len(lines), 'examples': lines[:3]}
               for category, lines in sorted(breakdown.items())]
    return recommendations, unattributed, ordered


def existing_recommendations(root, works=None):
    """work_id -> {'track_ids': [...], 'sources': [...]} for every current
    recommendation; plus unattributed docs lines and their category breakdown."""
    found = {}
    works = works if works is not None else load_works(root)

    def add(wid, track, source):
        require(wid, f'{source} is recommended without a work_id')
        entry = found.setdefault(wid, {'track_ids': [], 'sources': []})
        if track and track not in entry['track_ids']:
            entry['track_ids'].append(track)
        entry['sources'].append(source)

    performances_by_work = {}
    for path in sorted((Path(root) / 'data/performances').glob('*.yaml')):
        data = read_yaml(path)
        if not isinstance(data, dict) or not data.get('work_id'):
            continue
        performances_by_work.setdefault(data['work_id'], []).append((path.name, data))
    for wid, items in sorted(performances_by_work.items(), key=lambda kv: str(kv[0])):
        # #444: a canonical performance is a current recommendation, in line
        # with the publication site (works with performances are the
        # recommended ones). With several performances on one work the
        # current recommendation is ambiguous: no playlist is built
        # (fail-closed) until the curator marks the chosen performance
        # ``recommended: true``.
        flagged = [item for item in items if item[1].get('recommended') is True]
        if flagged or len(items) == 1:
            for name, data in (flagged or items):
                add(wid, tidal_track_of(data), name)
        elif wid not in found:
            found[wid] = {'track_ids': [], 'sources': [name for name, _ in items],
                          'ambiguous': True}
    for path in sorted((Path(root) / 'data/recordings').glob('*.y*ml')):
        if path.name == 'README.md':
            continue
        data = read_yaml(path)
        if not isinstance(data, dict):
            continue
        for entry in data.get('works') or []:
            if not isinstance(entry, dict) or entry.get('status') != 'recommended':
                continue
            link = (entry.get('links') or {}).get('tidal') if isinstance(entry.get('links'), dict) else None
            if not isinstance(link, dict):
                link = (data.get('links') or {}).get('tidal') if isinstance(data.get('links'), dict) else None
            add(entry.get('work_id'),
                track_id_from_url(link.get('url') if isinstance(link, dict) else None), path.name)
    doc_found, unattributed, breakdown = doc_recommendations(
        root, works, performance_track_index(root),
        page_composer_index(Path(root) / 'docs', load_persons(root)))
    for wid, entry in doc_found.items():
        target = found.setdefault(wid, {'track_ids': [], 'sources': []})
        for track in entry['track_ids']:
            if track not in target['track_ids']:
                target['track_ids'].append(track)
        target['sources'].extend(entry['sources'])
    return found, unattributed, breakdown


def track_album_id(client, track_id):
    """The unique album behind an existing recommendation's anchor track; fail-closed."""
    document = client.try_request(f'/v2/tracks/{track_id}?countryCode={COUNTRY}&include=albums')
    require(document is not None, f'Track {track_id} is unavailable through the catalogue')
    data = document.get('data')
    require(isinstance(data, dict) and data.get('type') == 'tracks'
            and str(data.get('id')) == str(track_id),
            f'Track response does not identify track {track_id}')
    related = (data.get('relationships') or {}).get('albums', {}).get('data') or []
    ids = [row.get('id') for row in related if isinstance(row, dict) and row.get('id')]
    if not ids:
        ids = [row.get('id') for row in document.get('included', [])
               if isinstance(row, dict) and row.get('type') == 'albums' and row.get('id')]
    require(len(ids) == 1,
            f'Track {track_id} has no unique album; refusing a fragmentary comparison playlist')
    return str(ids[0])


def expand_current_tracks(read_client, catalog_factory, anchor_ids, work, persons):
    """The complete current recording(s) behind the recommendation anchors.

    A docs or performance anchor is a single track; a multi-movement work
    needs its complete recording in a comparison playlist (the issue-bound
    listening playlists already refuse to let one anchor stand in for a
    complete work). The anchor track's album is fetched and every track
    matched to the same canonical work is included, in album order.
    Fail-closed: the anchor itself must match again on its own album,
    otherwise the comparison would silently present a fragment.
    """
    expanded, seen = [], set()
    for anchor in anchor_ids:
        album = track_album_id(read_client, anchor)
        client = catalog_factory(album)
        document = album_document(client, album)
        tracks = album_tracks(client, album)
        matches = match_works(tracks, [work], persons, document['artists'],
                              document.get('title', ''))
        ids = [m['track']['id'] for m in matches
               if m['state'] == 'matched' and m['work']['id'] == work['id']]
        require(anchor in ids,
                f"Anchor track {anchor} does not match {work['id']} on its own album; "
                'refusing a fragmentary comparison playlist')
        for tid in ids:
            if tid not in seen:
                seen.add(tid)
                expanded.append(tid)
    return expanded


def bind_issue(recording, matches, roles, performers, issue, work):
    """Bind one curator comparison issue to its candidate work entry (#342-volg).

    ``./curator <issue> <choice>`` needs the binding that this run established:
    the issue number on the candidate entry, the candidate track IDs in album
    order, and reviewed performers derived from the canonical performers
    registry (registry name + registry role; unknown artists stay raw).
    """
    entries = [e for e in recording['works'] if e.get('work_id') == work]
    require(entries, f'--work {work} is not a candidate on this recording')
    require(len(entries) == 1 and entries[0].get('status') == 'candidate',
            f'--work {work} is not a single candidate work entry on this recording')
    track_ids = [m['track']['id'] for m in matches
                 if m['state'] == 'matched' and m['work']['id'] == work]
    require(track_ids, f'--work {work} has no matched candidate tracks')
    names = []
    for m in matches:
        if m['state'] == 'matched' and m['work']['id'] == work:
            for name in m['track']['artists']:
                if name not in names:
                    names.append(name)
    reviewed = []
    for name in names:
        hits = [pid for pid, (canonical, _role) in performers.items()
                if norm(canonical) == norm(name)]
        if len(hits) == 1:
            pid = hits[0]
            category = next((cat for cat, ids in roles.items() if pid in ids), None)
            reviewed.append(f"{performers[pid][0]} ({category})" if category
                            else performers[pid][0])
        else:
            reviewed.append(name)
    require(reviewed, f'--work {work} has no candidate performers to review')
    entry = entries[0]
    entry['issue'] = issue
    entry['track_ids'] = track_ids
    entry['performers'] = reviewed
    return entry


def playlist_plan(root, album, recording, matches, recommendations, today, *,
                  issue=None, work=None, whole=False, read_client=None, catalog_factory=None,
                  works=None, persons=None):
    """One comparison playlist per matched work that already has a recommendation.

    The current recommendation enters the playlist as its complete recording
    (the anchor track's album, every track matched to the same work), not as
    the single anchored track. With issue/work only the issue's work is
    planned, named "Curator <date> Issue #<nr>"; without an issue the plans
    are report-only and the caller is told how to create the playlist.
    Expansion failures are reported per work (playlist_errors) and never
    silently produce a fragmentary playlist.
    """
    works = works if works is not None else load_works(root)
    persons = persons if persons is not None else load_persons(root)
    by_id = {w['id']: w for w in works}
    plans, errors = [], []
    scope = []
    for entry in recording['works']:
        wid = entry['work_id']
        if wid not in recommendations or entry.get('status') != 'candidate':
            continue
        if issue is not None:
            if whole:
                # Only the works this run actually bound (bind_issue wrote the
                # issue number on their entries); a recommended work without a
                # TIDAL anchor is not bound and must not enter the cycle plan.
                if entry.get('issue') != issue:
                    continue
            elif wid != work:
                continue
        current = recommendations[wid]
        if current.get('ambiguous'):
            errors.append({'work_id': wid,
                           'error': 'multiple current performances without a recommended '
                                    'flag; the curator marks the chosen performance '
                                    'recommended: true (#444); no comparison playlist'})
            continue
        candidate_ids = [m['track']['id'] for m in matches
                         if m['state'] == 'matched' and m['work']['id'] == wid]
        require(candidate_ids, f'Work {wid} matched without candidate tracks')
        current_ids = list(current['track_ids'])
        if current_ids and read_client is not None:
            try:
                current_ids = expand_current_tracks(read_client, catalog_factory,
                                                    current_ids, by_id[wid], persons)
            except ValueError as exc:
                errors.append({'work_id': wid, 'error': str(exc)})
                continue
        scope.append({'work_id': wid, 'current_track_ids': current_ids,
                      'candidate_track_ids': candidate_ids,
                      'sources': current['sources']})
    if whole:
        # Route A (#450): one combined playlist — every current recommendation
        # in album order, then every candidate. A single expansion failure
        # suppresses the whole plan; the caller fails closed on the fragment.
        if errors or not scope:
            return [], errors
        current_ids, candidate_ids, sources, wids = [], [], [], []
        for row in scope:
            wids.append(row['work_id'])
            sources.extend(src for src in row['sources'] if src not in sources)
            for tid in row['current_track_ids']:
                if tid not in current_ids:
                    current_ids.append(tid)
            for tid in row['candidate_track_ids']:
                if tid not in candidate_ids:
                    candidate_ids.append(tid)
        description = comparison_description(album['id'], sources, issue)
        plans.append({'work_id': 'whole-recording', 'work_ids': wids, 'issue': issue,
                      'name': f"Curator {today} Issue #{issue}",
                      'description': description,
                      'current_track_ids': current_ids, 'candidate_track_ids': candidate_ids,
                      'current_sources': sources})
        return plans, errors
    for row in scope:
        description = comparison_description(album['id'], row['sources'], issue)
        plans.append({'work_id': row['work_id'], 'issue': issue,
                      'name': f"Curator {today} Issue #{issue}" if issue is not None else None,
                      'description': description,
                      'current_track_ids': row['current_track_ids'],
                      'candidate_track_ids': row['candidate_track_ids'],
                      'current_sources': row['sources']})
    return plans, errors


def provision_playlist(client, plan):
    """Create one comparison playlist: current recommendation first, then the candidate.

    Duplicate track IDs are kept once, in first-seen order: when the existing
    anchor already sits on the candidate's own album (consolidation), the
    recording must not appear twice in its own comparison.
    """
    expected = []
    for tid in plan['current_track_ids'] + plan['candidate_track_ids']:
        if tid not in expected:
            expected.append(tid)
    created = client.request('/playlists', 'POST', {'data': {'type': 'playlists', 'attributes': {
        'name': plan['name'], 'description': plan['description'], 'accessType': 'UNLISTED'}}})
    pid = created['data']['id']
    require(re.fullmatch(r'[0-9a-f-]{36}', str(pid)), 'Invalid playlist ID returned by create')
    for offset in range(0, len(expected), BATCH_SIZE):
        client.request(f'/playlists/{pid}/relationships/items', 'POST', {
            'data': [{'type': 'tracks', 'id': tid} for tid in expected[offset:offset + BATCH_SIZE]],
            'meta': {'onDuplicates': 'ADD'}})
    snapshot = client.snapshot(pid)
    live = [str(item['id']) for item in snapshot['items']]
    require(live == expected, 'Comparison playlist does not match the plan; inspect it in TIDAL')
    return f'https://tidal.com/playlist/{pid}'


def provision_playlist_journaled(client, plan, operation, operation_id, operation_key,
                                 checkpoint, *, recover=False):
    """Create or resume a playlist using durable state and stable idempotency keys."""
    expected = list(dict.fromkeys(plan['current_track_ids'] + plan['candidate_track_ids']))
    key = lambda action: str(uuid5(
        NAMESPACE_URL, f'{operation_id}/{operation_key}/{action}'))
    create_body = {'data': {'type': 'playlists', 'attributes': {
        'name': plan['name'], 'description': plan['description'],
        'accessType': 'UNLISTED'}}}

    phase = operation['phase']
    if phase == 'prepared' or (phase == 'creating' and recover):
        operation.update(phase='creating')
        checkpoint()
        created = client.request('/playlists', 'POST', create_body,
                                 idempotency_key=key('create'))
        pid = created.get('data', {}).get('id')
        require(re.fullmatch(r'[0-9a-f-]{36}', str(pid)),
                'Invalid playlist ID returned by create')
        operation.update(phase='created', playlist_id=pid, offset=0)
        checkpoint()
    elif phase == 'creating':
        raise ValueError('Playlist creation outcome is uncertain; rerun with '
                         f'--recover-operation {operation_id} to replay the same '
                         'TIDAL idempotency key')

    require(operation.get('phase') in ('created', 'adding', 'verified'),
            'Invalid playlist journal state; inspect the operation journal')
    pid = operation.get('playlist_id')
    require(isinstance(pid, str) and re.fullmatch(r'[0-9a-f-]{36}', pid),
            'Playlist journal has no valid playlist ID')

    def snapshot_ids():
        snapshot = client.snapshot(pid)
        resource = snapshot['playlist']
        attributes = resource.get('attributes', {})
        require(str(resource.get('id')) == pid and attributes.get('name') == plan['name']
                and attributes.get('description') == plan['description'],
                'Playlist identity/plan marker mismatch; inspect it in TIDAL')
        return [str(item['id']) for item in snapshot['items']]

    live = snapshot_ids()
    offset = operation.get('offset', 0)
    require(isinstance(offset, int) and 0 <= offset <= len(expected),
            'Invalid playlist journal offset')
    if operation['phase'] == 'adding':
        end = min(offset + BATCH_SIZE, len(expected))
        if live == expected[:end]:
            offset = end
            operation.update(phase='created', offset=offset)
            checkpoint()
        elif live != expected[:offset]:
            raise ValueError('Playlist append outcome is uncertain or incomplete; inspect '
                             'the playlist before recovering')

    require(live == expected[:offset],
            'Playlist differs from the journaled plan; refusing to append')
    while offset < len(expected):
        end = min(offset + BATCH_SIZE, len(expected))
        operation.update(phase='adding', offset=offset)
        checkpoint()
        client.request(f'/playlists/{pid}/relationships/items', 'POST', {
            'data': [{'type': 'tracks', 'id': tid} for tid in expected[offset:end]],
            'meta': {'onDuplicates': 'ADD'}},
            idempotency_key=key(f'append-{offset}'))
        live = snapshot_ids()
        require(live == expected[:end],
                'Playlist append verification failed; inspect it before recovering')
        offset = end
        operation.update(phase='created', offset=offset)
        checkpoint()

    require(live == expected, 'Comparison playlist does not match the plan; inspect it in TIDAL')
    operation.update(phase='verified')
    checkpoint()
    return f'https://tidal.com/playlist/{pid}'


def recording_path(root, recording):
    return Path(root) / 'data/recordings' / (recording['id'] + '.yml')


def write_recording(root, recording, *, update_existing=False, existing_document=None):
    path = recording_path(root, recording)
    if path.exists() and not update_existing:
        raise ValueError(f'Recording ID already exists: {path.name}; use --update-existing to extend it, '
                         'or pass --recording-id with a new unique slug')
    document = {key: value for key, value in recording.items() if value is not None}
    if path.exists() and update_existing:
        existing = existing_document if existing_document is not None else read_yaml(path)
        if not isinstance(existing, dict):
            raise ValueError(f'Existing recording file is not a mapping: {path.name}')
        if (existing.get('links', {}).get('tidal', {}).get('url')
                != recording['links']['tidal']['url']):
            raise ValueError(f'{path.name} belongs to another album; refusing to merge')
        known = {entry.get('work_id') for entry in existing.get('works') or []}
        existing['works'] = list(existing.get('works') or [])
        for entry in document['works']:
            if entry['work_id'] not in known:
                existing['works'].append(entry)
            elif entry.get('issue'):
                # Issue-bound entries carry the reviewed binding (issue,
                # track_ids, performers): a re-run with --issue/--work replaces
                # the older entry instead of leaving it unbound (#355). An
                # older file can carry the same work more than once (pre-#351
                # matching artifacts: one candidate plus one unevaluated entry
                # from an ambiguous track); assigning the new entry to every
                # occurrence would plant the same dict at two positions, which
                # ruamel dumps as an anchor/alias pair and the curator then
                # correctly refuses as a double binding. Replace the first
                # occurrence and drop the duplicates.
                indices = [index for index, old in enumerate(existing['works'])
                           if old.get('work_id') == entry['work_id']]
                existing['works'][indices[0]] = entry
                for index in reversed(indices[1:]):
                    del existing['works'][index]
        existing['links'] = recording['links']
        document = existing
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as handle:
        yaml.dump(document, handle)
    return path


WHOLE_RECORDING = '__whole-recording__'
"""Marker a selector returns for the 'alle werken' prompt answer (#450): the
issue binds the whole recording instead of one work. Never a valid work ID."""


def resolve_issue_work(recording, recommendations, issue, selector=None, whole=False):
    """Resolve the work a comparison issue belongs to, when --issue is given
    without --work (#435).

    Eligible works: candidate entries of works that already carry a
    recommendation with a TIDAL track anchor — the comparison route. Exactly
    one eligible work resolves automatically; several ask the curator through
    ``selector`` (a callable taking the work-id options); with no selector the
    run fails closed listing the options. No eligible work returns ``None``:
    the run then reports direct adoption and/or parking instead of guessing.
    Ambiguous tracks never create candidate entries, so they never resolve.
    """
    eligible, seen = [], set()
    for entry in recording['works']:
        wid = entry.get('work_id')
        if (entry.get('status') == 'candidate' and wid not in seen
                and recommendations.get(wid, {}).get('track_ids')):
            seen.add(wid)
            eligible.append(wid)
    if whole:
        # Route A (#450): --whole-recording binds every eligible work; the
        # prompt is unnecessary and the curator decides per work afterwards.
        require(eligible,
                f'Issue #{issue} was given --whole-recording, but this album has no '
                'comparison candidates with an existing recommendation: nothing to compare')
        return {'work_id': None, 'whole': True, 'prompted': False, 'options': eligible}
    if len(eligible) == 1:
        return {'work_id': eligible[0], 'prompted': False, 'options': eligible}
    if len(eligible) > 1:
        if selector is None:
            raise ValueError(
                f'Issue #{issue} has several comparison candidates on this album: '
                + ', '.join(eligible)
                + '. Pass --work <work-id>, pass --whole-recording (route A, #450), '
                'or answer the interactive prompt.')
        chosen = selector(list(eligible))
        if chosen == WHOLE_RECORDING:
            return {'work_id': None, 'whole': True, 'prompted': True, 'options': eligible}
        require(chosen in eligible,
                f'The selected comparison work must be one of: {", ".join(eligible)}')
        return {'work_id': chosen, 'prompted': True, 'options': eligible}
    return {'work_id': None, 'prompted': False, 'options': []}


class GithubCli:
    """Local ``gh`` wrapper: the only GitHub write path from this script (#435).

    Posting a comment or creating a parking issue is bookkeeping, never a
    curator decision. Every call stays behind an explicit CLI flag, and the
    terminal report is always the fallback when ``gh`` is unavailable.
    """

    def __init__(self, root=None):
        self.root = str(root) if root is not None else str(ROOT)

    def available(self):
        import shutil
        return shutil.which('gh') is not None

    def authenticated(self):
        self._run(['auth', 'status'])
        return True

    def issue_exists(self, number):
        completed = self._run(['issue', 'view', str(number), '--json', 'number'])
        try:
            return json.loads(completed.stdout or '{}').get('number') == number
        except ValueError:
            raise ValueError('gh issue view returned invalid JSON') from None

    def _run(self, args):
        import subprocess
        completed = subprocess.run(['gh', *args], cwd=self.root,
                                   capture_output=True, text=True)
        if completed.returncode != 0:
            raise ValueError('gh ' + args[0] + ' failed: '
                             + (completed.stderr.strip() or completed.stdout.strip()
                                or 'unknown error'))
        return completed

    def find_open_issues(self, query):
        """Open issues matching `query`; a failed search raises so a possible
        duplicate is never overwritten (fail-closed)."""
        completed = self._run(['issue', 'list', '--state', 'open',
                               '--search', query, '--json', 'number,title,url'])
        try:
            return json.loads(completed.stdout or '[]')
        except ValueError:
            raise ValueError('gh issue list returned invalid JSON') from None

    def find_issues(self, query):
        completed = self._run(['issue', 'list', '--state', 'all',
                               '--search', query, '--json', 'number,title,url'])
        try:
            return json.loads(completed.stdout or '[]')
        except ValueError:
            raise ValueError('gh issue list returned invalid JSON') from None

    def issue_comments(self, number):
        completed = self._run(['issue', 'view', str(number), '--json', 'comments'])
        try:
            return json.loads(completed.stdout or '{}').get('comments', [])
        except ValueError:
            raise ValueError('gh issue view returned invalid JSON') from None

    def create_issue(self, title, body):
        return self._gh_file(['issue', 'create', '--title', title], body)

    def comment_issue(self, number, body):
        return self._gh_file(['issue', 'comment', str(number)], body)

    def _gh_file(self, args, body):
        import os
        import tempfile
        handle = tempfile.NamedTemporaryFile('w', suffix='.md', delete=False,
                                              encoding='utf-8')
        try:
            handle.write(body)
            handle.close()
            completed = self._run([*args, '--body-file', handle.name])
        finally:
            os.unlink(handle.name)
        return completed.stdout.strip()


def parking_issue_title(album):
    return f'Parkeerissue: geen canoniek werk op album "{album["title"]}"'


def _suggestion_lines(entry):
    lines = []
    suggestions = entry.get('external_suggestions')
    if suggestions:
        lines.append('  - advisering MusicBrainz (nooit canoniek):')
        for hit in suggestions:
            composers = ', '.join(c['name'] for c in hit['composers']) or 'not stated on the work'
            lines.append(f"    - {hit['title']} (musicbrainz work {hit['musicbrainz_work_id']})"
                         f' — composer: {composers}')
    elif suggestions is None:
        lines.append('  - advisering MusicBrainz: niet beschikbaar (lookup faalde of was uitgeschakeld)')
    return lines


def render_parking_issue_body(report):
    """Markdown body of a parking issue: evidence for tracks without a
    canonical work. Advisory only — canonisation is a separate curator
    decision (#327 route; mint proposal mode #331)."""
    album = report['album']
    lines = ['## Parkeerissue (#435-route)', '',
             f'Album **{album}** bevat tracks zonder canoniek werk in `data/works/`.',
             'Het kandidaat-album is nooit het bestaansrecht van een werk: canonisatie is',
             'een afzonderlijk curatorbesluit (route #327; mint-voorstelmodus #331).', '',
             '## Tracks zonder canoniek werk', '']
    for entry in report['unmatched_track_details']:
        if entry['state'] != 'unknown':
            continue
        version = f" (version: {entry['version']})" if entry['version'] else ''
        tokens = ', '.join(entry['catalogue_tokens']) or 'none'
        composers = ', '.join(entry['composers']) or 'no composer evidence found'
        lines.append(f"- {entry['position']}. {entry['title']}{version}")
        lines.append(f'  - catalogue tokens: {tokens}; composer evidence: {composers}')
        lines.extend(_suggestion_lines(entry))
    proposals = report.get('proposed_works') or []
    if proposals:
        lines += ['', '## Voorgestelde werkdefinities (advisory, nooit automatisch canoniek)', '']
        for proposal in proposals:
            lines.append(f'--- data/works/{proposal["work_id"]}.yaml (alleen voorstel) ---')
            lines.append(dump_yaml({key: value for key, value in proposal.items()
                                    if key != 'evidence' and value is not None}))
            lines.append('--- einde voorstel ---')
    lines += ['', '## Vervolg', '',
              '1. Canoniseer het werk via een gewone review-wijziging (mint-voorstelmodus',
              '   #331, of een handmatige werk-YAML).',
              '2. Her-run daarna de registratie van het album: de track matcht automatisch.']
    return chr(10).join(lines)


def render_issue_comment(result):
    """Markdown mirror of the registration report for the curator issue (#435).

    Works, playlist links, the direct-adoption and parking routes and the
    exact next curator steps. The comment contains no decision: the curator
    decides through the existing routes.
    """
    report = result['report']
    issue = report.get('issue')
    lines = [f"## Registratierapport — {report['album']}",
             f"Recording ID: `{report['recording_id']}`", '']
    if report['works']:
        lines += ['### Werken', '']
        for entry in report['works']:
            lines.append(f"- `{entry['work_id']}`: {entry['action']}")
        lines.append('')
    playlist_lines = [f"- Vergelijkingsplaylist [{entry['name']}]({entry['playlist_url']})"
                      for entry in report.get('playlist_plans') or []
                      if entry.get('playlist_url')]
    if playlist_lines:
        lines += ['### Vergelijkingsplaylist(s)', ''] + playlist_lines + ['']
    if report.get('direct_adoption_works'):
        lines += ['### Directe adoptie mogelijk (geen bestaande aanbeveling)', '']
        lines += [f"- `{wid}`" for wid in report['direct_adoption_works']]
        lines += ['', 'Het album kan direct de aanbeveling worden: geen vergelijking nodig;',
                  'besluit vastleggen via curatorrecord + PR (PR #339-patroon).', '']
    unmatched = [e for e in report['unmatched_tracks']
                 if e['state'] in ('unknown', 'ambiguous')]
    if unmatched:
        lines += ['### Niet-gematchte tracks (fail-closed, geen kandidaat)', '']
        for entry in unmatched:
            detail = f" [kandidaten: {', '.join(entry['candidates'])}]" if entry['candidates'] else ''
            lines.append(f"- {entry['title']} ({entry['state']}){detail}")
        lines.append('')
    parking = result.get('parking_issue')
    if parking:
        if parking.get('url'):
            lines += [f"Parkeerissue voor tracks zonder canoniek werk: {parking['url']}", '']
        elif parking.get('state') == 'existing':
            existing = parking['issue']
            lines += ['Parkeerissue bestaat al voor dit album: '
                      + str(existing.get('url') or existing.get('title')), '']
    lines += ['### Vervolgstappen', '']
    if issue is not None and (playlist_lines or report.get('issue_work_options')):
        if report.get('whole_recording'):
            lines.append(f'- Vergelijkingsroute (hele opname, #450 route A): per gebonden werk '
                         f'`./curator {issue} <keuze> --work <werk-id> --apply`, '
                         'daarna `./curator finish` (git blijft handmatig).')
        else:
            lines.append(f'- Vergelijkingsroute: `./curator {issue} <keuze> --apply`, '
                         'daarna `./curator finish` (git blijft handmatig).')
    if report.get('direct_adoption_works'):
        lines.append('- Directe adoptie: curatorrecord + PR (PR #339-patroon); '
                     'geen vergelijkingsplaylist nodig.')
    if parking or unmatched:
        lines.append('- Tracks zonder canoniek werk: canonisatie via de parkeerissue '
                     '(#327-route), daarna de registratie her-runnen.')
    return chr(10).join(lines)


def journal_marker(operation_id, action):
    return f'<!-- earmarked-registration:{operation_id}:{action} -->'


def marked_external_body(body, operation_id, action):
    return body.rstrip() + '\n\n' + journal_marker(operation_id, action)


def execute_registration_external_operations(journal_path, journal, operation_id, plans,
                                             user_client, gh, report, album, *,
                                             comment_requested, parking_requested,
                                             parking_duplicate=None, recover=False):
    """Run journaled external writes; stop at the first incomplete operation."""
    def checkpoint():
        journal['updated_at'] = datetime.now(timezone.utc).isoformat()
        save_registration_journal(journal_path, journal)

    created = []
    for index, plan in enumerate(plans):
        operation = journal['playlists'][index]
        operation_key = f'playlist-{index}'
        try:
            url = provision_playlist_journaled(
                user_client, plan, operation, operation_id, operation_key, checkpoint,
                recover=recover)
            created.append({'work_id': plan['work_id'], 'url': url})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            operation['error'] = str(exc)
            journal.update(status='incomplete', error=str(exc))
            checkpoint()
            return created, None, None, str(exc)

    created_by_work = {row['work_id']: row['url'] for row in created}
    for entry in report.get('playlist_plans', []):
        entry['playlist_url'] = created_by_work.get(entry['work_id'])

    parking = None
    parking_operation = journal.get('parking_issue')
    if parking_duplicate and not (
            recover and parking_operation
            and parking_operation.get('phase') in ('creating', 'uncertain')):
        parking = {'url': parking_duplicate.get('url'), 'state': 'existing',
                   'issue': parking_duplicate}
        if parking_operation:
            parking_operation.update(phase='existing', url=parking['url'])
            checkpoint()
    elif parking_requested and parking_operation:
        marker = journal_marker(operation_id, 'parking-issue')
        try:
            if parking_operation['phase'] in ('creating', 'uncertain'):
                require(recover,
                        'Parking issue creation outcome is uncertain; recover explicitly '
                        'with --recover-operation ' + operation_id)
                found = [issue for issue in gh.find_issues(operation_id)
                         if marker in issue.get('body', '')]
                require(len(found) <= 1,
                        'Multiple parking issues contain this operation marker; reconcile manually')
                require(found,
                        'Parking issue creation outcome is uncertain and no matching marker '
                        'was found. Inspect GitHub; do not retry create blindly.')
                parking = {'url': found[0].get('url'), 'state': 'recovered',
                           'issue': found[0]}
                parking_operation.update(phase='created', recovered=True,
                                         url=parking['url'])
                checkpoint()
            else:
                body = parking_operation.get('body')
                if body is None:
                    body = marked_external_body(
                        render_parking_issue_body(report), operation_id, 'parking-issue')
                    parking_operation['body'] = body
                parking_operation.update(phase='creating')
                checkpoint()
                url = gh.create_issue(parking_issue_title(album), body)
                parking = {'url': url, 'state': 'created'}
                parking_operation.update(phase='created', url=url)
                checkpoint()
        except (ValueError, OSError, KeyError, TypeError) as exc:
            parking_operation['error'] = str(exc)
            journal.update(status='incomplete', error=str(exc))
            checkpoint()
            return created, parking, None, str(exc)

    comment_url = None
    comment_operation = journal.get('issue_comment')
    if comment_requested and comment_operation:
        marker = journal_marker(operation_id, 'issue-comment')
        try:
            if comment_operation['phase'] in ('posting', 'uncertain'):
                require(recover,
                        'Issue comment outcome is uncertain; recover explicitly with '
                        '--recover-operation ' + operation_id)
                found = [comment for comment in gh.issue_comments(report['issue'])
                         if marker in comment.get('body', '')]
                require(len(found) <= 1,
                        'Multiple issue comments contain this operation marker; reconcile manually')
                require(found,
                        'Issue comment outcome is uncertain and no matching marker was found. '
                        'Inspect GitHub; do not post another comment blindly.')
                comment_url = found[0].get('url')
                comment_operation.update(phase='posted', url=comment_url)
                checkpoint()
            else:
                body = comment_operation.get('body')
                if body is None:
                    body = marked_external_body(
                        render_issue_comment({'report': report, 'parking_issue': parking}),
                        operation_id, 'issue-comment')
                    comment_operation['body'] = body
                comment_operation.update(phase='posting')
                checkpoint()
                comment_url = gh.comment_issue(report['issue'], body)
                comment_operation.update(phase='posted', url=comment_url)
                checkpoint()
        except (ValueError, OSError, KeyError, TypeError) as exc:
            comment_operation['error'] = str(exc)
            journal.update(status='incomplete', error=str(exc))
            checkpoint()
            return created, parking, comment_url, str(exc)

    journal.update(status='complete', error=None,
                   completed_at=datetime.now(timezone.utc).isoformat())
    checkpoint()
    return created, parking, comment_url, None


def run(root, url, *, dry_run=False, recording_id=None, update_existing=False,
        read_client=None, user_client_factory=None, today=None, suggest_client=None,
        canonize=False, issue=None, work=None, whole_recording=False, catalog_factory=None,
        comment=False, create_parking_issue=False, gh_client=None, selector=None,
        recover_operation=None):
    from datetime import date
    validate_run_options(
        url, recording_id=recording_id, issue=issue, work=work,
        whole_recording=whole_recording, comment=comment,
        recover_operation=recover_operation)
    today = today or date.today().isoformat()
    identifier = album_id(url)
    root = Path(root)
    if dry_run:
        baseline = None
    else:
        from classical_music.curator import input_snapshot
        baseline = input_snapshot(root)
    works, persons, performers = load_works(root), load_persons(root), load_performers(root)
    require(works and persons, 'Canonical data is missing or empty; refusing to guess')
    client = read_client or CatalogClient(access_token(), identifier)
    album = album_document(client, identifier)
    tracks = album_tracks(client, identifier)
    matches = match_works(tracks, works, persons, album['artists'], album.get('title', ''))
    roles, unmatched_artists = assign_artists(tracks, album['artists'], performers)
    recording, unmatched_tracks = build_recording(root, album, matches, roles, unmatched_artists, today, recording_id)
    # Canonization proposals (#327): new works are canonized as part of
    # registering the album, not as a separate manual step. Proposals are
    # fail-closed (unique ISRC-chain work + canonical composer evidence) and
    # are only written with --canonize.
    proposals, canonized, canonized_groups = [], [], []
    if (canonize or dry_run or create_parking_issue) and any(m['state'] != 'matched'
                                                            for m in matches):
        suggest = suggest_client if suggest_client is not None else SuggestionClient()
        proposals = build_work_proposals(matches, persons, album, suggest)
        if canonize and not dry_run and proposals:
            works = works + proposed_work_rows(proposals)
            matches = match_works(tracks, works, persons, album['artists'], album.get('title', ''))
            recording, unmatched_tracks = build_recording(
                root, album, matches, roles, unmatched_artists, today, recording_id)
    parking_details = [d for d in unmatched_track_details(matches, persons)
                       if d['state'] == 'unknown']
    if not recording['works'] and not dry_run and not (create_parking_issue and parking_details):
        raise ValueError('No track could be related to canonical works; refusing to write anything. '
                         'Re-run with --dry-run for the per-track report of missing work definitions.'
                         + (' Canonization (--canonize) found no safe work proposal for the '
                            'remaining tracks.' if canonize else '')
                         + (' Use --create-parking-issue to open a separate issue for the '
                            'non-canonical tracks instead.' if parking_details else ''))
    recommendations, unattributed, breakdown = existing_recommendations(root, works)
    resolution = None
    whole = False
    if issue is not None and work is None:
        # #435: the issue author supplies only the album URL; the comparison
        # work is resolved from the album itself, never guessed. Route A
        # (#450) binds the whole recording: every eligible work.
        resolution = resolve_issue_work(recording, recommendations, issue, selector,
                                        whole=whole_recording)
        whole = resolution.get('whole', False)
        work = resolution['work_id']
    if issue is not None and whole:
        for wid in resolution['options']:
            bind_issue(recording, matches, roles, performers, issue, wid)
    elif issue is not None and work is not None:
        bind_issue(recording, matches, roles, performers, issue, work)
    plans, playlist_errors = playlist_plan(
        root, album, recording, matches, recommendations, today,
        issue=issue, work=work, whole=whole, read_client=client,
        catalog_factory=catalog_factory
        or (lambda album_id: CatalogClient(access_token(), album_id)),
        works=works, persons=persons)
    plans = [p for p in plans if p['current_track_ids']]
    if whole and playlist_errors:
        # Route A (#450): a cycle comparison that is missing one work is a
        # fragment; fail closed before writing anything, exactly like the
        # one-work route refuses its own missing playlist.
        raise ValueError('Whole-recording comparison is incomplete; nothing was written. '
                         + ' | '.join(f"{e['work_id']}: {e['error']}" for e in playlist_errors))
    if work is not None and issue is not None and not plans \
            and not any(e['work_id'] == work for e in playlist_errors):
        raise ValueError(f'Issue #{issue} work {work} has no comparison playlist on this album: '
                         'the work must be a matched candidate with an existing recommendation '
                         'carrying a TIDAL track anchor')
    direct_adoption = sorted({entry['work_id'] for entry in recording['works']
                              if entry.get('status') == 'candidate'
                              and entry['work_id'] not in recommendations})
    work_lines = []
    for entry in recording['works']:
        if entry.get('status') == 'candidate':
            plan_row = next((p for p in plans if entry['work_id'] == p['work_id']
                             or entry['work_id'] in (p.get('work_ids') or [])), None)
            if plan_row is not None:
                if plan_row.get('work_ids'):
                    action = ('candidate; whole-recording comparison playlist planned '
                              '(#450 route A; current recommendations: '
                              + ', '.join(plan_row['current_sources']) + ')')
                else:
                    action = ('candidate; comparison playlist planned (existing recommendation: '
                              + ', '.join(plan_row['current_sources']) + ')')
            elif recommendations.get(entry['work_id'], {}).get('ambiguous'):
                action = ('candidate; multiple current performances ('
                          + ', '.join(recommendations[entry['work_id']]['sources'])
                          + '); mark the chosen performance recommended: true '
                          '(curator decision, #444); no comparison playlist')
            elif entry['work_id'] in recommendations:
                if issue is not None and work is not None and entry['work_id'] != work:
                    action = ('candidate; existing recommendation present; this issue '
                              f'is bound to {work} (register this work via its own issue)')
                else:
                    action = ('candidate; existing recommendation has no TIDAL track anchor, '
                              'no comparison playlist')
            else:
                action = ('candidate; no existing recommendation, no playlist; '
                          'direct adoption possible (no comparison needed)')
        else:
            action = 'unevaluated work entry (no status); see notes'
        work_lines.append({'work_id': entry['work_id'], 'action': action})
    report = {'album': f"{album['title']} ({album_url(identifier)})",
              'recording_id': recording['id'],
              'works': work_lines,
              'playlist_plans': [{'work_id': p['work_id'], 'issue': p['issue'], 'name': p['name'],
                                  'work_ids': p.get('work_ids'),
                                  'description': p['description'],
                                  'current_tracks': p['current_track_ids'],
                                  'candidate_tracks': p['candidate_track_ids']} for p in plans],
              'playlist_errors': playlist_errors,
              'unmatched_tracks': [{'title': u['track']['title'], 'state': u['state'],
                                    'candidates': u.get('candidates', []),
                                    'variant': u.get('variant')} for u in unmatched_tracks],
              'unmatched_track_details': unmatched_track_details(matches, persons),
              'unmatched_artists': unmatched_artists,
              'direct_adoption_works': direct_adoption,
              'issue': issue,
              'whole_recording': whole,
              'issue_work_options': resolution['options'] if resolution else None,
              'unattributed_recommendation_lines': unattributed,
              'unattributed_breakdown': breakdown,
              'proposed_works': proposals,
              'canonized_work_groups': canonized_groups,
              'canonized_works': canonized}
    output = {'recording': recording, 'report': report, 'dry_run': dry_run}
    if dry_run and not recording['works'] and report['unmatched_track_details']:
        attach_external_suggestions(report, suggest_client=suggest_client)
    elif create_parking_issue and parking_details:
        # Advisory MusicBrainz evidence for the parking issue body (#435);
        # fail-open like the dry-run path, never canonical.
        attach_external_suggestions(report, suggest_client=suggest_client)
    if dry_run:
        output['note'] = ('Dry run: nothing written, no playlist created; no issue '
                          'comment or parking issue is posted either. '
                          'Re-run without --dry-run to apply.')
        if not recording['works']:
            output['note'] = ('Dry run: no track could be related to canonical works; nothing to '
                              'register yet. See the per-track report above for the missing work '
                              'definitions; add the works under data/works/, then re-run.')
            if proposals:
                output['note'] = ('Dry run: no track could be related to canonical works yet; '
                                  'see the proposed work definitions above (advisory). Apply with '
                                  '--canonize to canonize them as part of the registration and '
                                  're-run.')
        output['local_status'] = 'preview'
        output['remote_status'] = 'not_started'
        return output

    user_client = None
    if plans and issue is not None:
        factory = user_client_factory or (lambda: UserClient(user_access_token()))
        user_client = factory()

    parking_requested = bool(create_parking_issue and parking_details)
    comment_requested = bool(comment and issue is not None)
    gh = None
    gh_available = False
    parking_duplicate = None
    parking_preflight_error = None
    if parking_requested or comment_requested:
        gh = gh_client or GithubCli(root)
        gh_available = gh.available()
        if gh_available:
            authenticated = getattr(gh, 'authenticated', None)
            if authenticated is not None:
                authenticated()
            if comment_requested:
                issue_exists = getattr(gh, 'issue_exists', None)
                require(issue_exists is None or issue_exists(issue),
                        f'GitHub issue #{issue} could not be verified before local writes')
            if parking_requested:
                try:
                    duplicates = gh.find_open_issues(f'"{album_url(identifier)}"')
                    parking_duplicate = duplicates[0] if duplicates else None
                except ValueError as exc:
                    parking_preflight_error = str(exc)

    journaled_parking = (parking_requested and gh_available
                         and parking_preflight_error is None)
    journaled_comment = comment_requested and gh_available
    external_requested = bool((plans and issue is not None)
                              or journaled_parking or journaled_comment)
    operation_id = None
    journal_path = None
    journal = None
    plan_hash = None
    if external_requested:
        operation_id = registration_operation_id(
            identifier, recording, plans, issue=issue, whole=whole,
            comment_requested=journaled_comment,
            parking_requested=journaled_parking)
        plan_hash = registration_plan_hash(
            recording, proposals, plans, issue=issue, whole=whole,
            canonize=canonize, update_existing=update_existing,
            comment_requested=journaled_comment,
            parking_requested=journaled_parking)
        journal_path = root / 'reports/earmarked-registration' / (operation_id + '.json')
        journal_relative = journal_path.relative_to(root).as_posix()
        if recover_operation is not None:
            require(recover_operation == operation_id,
                    f'--recover-operation does not match this registration; expected {operation_id}')
        if journal_path.exists():
            journal = json.loads(journal_path.read_text(encoding='utf-8'))
            require(isinstance(journal, dict),
                    'Registration journal is not a JSON object; inspect it manually')
            require(journal.get('operation_id') == operation_id,
                    'Registration journal ID does not match its file; inspect it manually')
            saved_plans = journal.get('plans')
            saved_proposals = journal.get('proposals', proposals)
            require(isinstance(saved_plans, list) and isinstance(saved_proposals, list),
                    'Registration journal has invalid plan metadata; inspect it manually')
            current_plan_rows = [{key: value for key, value in plan.items() if key != 'name'}
                                 for plan in plans]
            saved_plan_rows = [{key: value for key, value in plan.items() if key != 'name'}
                               for plan in saved_plans]
            require(current_plan_rows == saved_plan_rows,
                    'Registration playlist plan changed since its journal was created; inspect '
                    'the journal before continuing')
            plan_hash = registration_plan_hash(
                recording, saved_proposals, saved_plans, issue=issue, whole=whole,
                canonize=canonize, update_existing=update_existing,
                comment_requested=journaled_comment,
                parking_requested=journaled_parking)
            require(journal.get('plan_sha256') == plan_hash,
                    'Registration plan changed since its journal was created; inspect the journal '
                    'before starting another operation')
            require(journal.get('status') in ('local_committed', 'incomplete', 'complete'),
                    'Registration journal has an unsupported status; inspect it manually')
            local_files = journal.get('local_files')
            require(isinstance(local_files, dict),
                    'Registration journal has invalid local-file metadata; inspect it manually')
            for relative, expected_hash in local_files.items():
                relative_path = Path(relative)
                require(not relative_path.is_absolute()
                        and relative_path.parts[:1] == ('data',)
                        and '..' not in relative_path.parts
                        and isinstance(expected_hash, str)
                        and re.fullmatch(r'[0-9a-f]{64}', expected_hash),
                        'Registration journal contains invalid local-file metadata; inspect it manually')
                local_path = root / relative_path
                require(local_path.is_file()
                        and hashlib.sha256(local_path.read_bytes()).hexdigest() == expected_hash,
                        f'Local output {relative} differs from its journal; reconcile it manually')
            plans = saved_plans
            proposals = saved_proposals
            report['proposed_works'] = proposals
            for entry, saved_plan in zip(report['playlist_plans'], plans):
                entry['name'] = saved_plan.get('name')
                entry['description'] = saved_plan.get('description')
            if journal.get('status') == 'complete':
                if canonize:
                    report['canonized_works'] = [
                        f'data/works/{proposal["work_id"]}.yaml'
                        for proposal in proposals]
                    report['canonized_work_groups'] = [
                        f'data/work-groups/{proposal["work_group_id"]}.yaml'
                        for proposal in proposals]
                output['written'] = ('data/recordings/' + recording['id'] + '.yml'
                                     if recording['works'] else None)
                output['playlists'] = [
                    {'work_id': plan['work_id'],
                     'url': 'https://tidal.com/playlist/' + operation['playlist_id']}
                    for plan, operation in zip(plans, journal.get('playlists', []))
                    if operation.get('phase') == 'verified' and operation.get('playlist_id')]
                for entry in report['playlist_plans']:
                    entry['playlist_url'] = next(
                        (row['url'] for row in output['playlists']
                         if row['work_id'] == entry['work_id']), None)
                parking_state = journal.get('parking_issue') or {}
                output['parking_issue'] = (
                    {'url': parking_state.get('url'), 'state': parking_state.get('phase')}
                    if parking_state else
                    ({'url': parking_duplicate.get('url'), 'state': 'existing',
                      'issue': parking_duplicate} if parking_duplicate else None))
                comment_state = journal.get('issue_comment') or {}
                output['comment_url'] = comment_state.get('url')
                output['comment_notice'] = None
                output['operation'] = {
                    'id': operation_id, 'journal': journal_relative, 'status': 'complete'}
                output['local_status'] = 'already_committed'
                output['remote_status'] = 'complete'
                return output
            require(recover_operation == operation_id,
                    'An incomplete registration journal already exists. Inspect it and resume '
                    f'with --recover-operation {operation_id}; do not rerun its external writes.')
        else:
            require(recover_operation is None,
                    f'No registration journal exists for operation {recover_operation}')

    if not external_requested:
        require(recover_operation is None,
                '--recover-operation does not match a pending external registration')

    if journal is None and external_requested:
        journal = {
            'schema_version': 1,
            'operation_id': operation_id,
            'plan_sha256': plan_hash,
            'status': 'prepared',
            'album_id': identifier,
            'recording_id': recording['id'],
            'created_at': datetime.now(timezone.utc).isoformat(),
            'plans': plans,
            'proposals': proposals,
            'local_files': {},
            'playlists': [{'phase': 'prepared', 'offset': 0}
                          for _ in plans] if issue is not None else [],
            'parking_issue': {'phase': 'prepared'} if journaled_parking else None,
            'issue_comment': {'phase': 'prepared'} if journaled_comment else None,
        }

    already_journaled = bool(journal_path and journal_path.exists())
    if already_journaled:
        local_status = 'already_committed'
    else:
        from classical_music.curator import input_snapshot, install_changes
        from classical_music.curator_batch import writer_lock

        with writer_lock(root):
            require(input_snapshot(root) == baseline,
                    'Repository inputs changed while registration was being planned; rerun.')
            changes, expected = stage_registration_changes(
                root, proposals if canonize and not dry_run else [],
                recording, update_existing, persons,
                {work['id'] for work in works})
            if journal is not None:
                journal['status'] = 'local_committed'
                journal['local_files'] = {
                    relative: hashlib.sha256(content).hexdigest()
                    for relative, content in changes.items() if content is not None}
                changes[journal_relative] = registration_journal_bytes(journal)
                expected[journal_relative] = None
            require(input_snapshot(root) == baseline,
                    'Repository inputs changed while local output was being staged; rerun.')
            install_changes(root, changes, expected)
        local_status = 'committed' if changes else 'unchanged'
        canonized = [
            f'data/works/{proposal["work_id"]}.yaml'
            for proposal in (proposals if canonize else [])
        ]
        canonized_groups = [
            f'data/work-groups/{proposal["work_group_id"]}.yaml'
            for proposal in (proposals if canonize else [])
        ]
        report['canonized_works'] = canonized
        report['canonized_work_groups'] = canonized_groups

    output['written'] = ('data/recordings/' + recording['id'] + '.yml'
                         if recording['works'] else None)
    output['local_status'] = local_status
    output['playlists'] = []
    if plans and issue is None:
        report['playlist_notice'] = ('Comparison playlist(s) planned but not created: re-run with '
                                     '--issue <nr> --work <work-id> to create the playlist for one issue')
    for entry in report['playlist_plans']:
        entry['playlist_url'] = None
    parking = ({'url': None, 'state': 'unavailable'}
               if parking_requested and not gh_available else None)
    if parking_preflight_error:
        parking = {'url': None, 'state': 'failed',
                   'error': parking_preflight_error}
    if parking_duplicate:
        parking = {'url': parking_duplicate.get('url'), 'state': 'existing',
                   'issue': parking_duplicate}
    comment_notice = ('gh unavailable: issue comment not posted; the terminal '
                      'report above is the fallback.'
                      if comment_requested and not gh_available else None)
    comment_url = None
    operation_error = None
    if journal is not None:
        if already_journaled and canonize:
            report['canonized_works'] = [
                f'data/works/{proposal["work_id"]}.yaml' for proposal in proposals]
            report['canonized_work_groups'] = [
                f'data/work-groups/{proposal["work_group_id"]}.yaml'
                for proposal in proposals]
        from classical_music.curator_batch import writer_lock

        with writer_lock(root):
            journal = json.loads(journal_path.read_text(encoding='utf-8'))
            require(isinstance(journal, dict)
                    and journal.get('operation_id') == operation_id
                    and journal.get('plan_sha256') == plan_hash,
                    'Registration journal changed while waiting for the writer lock; '
                    'inspect it manually')
            if journal.get('status') != 'complete':
                (output['playlists'], completed_parking,
                 comment_url, operation_error) = \
                    execute_registration_external_operations(
                        journal_path, journal, operation_id, plans, user_client, gh,
                        report, album, comment_requested=journaled_comment,
                        parking_requested=journaled_parking,
                        parking_duplicate=parking_duplicate,
                        recover=recover_operation == operation_id)
                if completed_parking is not None:
                    parking = completed_parking
        if journal.get('status') == 'complete' and operation_error is None:
            output['playlists'] = [
                {'work_id': plan['work_id'],
                 'url': 'https://tidal.com/playlist/' + operation['playlist_id']}
                for plan, operation in zip(plans, journal.get('playlists', []))
                if operation.get('phase') == 'verified' and operation.get('playlist_id')]
            for entry in report['playlist_plans']:
                entry['playlist_url'] = next(
                    (row['url'] for row in output['playlists']
                     if row['work_id'] == entry['work_id']), None)
            parking_state = journal.get('parking_issue') or {}
            if parking_state.get('phase') in ('created', 'recovered', 'existing'):
                parking = {
                    'url': parking_state.get('url'),
                    'state': ('recovered' if parking_state.get('recovered')
                              else parking_state.get('phase')),
                }
                if parking_state.get('phase') == 'existing' and parking_duplicate:
                    parking['issue'] = parking_duplicate
            comment_url = (journal.get('issue_comment') or {}).get('url')
        output['operation'] = {
            'id': operation_id,
            'journal': str(journal_path.relative_to(root)),
            'status': journal.get('status'),
        }
        output['operation_error'] = operation_error
        output['remote_status'] = (
            'incomplete' if operation_error else
            'complete' if journal.get('status') == 'complete' else 'pending')
    else:
        output['remote_status'] = (
            'unavailable' if ((parking_requested and not gh_available)
                              or (comment_requested and not gh_available))
            else 'not_requested')

    output['parking_issue'] = parking
    if operation_error:
        if comment_requested:
            comment_notice = ('External operation incomplete: ' + operation_error
                              + (f' See {output["operation"]["journal"]}; recover explicitly with '
                                 f'--recover-operation {operation_id}.'))
    output['comment_url'] = comment_url
    output['comment_notice'] = comment_notice
    return output


def dump_yaml(recording):
    """Render the proposed recording document exactly as it would be written."""
    import io
    document = {key: value for key, value in recording.items() if value is not None}
    handle = io.StringIO()
    yaml.dump(document, handle)
    return handle.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('album_url', help='TIDAL album URL, e.g. https://tidal.com/browse/album/<id> '
                                          '(or tidal.com/album/<id>, optionally with /u)')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show the proposed recording YAML and playlist plan without writing anything')
    parser.add_argument('--recording-id', help='Override the derived recording ID slug')
    parser.add_argument('--update-existing', action='store_true',
                        help='Allow extending an existing recording file for the same album URL')
    parser.add_argument('--no-external-lookups', action='store_true',
                        help='Skip the advisory MusicBrainz suggestions in the zero-match dry-run report')
    parser.add_argument('--verbose-unattributed', action='store_true',
                        help='Print every unattributed docs recommendation line instead of a summary')
    parser.add_argument('--canonize', action='store_true',
                        help='Canonize proposed new works (unique ISRC-chain MusicBrainz work with '
                             'canonical composer evidence) as part of this registration; without '
                             'this flag proposals are advisory only')
    parser.add_argument('--issue', type=int,
                        help='Curator issue number; names the playlist "Curator <date> Issue '
                             '#<nr>". Without --work the comparison work is resolved from the '
                             'album: unique candidate automatically, several interactively')
    parser.add_argument('--work',
                        help='Canonical work ID bound to the issue; optional with --issue — '
                             'omit it to let the script resolve the comparison work')
    parser.add_argument('--whole-recording', action='store_true',
                        help='With --issue (route A, #450): bind every comparison-eligible '
                             'work on this recording to the issue and plan ONE combined '
                             'comparison playlist; the curator decides per work afterwards')
    parser.add_argument('--comment', action='store_true',
                        help='Post the report as a comment on the --issue via the local gh CLI '
                             '(bookkeeping only, never a decision); falls back to the terminal '
                             'report when gh is unavailable')
    parser.add_argument('--create-parking-issue', action='store_true',
                        help='Open a separate issue for tracks without a canonical work (via gh, '
                             'after a duplicate check on the album URL), with advisory '
                             'MusicBrainz evidence; canonisation stays a curator decision')
    parser.add_argument('--recover-operation',
                        help='Explicitly resume the journaled external operations for an '
                             'incomplete registration; inspect its journal first')
    args = parser.parse_args(argv)
    if args.comment and args.issue is None:
        parser.error('--comment requires --issue')
    if args.whole_recording and args.issue is None:
        parser.error('--whole-recording is only meaningful together with --issue')
    if args.whole_recording and args.work:
        parser.error('--whole-recording and --work cannot be combined: route A (#450) '
                     'binds the whole recording')
    if args.create_parking_issue and args.dry_run:
        parser.error('--create-parking-issue writes to GitHub; run it without --dry-run')
    selector = None
    if args.issue is not None and args.work is None:
        def selector(options):
            print('Meerdere kandidaat-werken met een bestaande aanbeveling op dit album:')
            for index, wid in enumerate(options, 1):
                print(f'  {index}. {wid}')
            print(f'  a. alle {len(options)} werken (hele opname, route A #450)')
            while True:
                raw = input(f'Voor welk werk is issue #{args.issue}? '
                            f'[1-{len(options)}], a = alles, lege regel = afbreken: ')
                if not raw.strip():
                    raise ValueError('No comparison work chosen; run aborted before '
                                     'writing anything')
                if raw.strip().lower() == 'a':
                    return WHOLE_RECORDING
                if raw.strip().isdigit() and 1 <= int(raw.strip()) <= len(options):
                    return options[int(raw.strip()) - 1]
                print(f'  Kies 1 t/m {len(options)} of a.')
    try:
        result = run(ROOT, args.album_url, dry_run=args.dry_run,
                     recording_id=args.recording_id, update_existing=args.update_existing,
                     suggest_client=NullSuggestionClient() if args.no_external_lookups else None,
                     canonize=args.canonize, issue=args.issue, work=args.work,
                     whole_recording=args.whole_recording,
                     comment=args.comment, create_parking_issue=args.create_parking_issue,
                     selector=selector, recover_operation=args.recover_operation)
    except (ValueError, OSError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    print_report(result, verbose_unattributed=args.verbose_unattributed)
    return 0


def print_report(result, *, verbose_unattributed=False):
    """Print the human-readable report of a run() result (CLI stdout).

    Standalone function (#352): the print path is exercised by the tests with
    fake results, so a report key mismatch crashes in CI instead of in the
    curator's terminal.
    """
    report = result['report']
    print(f"Album: {report['album']}")
    print(f"Recording ID: {report['recording_id']}")
    for entry in report['works']:
        print(f"  {entry['work_id']}: {entry['action']}")
    for entry in report.get('playlist_plans', []):
        prefix = (f"  whole-recording ({len(entry['work_ids'])} works)"
                  if entry.get('work_ids') else f"  {entry['work_id']}")
        line = prefix + ": comparison playlist"
        if entry.get('playlist_url'):
            line += f" {entry['playlist_url']}"
        else:
            line += (f" planned (current {len(entry['current_tracks'])} track(s), "
                     f"candidate {len(entry['candidate_tracks'])} track(s))")
        if entry.get('name'):
            line += f" — {entry['name']}"
        print(line)
    for entry in report.get('playlist_errors') or []:
        print(f"  PLAYLIST SKIPPED ({entry['work_id']}): {entry['error']}")
    notice = report.get('playlist_notice')
    if notice:
        print(f"  {notice}")
    for entry in report['unmatched_tracks']:
        if entry['state'] == 'variant':
            print(f"  SKIPPED VARIANT: {entry['title']} ({entry['variant']})")
            continue
        detail = f" [{', '.join(entry['candidates'])}]" if entry['candidates'] else ''
        print(f"  UNMATCHED ({entry['state']}): {entry['title']}{detail}")
    if report['unmatched_artists']:
        print('  Unmatched artists (raw text in notes): ' + ', '.join(report['unmatched_artists']))
    if not report['works'] and report.get('unmatched_track_details'):
        print('  No track could be related to canonical works; per-track report:')
        for entry in report['unmatched_track_details']:
            version = f" (version: {entry['version']})" if entry['version'] else ''
            tokens = ', '.join(entry['catalogue_tokens']) or 'none'
            composers = ', '.join(entry['composers']) or 'no composer evidence found'
            print(f"    {entry['position']}. {entry['title']}{version}")
            print(f"       catalogue tokens: {tokens}; composer evidence: {composers}")
            suggestions = entry.get('external_suggestions')
            if suggestions:
                print('       external suggestions (advisory, MusicBrainz — never canonical):')
                for hit in suggestions:
                    composers = ', '.join(c['name'] for c in hit['composers'])
                    print(f"         - {hit['title']} (musicbrainz work {hit['musicbrainz_work_id']})"
                          f" — composer: {composers or 'not stated on the work'}")
            elif suggestions is None:
                print('       external suggestions: unavailable (lookup failed or disabled)')
    if report['unattributed_recommendation_lines']:
        if verbose_unattributed:
            print('  Recommendation lines without a canonical work attribution: '
                  + ', '.join(report['unattributed_recommendation_lines']))
        else:
            print(f"  Unattributed docs recommendation lines: {len(report['unattributed_recommendation_lines'])}"
                  ' (re-run with --verbose-unattributed for the full list)')
            for entry in report['unattributed_breakdown']:
                examples = '; '.join(entry['examples'])
                print(f"    {entry['category']}: {entry['count']}"
                      + (f' — e.g. {examples}' if examples else ''))
    for proposal in report.get('proposed_works') or []:
        print(f"  Proposed new work (advisory): {proposal['work_id']}")
        print(f"    evidence: ISRC {proposal['evidence']['isrc']}"
              f" (musicbrainz work {proposal['evidence']['musicbrainz_work_id']}"
              + (f", recording {proposal['evidence']['musicbrainz_recording_id']}"
                 if proposal['evidence'].get('musicbrainz_recording_id') else '')
              + (f", wikidata {proposal['evidence']['wikidata_url']}"
                 if proposal['evidence'].get('wikidata_url') else '')
              + f", label: {proposal['evidence'].get('label') or 'unknown'})")
    if result['dry_run'] and report.get('proposed_works'):
        for proposal in report['proposed_works']:
            group_path = f"data/work-groups/{proposal['work_group_id']}.yaml"
            print(f"--- Proposed {group_path} (apply with --canonize) ---")
            print(dump_yaml(work_group_document(proposal)), end='')
            print('--- End of proposed Work Group ---')
            work_path = f"data/works/{proposal['work_id']}.yaml"
            print(f"--- Proposed {work_path} (apply with --canonize) ---")
            print(dump_yaml(work_document(proposal)), end='')
            print('--- End of proposed Work ---')
    if report.get('canonized_works'):
        print('  Canonized Work Groups: '
              + ', '.join(report['canonized_work_groups']))
        print('  Canonized new works: ' + ', '.join(report['canonized_works']))
    if result['dry_run']:
        print('--- Proposed data/recordings YAML ---')
        print(dump_yaml(result['recording']), end='')
        print('--- End of proposed YAML ---')
        print(result['note'])
    if result.get('written'):
        print(f"Written: {result['written']}")
    parking = result.get('parking_issue')
    if parking:
        if parking.get('url'):
            print(f"Parking issue created: {parking['url']}")
        elif parking.get('state') == 'existing':
            existing = parking['issue']
            print('Parking issue skipped, an open issue for this album already exists: '
                  + str(existing.get('url') or existing.get('title')))
        elif parking.get('state') == 'failed':
            print(f"Parking issue not created: {parking.get('error')}")
        else:
            print('Parking issue not created: gh unavailable; the terminal report '
                  'above is the fallback.')
    if result.get('comment_url'):
        print(f"Issue comment posted: {result['comment_url']}")
    if result.get('comment_notice'):
        print(f"  {result['comment_notice']}")
    if result.get('local_status'):
        print(f"  Local files: {result['local_status']}")
    if result.get('remote_status'):
        print(f"  External operations: {result['remote_status']}")
    if result.get('operation'):
        operation = result['operation']
        print(f"  Operation journal: {operation['journal']} "
              f"(ID {operation['id']}, {operation['status']})")
    if result.get('operation_error'):
        print('  Recovery required: ' + result['operation_error'])


if __name__ == '__main__':
    sys.exit(main())
