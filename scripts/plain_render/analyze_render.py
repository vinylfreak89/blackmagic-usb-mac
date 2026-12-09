#!/usr/bin/env python3
"""analyze_render.py CAPTURE.mov.raw.tpc --work DIR [--sidecar CSV] [--report FILE.json]

Says what the plain render would show at every stretch of a capture where something went wrong, without rendering it:
where it fills blue (no-signal fill), where it repeats a frame, and which wrong-length units it puts back or declines.

The sidecar only says what arrived. What the render shows depends on decisions made while rendering (whether unit_repair
can put a unit back, where each frame lands on the audio clock, whether a gap holds only the Shuttle's own no-signal
units), so nothing here predicts them: each stretch's bytes are copied out of the capture and run through plain_render.sh
itself with PLAIN_RENDER_NO_ENCODE=1 (the same replay, settings, relay and lost-unit list, no encoder), and its logs are read.

  1. The sidecar (CSV, default NAME.mov.registration.csv beside the capture; a live sidecar still being written is read up
     to its last whole row) names the damaged rows: anything not published as a whole picture unit, ring drops, and audio
     steps. Rows closer than GAP rows make one stretch; each stretch gets LEAD rows of picture on both sides (GAP is 2.5
     LEAD, so no two stretches share a window, with the LEAD/4 rows a window may reach past its own).
  2. A run of more than SKIP rows that can carry no picture (no-signal or other-format units, host loss) is not copied: the
     relay has no frame to place there and holds across at most 15 empty slots, so all of it is fill. Its edges are run like
     any stretch, ending inside the run (SKIP >= 2 LEAD); the blue between them runs from the last frame the window before
     it placed to the first the window after it placed (so units beside the run that the render declines are counted). A
     run with no picture after it ends the render there; one with none before it is before the render's start. SKIP only
     saves reading; it changes no answer.
  3. Each window of the capture is found from the sidecar's rows per byte and checked by replaying it: the replay's
     observations are matched to the sidecar's (the method capture_truncate uses), and the window is re-aimed until it
     covers the stretch with its lead-in. On a capture still being recorded, a stretch whose window is not written yet is
     reported as pending.
  4. Times are render times: the audio clock (the sidecar's counter_extended x 8008 ticks less audio_residual_ticks) from
     the render's first placed frame, found by replaying the capture's first rows from byte 0 as the render does. A relay
     slot in a window is timed from the nearest frame placed at or before it whose unit the sidecar times.
The first picture line is set to 21,284 for these runs: it only chooses the crop, never a fill, hold or repair.
Prints the report and writes it as JSON with --report. Exit 0 when every stretch was analysed (pending ones included);
1 when a window could not be analysed (named in the report); 2 on a refusal before any analysis.
"""
import argparse, csv, json, os, re, resource, shutil, signal, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__)); REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, 'experiments')); sys.path.insert(0, os.path.join(REPO, 'scripts'))
import tpc_slice as ts
import capture_truncate as ct           # where / read_rows / obs / copy_window / record_ends / hms: one copy of each

TICKS, SLOT = 240000, 8008               # audio-clock ticks per second, and per frame slot (1001/30000 s)
LEAD = int(os.environ.get('ANALYZE_RENDER_LEAD', 150))   # rows of picture on each side of a stretch (~5 s): the replay and relay settle
GAP = 2 * LEAD + LEAD // 2               # rows: damaged rows closer than this make one stretch, so windows never overlap
                                         # (each may reach LEAD/4 rows past its own: analyse_window)
SKIP = int(os.environ.get('ANALYZE_RENDER_SKIP', 900))   # rows: a longer run that can carry no picture is not copied (~30 s)
# (the two environment variables are for the test's small synthetic capture only)
MAX_RSS = 3 << 30                        # bytes: the report stops rather than grow past this
FRAMELESS = ('Complete', 'Hole', 'RingFullTail')   # with published 0: no-signal / other format, or bytes the host lost
COLS = ('ordinal', 'epoch', 'observed_counter', 'counter_extended', 'published', 'drop_reason', 'audio_residual_ticks',
        'preceding_ring_drops', 'audio_step_samples')

# unit_repair's reasons for declining (src/frameserver/unit_repair.h), in a few words
DECLINED = {'no-fill': 'nothing marks where its error is', 'too-much-lost': 'too much picture lost', 'second-event': 'more than one error',
            'grid': 'its parts do not line up', 'no-source': 'nothing to rebuild from', 'check': 'failed its check',
            'delta-range': 'too far from a whole unit', 'marker': 'marker problem', 'not-a-unit': 'not a picture unit'}

class Refused(Exception): pass
def say(m): print(time.strftime('%H:%M:%S ') + m, flush=True)

def rss_check():
    if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > MAX_RSS:        # bytes on macOS
        raise Refused('memory use passed %d GB' % (MAX_RSS >> 30))

class Sidecar:
    """the sidecar's rows, the columns COLS only (ct.obs / ct.where / ct.audio_times read .f by position: COLS starts with
    capture_truncate's own seven). A row without its newline (a live sidecar mid-write) is not read."""
    def __init__(self, path):
        self.f = []; hdr = None
        with open(path, newline='') as fh:
            for line in fh:
                if not line.endswith('\n'): break
                if line.startswith('#'): continue
                r = next(csv.reader([line]))
                if hdr is None:
                    miss = [c for c in COLS if c not in r]
                    if miss: raise Refused('the sidecar has no %s column' % ', '.join(miss))
                    ix = [r.index(c) for c in COLS]; hdr = r; continue
                if len(r) != len(hdr): raise Refused('sidecar row %d has %d fields, the header %d' % (len(self.f) + 1, len(r), len(hdr)))
                self.f.append(tuple(r[k] for k in ix))
                if len(self.f) % 20000 == 0: rss_check()
        if hdr is None: raise Refused('the sidecar has no header')
    def get(self, i, col): return self.f[i][COLS.index(col)]

def damaged(f):
    return (f[4] != '1' or f[5] not in ('None', '') or f[7] not in ('', '0') or f[8] not in ('', '0'))
def frameless(f): return f[4] == '0' and f[5] in FRAMELESS

def label(f):
    """what arrived, in the Histogram tab's words"""
    if f[5] in ('Short', 'ShortShown', 'Unframed', 'OtherShown'): return 'wrong length (%s)' % f[5]
    if f[5] == 'Complete' and f[4] == '0': return 'no picture (no-signal or other format)'
    if f[5] in ('Hole', 'RingFullTail'): return 'lost by the Mac (%s)' % f[5]
    if f[5] in ('PoolFull', 'PublisherFull'): return 'dropped live, in the capture (%s)' % f[5]
    return None

def stretches(sc, live):
    """[(first, last)] damaged row ranges, rows closer than GAP joined. A finished recording's last row, the unit its stop
    cut short ('Unframed'), is not damage: every recording ends with one."""
    out = []
    for i, f in enumerate(sc.f):
        if not damaged(f) or (not live and i == len(sc.f) - 1 and f[5] == 'Unframed'): continue
        if out and i - out[-1][1] <= GAP: out[-1][1] = i
        else: out.append([i, i])
    return [tuple(x) for x in out]

def pieces(sc, a, b, n):
    """the windows (row ranges) that stretch a..b needs, and the frameless runs between them not copied: ([(lo, hi)], [(s, e)])"""
    lo, hi = max(0, a - LEAD), min(n - 1, b + LEAD)
    wins, skips = [], []; start = lo; i = a
    while i <= b:
        if frameless(sc.f[i]):
            j = i
            while j + 1 <= b and frameless(sc.f[j + 1]): j += 1
            if j - i + 1 > SKIP:
                # the windows on either side end LEAD rows inside the run (SKIP >= 2 LEAD), so neither places a frame from
                # beyond it: a window reaching past the run would see its far side and report its fill again
                wins.append((start, i + LEAD)); skips.append((i, j)); start = j - LEAD
            i = j + 1
        else: i += 1
    wins.append((start, hi))
    return wins, skips

class Times:
    """render time of sidecar rows: the audio clock from the first picture unit"""
    def __init__(self, sc):
        self.at = ct.audio_times(sc)                      # [(row, ticks)]
        if len(self.at) < 2: raise Refused('the sidecar has fewer than two picture units with an audio time')
        self.a0 = self.at[0][1]; self.rows = [r for r, _ in self.at]
        self.by_ce = {int(sc.get(r, 'counter_extended')): t for r, t in self.at}
    def before(self, i):
        """(row, ticks) of the last timed row at or before row i, or None"""
        import bisect
        k = bisect.bisect_right(self.rows, i) - 1
        return self.at[k] if k >= 0 else None
    def after(self, i):
        import bisect
        k = bisect.bisect_left(self.rows, i)
        return self.at[k] if k < len(self.at) else None
    def sec(self, ticks): return (ticks - self.a0) / TICKS

def clock(s):
    s = max(0.0, s); h = int(s // 3600); m = int(s % 3600 // 60)
    return ('%d:%02d:%05.2f' % (h, m, s - h * 3600 - m * 60)) if h else ('%d:%05.2f' % (m, s - m * 60))

# ------------------------------------------------------------------ one window through plain_render.sh
def run_window(src, sc_path, a, b, wd):
    """copy bytes a..b (record-aligned at a) of src into wd, run plain_render.sh on it with no encoder; returns the work
    folder's paths, or raises with the reason"""
    if os.path.exists(wd): shutil.rmtree(wd)
    os.makedirs(wd); win = os.path.join(wd, 'window.tpc'); pw = os.path.join(wd, 'render')
    try:
        ct.copy_window(src, a, b, win)
        ends = ct.record_ends(win)
        if not ends: raise Refused('the window holds no whole record')
        os.truncate(win, ends[-1])
        dlog = os.path.join(wd, 'decisions.csv')
        env = dict(os.environ, PLAIN_RENDER_NO_ENCODE='1', PLAIN_RENDER_SIDECAR=sc_path, PLAIN_RENDER_FIRST_LINE='21,284',
                   PLAIN_RENDER_DECISION_LOG=dlog, PLAIN_RENDER_CHECKED_READ='0')
        # its own process group: on a timeout the replay, relays and readers under it go too, not only bash
        p = subprocess.Popen(['/bin/bash', os.path.join(HERE, 'plain_render.sh'), win, '/dev/null', pw], env=env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        try: text = p.communicate(timeout=3600)[0]
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL); p.communicate(); raise
        open(os.path.join(wd, 'plain_render.log'), 'w').write(text)
    finally:                                              # the window's bytes never outlive their replay
        for x in (win, os.path.join(pw, 'v.fifo'), os.path.join(pw, 'a.fifo'), os.path.join(pw, 'a.s24')):
            try: os.remove(x)
            except FileNotFoundError: pass
    if p.returncode != 0 or 'ALL DONE' not in text:
        raise Refused('plain_render.sh failed on the window (exit %d): %s' % (p.returncode, text.strip()[-400:]))
    return dlog, pw

def analyse_window(src, size, sc, sc_path, lo, hi, per, wd, live_end=False):
    """run the window covering sidecar rows lo..hi; returns (cover, dlog, pw) or raises. Pending when not yet recorded."""
    a = int(max(0, lo) * per)
    for attempt in range(5):
        try:
            with open(src, 'rb') as fh: a = ts.find_boundary(fh, max(0, min(a, size - (1 << 20))))
        except SystemExit as e: raise Refused('no record boundary near byte %d: %s' % (a, e))
        b = min(size, a + int((hi - lo + 1) * per) + (2 << 20))
        say('window for sidecar rows %d-%d: bytes %d-%d (%.0f MB), try %d' % (lo, hi, a, b, (b - a) / 1e6, attempt + 1))
        dlog, pw = run_window(src, sc_path, a, b, wd)
        rows = ct.read_rows(dlog)
        cov = ct.where(rows, sc, (lo + hi) // 2)
        if cov is None: raise Refused('the window\'s replay matches no run of the sidecar near rows %d-%d' % (lo, hi))
        off = cov[0]                                       # sidecar row - window row, at the first match
        cov = (max(0, cov[0]), min(len(sc.f) - 1, cov[1] - 1))   # where() gives the end row plus one
        # the capture's first bytes and its last cannot be widened past: a window starting at byte 0 covers the start (the
        # replay's first rows differ while its parser finds the stream), one ending at the capture's end covers the end
        ok_lo = a == 0 or cov[0] <= (lo + LEAD // 2 if lo > 0 else 0)
        ok_hi = (b >= size and not live_end) or cov[1] >= (hi - LEAD // 2 if hi < len(sc.f) - 1 else hi)
        # nor reach more than LEAD/4 rows past its rows on either side: past a run that is not copied it would report what
        # the window beyond reports
        over = (a > 0 and cov[0] < lo - LEAD // 4) or (b < size and cov[1] > hi + LEAD // 4)
        if ok_lo and ok_hi and not over: return cov, dlog, pw, (rows, off)
        if b >= size and live_end and not ok_hi: raise Pending('rows %d-%d are not all in the capture yet' % (lo, hi))
        scale = (b - a) / max(1, cov[1] - cov[0])            # bytes per row as measured in this window
        say('the window covers sidecar rows %d-%d; aiming again' % cov)
        a = max(0, a + int((lo - cov[0]) * scale)); per = scale
    raise Refused('could not get a window covering just rows %d-%d (with LEAD/4 rows of slack) after 5 tries' % (lo, hi))

class Pending(Exception): pass

def frame_clock(sc, tm, matched, pw):
    """(schedule.json, f, frames) for a window: f(window ticks) -> sidecar audio ticks, from the nearest frame placed at or
    before it whose unit the sidecar times; frames: the sidecar ticks of the frames it placed with an audio time, in order.
    The window's counters are its own replay's extension (from its own start, and bumped where the parser met a repeated
    counter), so each is matched to the sidecar's through the rows the window's replay and the sidecar agree on (the same
    16-bit counter and kind at the aligned row, within a few rows); its audio clock can differ from the sidecar's by a
    constant until its first audio break, so every frame is timed from a matched one."""
    rows, off = matched
    fl = [r for r, _ in rows]; to_sc = {}
    for j, f in enumerate(fl):
        if not f[3]: continue
        want = ct.obs(fl, j)
        for d in (0, -1, 1, -2, 2, -3, 3):
            i = j + off + d
            if 0 <= i < len(sc.f) and sc.get(i, 'counter_extended') and ct.obs(sc, i) == want:
                to_sc[int(f[3])] = int(sc.get(i, 'counter_extended')); break
    sched = json.load(open(os.path.join(pw, 'schedule.json')))
    vs = []
    for line in open(os.path.join(pw, 'timing.csv')):
        if line.startswith('V,'):
            p = line.rstrip('\n').split(',')
            if p[7] == '1': vs.append((int(p[1]), int(p[8])))
    if not vs: raise Refused('the window placed no frame with an audio time')
    anchors = sorted((pts, tm.by_ce[to_sc[c]]) for c, pts in vs if c in to_sc and to_sc[c] in tm.by_ce)
    if not anchors: raise Refused('no frame of the window matches a timed sidecar unit')
    keys = [x for x, _ in anchors]
    def f(wticks):
        import bisect
        k = max(0, bisect.bisect_right(keys, wticks) - 1)
        x, t = anchors[k]
        return t + (wticks - x)
    return sched, f, sorted(f(pts) for _, pts in vs)

def window_result(sc, tm, matched, pw, lo, hi):
    """what the relay did in a window, in render time: its fill and hold runs inside the stretch rows lo..hi, every
    single-slot hold and repair of the window (a window holds no damaged unit of another stretch: GAP is 2.5 LEAD), and
    its first and last placed frames (sidecar ticks)"""
    sched, clk, frames = frame_clock(sc, tm, matched, pw)
    t_lo = tm.before(lo); t_hi = tm.after(hi)
    core = (tm.sec(t_lo[1]) if t_lo else -1e9, tm.sec(t_hi[1]) if t_hi else 1e9)
    def runs(name):
        out = []
        for s, n in sched.get(name, []):
            st = tm.sec(clk(sched['a0_ticks'] + s * SLOT))
            if core[0] - 0.5 <= st <= core[1] + 0.5: out.append(dict(at=round(st, 3), slots=n, seconds=round(n * SLOT / TICKS, 3)))
        return out
    repairs = {}
    for line in open(os.path.join(pw, '..', 'plain_render.log')):
        mm = re.match(r'repair: counter (\d+) \((\d+)\) delta ([+-]\d+) ([\w-]+):', line)
        if mm: repairs[mm.group(4)] = repairs.get(mm.group(4), 0) + 1
    return dict(fill=runs('fill_runs'), lock_holds=runs('lock_runs'), held_single=sched.get('held', 0), repairs=repairs,
                first=frames[0], last=frames[-1])

def render_origin(src, size, sc, scl, tm, per, work):
    """the render's 0:00 in sidecar audio ticks: its first placed frame. The capture is replayed from byte 0, exactly as the
    render starts, to LEAD rows past its first timed picture unit (a capture can open with no picture for any length)."""
    wd = os.path.join(work, 'origin')
    cov, dlog, pw, matched = analyse_window(src, size, sc, scl, 0, min(len(sc.f) - 1, tm.at[0][0] + LEAD), per, wd)
    sched, clk, _ = frame_clock(sc, tm, matched, pw)
    t = clk(sched['a0_ticks']); shutil.rmtree(wd, ignore_errors=True)
    return t

# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('capture'); ap.add_argument('--work', required=True); ap.add_argument('--sidecar'); ap.add_argument('--report')
    o = ap.parse_args()
    try: report = analyse(o)
    except Refused as e: print('REFUSED: %s' % e, flush=True); sys.exit(2)
    if o.report:
        tmp = o.report + '.new'; json.dump(report, open(tmp, 'w'), indent=1); os.replace(tmp, o.report)
    print_report(report)
    sys.exit(1 if report['failed'] else 0)

def analyse(o):
    if SKIP < 2 * LEAD: raise Refused('SKIP (%d) must be at least twice LEAD (%d)' % (SKIP, LEAD))
    src = o.capture
    if not src.endswith('.mov.raw.tpc') or not os.path.isfile(src): raise Refused('%s is not a capture (NAME.mov.raw.tpc)' % src)
    scp = o.sidecar or src[:-len('.raw.tpc')] + '.registration.csv'
    if not os.path.isfile(scp): raise Refused('no sidecar at %s' % scp)
    os.makedirs(o.work, exist_ok=True)
    size = os.path.getsize(src)                           # first: the sidecar copied after it is at least as far along
    scl = os.path.join(o.work, 'sidecar.csv')
    with open(scp, 'rb') as fi, open(scl, 'wb') as fo: shutil.copyfileobj(fi, fo, 8 << 20)
    data_end = None
    with open(scl, 'rb+') as fh:                          # a live sidecar: keep whole rows only
        fh.seek(0, 2); n = fh.tell(); back = min(n, 1 << 20); fh.seek(n - back); tail = fh.read()
        k = tail.rfind(b'\n')
        if k >= 0 and k != len(tail) - 1: fh.truncate(n - back + k + 1)
    sc = Sidecar(scl); n = len(sc.f); tm = Times(sc)
    live = '.partial-' in os.path.basename(scp)
    say('sidecar: %d rows%s; capture %.1f GB' % (n, ' (live, still being written)' if live else '', size / 1e9))
    per = size / n
    try: tm.a0 = render_origin(src, size, sc, scl, tm, per, o.work)
    except (Refused, OSError, subprocess.TimeoutExpired, ct.Refused, ValueError, KeyError, IndexError, Pending) as e:
        raise Refused('could not find the render\'s start (its first placed frame): %s' % e)
    say('the render starts %.3f s after the sidecar\'s first picture unit' % ((tm.a0 - tm.at[0][1]) / TICKS))
    out = dict(capture=os.path.basename(src), sidecar=os.path.basename(scp), live=live, rows=n,
               duration=round(tm.sec(tm.at[-1][1]), 3), tools=git_commit(), stretches=[], failed=0)
    for k, (a, b) in enumerate(stretches(sc, live)):
        rss_check()
        tb, ta = tm.before(a), tm.after(b)
        st = dict(first_row=a, last_row=b, start=round(tm.sec(tb[1]), 3) if tb else 0.0,
                  end=round(tm.sec(ta[1]), 3) if ta else None, arrived={}, audio_steps=[],
                  fill=[], lock_holds=[], held_single=0, repairs={}, notes=[])
        for f in sc.f[a:b + 1]:
            l = label(f)
            if l: st['arrived'][l] = st['arrived'].get(l, 0) + 1
            if f[7] not in ('', '0'): st['arrived']['ring drops'] = st['arrived'].get('ring drops', 0) + int(f[7])
            if f[8] not in ('', '0'): st['audio_steps'].append(int(f[8]))
        if tb is None: st['notes'].append('before the first picture unit: not in the render')
        wins, skips = pieces(sc, a, b, n); spans = []; edges = {}           # edges: window index -> (first, last) frame ticks
        drop = set()
        for k2, (s, e) in enumerate(skips):
            pb, pa = tm.before(s), tm.after(e)
            if pb and pa: spans.append((tm.sec(pb[1]), tm.sec(pa[1])))
            if pb is None: drop.add(k2)                    # nothing before the run: before the render's start
            if pa is None:                                 # nothing after it: the render ends at its last frame before it
                drop.add(k2 + 1)
                if not live: st['notes'].append('no picture from %s to the end of the capture: the render ends there' % clock(tm.sec(pb[1]) if pb else 0))
        for j, (lo, hi) in enumerate(wins):
            if j in drop: continue
            if live and hi >= n - 1 - LEAD // 2 and b + LEAD > n - 1:
                st['notes'].append('pending: the recording is still going past it'); st['pending'] = True; break
            wd = os.path.join(o.work, 'w%03d_%d' % (k, j))
            try:
                cov, dlog, pw, matched = analyse_window(src, size, sc, scl, lo, hi, per, wd, live)
                core_lo = a if j == 0 else skips[j - 1][1] + 1          # the stretch's rows this window answers for
                core_hi = b if j == len(wins) - 1 else skips[j][0] - 1
                r = window_result(sc, tm, matched, pw, core_lo, core_hi); edges[j] = (r['first'], r['last'])
                inside = lambda x: any(t0 < x['at'] < t1 for t0, t1 in spans)   # a run not copied is answered from the sidecar
                st['fill'] += [x for x in r['fill'] if not inside(x)]; st['lock_holds'] += [x for x in r['lock_holds'] if not inside(x)]
                st['held_single'] += r['held_single']
                for x, c in r['repairs'].items(): st['repairs'][x] = st['repairs'].get(x, 0) + c
                shutil.rmtree(wd, ignore_errors=True)       # its logs served; nothing in it is kept
            except Pending as e:
                st['notes'].append('pending: %s' % e); st['pending'] = True; shutil.rmtree(wd, ignore_errors=True); break
            except (Refused, OSError, subprocess.TimeoutExpired, ct.Refused, ValueError, KeyError, IndexError) as e:
                st['notes'].append('NOT ANALYSED: %s (logs kept in %s)' % (e, wd)); out['failed'] += 1; st['failed'] = True
        for k2, (s, e) in enumerate(skips):               # each run not copied: fill from the frame before it to the one after
            if k2 in drop or k2 + 1 in drop: continue
            if k2 in edges and k2 + 1 in edges: t1, t2, how = edges[k2][1], edges[k2 + 1][0], ''
            else:
                pb, pa = tm.before(s), tm.after(e); t1, t2, how = pb[1], pa[1], '; timed from the sidecar (a window beside it failed)'
            gap = round((t2 - t1) / SLOT) - 1
            st['fill'].append(dict(at=round(tm.sec(t1 + SLOT), 3), seconds=round(gap * SLOT / TICKS, 3), slots=gap,
                                   note='no picture arrived (%d units); not replayed%s' % (e - s + 1, how)))
        st['fill'].sort(key=lambda x: x['at']); st['lock_holds'].sort(key=lambda x: x['at'])
        out['stretches'].append(st)
        say('stretch %d of %s-%s: %s' % (k + 1, clock(st['start']), clock(st['end']) if st['end'] is not None else 'end', summary(st)))
    out['blue_seconds'] = round(sum(x['seconds'] for s in out['stretches'] for x in s['fill']), 3)
    out['blue_places'] = sum(len(s['fill']) for s in out['stretches'])
    return out

def git_commit():
    r = subprocess.run(['git', '-C', REPO, 'rev-parse', 'HEAD'], capture_output=True, text=True)
    if r.returncode == 0: return r.stdout.strip()
    try: return open(os.path.join(REPO, '.complete')).read().strip()      # a dashboard tools tree (git archive)
    except OSError: return None

def summary(st):
    if st.get('failed'): return 'NOT ANALYSED (see below)'
    if st.get('pending') and not st['fill']: return 'pending'
    parts = []
    if st['fill']: parts.append('BLUE %.2f s' % sum(x['seconds'] for x in st['fill']))
    else: parts.append('no blue')
    if st['lock_holds']: parts.append('%d frame repeats across lock loss (%.2f s)' % (len(st['lock_holds']), sum(x['seconds'] for x in st['lock_holds'])))
    if st['held_single']: parts.append('%d single frame repeat%s' % (st['held_single'], '' if st['held_single'] == 1 else 's'))
    ok = st['repairs'].get('ok', 0); bad = {k: v for k, v in st['repairs'].items() if k != 'ok'}
    if ok or bad: parts.append('%d wrong-length unit%s put back' % (ok, '' if ok == 1 else 's') + (', %d declined (%s)' % (sum(bad.values()), ', '.join('%s %d' % (DECLINED.get(k, k), v) for k, v in sorted(bad.items()))) if bad else ''))
    return ' · '.join(parts)

def print_report(r):
    print()
    print('RENDER ANALYSIS of %s%s' % (r['capture'][:-len('.mov.raw.tpc')], ' (still recording: up to %s)' % clock(r['duration']) if r['live'] else ''))
    print('%d stretch%s with problems; blue in %d place%s, %.2f s in all' % (
        len(r['stretches']), '' if len(r['stretches']) == 1 else 'es', r['blue_places'], '' if r['blue_places'] == 1 else 's', r['blue_seconds']))
    for st in r['stretches']:
        print()
        print('%s - %s   %s' % (clock(st['start']), clock(st['end']) if st['end'] is not None else 'end', summary(st)))
        arr = ', '.join('%s %d' % kv for kv in sorted(st['arrived'].items(), key=lambda kv: -kv[1]))
        if st['audio_steps']: arr += (', ' if arr else '') + 'audio step%s %s samples' % ('s' if len(st['audio_steps']) > 1 else '', ', '.join('%+d' % x for x in st['audio_steps']))
        print('    arrived: %s' % (arr or 'nothing unusual'))
        for x in st['fill']:
            print('    blue at %s for %.2f s (%d frames)%s' % (clock(x['at']), x['seconds'], x['slots'], ' - ' + x['note'] if x.get('note') else ''))
        for x in st['notes']: print('    %s' % x)
    print()
    print('Times are times in the render, to within a frame.')

if __name__ == '__main__': main()
