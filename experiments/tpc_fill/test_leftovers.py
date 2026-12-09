#!/usr/bin/env python3
"""capture_patch.clear_own_leftovers, with a temporary folder standing in for the share (and for JuiceFS behind it):
  - an earlier run's partial outputs of this job (recorded in outputs.json, or written after its work folder was made) are
    truncated, held until the share lets go of them, deleted with their ._ companions, and the run goes on;
  - a file this job did not make (older than its work folder and not recorded: a finished patch waiting to be swapped in)
    stops the run by name and is left as it is;
  - a leftover some program still has open stops the run.
usage: test_leftovers.py"""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import capture_patch as CP

d = os.path.realpath(tempfile.mkdtemp(prefix='leftovers_')); share = os.path.join(d, 'share'); os.makedirs(share)
CP.SHARE = CP.FUSE = share; CP.POOL_IDLE_S = 0; CP.time.sleep = lambda s: None
held = {'n': 0}; truncated_before_delete = []
def busy(paths):                       # JuiceMount holds the truncated file's write handle for two polls
    if held['n'] > 0: held['n'] -= 1; return [p + ' (JuiceMount write handle)' for p in paths]
    return []
CP.busy = busy
def put(name, size, age=0):
    p = os.path.join(share, name); open(p, 'wb').write(b'x' * size); open(os.path.join(share, '._' + name), 'wb').write(b'm')
    if age: os.utime(p, (time.time() - age, time.time() - age))
    return p
def work():
    W = os.path.join(d, 'work%d' % len(os.listdir(d))); os.makedirs(W); return W
logs = []; L = logs.append

# 1. this job's own partials, recorded: removed, companions too
W = work(); a = put('T patched.mov.raw.tpc', 1000); b = put('.T patched.partial.mov', 500)
CP.own_outputs(W, [a, b]); held['n'] = 2
CP.clear_own_leftovers(W, [a, b, os.path.join(share, 'T patched.mov')], log=L)
assert not any(os.path.lexists(x) for x in (a, b, os.path.join(share, '._T patched.mov.raw.tpc'), os.path.join(share, '._.T patched.partial.mov'))), os.listdir(share)
assert any('truncated' in m for m in logs) and any('idle again' in m for m in logs), logs

# 2. not recorded but written after the work folder was made (a run before outputs.json existed): this job's own, removed
W = work(); time.sleep(0.01); c = put('U patched.mov.raw.tpc', 10)
CP.clear_own_leftovers(W, [c], log=L); assert not os.path.exists(c)

# 3. not this job's: older than its work folder and not recorded; stops by name, left as it is
old = put('V patched.mov.raw.tpc', 10, age=3600); W = work()
try: CP.clear_own_leftovers(W, [old], log=L); raise SystemExit('FAIL: a file this job did not make was removed')
except CP.Failed as e: assert 'not this job' in str(e) and os.path.getsize(old) == 10, e

# 4. still open by a program: stops, nothing removed
W = work(); e2 = put('X patched.mov.raw.tpc', 10); CP.own_outputs(W, [e2])
CP.busy = lambda paths: [p for p in paths]
try: CP.clear_own_leftovers(W, [e2], log=L); raise SystemExit('FAIL: an open leftover was removed')
except CP.Failed as e: assert 'still open' in str(e) and os.path.getsize(e2) == 10, e
print('leftovers: OK')
