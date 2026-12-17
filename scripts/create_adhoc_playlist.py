#!/usr/bin/env python3
"""Create an ad-hoc UNLISTED TIDAL playlist from a free list of track URLs (#476).

Consumption object, deliberately outside the curator framework: no manifest,
no journal, no decision record. Preview by default; pass --apply to write.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid5, NAMESPACE_URL

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from classical_music.tidal_user import Client  # noqa: E402

COUNTRY = 'NL'
BATCH_SIZE = 20
MAX_ALBUM_PAGES = 200
TRACK_PATH = re.compile(r'^/(?:browse/)?track/([0-9]+)$')
ALBUM_PATH = re.compile(r'^/(?:browse/)?album/([0-9]+)$')
ALLOWED_HOSTS = {'tidal.com', 'listen.tidal.com', 'desktop.tidal.com'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_input_line(line):
    """Map one input line to ('track', id) or ('album', id); fail closed otherwise."""
    stripped = line.strip()
    require(bool(stripped), 'Empty input line')
    parts = urlsplit(stripped)
    require(parts.scheme == 'https' and parts.netloc in ALLOWED_HOSTS,
            'Only https tidal.com URLs are accepted, got: ' + stripped)
    for pattern, kind in ((TRACK_PATH, 'track'), (ALBUM_PATH, 'album')):
        match = pattern.match(parts.path)
        if match:
            return kind, match.group(1)
    raise ValueError('Unsupported TIDAL URL (expected track or album): ' + stripped)


def read_input_lines(urls, from_file):
    lines = list(urls)
    if from_file:
        text = Path(from_file).read_text(encoding='utf-8')
        lines.extend(row for row in text.splitlines() if row.strip() and not row.strip().startswith('#'))
    require(bool(lines), 'No track URLs supplied')
    return [parse_input_line(row) for row in lines]


def _album_page_url(following):
    """Normalize a links.next value (absolute or relative per #340) to a request path."""
    if isinstance(following, dict):
        following = following.get('href')
    require(isinstance(following, str) and bool(following), 'Invalid album pagination link')
    if following.startswith('https://'):
        p = urlsplit(following)
        require(p.netloc == 'openapi.tidal.com', 'Unexpected album pagination host')
        following = p.path + ('?' + p.query if p.query else '')
    require(following.startswith('/'), 'Unexpected album pagination target')
    path = following[1:]
    path = path.removeprefix('v2/')
    require(path.startswith('albums/') and '/relationships/items' in path,
            'Unexpected album pagination target')
    query = dict(parse_qsl(urlsplit(following).query))
    require(query.get('countryCode', COUNTRY) == COUNTRY, 'Pagination changed country')
    query.update(countryCode=COUNTRY)
    return '/' + path.split('?')[0] + '?' + urlencode(query)


def album_track_ids(client, album_id):
    """Follow bounded album item pages in itemIndex order; report skipped non-tracks."""
    next_path = f'/albums/{album_id}/relationships/items?countryCode={COUNTRY}&sort=itemIndex'
    ids, seen, skipped = [], set(), []
    for page_number in range(MAX_ALBUM_PAGES):
        require(next_path not in seen, 'Repeated album pagination link')
        seen.add(next_path)
        page = client.request(next_path)
        rows = page.get('data')
        require(isinstance(rows, list), 'Invalid album items page')
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get('id'), str) and row.get('type'),
                    'Invalid album item entry')
            if row['type'] == 'tracks':
                ids.append(row['id'])
            else:
                skipped.append({'id': row['id'], 'type': row['type']})
        following = page.get('links', {}).get('next')
        if not following:
            return ids, skipped
        next_path = _album_page_url(following)
    raise ValueError('Album exceeded page limit')


def build_plan(client, entries):
    """Resolve entries to an ordered, deduplicated track-id list with a stable hash."""
    tracks, skipped = [], []
    for kind, identifier in entries:
        if kind == 'track':
            tracks.append(identifier)
        else:
            album_ids, album_skipped = album_track_ids(client, identifier)
            require(bool(album_ids), 'Album has no tracks: ' + identifier)
            tracks.extend(album_ids)
            if album_skipped:
                skipped.append({'album': identifier, 'items': album_skipped})
    ordered, seen = [], set()
    for track_id in tracks:
        if track_id not in seen:
            seen.add(track_id)
            ordered.append(track_id)
    require(bool(ordered), 'Track list is empty')
    digest = hashlib.sha256('\n'.join(ordered).encode()).hexdigest()
    return {'tracks': ordered, 'duplicates': len(tracks) - len(ordered), 'skipped': skipped,
            'sha256': digest}


def live_track_ids(snapshot):
    """Track ids in live order; tolerate the absent numberOfItems attribute (#334)."""
    items = snapshot['items']
    require(all(item.get('type') == 'tracks' for item in items), 'Unexpected non-track in playlist')
    declared = snapshot['playlist'].get('attributes', {}).get('numberOfItems')
    require(declared is None or int(declared) == len(items), 'Incomplete playlist snapshot')
    return [str(item['id']) for item in items]


def provision(client, name, description, plan):
    """Create the playlist and append in verified batches; single shot, fail closed."""
    require(bool(name.strip()), 'Playlist name is required')
    token = name.strip() + '/' + (description or '') + '/' + plan['sha256']
    key = lambda operation: str(uuid5(NAMESPACE_URL, 'adhoc/' + token + '/' + operation))
    expected = plan['tracks']
    response = client.request('/playlists', 'POST', {'data': {'type': 'playlists', 'attributes': {
        'name': name.strip(), 'description': description or '', 'accessType': 'UNLISTED'}}},
        idempotency_key=key('create'))
    pid = response.get('data', {}).get('id')
    require(isinstance(pid, str) and re.match(r'^[0-9a-f-]{36}$', pid), 'Invalid playlist id returned by create')
    try:
        for offset in range(0, len(expected), BATCH_SIZE):
            batch = expected[offset:offset + BATCH_SIZE]
            client.request(f'/playlists/{pid}/relationships/items', 'POST', {
                'data': [{'type': 'tracks', 'id': tid} for tid in batch],
                'meta': {'onDuplicates': 'ADD'}}, idempotency_key=key(f'append-{offset}'))
            live = live_track_ids(client.snapshot(pid))
            require(live == expected[:offset + len(batch)],
                    'Append verification failed; live order does not match the plan')
    except ValueError as exc:
        raise ValueError(f'{exc} -- incomplete playlist {pid}: remove it in TIDAL and retry') from None
    return pid


def preview_text(name, description, plan):
    rows = [f'  {index + 1}. track {track_id}' for index, track_id in enumerate(plan['tracks'])]
    head = ['Playlist (preview, nothing written):', '  name: ' + name]
    if description:
        head.append('  description: ' + description)
    head.append(f'  tracks: {len(plan["tracks"])} (duplicates removed: {plan["duplicates"]})')
    for entry in plan['skipped']:
        for item in entry['items']:
            head.append(f'  skipped non-track in album {entry["album"]}: {item["type"]} {item["id"]}')
    head.append(f'  sha256: {plan["sha256"]}')
    return '\n'.join(head + rows)


def run(client, name, description, entries, *, apply=False):
    plan = build_plan(client, entries)
    if not apply:
        return preview_text(name, description, plan)
    pid = provision(client, name, description, plan)
    return 'Created playlist: https://tidal.com/playlist/' + pid


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', required=True, help='playlist name')
    parser.add_argument('--description', default='', help='optional playlist description')
    parser.add_argument('--track', action='append', default=[], metavar='URL', help='track or album URL')
    parser.add_argument('--from-file', metavar='PATH', help='text file with one URL per line')
    parser.add_argument('--apply', action='store_true', help='create the playlist (default: preview)')
    args = parser.parse_args(argv)
    from classical_music.tidal_auth import user_access_token
    try:
        entries = read_input_lines(args.track, args.from_file)
        client = Client(user_access_token())
        print(run(client, args.name, args.description, entries, apply=args.apply))
    except (ValueError, OSError) as exc:
        print('error: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
