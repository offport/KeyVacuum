# KeyVacuum

A keystroke and clipboard capturer for Windows that sends everything it sees to a
small Python listener, which prints it as readable text and serves a live web view.

Two programs, one port, no dependencies.

![How KeyVacuum works](docs/architecture.svg)

The name is the whole idea: it vacuums up what you type and dumps it somewhere
readable. It reassembles keystrokes into actual sentences rather than spraying
`[A][B][C]` at you, which is what makes the output worth looking at.

---

## What it actually gives you

Raw keystrokes are miserable to read, so the listener does the boring work:

- **Typed text is reassembled into lines.** A line flushes on Enter, when a
  navigation key interrupts, or after 1.5 seconds of quiet.
- **Backspace actually deletes.** The buffer is edited, not annotated.
- **Shortcuts are recognised as shortcuts.** `Ctrl+C` shows as `[Ctrl+C]`, not as
  four separate modifier events.
- **Clipboard changes appear inline**, with their length, in the right order.
- **Modifier-only noise can be hidden** with a checkbox.

A session looks like this in the console:

```
======================================================================
  Python Keyboard & Clipboard Listener
  Browser view:       http://127.0.0.1:8030
  Capturer posts to:  http://127.0.0.1:8030/ingest
  Token:              none (fine on loopback only)
  Waiting for PowerShell capturer to connect...
======================================================================

[127.0.0.1] Capturer connected
----------------------------------------------------------------------
  09:14:22.118 | line: "select * from users where id = 42"
  09:14:24.903 | [Ctrl+C]
  09:14:25.044 | CLIPBOARD [33 chars] "select * from users where id = 42"
  09:14:31.627 | typed: "and then I got distracted"
  09:14:38.200 | <ESC>
```

The browser view is the same stream with filters, a search box and auto-scroll.
It replays the last 500 events when you open it, so you can start watching late.

---

## Quick start

You need two windows. Start the listener first; the capturer exits immediately
if nothing is listening.

**Window 1 — the listener**

```
python listener.py
```

**Window 2 — the capturer**

```
.\capture.ps1
```

**Browser (optional)**

```
http://127.0.0.1:8030
```

That is the entire setup. Both sides default to `127.0.0.1:8030`, so with
everything on one machine there is nothing to configure.

While it runs: **ScrollLock** pauses and resumes capture, **Ctrl+C** stops either
side and prints a summary.

---

## One port, not two

An earlier design used a raw TCP socket for events and a separate HTTP port for
the web view — two protocols, two ports, two things to get wrong. Now everything
is HTTP on a single port:

| Endpoint | Method | What it is |
|---|---|---|
| `/ingest` | POST | the capturer posts batches of newline-delimited JSON |
| `/` | GET | the live view |
| `/events` | GET | the Server-Sent Events stream the page reads |

Events are queued and posted in batches (every 120 ms, or as soon as 200 pile up)
over one keep-alive connection, so a burst of typing costs about a millisecond.
A long-lived `/events` stream gets its own thread and never blocks an incoming
POST, which is what makes one port enough.

If the listener disappears mid-run, the capturer keeps queueing instead of losing
events, backs off its retries, and flushes the backlog when the listener returns.

---

## Running the two halves on different machines

The listener does not have to be on the same box — put it on a Pi, a spare laptop,
a VM, whatever.

**A token is required off loopback.** The listener refuses to bind a non-loopback
address without one, because anything that can reach that port could otherwise
read every keystroke. Generate one:

```
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

On the machine running Python:

```
python listener.py --host 0.0.0.0 --port 8030 --token YOUR_TOKEN
```

It prints the exact command to run on the other side, with its own address filled
in. On the Windows machine:

```
.\capture.ps1 <listener-ip> 8030 -Token YOUR_TOKEN
```

And in a browser — the token goes in the URL once, then rides in a cookie:

```
http://<listener-ip>:8030/?token=YOUR_TOKEN
```

Both sides also read the token from the `KEYEXP_TOKEN` environment variable, which
keeps it out of your shell history.

Every displayed timestamp comes from the **capturing** machine, so a listener in a
different time zone still produces one consistent clock instead of two interleaved
ones.

---

## Options

`capture.ps1` — the first two are positional, so `.\capture.ps1 192.168.1.50 8030`
works, and so does `.\capture.ps1 192.168.1.50:8030`.

| Parameter | Default | Notes |
|---|---|---|
| `-ServerHost` | `127.0.0.1` | position 0. Accepts `host:port`. Aliases `-IP`, `-Address`, `-Server` |
| `-ServerPort` | `8030` | position 1. Alias `-Port` |
| `-Token` | `$env:KEYEXP_TOKEN` | required when the listener is on another machine |
| `-BatchMs` | `120` | how often queued events are posted |
| `-ConnectTimeoutMs` | `5000` | without this a wrong IP hangs for ~21 s |
| `-PostTimeoutMs` | `5000` | per-POST timeout |
| `-KeyPollMs` | `15` | keyboard poll interval |
| `-ClipPollMs` | `500` | clipboard poll interval |

`Get-Help .\capture.ps1 -Full` has the rest.

`listener.py` takes `--host`, `--port`, `--token` and `--insecure`
(`--insecure` allows a non-loopback bind with no token — it means what it says).

IPv6 literals are passed through untouched, so `::1` and `fe80::1` are never split
on a colon. Give the port separately for those: `.\capture.ps1 ::1 -Port 8030`.

---

## Requirements

- **Windows** for the capturer. It uses `GetAsyncKeyState` through P/Invoke, so it
  captures globally across every window. Works in Windows PowerShell 5.1 and
  PowerShell 7. No admin rights needed.
- **Python 3.7+** for the listener, standard library only. Runs on anything —
  Windows, Linux, a Raspberry Pi.
- No pip install, no venv, no build step, no `node_modules`.

---

## Things you should know before using it

This is a keylogger. It is a perfectly ordinary thing to run on your own machine —
for debugging input handling, checking what a macro really sends, keeping a record
of what you typed before a crash ate it — and a deeply unwelcome thing to run on
anyone else's. Use it on machines you own or administer.

Some specifics worth stating plainly:

- **Traffic is unencrypted HTTP.** The token stops strangers connecting; it does
  not stop anyone who can capture packets from reading your keystrokes *and the
  token*. Across an untrusted network, tunnel it over SSH and keep the listener on
  loopback:

  ```
  ssh -N -L 8030:127.0.0.1:8030 user@listener-host
  ```

  Then point the capturer at `127.0.0.1` and skip the token entirely.

- **Nothing is written to disk.** Events live in memory and in whatever your
  terminal scrollback keeps. Close the window and they are gone.

- **While the listener is unreachable, the capturer stutters.** Each retry blocks
  its poll loop for a couple of seconds, so fast keystrokes in that window can be
  missed. Backoff limits how often that happens.

- **`/ingest` requires an `X-Capture` header** even with no token, so a random web
  page cannot quietly POST junk into a listener on your loopback.

---

## Layout

```
KeyVacuum/
├── capture.ps1    # Windows: reads keyboard + clipboard, POSTs batches
├── listener.py    # anywhere: receives, reassembles, prints, serves the view
└── README.md
```

Two files. That is the whole program.
