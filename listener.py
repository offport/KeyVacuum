#!/usr/bin/env python3
"""
Python Keyboard & Clipboard Listener

Receives structured keyboard events and clipboard updates from capture.ps1
over HTTP and displays them as readable, coalesced messages -- both in the
console and in a live browser view.

ONE port for everything (http://127.0.0.1:8030 by default):
  * POST /ingest  -- capture.ps1 posts batches of newline-delimited JSON.
  * GET  /        -- the live browser view.
  * GET  /events  -- the Server-Sent Events stream that page reads.
No external libraries; standard library only.

Keystrokes are reassembled into the text that was actually typed. A text line
is flushed when Enter is pressed, when a navigation / editing / shortcut key
interrupts typing, or when typing pauses for IDLE_FLUSH_SEC. Navigation and
editing keys show as tokens (<LEFT>, <ESC>); real shortcuts as [Ctrl+C];
clipboard updates on their own line.
"""

import argparse
import hmac
import http.cookies
import os
import threading
import sys
import json
import time
import queue
import urllib.parse
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 8030
IDLE_FLUSH_SEC = 1.5   # flush a partial typed line after this much quiet
HISTORY = 500          # events replayed to a newly opened browser

INGEST_PATH = "/ingest"
# Shared secret for use across machines. The capturer sends it as a header;
# the browser passes it once as ?token=... and then carries it in a cookie.
# Anything reaching this port can otherwise read every keystroke typed.
TOKEN_HEADER = "x-capture-token"
TOKEN_COOKIE = "ke_token"
LOOPBACK = ("127.0.0.1", "::1", "localhost")
# capture.ps1 sends this header. A web page cannot set a custom header on a
# cross-origin "simple" POST without a CORS preflight, which this server never
# answers -- so requiring it stops a random site drive-by POSTing junk events
# into a listener running on your loopback.
INGEST_HEADER = "x-capture"
MAX_BODY = 4 << 20     # refuse a posted batch larger than 4 MiB


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Keyboard &amp; Clipboard Listener</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: #0b0f14; color: #d7dee7;
         font: 14px/1.5 ui-monospace, "Cascadia Code", Consolas, monospace; }
  header { position: sticky; top: 0; display: flex; align-items: center;
           gap: 12px; padding: 10px 16px; background: #0f151d;
           border-bottom: 1px solid #1e2a36; }
  header h1 { font-size: 14px; margin: 0; font-weight: 600; letter-spacing: .3px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: #c0392b;
         box-shadow: 0 0 6px currentColor; }
  .dot.on { background: #27ae60; }
  .spacer { flex: 1; }
  button { background: #1a2634; color: #d7dee7; border: 1px solid #2c3e50;
           border-radius: 6px; padding: 5px 10px; cursor: pointer; font: inherit; }
  button:hover { background: #22303f; }
  label.sw { display: flex; align-items: center; gap: 6px; user-select: none; }
  #log { padding: 10px 16px 40px; }
  .row { display: flex; gap: 12px; padding: 2px 0; white-space: pre-wrap;
         word-break: break-word; }
  .row .t { color: #5b6b7a; flex: none; }
  .row .m { flex: 1; }
  .k-line    .m { color: #7ee787; font-weight: 600; }
  .k-typed   .m { color: #56b870; }
  .k-chord   .m { color: #d2a8ff; }
  .k-key     .m { color: #79c0ff; }
  .k-clip    .m { color: #39c5cf; }
  .k-status  .m { color: #8b98a5; font-style: italic; }
  .k-unknown .m { color: #e3b341; }
  .tag { color: #5b6b7a; }
  .filters { position: sticky; top: 41px; display: flex; flex-wrap: wrap;
             align-items: center; gap: 8px 14px; padding: 8px 16px;
             background: #0d131b; border-bottom: 1px solid #1e2a36; z-index: 5; }
  .filters .group { display: flex; align-items: center; gap: 10px; }
  .filters .sep { width: 1px; height: 18px; background: #243344; }
  .chk { display: flex; align-items: center; gap: 5px; user-select: none; color: #aeb9c4; }
  .chk input { accent-color: #58a6ff; }
  .preset { background: #15202c; border: 1px solid #2c3e50; color: #cdd7e1;
            border-radius: 999px; padding: 3px 11px; cursor: pointer; font: inherit; }
  .preset:hover { background: #1d2a38; }
  #search { background: #0b0f14; border: 1px solid #2c3e50; color: #d7dee7;
            border-radius: 6px; padding: 4px 9px; font: inherit; min-width: 150px; }
  .muted { color: #5b6b7a; }
</style>
</head>
<body>
<header>
  <span id="dot" class="dot" title="stream status"></span>
  <h1>Keyboard &amp; Clipboard Listener</h1>
  <span class="tag" id="count" title="shown / total">0 / 0</span>
  <span class="spacer"></span>
  <label class="chk"><input type="checkbox" id="auto" checked> auto-scroll</label>
  <button id="clear" class="preset">Clear</button>
</header>
<div class="filters">
  <div class="group">
    <span class="muted">Show:</span>
    <button class="preset" data-preset="all">All</button>
    <button class="preset" data-preset="keys">Keystrokes</button>
    <button class="preset" data-preset="clip">Clipboard</button>
  </div>
  <span class="sep"></span>
  <div class="group" id="cats">
    <label class="chk"><input type="checkbox" data-cat="text" checked> Text</label>
    <label class="chk"><input type="checkbox" data-cat="shortcut" checked> Shortcuts</label>
    <label class="chk"><input type="checkbox" data-cat="navkey" checked> Nav keys</label>
    <label class="chk"><input type="checkbox" data-cat="clipboard" checked> Clipboard</label>
    <label class="chk"><input type="checkbox" data-cat="status"> Status</label>
    <label class="chk"><input type="checkbox" data-cat="other" checked> Other</label>
  </div>
  <span class="sep"></span>
  <label class="chk"><input type="checkbox" id="hideMods" checked> Hide modifier-only keys</label>
  <span class="sep"></span>
  <input id="search" type="search" placeholder="filter text..." autocomplete="off">
</div>
<div id="log"></div>
<script>
  const log = document.getElementById('log');
  const dot = document.getElementById('dot');
  const auto = document.getElementById('auto');
  const countEl = document.getElementById('count');
  const searchEl = document.getElementById('search');
  const hideModsEl = document.getElementById('hideMods');

  const all = [];   // every record received (unfiltered)
  const MODIFIERS = new Set(['LCTRL','RCTRL','LSHIFT','RSHIFT','LALT','RALT',
    'LWIN','RWIN','CTRL','ALT','SHIFT','WIN','CAPSLOCK','NUMLOCK','SCROLLLOCK']);

  const state = { cats: new Set(), hideMods: true, search: '' };

  function readCats() {
    state.cats = new Set();
    document.querySelectorAll('#cats input[data-cat]').forEach(c => {
      if (c.checked) state.cats.add(c.dataset.cat);
    });
  }
  function catOf(rec) {
    switch (rec.kind) {
      case 'line': case 'typed': return 'text';
      case 'chord': return 'shortcut';
      case 'key': return 'navkey';
      case 'clipboard': return 'clipboard';
      case 'status': return 'status';
      default: return 'other';
    }
  }
  function isModifierNoise(rec) {
    if (rec.kind === 'key') return MODIFIERS.has((rec.text || '').toUpperCase());
    if (rec.kind === 'chord') {
      const parts = (rec.text || '').split('+');
      return MODIFIERS.has((parts[parts.length - 1] || '').toUpperCase());
    }
    return false;
  }
  function messageText(rec) {
    if (rec.kind === 'line' || rec.kind === 'typed') return rec.kind + ': "' + rec.text + '"';
    if (rec.kind === 'chord') return '[' + rec.text + ']';
    if (rec.kind === 'key') return '<' + rec.text + '>';
    if (rec.kind === 'clipboard') return 'CLIPBOARD [' + (rec.length ?? '?') + ' chars] "' + rec.text + '"';
    return rec.text;
  }
  function shouldShow(rec) {
    if (!state.cats.has(catOf(rec))) return false;
    if (state.hideMods && isModifierNoise(rec)) return false;
    if (state.search) {
      const hay = (messageText(rec) + ' ' + rec.kind).toLowerCase();
      if (!hay.includes(state.search)) return false;
    }
    return true;
  }
  function makeRow(rec) {
    const row = document.createElement('div');
    row.className = 'row k-' + (rec.kind || 'status');
    const t = document.createElement('span'); t.className = 't'; t.textContent = rec.t || '';
    const m = document.createElement('span'); m.className = 'm';
    m.textContent = messageText(rec);   // textContent only -- never HTML
    row.append(t, m);
    return row;
  }
  function renderAll() {
    log.innerHTML = '';
    const frag = document.createDocumentFragment();
    let shown = 0;
    for (const rec of all) {
      if (shouldShow(rec)) { frag.appendChild(makeRow(rec)); shown++; }
    }
    log.appendChild(frag);
    countEl.textContent = shown + ' / ' + all.length;
    if (auto.checked) window.scrollTo(0, document.body.scrollHeight);
  }
  function addRecord(rec) {
    all.push(rec);
    if (shouldShow(rec)) {
      log.appendChild(makeRow(rec));
      if (auto.checked) window.scrollTo(0, document.body.scrollHeight);
    }
    countEl.textContent = log.childElementCount + ' / ' + all.length;
  }

  // ── controls ──
  document.getElementById('clear').onclick = () => { all.length = 0; renderAll(); };
  document.querySelectorAll('#cats input[data-cat]').forEach(c =>
    c.addEventListener('change', () => { readCats(); renderAll(); }));
  hideModsEl.addEventListener('change', () => { state.hideMods = hideModsEl.checked; renderAll(); });
  searchEl.addEventListener('input', () => { state.search = searchEl.value.trim().toLowerCase(); renderAll(); });

  function setCats(cats) {
    document.querySelectorAll('#cats input[data-cat]').forEach(c => {
      c.checked = cats.includes(c.dataset.cat);
    });
    readCats(); renderAll();
  }
  document.querySelectorAll('.preset[data-preset]').forEach(b =>
    b.addEventListener('click', () => {
      const p = b.dataset.preset;
      if (p === 'all')  setCats(['text','shortcut','navkey','clipboard','status','other']);
      if (p === 'keys') setCats(['text','shortcut','navkey','other']);
      if (p === 'clip') setCats(['clipboard']);
    }));

  readCats();

  function connect() {
    const es = new EventSource('/events');
    es.onopen = () => dot.classList.add('on');
    es.onerror = () => dot.classList.remove('on');  // EventSource auto-reconnects
    es.onmessage = (e) => { try { addRecord(JSON.parse(e.data)); } catch (_) {} };
  }
  connect();
</script>
</body>
</html>
"""


def _primary_address():
    """Best guess at this machine's outward address, for the banner only."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("203.0.113.1", 9))   # TEST-NET-3: routed nowhere, no traffic
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


class KeyboardListener:
    """Receives keyboard/clipboard events; shows them in console and browser."""

    def __init__(self, host=HOST, port=PORT, token=None):
        self.host = host
        self.port = port
        self.token = token or None
        self.httpd = None
        self.running = True

        self.event_count = 0
        self.clipboard_updates = 0
        self.key_events = 0
        self.lines_typed = 0
        self.start_time = datetime.now()
        self.src_time = None   # last timestamp sent by the capturer

        # Typed-text reconstruction state
        self.text_buffer = []
        self.buffer_lock = threading.RLock()
        self.print_lock = threading.Lock()
        self.last_key_time = time.time()

        # Browser (SSE) fan-out
        self.subscribers = []                 # list[queue.Queue]
        self.sub_lock = threading.Lock()
        self.history = deque(maxlen=HISTORY)
        self.hist_lock = threading.Lock()

    # ── Server lifecycle ────────────────────────────────────────────────
    def start(self):
        self._start_http()
        if not self.httpd:
            return

        shown = self.host
        if self.host in ("0.0.0.0", "::"):
            # Bound to every interface: show an address the other machine can
            # actually dial, not 0.0.0.0.
            shown = _primary_address() or self.host
        base = f"http://{shown}:{self.port}"
        suffix = f"/?token={self.token}" if self.token else ""

        banner = "=" * 70
        self._print(banner)
        self._print("  Python Keyboard & Clipboard Listener")
        self._print(f"  Browser view:       {base}{suffix}")
        self._print(f"  Capturer posts to:  {base}{INGEST_PATH}")
        if self.token:
            self._print("  Token:              required (capturer must match)")
            self._print(f"  On the other machine:  .\\capture.ps1 {shown} "
                        f"{self.port} -Token <token>")
        else:
            self._print("  Token:              none (fine on loopback only)")
        self._print("  Waiting for PowerShell capturer to connect...")
        self._print(banner)

        threading.Thread(target=self._idle_flusher, daemon=True).start()

        try:
            self.httpd.serve_forever(poll_interval=0.5)
        except KeyboardInterrupt:
            self._print("\nShutting down...")
        finally:
            self.running = False
            self._shutdown()

    def _start_http(self):
        """Create the single HTTP server: ingest, page and SSE stream."""
        listener = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.1 keeps the connection alive between requests, so the
            # capturer's repeated POSTs reuse one TCP connection instead of
            # building a new one per batch. Every finite response below must
            # therefore send an accurate Content-Length.
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass  # keep the console clean

            def handle_one_request(self):
                # A client that goes away mid keep-alive (the capturer exiting,
                # or a browser tab closing) otherwise dumps a ConnectionReset
                # traceback over the event log.
                try:
                    super().handle_one_request()
                except (ConnectionResetError, BrokenPipeError, TimeoutError):
                    self.close_connection = True

            def _reply(self, code, body=b"", ctype="text/plain; charset=utf-8",
                       cookie=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _query_token(self):
                qs = urllib.parse.urlparse(self.path).query
                return urllib.parse.parse_qs(qs).get("token", [None])[0]

            def _cookie_token(self):
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(self.headers.get("Cookie", ""))
                except http.cookies.CookieError:
                    return None
                return jar[TOKEN_COOKIE].value if TOKEN_COOKIE in jar else None

            def _authorised(self, browser=False):
                """True when no token is configured, or the right one arrived."""
                if not listener.token:
                    return True
                sent = self.headers.get(TOKEN_HEADER)
                if sent is None and browser:
                    # The page is opened once as ?token=..., which this server
                    # then stores in a cookie so /events is authorised too.
                    sent = self._query_token() or self._cookie_token()
                if sent is None:
                    return False
                return hmac.compare_digest(sent, listener.token)

            def do_POST(self):
                if self.path.split("?")[0] != INGEST_PATH:
                    self._reply(404, b"not found")
                    return
                if not self._authorised():
                    self._reply(401, b"bad or missing " + TOKEN_HEADER.encode())
                    return
                # See INGEST_HEADER above: this is the anti-drive-by check.
                if self.headers.get(INGEST_HEADER) is None:
                    self._reply(403, b"missing " + INGEST_HEADER.encode())
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._reply(411, b"bad Content-Length")
                    return
                if length < 0 or length > MAX_BODY:
                    self._reply(413, b"batch too large")
                    return

                body = b""
                while len(body) < length:
                    chunk = self.rfile.read(min(65536, length - len(body)))
                    if not chunk:
                        break
                    body += chunk

                peer = self.client_address[0]
                accepted = 0
                for raw in body.split(b"\n"):
                    text = raw.decode("utf-8", errors="replace").strip()
                    if text:
                        listener._process_event(text, peer)
                        accepted += 1
                self._reply(200, json.dumps({"accepted": accepted}).encode(),
                            "application/json")

            def do_GET(self):
                route = urllib.parse.urlparse(self.path).path
                if route == "/favicon.ico":
                    self._reply(204)
                    return
                if route not in ("/", "/index.html", "/events"):
                    self._reply(404, b"not found")
                    return
                if not self._authorised(browser=True):
                    self._reply(401, b"This listener needs a token. Open it as "
                                     b"http://host:port/?token=YOUR_TOKEN",
                                "text/plain; charset=utf-8")
                    return

                if route == "/events":
                    self._events()
                    return

                # Remember a token given in the query string, so the page's
                # own request to /events carries it without a second ?token=.
                cookie = None
                if listener.token and self._query_token():
                    cookie = (f"{TOKEN_COOKIE}={listener.token}; Path=/; "
                              f"SameSite=Strict")
                self._reply(200, PAGE.encode("utf-8"),
                            "text/html; charset=utf-8", cookie=cookie)

            def _events(self):
                # An endless stream: no Content-Length, so this connection
                # cannot be reused afterwards.
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                q = queue.Queue(maxsize=2000)
                listener._subscribe(q)
                try:
                    self.wfile.write(b"retry: 2000\n\n")
                    for rec in listener._history_snapshot():
                        self._send(rec)
                    while listener.running:
                        try:
                            rec = q.get(timeout=1.0)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        self._send(rec)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    listener._unsubscribe(q)

            def _send(self, rec):
                payload = json.dumps(rec, ensure_ascii=False)
                self.wfile.write(b"data: " + payload.encode("utf-8") + b"\n\n")
                self.wfile.flush()

        try:
            self.httpd = ThreadingHTTPServer((self.host, self.port), Handler)
            self.httpd.daemon_threads = True
            # A long-lived SSE GET occupies its own thread, so it never blocks
            # an incoming POST -- that is what makes one port enough.
        except OSError as exc:
            self.httpd = None
            self._print(f"Cannot bind {self.host}:{self.port} -- {exc}",
                        color="red")
            self._print("Another process is probably already on that port:",
                        color="yellow")
            self._print(f'  netstat -ano | findstr ":{self.port}"',
                        color="yellow")

    # ── Event routing ───────────────────────────────────────────────────
    def _process_event(self, json_str, peer="?"):
        try:
            event = json.loads(json_str)
        except json.JSONDecodeError:
            self._event("unknown", json_str, color="yellow",
                        console=f"  [{peer}] {json_str}")
            return

        self.event_count += 1
        event_type = event.get("type", "unknown")
        timestamp = event.get("time", "?")
        if timestamp and timestamp != "?":
            self.src_time = timestamp
        props = event.get("props", {}) or {}

        if event_type == "key":
            if str(props.get("action", "")).upper() == "DOWN":
                self.key_events += 1
                self._feed_key(props)
        elif event_type == "clipboard":
            with self.buffer_lock:
                self._emit_text_locked()
            self._display_clipboard_event(props, timestamp)
        elif event_type == "status":
            # The capturer announces itself and signs off. Over a raw socket
            # these were the connect/disconnect of the socket itself; over
            # HTTP there is no persistent connection, so it says so instead.
            state = str(props.get("state", "?"))
            with self.buffer_lock:
                self._emit_text_locked(prefix="[end] " if state == "disconnected" else "")
            self._event("status", f"capturer {state} ({peer})", color="white",
                        console=f"\n[{peer}] Capturer {state}")
            if state == "connected":
                self._print("-" * 70)
        else:
            with self.buffer_lock:
                self._emit_text_locked()
            self._event("unknown", json.dumps(event), color="yellow",
                        console=f"  {timestamp} | UNKNOWN: {json.dumps(event)}")

    # ── Typed-text reconstruction ───────────────────────────────────────
    @staticmethod
    def _parse_modifiers(raw):
        mods = set()
        if not raw:
            return mods
        for tok in raw.strip("[]").split(","):
            tok = tok.strip().upper()
            if not tok:
                continue
            if "CTRL" in tok:
                mods.add("CTRL")
            elif "ALT" in tok:
                mods.add("ALT")
            elif "WIN" in tok:
                mods.add("WIN")
            elif "SHIFT" in tok:
                mods.add("SHIFT")
        return mods

    def _chord_base(self, key, vk):
        if key and len(key) > 1:
            return key
        try:
            v = int(vk)
            if 65 <= v <= 90 or 48 <= v <= 57:
                return chr(v)
        except (TypeError, ValueError):
            v = None
        if key and len(key) == 1 and key.isprintable() and ord(key) >= 32:
            return key
        if v is not None:
            return f"0x{v:02X}"
        return key or "?"

    def _feed_key(self, props):
        key = props.get("key", "")
        vk = props.get("vk", "")
        mods = self._parse_modifiers(props.get("modifiers", ""))
        chord = mods & {"CTRL", "ALT", "WIN"}

        with self.buffer_lock:
            self.last_key_time = time.time()

            if chord:
                self._emit_text_locked()
                order = [m for m in ("CTRL", "ALT", "WIN", "SHIFT") if m in mods]
                label = "+".join(
                    {"CTRL": "Ctrl", "ALT": "Alt", "WIN": "Win",
                     "SHIFT": "Shift"}[m] for m in order
                )
                base = self._chord_base(key, vk)
                combo = f"{label}+{base}"
                self._event("chord", combo, color="magenta",
                            console=f"  {self._now()} | [{combo}]")
                return

            name = (key or "").upper()
            if name == "SPACE":
                self.text_buffer.append(" ")
            elif name == "TAB":
                self.text_buffer.append("\t")
            elif name == "ENTER":
                self._emit_text_locked(newline=True)
            elif name == "BACKSPACE":
                if self.text_buffer:
                    self.text_buffer.pop()
            elif len(key) == 1 and key.isprintable():
                self.text_buffer.append(key)
            else:
                self._emit_text_locked()
                if key:
                    self._event("key", key, color="blue",
                                console=f"  {self._now()} | <{key}>")

    def _emit_text_locked(self, newline=False, prefix=""):
        if not self.text_buffer:
            return
        text = "".join(self.text_buffer)
        self.text_buffer = []
        if not text:
            return
        display = text.replace("\t", "\\t")
        kind = "line" if newline else "typed"
        self.lines_typed += 1
        self._event(kind, prefix + display, color="green",
                    console=f'  {self._now()} | {prefix}{kind}: "{display}"')

    def _idle_flusher(self):
        while self.running:
            time.sleep(0.3)
            with self.buffer_lock:
                if (self.text_buffer
                        and (time.time() - self.last_key_time) >= IDLE_FLUSH_SEC):
                    self._emit_text_locked()

    def _display_clipboard_event(self, props, timestamp):
        content = props.get("content", "")
        length = props.get("length", "0")
        display_content = content
        if len(display_content) > 60:
            display_content = display_content[:57] + "..."
        display_content = display_content.replace("\n", "\\n").replace("\r", "\\r")
        self._event("clipboard", display_content, color="cyan", length=length,
                    console=f'  {timestamp} | CLIPBOARD [{length} chars] "{display_content}"')
        self.clipboard_updates += 1

    # ── Output: console + browser fan-out ───────────────────────────────
    def _event(self, kind, text, color="white", length=None, console=None):
        """Emit one event to the console and to any browser subscribers."""
        self._print(console if console is not None else text, color=color)
        rec = {"t": self._now(), "kind": kind, "text": text, "color": color}
        if length is not None:
            rec["length"] = length
        with self.hist_lock:
            self.history.append(rec)
        with self.sub_lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(rec)
            except queue.Full:
                pass

    def _subscribe(self, q):
        with self.sub_lock:
            self.subscribers.append(q)

    def _unsubscribe(self, q):
        with self.sub_lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def _history_snapshot(self):
        with self.hist_lock:
            return list(self.history)

    def _now(self):
        """Timestamp to display.

        Prefer the clock of the machine that did the capturing. The two can
        sit in different time zones -- a Pi on UTC feeding a PC on UTC+4 --
        and mixing them put two different wall times in one log. The
        capturer's own time is also the more accurate one, since events are
        batched and arrive a little after the key was actually pressed.
        """
        return self.src_time or datetime.now().strftime("%H:%M:%S")

    def _print(self, text="", color="white"):
        colors = {
            "green": "\033[92m", "blue": "\033[94m", "cyan": "\033[96m",
            "yellow": "\033[93m", "magenta": "\033[95m", "red": "\033[91m",
            "white": "\033[0m",
        }
        code = colors.get(color, "")
        line = f"{code}{text}\033[0m\n"
        with self.print_lock:
            try:
                sys.stdout.write(line)
            except UnicodeEncodeError:
                # Legacy (non-UTF-8) console: don't let an un-encodable
                # character crash the printer thread — drop to bytes with
                # replacement instead.
                enc = sys.stdout.encoding or "utf-8"
                sys.stdout.buffer.write(line.encode(enc, "replace"))
            sys.stdout.flush()

    def _shutdown(self):
        with self.buffer_lock:
            self._emit_text_locked(prefix="[end] ")
        elapsed = (datetime.now() - self.start_time).total_seconds()
        self._print()
        self._print("=" * 70)
        self._print(f"  Total events received: {self.event_count}")
        self._print(f"  Key presses:           {self.key_events}")
        self._print(f"  Text lines shown:      {self.lines_typed}")
        self._print(f"  Clipboard updates:     {self.clipboard_updates}")
        self._print(f"  Duration:              {elapsed:.1f}s")
        self._print("=" * 70)
        if self.httpd:
            try:
                self.httpd.server_close()
            except Exception:
                pass
        self._print("Server closed.")


if __name__ == "__main__":
    # Prefer UTF-8 for the console view so typed/clipboard Unicode shows
    # correctly; replace anything the target console truly can't render.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description="Keyboard & clipboard listener: one HTTP port serves the "
                    "capturer's POSTs and the live browser view.")
    ap.add_argument("--host", default=HOST,
                    help=f"address to bind (default {HOST}; use 0.0.0.0 to "
                         f"accept from the network)")
    ap.add_argument("--port", type=int, default=PORT,
                    help=f"port for both ingest and the browser view "
                         f"(default {PORT})")
    ap.add_argument("--token", default=os.environ.get("KEYEXP_TOKEN"),
                    help="shared secret the capturer must send and the browser "
                         "must pass as ?token=... Defaults to $KEYEXP_TOKEN. "
                         "Required when binding a non-loopback address.")
    ap.add_argument("--insecure", action="store_true",
                    help="allow a non-loopback bind with no token (anyone who "
                         "can reach the port then reads every keystroke)")
    args = ap.parse_args()
    if not 1 <= args.port <= 65535:
        ap.error("--port must be between 1 and 65535")

    # Fail closed. Binding off-loopback publishes keystrokes to the network,
    # so it takes either a token or an explicit acknowledgement.
    if args.host not in LOOPBACK and not args.token and not args.insecure:
        ap.error(
            f"binding {args.host} exposes every captured keystroke to the "
            f"network.\n  Pass --token <secret> (or set KEYEXP_TOKEN), and "
            f"give capture.ps1 the same -Token.\n  Generate one with:  "
            f"python -c \"import secrets; print(secrets.token_urlsafe(24))\""
            f"\n  Use --insecure only if you really want it open.")

    KeyboardListener(host=args.host, port=args.port,
                     token=args.token).start()
