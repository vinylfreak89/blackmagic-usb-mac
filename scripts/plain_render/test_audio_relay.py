#!/usr/bin/env python3
"""Known-answer tests of audio_relay.py on synthetic replay output (timing.csv A lines, a.s24, a0.json, replay.done).
Blocks are one resync interval each, 1601 or 1602 samples as the device sends them (1601.6 on average), timed on the
video clock: unit c at c * 8008 ticks of 1/240000 s, 5 ticks per sample."""
import json, os, struct, subprocess, sys, tempfile, shutil
HERE = os.path.dirname(os.path.abspath(__file__))
DISC, UNANCHORED, COUNTER_GAP = 1, 4, 8
U = 8008; T = 5
def n_at(c): return round((c + 1) * 1601.6) - round(c * 1601.6)        # samples in unit c's resync interval
def unit(c, flags=0, n=None, pts=None): return (c * U if pts is None else pts, n_at(c) if n is None else n, flags, c)
def samples_to(c): return round(c * 1601.6)                             # samples from unit 0 to unit c's resync

def run(a0, blocks):
    """blocks: (pts_ticks, n_samples, flags, counter). Sample values count up from 1, so every sample is identifiable.
    Returns the relay's output as sample numbers (0 = silence) and its audio.json."""
    d = tempfile.mkdtemp(); v = 1; ordinal = 0
    with open(os.path.join(d, 'timing.csv'), 'w') as log, open(os.path.join(d, 'a.s24'), 'wb') as pcm:
        log.write('kind,...\n')
        for pts, n, flags, ctr in blocks:
            log.write('A,%d,%d,240000,%d,%d,%d,0\n' % (ordinal, pts, n, flags, ctr)); ordinal += n
            for _ in range(n): pcm.write(struct.pack('<i', v)[:3] * 2); v += 1
    json.dump(dict(a0_ticks=a0), open(os.path.join(d, 'a0.json'), 'w')); open(os.path.join(d, 'replay.done'), 'w').close()
    out = os.path.join(d, 'out.s24')
    r = subprocess.run([sys.executable, os.path.join(HERE, 'audio_relay.py'), d, out], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    b = open(out, 'rb').read(); got = [int.from_bytes(b[i:i + 3], 'little') for i in range(0, len(b), 6)]
    j = json.load(open(os.path.join(d, 'audio.json'))); shutil.rmtree(d); return got, j

def zero_runs(got):
    runs = []; i = 0
    while i < len(got):
        if got[i] == 0:
            j = i
            while j < len(got) and got[j] == 0: j += 1
            runs.append((i, j - i)); i = j
        else: i += 1
    return runs

run1 = [unit(c) for c in range(10)]
def after(c0, count=6, **kw): return [unit(c, **kw) for c in range(c0, c0 + count)]

# 1. lead-in: the first block starts 3 samples after the first frame, so three samples of silence lead it; no break
got, j = run(0, [unit(0, pts=3 * T)] + [unit(c) for c in range(1, 4)])
assert got[:4] == [0, 0, 0, 1] and zero_runs(got) == [(0, 3)] and j['discontinuities'] == 0, (got[:5], j)
# 2. audio from 6 samples before the first frame is dropped, across as many blocks as that takes
got, _ = run(6 * T, [(0, 4, 0, 0), (4 * T, 3, 0, 0), (7 * T, 1601, 0, 1)])
assert got[:2] == [7, 8] and len(got) == 1 + 1601, got[:3]

# 3. a break (a hole: units 10-14 never arrived): 300 unanchored samples, then anchored units from 15. The anchor is
#    trusted, so silence fills exactly what the video's anchor says is missing, before the held samples
held = (0, 300, DISC | UNANCHORED, 0)
got, j = run(0, run1 + [held] + after(15))
gap = round(15 * U / T) - (samples_to(10) + 300)
assert zero_runs(got) == [(samples_to(10), gap)], (zero_runs(got), gap)
assert got[samples_to(10) + gap] == samples_to(10) + 1, 'the held samples follow the silence'
assert j['silence_inserted'] == [[15, gap]] and j['untrusted_breaks'] == [] and j['discontinuities'] == 1, j
# 5. the anchor comes from a counter running ~1.7 times too fast (an other-format mode: ~930 samples per step):
#    untrusted, so no silence; the audio stays contiguous and the break is recorded with the gap it implied
got, j = run(0, run1 + [held] + [unit(c, n=930) for c in range(15, 21)])
assert zero_runs(got) == [] and got == list(range(1, len(got) + 1)), zero_runs(got)
assert j['silence_inserted'] == [] and [x[0] for x in j['untrusted_breaks']] == [15], j
# 6. a counter jump inside the lookahead: untrusted
look = [unit(15), unit(16), unit(19, flags=COUNTER_GAP), unit(20), unit(21)]
got, j = run(0, run1 + [held] + look)
assert zero_runs(got) == [] and [x[0] for x in j['untrusted_breaks']] == [15], j
# 7. an anchor earlier than the samples already written: contiguous, recorded as an overlap
got, j = run(0, run1 + [(0, 3000, DISC | UNANCHORED, 0)] + after(11))
assert zero_runs(got) == [] and j['reanchors_earlier'] and j['reanchors_earlier'][0][0] == 11, j
# 8. a break too near the end to judge (fewer than three whole intervals after the anchor): untrusted, contiguous
got, j = run(0, run1 + [held] + after(15, count=2))
assert zero_runs(got) == [] and [x[0] for x in j['untrusted_breaks']] == [15], j
# 9. two breaks in a row, each settled on its own anchor
got, j = run(0, run1 + [held] + after(15) + [(0, 200, DISC | UNANCHORED, 0)] + after(25))
gap2 = round(25 * U / T) - (round(15 * U / T) + sum(n_at(c) for c in range(15, 21)) + 200)
assert [g for _, g in zero_runs(got)] == [gap, gap2] and j['discontinuities'] == 2, (zero_runs(got), gap, gap2)
# 10. ffmpeg stops reading when the video ends (-shortest): the relay ends cleanly and says so
import threading
d = tempfile.mkdtemp(); v = 1; ordinal = 0
with open(os.path.join(d, 'timing.csv'), 'w') as log, open(os.path.join(d, 'a.s24'), 'wb') as pcm:
    log.write('kind,...\n')
    for pts, n, flags, ctr in [unit(c) for c in range(200)]:          # ~6.7 s of audio, far more than a pipe holds
        log.write('A,%d,%d,240000,%d,%d,%d,0\n' % (ordinal, pts, n, flags, ctr)); ordinal += n; pcm.write(b'\1' * 6 * n)
json.dump(dict(a0_ticks=0), open(os.path.join(d, 'a0.json'), 'w')); open(os.path.join(d, 'replay.done'), 'w').close()
fifo = os.path.join(d, 'a.fifo'); os.mkfifo(fifo); took = []
def reader():
    with open(fifo, 'rb') as f: took.append(len(f.read(6 * 48000)))   # one second, then the reader goes away
t = threading.Thread(target=reader); t.start()
r = subprocess.run([sys.executable, os.path.join(HERE, 'audio_relay.py'), d, fifo], capture_output=True, text=True, timeout=60); t.join()
j = json.load(open(os.path.join(d, 'audio.json'))); shutil.rmtree(d)
assert r.returncode == 0 and 'Broken pipe' not in r.stderr and 'Exception ignored' not in r.stderr, r.stderr
assert j['ended_by_reader'] and j['samples'] >= 48000 and took == [6 * 48000], (j, took)
# 11. the reader goes away before the relay's last bytes leave its buffer, so the broken pipe comes only when the relay
#     closes its output (2026-11-19: the render of 16-31-48 failed on exactly this after its video had finished): the
#     relay still ends cleanly and says the reader ended it. The reader closes before a0.json exists, so before the relay
#     writes anything, and the audio (1200 bytes) fits in the relay's buffer.
d = tempfile.mkdtemp(); ordinal = 0
with open(os.path.join(d, 'timing.csv'), 'w') as log, open(os.path.join(d, 'a.s24'), 'wb') as pcm:
    log.write('kind,...\n')
    for c in range(2):
        log.write('A,%d,%d,240000,100,0,%d,0\n' % (ordinal, c * 500, c)); ordinal += 100; pcm.write(b'\1' * 600)
fifo = os.path.join(d, 'a.fifo'); os.mkfifo(fifo); closed = threading.Event()
def reader_gone():
    f = open(fifo, 'rb'); f.close(); closed.set()
t = threading.Thread(target=reader_gone); t.start()
p_ = subprocess.Popen([sys.executable, os.path.join(HERE, 'audio_relay.py'), d, fifo], stderr=subprocess.PIPE, text=True)
assert closed.wait(30), 'the reader never opened the FIFO'
json.dump(dict(a0_ticks=0), open(os.path.join(d, 'a0.json.new'), 'w')); os.replace(os.path.join(d, 'a0.json.new'), os.path.join(d, 'a0.json'))   # whole, as relay.py publishes it
open(os.path.join(d, 'replay.done'), 'w').close()
err = p_.communicate(timeout=60)[1]; t.join()
j = json.load(open(os.path.join(d, 'audio.json'))) if os.path.exists(os.path.join(d, 'audio.json')) else None; shutil.rmtree(d)
assert p_.returncode == 0 and 'Broken pipe' not in err and 'Exception ignored' not in err, (p_.returncode, err)
assert j and j['ended_by_reader'], j
print('11 ok: a reader gone before the last buffered bytes: ended cleanly, ended_by_reader')
# 12. the replay has exited (replay.done) before the relay publishes a0.json: the relay places its first frame from the log the
#     replay finishes flushing as it exits, so the audio relay must wait for a0.json, not give up (2026-12-09: a 40-unit
#     window failed so). It ends its wait only on the relay's own end (relay.ended): then without a0.json it fails.
#     The relay's late publication is staged at a known point: the audio relay has opened the FIFO (the reader's open
#     returned) and replay.done is already there; it must still be running after its own 1 s wait ceiling has passed twice.
def staged(publish_a0):
    d = tempfile.mkdtemp(); ordinal = 0
    with open(os.path.join(d, 'timing.csv'), 'w') as log, open(os.path.join(d, 'a.s24'), 'wb') as pcm:
        log.write('kind,...\n')
        for c in range(3):
            n = n_at(c); log.write('A,%d,%d,240000,%d,0,%d,0\n' % (ordinal, c * U, n, c)); ordinal += n; pcm.write(b'\1' * 6 * n)
    open(os.path.join(d, 'replay.done'), 'w').close()
    fifo = os.path.join(d, 'a.fifo'); os.mkfifo(fifo)
    p_ = subprocess.Popen([sys.executable, os.path.join(HERE, 'audio_relay.py'), d, fifo], stderr=subprocess.PIPE, text=True)
    f = open(fifo, 'rb')                                  # returns once the audio relay has opened it: it is in its wait now
    try: p_.wait(timeout=2.5); early = True               # two of its 1 s ceilings: a relay that gives up has done so
    except subprocess.TimeoutExpired: early = False
    if publish_a0: json.dump(dict(a0_ticks=0), open(os.path.join(d, 'a0.json.new'), 'w')); os.replace(os.path.join(d, 'a0.json.new'), os.path.join(d, 'a0.json'))
    open(os.path.join(d, 'relay.ended'), 'w').close()
    data = f.read(); f.close(); err = p_.communicate(timeout=60)[1]; shutil.rmtree(d)
    return early, p_.returncode, len(data), err
early, rc, n, err = staged(True)
assert not early and rc == 0 and n == 6 * sum(n_at(c) for c in range(3)), (early, rc, n, err)
early, rc, n, err = staged(False)
assert not early and rc == 3 and 'relay ended without placing a frame' in err, (early, rc, n, err)
print('12 ok: replay exited before the relay\'s a0.json: waited for it; a relay that ended without one: failed')
print('audio_relay: all tests passed')
