"""Offline contract checks for the executable headless YTBSD batch route."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ytbsd_batch as y
import ytbsd_browser as browser
import ytbsd_proxies as proxies


class IpBlocked(Exception):
    pass


class BatchContract(unittest.TestCase):
    def test_public_proxy_feed_formats_and_deduplication(self):
        raw = [
            ['8.8.8.8:3128', 'HTTP', 'US', 'US', 'elite', 'Yes', 'now'],
            ['8.8.8.8', '3128', 'US', 'US', 'elite', 'yes', 'yes', 'now'],
            ['1.1.1.1:1080', 'SOCKS5', 'US', 'US', 'elite', 'Yes', 'now'],
            ['10.0.0.2:8080', 'HTTP', 'US', 'US', 'elite', 'Yes', 'now'],
            ['9.9.9.9:80', 'HTTP', 'US', 'US', 'elite', 'No', 'now'],
            ['9.9.9.9:8080', 'HTTP', 'US', 'US', 'elite', 'Yes', 'now'],
        ]
        page = '<table>' + ''.join('<tr>' + ''.join(f'<td>{x}</td>' for x in row) + '</tr>' for row in raw) + '</table>'
        self.assertEqual(proxies.parse_public_proxies(page), ['8.8.8.8:3128', '9.9.9.9:8080'])

    def test_english_first_refreshes_and_never_falls_back_on_valid_captions(self):
        data = [{'text': 'speech in the tutorial', 'start': 2, 'duration': 3}]
        first, second = 'EBuB6G9ik1A', 'UF5l0dyIQlY'
        with tempfile.TemporaryDirectory() as d:
            def download(v, *, proxy, english_only):
                self.assertTrue(english_only)
                if proxy or v == second:
                    raise IpBlocked()
                return data, {'source': 'youtube_captions', 'language': 'en-GB'}
            with patch.object(proxies, 'fetch_public_proxies', return_value=['8.8.8.8:3128']) as refresh, patch.object(y, 'fetch_captions', side_effect=download) as captions, patch.object(y, 'LocalASR') as asr:
                asr.return_value.return_value = data, {'source': 'local_asr', 'language': 'en'}
                args = [first, second, '--english-first', '--audio-fallback', '--delay', '0', '--out', d]
                self.assertEqual(y.main(args), 0)
                self.assertEqual(y.main(args), 0)
                self.assertEqual(refresh.call_count, 2)
                self.assertEqual([call.args[0] for call in captions.call_args_list], [first, first, second])
                asr.return_value.assert_called_once_with(second, Path(d).resolve())
            native, fallback = (y.read_verified(Path(d) / v, v) for v in (first, second))
            assert native is not None and fallback is not None
            self.assertEqual(native['source'], 'youtube_captions')
            self.assertEqual(native['english_caption_attempts'][-1]['status'], 'saved')
            self.assertEqual(fallback['source'], 'local_asr')
            self.assertTrue(all(a['status'] == 'failed' for a in fallback['english_caption_attempts']))

    def test_browser_route_rotates_only_explicit_proxies(self):
        with tempfile.TemporaryDirectory() as d:
            prepared = ([{"text": "caption", "start": 1, "duration": 2}], {"source": "youtube_captions"})
            with patch.object(browser, "fetch", side_effect=[browser.PanelError("offline"), prepared]) as fetch, patch.object(y, "fetch_captions") as fallback:
                self.assertEqual(y.main(["EBuB6G9ik1A", "--out", d, "--browser-captions", "--caption-proxy", "localhost:10001", "--caption-proxy", "localhost:10002"]), 0)
                self.assertEqual([c.args[3] for c in fetch.call_args_list], ["http://localhost:10001", "http://localhost:10002"])
                fallback.assert_not_called()
            receipt = y.read_verified(Path(d) / "EBuB6G9ik1A", "EBuB6G9ik1A")
            assert receipt is not None
            self.assertEqual(receipt["configured_proxy_number"], 2)

    def test_browser_cue_timing_and_proxy_validation(self):
        rows = [{"time": "1:06", "text": "first"}, {"time": "1:06", "text": "second"}, {"time": "1:08", "text": "third"}]
        self.assertEqual(browser.panel_segments(rows, 71), [
            {"start": 66, "duration": 2, "text": "first second"},
            {"start": 68, "duration": 3, "text": "third"},
        ])
        with self.assertRaises(browser.PanelError):
            browser.panel_segments([], 71)
        for invalid in ('file://C:/some/path', 'http://user:secret@localhost:8080', 'http://localhost:8080/path'):
            with self.assertRaises(ValueError):
                browser.normalize_proxy(invalid)

    def test_duplicate_aliases_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            data = [{"text": "an audible segment", "start": 0.1, "duration": 0.8}]
            with patch.object(y, "fetch_captions", return_value=(data, {"source": "youtube_captions"})) as fetch:
                args = ["EBuB6G9ik1A", "https://youtu.be/EBuB6G9ik1A", "--out", d]
                self.assertEqual(y.main(args), 0)
                self.assertEqual(y.main(args), 0)
                fetch.assert_called_once_with("EBuB6G9ik1A")
            receipt = y.read_verified(Path(d) / "EBuB6G9ik1A", "EBuB6G9ik1A")
            assert receipt is not None
            self.assertEqual(receipt["segments"], 1)

    def test_blocked_circuit_falls_back_and_records_source(self):
        with tempfile.TemporaryDirectory() as d:
            testdata = ([{"text": "fallback speech", "start": 0, "duration": 2}], {"source": "local_asr"})
            with patch.object(y, "fetch_captions", side_effect=IpBlocked) as captions, patch.object(y, "LocalASR") as model:
                model.return_value.side_effect = lambda *args: (testdata[0], testdata[1].copy())
                self.assertEqual(y.main(["EBuB6G9ik1A", "UF5l0dyIQlY", "--out", d, "--audio-fallback", "--delay", "0"]), 0)
                captions.assert_called_once()
                self.assertEqual(model.return_value.call_count, 2)
            first = y.read_verified(Path(d) / "EBuB6G9ik1A", "EBuB6G9ik1A")
            second = y.read_verified(Path(d) / "UF5l0dyIQlY", "UF5l0dyIQlY")
            assert first is not None and second is not None
            self.assertEqual(first["caption_error"], "IpBlocked")
            self.assertEqual(second["source"], "local_asr")

    def test_rejects_wrong_host_and_non_speech_payloads(self):
        with self.assertRaises(ValueError):
            y.video_id("https://www.youtube.com.evil.example/watch?v=EBuB6G9ik1A")
        for case in ([], [{"text": "", "start": 0, "duration": 1}], [{"text": "word", "start": float('nan'), "duration": 2}]):
            with self.assertRaises(ValueError):
                y.clean_segments(case)


if __name__ == "__main__":
    unittest.main()
