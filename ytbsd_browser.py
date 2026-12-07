"""Read native captions from YouTube's public Show transcript panel in isolated Chrome."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler


class PanelError(RuntimeError):
    pass


def normalize_proxy(value):
    raw = value.strip()
    if '://' not in raw:
        raw = 'http://' + raw
    uri = urlsplit(raw)
    if (uri.scheme not in {'http', 'https', 'socks5'} or not uri.hostname or uri.username or uri.password
            or uri.path not in {'', '/'} or uri.query or uri.fragment or not uri.port):
        raise ValueError('Caption proxy must be an unauthenticated http(s) or socks5 host:port')
    return f'{uri.scheme}://{uri.netloc}'


def chrome_binary(explicit=None):
    if explicit:
        return str(Path(explicit).resolve(strict=True))
    native = shutil.which('chrome') or shutil.which('chromium')
    if native:
        return native
    for env in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        root = os.environ.get(env)
        if root:
            candidate = Path(root) / 'Google/Chrome/Application/chrome.exe'
            if candidate.is_file():
                return str(candidate)
    raise PanelError('Chrome not found; pass --chrome-path or install Chrome')


def timestamp(value):
    text = value.strip()
    if not re.fullmatch(r'\d+(?::[0-5]\d){1,2}', text):
        raise PanelError('Unexpected caption timestamp in transcript panel')
    result = 0
    for piece in text.split(':'):
        result = result * 60 + int(piece)
    return result


def panel_segments(rows, video_duration):
    spans = []
    for row in rows:
        text = ' '.join(row['text'].split())
        if not text:
            continue
        start = timestamp(row['time'])
        if spans and start < spans[-1][0]:
            raise PanelError('Transcript panel returned timestamps out of order')
        if spans and start == spans[-1][0]:
            if text not in spans[-1][1]:
                spans[-1] = (start, spans[-1][1] + ' ' + text)
        else:
            spans.append((start, text))
    if not spans:
        raise PanelError('YouTube transcript panel returned zero timed captions')
    media_end = float(video_duration or 0)
    return [{'start': start, 'duration': (spans[n + 1][0] - start if n + 1 < len(spans) else max(1, min(8, media_end - start))), 'text': text}
            for n, (start, text) in enumerate(spans)]


class DevTools:
    def __init__(self, url):
        import websocket
        self.ws = websocket.create_connection(url, timeout=6, suppress_origin=True, http_proxy_host=None, http_proxy_port=None, http_no_proxy=['127.0.0.1', 'localhost'])
        self.serial = 0

    def call(self, method, **params):
        self.serial += 1
        self.ws.send(json.dumps({'id': self.serial, 'method': method, 'params': params}))
        until = time.monotonic() + 7
        while time.monotonic() < until:
            reply = json.loads(self.ws.recv())
            if reply.get('id') == self.serial:
                if 'error' in reply:
                    raise PanelError(f"Chrome {method}: {reply['error'].get('message')}")
                return reply.get('result', {})
        raise PanelError(f'Chrome did not reply to {method}')

    def eval(self, expr):
        result = self.call('Runtime.evaluate', expression=expr, returnByValue=True)
        if 'exceptionDetails' in result:
            raise PanelError('Caption DOM query raised a browser exception')
        return result.get('result', {}).get('value')

    def close(self):
        self.ws.close()


SNAPSHOT = r'''(() => {
  const panel=document.querySelector('ytd-engagement-panel-section-list-renderer[visibility$="EXPANDED"][target-id*="transcript"]');
  if (!panel) return null;
  const rows=[...panel.querySelectorAll('transcript-segment-view-model, ytd-transcript-segment-renderer')].map(e=>({
    time:(e.querySelector('[class*="ViewModelTimestamp"]') || e.querySelector('.segment-timestamp'))?.textContent?.trim(),
    text:(e.querySelector(':scope > span[role="text"]') || e.querySelector('.segment-text') || e.querySelector(':scope > span'))?.textContent?.trim()
  })).filter(x=>x.time&&x.text);
  return {rows, duration:document.querySelector('video')?.duration||0, note:rows.length?'':panel.innerText.slice(0,180)};
})()'''


def _wait(fn, until, message):
    while time.monotonic() < until:
        value = fn()
        if value:
            return value
        time.sleep(.2)
    raise PanelError(message)


def _click(dev, selector, require):
    box = dev.eval(f'''(() => {{
      const visible = [...document.querySelectorAll({json.dumps(selector)})].filter(e=>{{const r=e.getBoundingClientRect();return r.width>0&&r.height>0}});
      if(visible.length!==1) return null;
      const e=visible[0]; e.scrollIntoView({{block:'center'}}); const r=e.getBoundingClientRect();
      const x=r.x+r.width/2,y=r.y+r.height/2,at=document.elementFromPoint(x,y);
      return e===at||e.contains(at)?{{x,y}}:null;
    }})()''')
    if not box:
        if require:
            raise PanelError('Could not click the public transcript control')
        return False
    for kind in ('mousePressed','mouseReleased'):
        dev.call('Input.dispatchMouseEvent', type=kind, x=box['x'], y=box['y'], button='left', clickCount=1)
    return True


def fetch(v, work_dir, explicit=None, proxy=None, timeout=28, *, english_only=False):
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', v):
        raise ValueError('Invalid YouTube video ID')
    open_loopback = build_opener(ProxyHandler({}))
    route = normalize_proxy(proxy) if proxy else None
    binary = chrome_binary(explicit)
    with TemporaryDirectory(prefix='.ytbsd-chrome-', dir=work_dir) as raw:
        profile = Path(raw)
        cmd = [binary, '--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--autoplay-policy=user-gesture-required', '--lang=en-US', '--remote-debugging-port=0', '--window-size=1280,900', f'--user-data-dir={profile}']
        cmd.append(f'--proxy-server={route}' if route else '--no-proxy-server')
        proc = subprocess.Popen(cmd + ['about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dev = None
        browser_ws = None
        try:
            start = time.monotonic()
            def find_port():
                if proc.poll() is not None:
                    raise PanelError('Isolated Chrome exited before DevTools was ready')
                try:
                    lines = (profile / 'DevToolsActivePort').read_text().splitlines()
                    return int(lines[0]) if len(lines) >= 2 else None
                except (OSError, ValueError):
                    return None
            port = _wait(find_port, start + 10, 'Isolated Chrome did not expose DevTools')
            def get_local(path):
                with open_loopback.open(f'http://127.0.0.1:{port}/{path}', timeout=4) as resp:
                    return json.load(resp)
            browser_ws = get_local('json/version')['webSocketDebuggerUrl']
            page = next((x for x in get_local('json/list') if x.get('type')=='page'), None)
            if not page:
                raise PanelError('Isolated Chrome returned no tab')
            dev = DevTools(page['webSocketDebuggerUrl'])
            expected = f'https://www.youtube.com/watch?v={v}'
            dev.call('Page.enable')
            nav = dev.call('Page.navigate', url=expected)
            if nav.get('errorText'):
                raise PanelError(f"YouTube navigation failed: {nav['errorText']}")
            def watch_ready():
                state = dev.eval('({url:location.href, ready:!!document.querySelector("ytd-watch-metadata"), title:document.title})') or {}
                if state.get('url','').startswith(('https://consent.youtube.com/', 'https://accounts.google.com/')):
                    raise PanelError('YouTube showed a consent or sign-in wall; no automated interaction')
                return state.get('url')==expected and state.get('ready') and state.get('title','').endswith('YouTube')
            end = time.monotonic() + timeout
            _wait(watch_ready, end, 'Public YouTube watch page did not become ready')
            show = ('ytd-watch-metadata button[aria-label="Show transcript"], '
                    'ytd-watch-metadata button[aria-label="See transcript"]')
            if not _click(dev, show, False):
                _wait(lambda: _click(dev, 'ytd-watch-metadata #description-inline-expander #expand', False), end, 'Video description did not expose its expand control')
                _wait(lambda: _click(dev, show, False), end, 'No public Show transcript button for this video')
            def read_rows():
                snap = dev.eval(SNAPSHOT) or {}
                return snap if snap.get('rows') else None
            snap = _wait(read_rows, end, 'Show transcript panel did not return nonempty native captions')
            final_url = dev.eval('location.href')
            if final_url != expected:
                raise PanelError('Video changed during caption readback')
            # YouTube replaces the empty shell with the list asynchronously. Re-read the populated view.
            time.sleep(.35)
            second = read_rows() or snap
            rows = second if len(second['rows']) >= len(snap['rows']) else snap
            language = {}
            if english_only:
                # The panel can omit a language label. Only accept that case if
                # the exact video's player advertises one caption track, in English.
                tracks = dev.eval('''(() => {
                  const player=document.querySelector('#movie_player');
                  const data=player?.getPlayerResponse?.() || window.ytInitialPlayerResponse;
                  return {id:data?.videoDetails?.videoId,
                    languages:data?.captions?.playerCaptionsTracklistRenderer?.captionTracks?.map(x=>x.languageCode)||[]};
                })()''') or {}
                codes = tracks.get('languages', [])
                if tracks.get('id') != v or len(codes) != 1 or not isinstance(codes[0], str) or not re.fullmatch(r'en(?:-[a-z0-9]+)*', codes[0].casefold()):
                    raise PanelError('Cannot verify the panel is on a single native English track')
                language = {'language': codes[0], 'language_evidence': 'sole caption track advertised for exact video'}
            return panel_segments(rows['rows'], rows.get('duration')), {
                'source': 'youtube_captions', 'backend': 'youtube_public_transcript_panel',
                'timing': 'YouTube displayed start times (whole seconds); cue ends inferred',
                'route': 'configured_proxy' if route else 'direct_chrome',
                **language,
            }
        finally:
            if dev:
                dev.close()
            if browser_ws and proc.poll() is None:
                try:
                    browser = DevTools(browser_ws)
                    try:
                        browser.call('Browser.close')
                    finally:
                        browser.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=7)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
