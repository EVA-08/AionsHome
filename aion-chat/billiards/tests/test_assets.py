import re
import unittest

from billiards.routes import STATIC, BilliardsAssets


class AssetTests(unittest.IsolatedAsyncioTestCase):
    async def test_scripts_and_styles_revalidate_even_on_not_modified(self):
        assets = BilliardsAssets(directory=str(STATIC))
        scope = {'type': 'http', 'method': 'GET', 'headers': []}
        response = await assets.get_response('room.js', scope)
        self.assertEqual(response.headers.get('cache-control'), 'no-cache')
        scope['headers'] = [(b'if-none-match', response.headers['etag'].encode())]
        cached = await assets.get_response('room.js', scope)
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.headers.get('cache-control'), 'no-cache')

    async def test_lobby_requests_versioned_scripts_and_styles(self):
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        urls = re.findall(r'(?:src|href)="(/billiards-assets/[^"?]+\.(?:js|css)[^"]*)"', html)
        self.assertGreaterEqual(len(urls), 13)
        self.assertTrue(all('?v=' in url for url in urls))

    async def test_transcript_assets_are_served_with_revalidation(self):
        assets = BilliardsAssets(directory=str(STATIC))
        for path in ('transcript.js', 'transcript.css'):
            scope = {'type': 'http', 'method': 'GET', 'headers': []}
            response = await assets.get_response(path, scope)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get('cache-control'), 'no-cache')

    def test_lobby_wires_transcript_module_and_controls(self):
        html = (STATIC / 'index.html').read_text(encoding='utf-8')
        for asset in ('transcript.css', 'transcript.js'):
            self.assertRegex(
                html,
                rf'/billiards-assets/{re.escape(asset)}\?v=[0-9a-f]{{12}}',
            )
        for element_id in (
            'chatTranscriptBtn',
            'endTranscriptBtn',
            'transcriptView',
            'transcriptBack',
            'transcriptThemeBtn',
            'transcriptExportBtn',
            'transcriptRacks',
            'transcriptStatus',
            'transcriptPoster',
        ):
            self.assertIn(f'id="{element_id}"', html)
        room_js = (STATIC / 'room.js').read_text(encoding='utf-8')
        self.assertIn("Billiards.Transcript.mount(transcriptId", room_js)
        self.assertIn('/billiards?transcript=', room_js)
        self.assertIn('loadHistory(true)', room_js)

