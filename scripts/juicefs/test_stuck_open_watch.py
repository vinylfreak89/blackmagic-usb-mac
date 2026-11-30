#!/usr/bin/env python3
"""Offline known-answer test of stuck_open_watch.py and stuck_open_spindump.sh (no JuiceMount, no root):
  1. the trigger (and finding juicefs, which rewrites its process name): only NFS-request goroutines in a syscall for >= 2 minutes; not "1 minutes", not a runtime thread locked in a
     syscall for days, not a long syscall outside an NFS request; path length and flags read from os.OpenFile's arguments;
  2. a healthy check writes nothing at all (the incident folder is not even created);
  3. a stuck request writes one complete incident folder, starts the spindump once per JuiceMount process with the folder
     and pid, and a second check of the same stall writes nothing;
  4. a restarted watcher remembers what was captured, and removes a .partial left by a crash;
  5. only the newest KEEP incidents are kept;
  6. the root script's checks, run with a stand-in `id` and `spindump`: refuses a folder outside the base, a symlink and a
     bad name; samples nothing once the pid is no longer JuiceMount; writes and hands over spindump.txt otherwise."""
import json, os, shutil, subprocess, sys, tempfile
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import stuck_open_watch as w

NFS = '''goroutine {g} [{state}]:
syscall.syscalln(0x102e69fe0, {{0x6ad7c4aaa8f0, 0x3, 0x3}})
\t/go/src/runtime/sys_darwin.go:38 +0x20
syscall.Open({{0x6ad7c372f4f0?, 0x43?}}, 0x1000002, 0x1a4)
\t/go/src/syscall/zsyscall_darwin_arm64.go:1162 +0x70
os.OpenFile({{0x6ad7c372f4f0, {plen}}}, {flag}, 0x1a4)
\t/go/src/os/file.go:412 +0x40
github.com/lelanddutcher/juicemount/nfs.(*FDPool).GetWrite(0x6ad7c3c3a330, {{0x6ad7c372f4f0, {plen}}}, {flag}, 0x1a4)
\t/src/nfs/fdpool.go:132 +0x1e4
github.com/lelanddutcher/juicemount/internal/nfs.{op}({{0x1039e53a0?, 0x6ad7c3da1380?}}, 0x6ad7c3ea2580, {{0x103aab630, 0x6ad7c36fe140}})
\t/src/internal/nfs/nfs_onwrite.go:59 +0x2d4
github.com/lelanddutcher/juicemount/internal/nfs.(*conn).handle(0x6ad7c3c921a0, {{0x103aa86a8, 0x6ad7c385a780}}, 0x6ad7c3ea2580)
\t/src/internal/nfs/conn.go:389 +0x8c

'''
OTHER = '''goroutine 17 [syscall, 2112 minutes, locked to thread]:
runtime.goexit({})
\t/go/src/runtime/asm_arm64.s:1447 +0x4

goroutine 40 [syscall, 30 minutes]:
syscall.syscall(0x1, 0x2, 0x3, 0x4)
\t/go/src/syscall/syscall_darwin.go:365 +0x24
syscall.Kevent(0x5, {0x0, 0x0, 0x0}, {0x6ad7c3, 0x1, 0x1}, 0x0)
\t/go/src/syscall/zsyscall_darwin_arm64.go:300 +0x70
github.com/fsnotify/fsnotify.(*kqueue).read(0x1)
\t/src/kqueue.go:700 +0x40

goroutine 41 [select, 900 minutes]:
main.loop()
\t/src/main.go:1 +0x1

'''


def nfs(g, state, plen='0x4e', flag='0x2', op='onWrite'):
    return NFS.format(g=g, state=state, plen=plen, flag=flag, op=op)


# 1
dump = OTHER + nfs(101, 'syscall, 1 minutes') + nfs(102, 'syscall, 2 minutes') + nfs(103, 'syscall, 503 minutes', '0x6f', '0x1', 'onSetAttr') + nfs(104, 'IO wait, 50 minutes')
got = w.stuck_requests(dump)
assert [(r['goroutine'], r['minutes'], r['nfs_op'], r['syscall'], r['fdpool'], r['path_len'], r['open_flags']) for r in got] == [
    (102, 2, 'onWrite', 'Open', 'GetWrite', 78, '0x2'), (103, 503, 'onSetAttr', 'Open', 'GetWrite', 111, '0x1')], got
assert w.stuck_requests(OTHER + nfs(101, 'syscall, 1 minutes') + nfs(105, 'syscall')) == []

# pid lookup: juicefs shows its whole command line as its process name
ps_out = ('  36265 /opt/homebrew/bin/juicefs mount redis://127.0.0.1:6379/1 /x -d --metrics 127.0.0.1:9568\n'
          '  36018 /Applications/JuiceMount.app/Contents/MacOS/JuiceMount\n   1468 /usr/libexec/doubleagentd\n'
          '   7777 /usr/local/bin/juicefs-helper\n')
with mock.patch.object(w.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a, 0, ps_out, '')):
    assert (w.pid_of('juicefs'), w.pid_of('JuiceMount'), w.pid_of('doubleagentd')) == ([36265], [36018], [1468])

# 2-5
tmp = tempfile.mkdtemp(prefix='stuck_open_watch_test_')
try:
    root = os.path.join(tmp, 'incidents')
    share = os.path.join(tmp, 'share'); os.mkdir(share)
    fake_sudo = os.path.join(tmp, 'sudo_run.sh')
    calls = os.path.join(tmp, 'calls')
    with open(fake_sudo, 'w') as f:
        f.write('#!/bin/sh\necho "$@" >> %s\n' % calls)
    os.chmod(fake_sudo, 0o755)
    served = {'dump': OTHER}
    stamps = iter('20261129T%06dZ' % i for i in range(100))

    def fake_run_capped(cmd, path, timeout):
        with open(path, 'w') as f:
            f.write(' '.join(cmd))
        return 'stub'

    patches = [mock.patch.object(w, 'fetch', lambda url, t: served['dump']),
               mock.patch.object(w, 'pid_of', lambda name: {'JuiceMount': [4242], 'juicefs': [], 'doubleagentd': [99]}[name]),
               mock.patch.object(w, 'juicefs_debug_ports', lambda: {}),
               mock.patch.object(w, 'run_capped', fake_run_capped),
               mock.patch.object(w, 'utc_stamp', lambda: next(stamps)),
               mock.patch.object(w, 'SUDO_RUN', fake_sudo)]
    for p in patches:
        p.start()

    def ran():
        try:
            with open(calls) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def wait_spindumps(watcher):
        for _, p in watcher.pending:
            p.wait(10)

    W = w.Watcher(root=root, share=share, project_dir=tmp)
    W.check(); W.check()
    assert not os.path.exists(root), 'a healthy check wrote something'

    served['dump'] = OTHER + nfs(201, 'syscall, 3 minutes')
    W.check(); wait_spindumps(W)
    incs = W._incidents()
    assert len(incs) == 1 and not [n for n in os.listdir(root) if n.startswith('.')], os.listdir(root)
    with open(os.path.join(incs[0], 'incident.json')) as f:
        inc = json.load(f)
    assert inc['juicemount_pid'] == 4242 and inc['new_goroutines'] == [201] and inc['spindump_started'] is True
    assert inc['share_listxattr']['returned'] is True and inc['share_listxattr']['rc'] == 0, inc['share_listxattr']
    for name in ('juicemount_goroutines.txt', 'ps_threads.txt', 'sysctl_macfuse.txt', 'log_show.txt', 'lsof_juicemount.txt'):
        assert os.path.exists(os.path.join(incs[0], name)), name
    assert ran() == ['%s %s 4242' % (w.SPINDUMP, incs[0])], ran()

    W.check(); W.check()
    assert len(W._incidents()) == 1, 'the same stall was captured twice'

    # 4: a second stuck request in the same JuiceMount: a new incident, no second password dialog
    os.mkdir(os.path.join(root, '.partial-20261129T999999Z'))
    W3 = w.Watcher(root=root, share=share, project_dir=tmp)
    assert not os.path.exists(os.path.join(root, '.partial-20261129T999999Z'))
    assert (4242, 201) in W3.seen and 4242 in W3.spindumped
    W3.check()
    assert len(W3._incidents()) == 1, 'a restarted watcher captured the same stall again'
    served['dump'] = OTHER + nfs(201, 'syscall, 9 minutes') + nfs(202, 'syscall, 2 minutes')
    W3.check(); wait_spindumps(W3)
    assert len(W3._incidents()) == 2 and len(ran()) == 1, (W3._incidents(), ran())

    # 5
    for g in (301, 302, 303):
        served['dump'] = OTHER + nfs(g, 'syscall, 2 minutes')
        W3.check()
    left = W3._incidents()
    assert len(left) == w.KEEP and left[-1].endswith('20261129T000004Z'), left
    for p in patches:
        p.stop()

    # 6: the root script with a stand-in id (uid 0) and spindump, against a base under a fake home
    bin_ = os.path.join(tmp, 'bin'); os.mkdir(bin_)
    with open(os.path.join(bin_, 'id'), 'w') as f:
        f.write('#!/bin/sh\n[ "$1" = "-u" ] && [ $# = 1 ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n')
    with open(os.path.join(bin_, 'spindump'), 'w') as f:
        f.write('#!/bin/sh\nall="$*"\nwhile [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo "stub $all" > "$2"; shift; done\n')
    home = os.path.join(tmp, 'home'); base = os.path.join(home, 'Library/Logs/juicemount-stuck-open')
    os.makedirs(os.path.join(base, '20261129T010203Z'))
    with open(os.path.join(bin_, 'dscl'), 'w') as f:
        f.write('#!/bin/sh\necho "NFSHomeDirectory: %s"\n' % home)
    for n in ('id', 'spindump', 'dscl'):
        os.chmod(os.path.join(bin_, n), 0o755)
    env = dict(os.environ, PATH=bin_ + ':/usr/bin:/bin:/usr/sbin:/sbin', SUDO_UID=str(os.getuid()))
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'stuck_open_spindump.sh')
    me = os.getpid()   # a live pid that is not JuiceMount

    def root_run(inc, pid):
        r = subprocess.run(['/bin/bash', script, inc, str(pid)], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    good = os.path.join(base, '20261129T010203Z')
    outside = os.path.join(tmp, '20261129T010203Z'); os.mkdir(outside)
    link = os.path.join(base, '20261129T010204Z'); os.symlink(good, link)
    badname = os.path.join(base, 'whatever'); os.mkdir(badname)
    for inc, why in ((outside, 'not an incident folder under'), (link, 'refusing a symlink'), (badname, 'not an incident folder name')):
        rc, out = root_run(inc, me)
        assert rc != 0 and why in out, (inc, rc, out)
    rc, out = root_run(good, me)
    assert rc == 0 and 'is gone' in out and not os.path.exists(os.path.join(good, 'spindump.txt')), out
    # a stand-in JuiceMount: a process whose command is named JuiceMount
    # (a copied system binary is killed by code signing, so compile one; clang signs it ad hoc)
    src = os.path.join(tmp, 'jm.c'); jm_bin = os.path.join(tmp, 'JuiceMount')
    with open(src, 'w') as f:
        f.write('#include <unistd.h>\nint main(void) { sleep(30); return 0; }\n')
    subprocess.run(['clang', '-o', jm_bin, src], check=True)
    jm = subprocess.Popen([jm_bin])
    try:
        rc, out = root_run(good, jm.pid)
        sd = os.path.join(good, 'spindump.txt')
        assert rc == 0 and os.path.exists(sd) and oct(os.stat(sd).st_mode & 0o777) == '0o600', out
        with open(sd) as f:
            assert f.read().startswith('stub %d 3 100 -onlyBlocked -noBinary' % jm.pid)
        rc, out = root_run(good, jm.pid)
        assert rc != 0 and 'already exists' in out, 'overwrote an existing spindump.txt'
    finally:
        jm.kill(); jm.wait()
finally:
    shutil.rmtree(tmp)
print('test_stuck_open_watch: ok')
