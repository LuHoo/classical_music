"""Tests for the ad-hoc playlist script (#476)."""
import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from create_adhoc_playlist import (  # noqa: E402
    album_track_ids, build_plan, live_track_ids, parse_input_line, preview_text,
    provision, read_input_lines, run)


class FakeClient:
    """Records mutations and serves album items and playlist snapshots."""

    def __init__(self, albums=None):
        self.albums = albums or {}
        self.requests = []
        self.playlists = {}

    def request(self, path, method='GET', body=None, *, idempotency_key=None):
        self.requests.append((method, path, body, idempotency_key))
        if method == 'GET':
            parsed = urlsplit('https://x' + path if path.startswith('/') else path)
            if parsed.path.startswith('/albums/') or parsed.path.startswith('/v2/albums/'):
                album_id = parsed.path.split('/')[2]
                pages = self.albums.get(album_id)
                if not pages:
                    return {'data': [], 'links': {}}
                return pages.pop(0)
            if ('/playlists/' in parsed.path or '/v2/playlists/' in parsed.path) and '/relationships/items' in parsed.path:
                pid = parsed.path.split('/')[2]
                playlist = self.playlists.get(pid)
                return {'data': {'id': pid, 'attributes': {
                    'lastModifiedAt': 'm', 'numberOfItems': len(playlist)}}}
            raise AssertionError('unexpected GET ' + path)
        if method == 'POST' and path == '/playlists':
            pid = '11111111-2222-3333-4444-555555555555'
            attributes = body['data']['attributes']
            self.playlists[pid] = {'attributes': attributes, 'items': []}
            return {'data': {'id': pid}}
        if method == 'POST' and '/relationships/items' in path:
            pid = path.split('/')[2]
            for row in body['data']:
                self.playlists[pid]['items'].append({'id': row['id'], 'type': 'tracks'})
            return {}
        raise AssertionError('unexpected ' + method + ' ' + path)

    def snapshot(self, playlist):
        return {'playlist': self.playlists[playlist], 'items': self.playlists[playlist]['items']}


def album_page(rows, next_link=None):
    return {'data': rows, 'links': {'next': next_link} if next_link else {}}


class ParseInputTest(unittest.TestCase):
    def test_accepts_track_and_album_urls(self):
        self.assertEqual(parse_input_line('https://tidal.com/track/4472473'), ('track', '4472473'))
        self.assertEqual(parse_input_line('https://listen.tidal.com/browse/album/56536099'),
                         ('album', '56536099'))

    def test_rejects_other_kinds_and_schemes(self):
        for bad in ('https://tidal.com/playlist/abc', 'https://tidal.com/artist/123',
                    'http://tidal.com/track/1', 'https://youtube.com/track/1', 'notaurl'):
            with self.assertRaises(ValueError):
                parse_input_line(bad)

    def test_read_input_skips_comments_and_requires_content(self):
        path = ROOT / 'tests' / 'fixtures' / 'adhoc_input.txt'
        entries = read_input_lines([], path)
        self.assertEqual(entries, [('track', '4472473'), ('album', '56536099')])
        with self.assertRaises(ValueError):
            read_input_lines([], None)
        with self.assertRaises(ValueError):
            read_input_lines(['https://tidal.com/track/'], None)


class AlbumExpansionTest(unittest.TestCase):
    def test_album_pages_are_followed_and_non_tracks_reported(self):
        client = FakeClient(albums={'1': [
            album_page([{'id': '11', 'type': 'tracks'}, {'id': '12', 'type': 'videos'}],
                       '/v2/albums/1/relationships/items?countryCode=NL&page%5Bcursor%5D=x'),
            album_page([{'id': '13', 'type': 'tracks'}])]})
        ids, skipped = album_track_ids(client, '1')
        self.assertEqual(ids, ['11', '13'])
        self.assertEqual(skipped, [{'id': '12', 'type': 'videos'}])
        get_paths = [path for method, path, _, _ in client.requests if method == 'GET']
        self.assertEqual(len(get_paths), 2)
        query = dict(parse_qsl(urlsplit('https://x' + get_paths[0]).query))
        self.assertEqual(query.get('countryCode'), 'NL')

    def test_album_pagination_to_foreign_target_fails_closed(self):
        client = FakeClient(albums={'1': [
            album_page([{'id': '11', 'type': 'tracks'}],
                       '/v2/playlists/9/relationships/items?countryCode=NL')]})
        with self.assertRaises(ValueError):
            album_track_ids(client, '1')

    def test_trackless_album_fails_closed(self):
        client = FakeClient(albums={'1': [album_page([])]})
        with self.assertRaises(ValueError):
            build_plan(client, [('album', '1')])


class PlanTest(unittest.TestCase):
    def test_plan_deduplicates_and_hashes_stably(self):
        client = FakeClient()
        plan = build_plan(client, [('track', '7'), ('track', '7'), ('track', '3')])
        self.assertEqual(plan['tracks'], ['7', '3'])
        self.assertEqual(plan['duplicates'], 1)
        again = build_plan(client, [('track', '7'), ('track', '3')])
        self.assertEqual(plan['sha256'], again['sha256'])


class ProvisionTest(unittest.TestCase):
    def test_preview_writes_nothing(self):
        client = FakeClient()
        text = run(client, 'Meesterverheffing', 'Muziek [2]', [('track', '7')], apply=False)
        self.assertIn('preview', text)
        self.assertIn('track 7', text)
        self.assertEqual([r for r in client.requests if r[0] != 'GET'], [])

    def test_apply_creates_unlisted_playlist_and_verifies_batches(self):
        client = FakeClient()
        entries = [('track', str(n)) for n in range(1, 45)]
        result = run(client, 'Naam', 'Omschrijving', entries, apply=True)
        self.assertTrue(result.startswith('Created playlist: https://tidal.com/playlist/'))
        pid = list(client.playlists)[0]
        attributes = client.playlists[pid]['attributes']
        self.assertEqual(attributes['accessType'], 'UNLISTED')
        live = live_track_ids(client.snapshot(pid))
        self.assertEqual(live, [str(n) for n in range(1, 45)])
        appends = [body for method, path, body, _ in client.requests
                   if method == 'POST' and 'relationships/items' in path]
        self.assertEqual(len(appends), 3)
        self.assertEqual(sum(len(batch['data']) for batch in appends), 44)

    def test_idempotency_keys_are_deterministic_per_operation(self):
        client = FakeClient()
        entries = [('track', '7'), ('track', '8')]
        run(client, 'Naam', '', entries, apply=True)
        keys = [key for method, path, body, key in client.requests if method == 'POST']
        self.assertEqual(len(keys), len(set(keys)))
        client_two = FakeClient()
        run(client_two, 'Naam', '', entries, apply=True)
        keys_two = [key for method, path, body, key in client_two.requests if method == 'POST']
        self.assertEqual(keys, keys_two)

    def test_tampered_live_order_fails_with_playlist_id(self):
        class Tamper(FakeClient):
            def request(self, path, method='GET', body=None, *, idempotency_key=None):
                result = super().request(path, method, body, idempotency_key=idempotency_key)
                if method == 'POST' and '/relationships/items' in path:
                    pid = path.split('/')[2]
                    self.playlists[pid]['items'].reverse()
                return result

        client = Tamper()
        with self.assertRaises(ValueError) as caught:
            run(client, 'Naam', '', [('track', '7'), ('track', '8')], apply=True)
        self.assertIn('11111111-2222-3333-4444-555555555555', str(caught.exception))
        self.assertIn('remove it in TIDAL', str(caught.exception))

    def test_empty_name_fails_closed(self):
        client = FakeClient()
        with self.assertRaises(ValueError):
            provision(client, '  ', '', {'tracks': ['7'], 'duplicates': 0, 'skipped': [],
                                         'sha256': 'x'})


class LiveSnapshotTest(unittest.TestCase):
    def test_non_track_item_fails(self):
        with self.assertRaises(ValueError):
            live_track_ids({'playlist': {'attributes': {}}, 'items': [{'id': '1', 'type': 'videos'}]})

    def test_numberofitems_mismatch_fails_but_absent_tolerated(self):
        with self.assertRaises(ValueError):
            live_track_ids({'playlist': {'attributes': {'numberOfItems': 5}},
                            'items': [{'id': '1', 'type': 'tracks'}]})
        self.assertEqual(live_track_ids({'playlist': {'attributes': {}},
                                          'items': [{'id': '1', 'type': 'tracks'}]}), ['1'])


class PreviewTextTest(unittest.TestCase):
    def test_preview_lists_skipped_album_items(self):
        plan = {'tracks': ['1'], 'duplicates': 0,
                'skipped': [{'album': '9', 'items': [{'id': '12', 'type': 'videos'}]}],
                'sha256': 'abc'}
        text = preview_text('Naam', 'Omschrijving', plan)
        self.assertIn('skipped non-track in album 9: videos 12', text)
        self.assertIn('sha256: abc', text)


if __name__ == '__main__':
    unittest.main()
