#!/usr/bin/env python3
"""encode_watch.py LOG PID -- ends the render's encoder once it has reported that its output failed.

ffmpeg logs "Task finished with error code" when its output (mux) task ends in error: from then on nothing more can be
written and the render has failed. ffmpeg normally exits a moment later, but when the error is the share refusing a write
its next write (the trailer, the close) can block for good: on 2026-12-11 the JuiceFS worker behind the share crashed and
was restarted, ffmpeg's write got EIO, and ffmpeg then sat for 90 minutes with the replay, relays and checked reader all
stopped behind it, the job still "running". So on that line this sends ffmpeg SIGTERM (SIGKILL if it is still there 10 s
later: a liveness backstop, never the signal), and the render fails at once with the error named.

Waits on events, never a polling interval: the log growing (kqueue on the file) and PID exiting (kqueue on the process).
Exits when PID exits. Prints what it did to stderr."""
import os, select, signal, sys, time

LOG, PID = sys.argv[1], int(sys.argv[2])
MARK = b'Task finished with error code'
kq = select.kqueue()
try: kq.control([select.kevent(PID, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)], 0)
except ProcessLookupError: sys.exit(0)                       # already gone
fd = None; seen = b''; killed_at = None
while True:
    if fd is None:
        try:
            fd = os.open(LOG, os.O_RDONLY)
            kq.control([select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                      select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND)], 0)
        except FileNotFoundError: fd = None
    if fd is not None and killed_at is None:
        while True:
            b = os.read(fd, 65536)
            if not b: break
            seen = (seen + b)[-65536:]
        if MARK in seen:
            line = seen[seen.index(MARK):].split(b'\n')[0].decode(errors='replace')
            print('encode_watch: ffmpeg reported its output failed (%s); ending it so the render fails now' % line, file=sys.stderr, flush=True)
            try: os.kill(PID, signal.SIGTERM)
            except ProcessLookupError: sys.exit(0)
            killed_at = time.monotonic()
    # the log's growth or the process's exit; without the log open yet, a 1 s ceiling looks for it again
    left = None if killed_at is None else max(0.0, killed_at + 10.0 - time.monotonic())
    evs = kq.control(None, 2, left if killed_at is not None else (None if fd is not None else 1.0))
    if any(e.filter == select.KQ_FILTER_PROC for e in evs): sys.exit(0)
    if killed_at is not None and time.monotonic() >= killed_at + 10.0:
        print('encode_watch: ffmpeg still running 10 s after SIGTERM; SIGKILL', file=sys.stderr, flush=True)
        try: os.kill(PID, signal.SIGKILL)
        except ProcessLookupError: pass
        sys.exit(0)
