#!/usr/bin/env python3
"""Tests analyze_render.py on a synthetic capture, against plain_render.sh run over the whole capture. No captured media.

The capture: N unit periods, audio and video packets interleaved as the device sends them. Three stretches carry the
Shuttle's no-signal (0x0800) units, numbered on their own, the audio running on, in six stretches (LEAD lowered to 20, SKIP
to 40): S (30 units) opens the capture, longer than LEAD, so the render's start is past the first window LEAD would give;
A (30) and D (20) are replayed and longer than the relay holds across, so blue; B (8) is held across the lock loss; C (60)
is longer than SKIP, so it is not copied and its blue runs from the frame before it to the frame after it; E (60) runs to
the end, so the render ends before it and nothing is blue there. Every period carries one audio resync. Its sidecar is its own replay, as the live
sidecar is the plugin's.

The answer is plain_render.sh itself on the whole capture (PLAIN_RENDER_NO_ENCODE=1: the same replay and relay, no encoder):
its schedule.json's fill and hold runs, at their slot times. analyze_render.py must report the same runs, at the same times
to within a frame, and the same number of single-slot holds. A live sidecar that stops inside C reports C as pending and
A and B as before. PLAIN_RENDER_NO_ENCODE=1 writes no output file and no partial.
    test_analyze_render.py      (builds nothing: uses src/frameserver/frameserver_replay, which must be built)"""
import importlib.util, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('fixture', root / 'src/unit_parser/tests/gen_unit_parser_capture.py')
fx = importlib.util.module_from_spec(spec); spec.loader.exec_module(fx)
REPLAY = root / 'src/frameserver/frameserver_replay'
PLAIN = root / 'scripts/plain_render/plain_render.sh'; TOOL = root / 'scripts/plain_render/analyze_render.py'
N = 500
NOSIG = [(0, 30), (85, 115), (170, 178), (235, 255), (315, 375), (440, 500)]   # [start, end): S, A, B, D, C, E
SLOT, TICKS = 8008, 240000
SAMPLES = [1602 if p % 5 in (0, 2, 4) else 1601 for p in range(N)]
START = [sum(SAMPLES[:p]) for p in range(N + 1)]
RASTER = bytes((128, 16)) * ((fx.UNIT_BYTES - fx.HEADER_BYTES) // 2)
ENV = dict(os.environ, ANALYZE_RENDER_LEAD='20', ANALYZE_RENDER_SKIP='40')

def nosig(p): return any(a <= p < b for a, b in NOSIG)
def header(counter, fmt): return b'\x00\x00\xff\xff' + counter.to_bytes(2, 'little') + fmt.to_bytes(2, 'little') + bytes(40)

def write_capture(path):
    video = [header(900 + p, 0x0800) if nosig(p) else header(p, 0xe801) for p in range(N)]
    vstream = b''.join(h + RASTER for h in video) + header(N, 0xe801)[:8]
    astream = b''.join(fx.resync(p) + b''.join(fx.pcm(START[p] + i) for i in range(SAMPLES[p])) for p in range(N))
    recs = []
    for ep, stream, size, per in ((fx.VIDEO, vstream, 15360, fx.UNIT_BYTES), (fx.AUDIO, astream, 2048, len(astream) / N)):
        for o in range(0, len(stream), size): recs.append(((o + size) / per, ep, stream[o:o + size]))
    recs.sort(key=lambda r: (r[0], r[1]))
    seq = {fx.VIDEO: 0, fx.AUDIO: 0}
    with open(path, 'wb') as out:
        for _, ep, payload in recs:
            out.write(fx.record(fx.DATA, ep, 0, seq[ep], 0, len(payload) if ep == fx.AUDIO else 15360, payload)); seq[ep] += 1

def run(cmd, env=None, ok=(0,)):
    r = subprocess.run([str(x) for x in cmd], env=env or os.environ, capture_output=True, text=True, timeout=1800)
    assert r.returncode in ok, (cmd, r.returncode, r.stdout[-2000:], r.stderr[-2000:])
    return r

def runs(sched, name): return [(round(s * SLOT / TICKS, 3), n) for s, n in sched[name]]

def same_runs(got, want, what):
    assert len(got) == len(want), (what, got, want)
    for (gt, gn), (wt, wn) in zip(sorted(got), sorted(want)):
        assert gn == wn and abs(gt - wt) <= SLOT / TICKS + 1e-6, (what, got, want)

assert REPLAY.exists(), 'build %s first' % REPLAY
with tempfile.TemporaryDirectory(prefix='analyze-render-test-', dir='/private/tmp') as d:
    d = Path(d); cap = d / 'synth.mov.raw.tpc'; sc = d / 'synth.mov.registration.csv'
    write_capture(cap)
    run([REPLAY, cap, sc, '--offline', '--pool', '32'], env=dict(os.environ, FS_REGISTRATION_OFF='1', FS_HRETIME='0', FS_SHOW_PARTIAL='1', FS_REPAIR='1'))

    # the answer: plain_render.sh over the whole capture, no encoder; it must not write an output or a partial
    out = d / 'out.mov'; pw = d / 'whole'
    r = run(['/bin/bash', PLAIN, cap, out, pw], env=dict(os.environ, PLAIN_RENDER_NO_ENCODE='1', PLAIN_RENDER_FIRST_LINE='21,284'))
    assert 'ALL DONE' in r.stdout and not out.exists() and not (d / '.out.partial.mov').exists(), r.stdout[-800:]
    want = json.load(open(pw / 'schedule.json'))
    wf, wl = runs(want, 'fill_runs'), runs(want, 'lock_runs')
    assert [n for _, n in wf] == [30, 20, 60] and [n for _, n in wl] == [8], (wf, wl)    # the fixture does what it is meant to

    # the whole capture
    r = run([sys.executable, TOOL, cap, '--work', d / 'w1', '--report', d / 'r1.json'], env=ENV)
    rep = json.load(open(d / 'r1.json'))
    assert rep['failed'] == 0 and len(rep['stretches']) == 6, r.stdout[-3000:]
    got_f = [(x['at'], x['slots']) for s in rep['stretches'] for x in s['fill']]
    got_l = [(x['at'], x['slots']) for s in rep['stretches'] for x in s['lock_holds']]
    same_runs(got_f, wf, 'fill'); same_runs(got_l, wl, 'lock-loss holds')
    assert sum(s['held_single'] for s in rep['stretches']) == want['held'], (rep, want['held'])
    skipped = [any('not replayed' in x.get('note', '') for x in s['fill']) for s in rep['stretches']]
    assert skipped == [False, False, False, False, True, False], skipped    # C not copied; S, A, B, D replayed; E has no fill
    assert any('render ends there' in x for x in rep['stretches'][5]['notes']) and not rep['stretches'][5]['fill'], rep['stretches'][5]
    assert any('before the first picture unit' in x for x in rep['stretches'][0]['notes']), rep['stretches'][0]
    assert 'BLUE' in r.stdout and 'blue in 3 places' in r.stdout, r.stdout[-2000:]

    # live: the sidecar stops inside C (A, B and D as before)
    lines = open(sc).read().split('\n')
    hdr = next(i for i, l in enumerate(lines) if not l.startswith('#'))
    live = d / 'synth.mov.registration.csv.partial-test'
    open(live, 'w').write('\n'.join(lines[:hdr + 1 + 345]) + '\n' + lines[hdr + 346][:20])   # 345 rows and half a row
    r = run([sys.executable, TOOL, cap, '--sidecar', live, '--work', d / 'w2', '--report', d / 'r2.json'], env=ENV)
    rep2 = json.load(open(d / 'r2.json'))
    assert rep2['live'] and rep2['failed'] == 0 and len(rep2['stretches']) == 5, r.stdout[-3000:]
    assert rep2['stretches'][4].get('pending'), rep2['stretches'][4]
    same_runs([(x['at'], x['slots']) for s in rep2['stretches'][:4] for x in s['fill']], wf[:2], 'live fill')
    same_runs([(x['at'], x['slots']) for s in rep2['stretches'][:4] for x in s['lock_holds']], wl, 'live lock-loss holds')
    for w in ('w1', 'w2'):                                # windows are deleted once read
        assert not [p for p in (d / w).iterdir() if p.is_dir()], list((d / w).iterdir())
print('test_analyze_render: OK')
