#!/usr/bin/env python3
"""plain_render.sh fails at once when its encoder reports that its output failed, instead of waiting on an encoder that
never exits (2026-12-11: the share's JuiceFS worker crashed, ffmpeg's write got EIO, and ffmpeg then blocked for 90
minutes with the whole render stopped behind it).

A synthetic capture of 90 picture units is rendered twice:
  1. with a stand-in ffmpeg first on PATH that reads two frames, logs ffmpeg's own output-failure line ("Task finished with
     error code: -5 (Input/output error)") and then sleeps for good: the render must end, exit 1, say RENDER FAILED and name
     the error. The subprocess deadline only fails a render that never ends; it supplies no evidence that one did.
  2. with the real ffmpeg: the render must finish (ALL DONE), so the watcher leaves a working encoder alone.
    test_plain_render_encoder_failure.py      (uses src/frameserver/frameserver_replay, which must be built)"""
import importlib.util, os, stat, subprocess, sys, tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('fixture', root / 'src/unit_parser/tests/gen_unit_parser_capture.py')
fx = importlib.util.module_from_spec(spec); spec.loader.exec_module(fx)
PLAIN = root / 'scripts/plain_render/plain_render.sh'
assert (root / 'src/frameserver/frameserver_replay').exists(), 'build src/frameserver/frameserver_replay first'
N = 90
SAMPLES = [1602 if p % 5 in (0, 2, 4) else 1601 for p in range(N)]
START = [sum(SAMPLES[:p]) for p in range(N + 1)]
RASTER = bytes((128, 16)) * ((fx.UNIT_BYTES - fx.HEADER_BYTES) // 2)

def header(counter, fmt): return b'\x00\x00\xff\xff' + counter.to_bytes(2, 'little') + fmt.to_bytes(2, 'little') + bytes(40)

def write_capture(path):
    vstream = b''.join(header(p, 0xe801) + RASTER for p in range(N)) + header(N, 0xe801)[:8]
    astream = b''.join(fx.resync(p) + b''.join(fx.pcm(START[p] + i) for i in range(SAMPLES[p])) for p in range(N))
    recs = []
    for ep, stream, size, per in ((fx.VIDEO, vstream, 15360, fx.UNIT_BYTES), (fx.AUDIO, astream, 2048, len(astream) / N)):
        for o in range(0, len(stream), size): recs.append(((o + size) / per, ep, stream[o:o + size]))
    recs.sort(key=lambda r: (r[0], r[1]))
    seq = {fx.VIDEO: 0, fx.AUDIO: 0}
    with open(path, 'wb') as out:
        for _, ep, payload in recs:
            out.write(fx.record(fx.DATA, ep, 0, seq[ep], 0, len(payload) if ep == fx.AUDIO else 15360, payload)); seq[ep] += 1

FAKE = '''#!/usr/bin/env python3
import sys, time
for _ in range(2): sys.stdin.buffer.read(720 * 480 * 2)
print("[out#0/mov @ 0x0] Error muxing a packet", file=sys.stderr)
print("[out#0/mov @ 0x0] Task finished with error code: -5 (Input/output error)", file=sys.stderr)
print("[out#0/mov @ 0x0] Terminating thread with return code -5 (Input/output error)", file=sys.stderr, flush=True)
time.sleep(1e6)
'''

def render(cap, out, work, path_prefix=None):
    env = dict(os.environ, PLAIN_RENDER_FIRST_LINE='21,284')
    if path_prefix: env['PATH'] = path_prefix + ':' + env['PATH']
    return subprocess.run(['/bin/bash', str(PLAIN), str(cap), str(out), str(work)], env=env, capture_output=True, text=True,
                          timeout=600)

with tempfile.TemporaryDirectory(prefix='encoder-failure-test-', dir='/private/tmp') as d:
    d = Path(d); cap = d / 'synth.tpc'; write_capture(cap)
    fake = d / 'bin'; fake.mkdir(); f = fake / 'ffmpeg'; f.write_text(FAKE); f.chmod(f.stat().st_mode | stat.S_IEXEC)

    r = render(cap, d / 'fail.mov', d / 'w1', str(fake))
    out = r.stdout + r.stderr
    assert r.returncode == 1 and 'RENDER FAILED' in out, (r.returncode, out[-2000:])
    assert 'encode_watch: ffmpeg reported its output failed (Task finished with error code: -5' in out, out[-2000:]
    assert not (d / 'fail.mov').exists(), 'a failed render must not publish'
    print('1 ok: the encoder reported its output failed and hung: the render ended at once, RENDER FAILED, the error named')

    r = render(cap, d / 'ok.mov', d / 'w2')
    out = r.stdout + r.stderr
    assert r.returncode == 0 and 'ALL DONE' in out and (d / 'ok.mov').exists(), (r.returncode, out[-2000:])
    print('2 ok: a working encoder is left alone: the render finished')
print('test_plain_render_encoder_failure: all tests passed')
