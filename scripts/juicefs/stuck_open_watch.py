#!/usr/bin/env python3
"""Watch JuiceMount for an NFS request stuck in a syscall and capture the evidence while it is still stuck.

Why (2026-11-26 and 11-28): JuiceMount's NFS handlers hung for hours inside open() on the FUSE mount
(FDPool.GetWrite → os.OpenFile), and only a JuiceMount restart cleared them. The kernel and unified logs roll off within a
day, and the code trace narrowed the waiter to the kernel (the macFUSE "fuse_open" sleep after a create, or a doubleagentd
upcall), which only a kernel stack taken during the stall can decide. This watcher takes that evidence when it happens.

Trigger: a goroutine whose state is "syscall, N minutes" with N >= 2 and whose stack is an NFS request
(internal/nfs.(*conn).handle). The bound comes from the mount's daemon_timeout=60: macFUSE ejects the volume when juicefs
takes more than 60 s to answer, so an open blocked longer than that with the volume still mounted is not waiting on a juicefs
reply. Go prints whole minutes only (floor), so ">= 2 minutes" is the first reading certainly past 60 s; "1 minutes" can be
60-119 s. Healthy opens on this share take under 0.1 s.

Polling once a minute is a liveness backstop: a call that never returns produces no event to block on.

Storage: nothing is written while no request is stuck. On a new stuck request it writes one incident folder under
~/Library/Logs/juicemount-stuck-open/ (built as .partial-*, renamed when complete) and keeps only the newest KEEP folders.
It then starts the pinned root spindump through ~/.claude/bin/sudo_run.sh, whose password dialog is how the owner learns of
the stall; cancelling it costs nothing but the kernel stacks. Once per JuiceMount process. It never kills, restarts or writes
to anything else, and it never opens anything on the FUSE mount (a probe stuck there would hold the macFUSE mount count and
block the JuiceMount restart that clears the stall, as on 2026-11-26).

    stuck_open_watch.py                      run (until SIGTERM/SIGINT)
    stuck_open_watch.py --dump FILE --once   parse a saved goroutine dump, print what would trigger, write nothing
"""
import argparse, datetime, json, os, re, shutil, signal, subprocess, sys, threading, time, urllib.request

JM_PPROF = 'http://127.0.0.1:11050/debug/pprof/goroutine?debug=2'
SHARE = '/Volumes/zpool'
ROOT = os.path.expanduser('~/Library/Logs/juicemount-stuck-open')
SUDO_RUN = os.path.expanduser('~/.claude/bin/sudo_run.sh')
HERE = os.path.dirname(os.path.abspath(__file__))
SPINDUMP = os.path.join(HERE, 'stuck_open_spindump.sh')
INTERVAL = 60
MIN_MINUTES = 2
KEEP = 3
CAP = 32 << 20            # bytes kept per captured output
NFS_FRAME = 'juicemount/internal/nfs.(*conn).handle'

HEADER = re.compile(r'^goroutine (\d+) \[([^\]]*)\]:', re.M)
MINUTES = re.compile(r'(\d+) minutes')
OP = re.compile(r'juicemount/internal/nfs\.(on\w+)\(')
SYSCALL = re.compile(r'^syscall\.([A-Z]\w*)\(', re.M)
# os.OpenFile({ptr, len}, flag, perm): Go prints the string header, not the text, so the path is known by length only
OPENFILE = re.compile(r'^os\.OpenFile\(\{0x[0-9a-f]+, (0x[0-9a-f]+)\}, (0x[0-9a-f]+), (0x[0-9a-f]+)\)', re.M)
POOL = re.compile(r'nfs\.\(\*FDPool\)\.(\w+)\(')


def stuck_requests(dump):
    """NFS-request goroutines blocked in a syscall for >= MIN_MINUTES, as dicts."""
    out = []
    starts = [m.start() for m in HEADER.finditer(dump)] + [len(dump)]
    for a, b in zip(starts, starts[1:]):
        block = dump[a:b]
        m = HEADER.match(block)
        state = m.group(2)
        if not state.startswith('syscall'):
            continue
        mm = MINUTES.search(state)
        if not mm or int(mm.group(1)) < MIN_MINUTES or NFS_FRAME not in block:
            continue
        r = {'goroutine': int(m.group(1)), 'minutes': int(mm.group(1)), 'state': state}
        for key, rx in (('nfs_op', OP), ('syscall', SYSCALL), ('fdpool', POOL)):
            x = rx.search(block)
            r[key] = x.group(1) if x else None
        x = OPENFILE.search(block)
        if x:
            r['path_len'], r['open_flags'], r['perm'] = int(x.group(1), 16), x.group(2), x.group(3)
        out.append(r)
    return out


def fetch(url, timeout):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read(CAP).decode('utf-8', 'replace')


def pid_of(name):
    """Pids whose command's first word is `name` or ends in /name. Not pgrep: juicefs rewrites its process name to its
    whole command line ("/opt/homebrew/bin/juicefs mount ..."), and pgrep finds it neither with nor without -x."""
    r = subprocess.run(['ps', '-axo', 'pid=,comm='], capture_output=True, text=True)
    pids = []
    for line in r.stdout.splitlines():
        f = line.split()
        if len(f) >= 2 and os.path.basename(f[1]) == name:
            pids.append(int(f[0]))
    return pids


def run_capped(cmd, path, timeout):
    """Run cmd with stdout+stderr to path, at most CAP bytes kept; returns a short status string. Never raises."""
    try:
        with open(path, 'wb') as f:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            killer = threading.Timer(timeout, p.kill)
            killer.start()
            n = 0
            try:
                for chunk in iter(lambda: p.stdout.read(1 << 16), b''):
                    if n < CAP:
                        f.write(chunk[:CAP - n])
                    n += len(chunk)
            finally:
                killer.cancel()
            rc = p.wait()
        return 'rc=%d bytes=%d%s%s' % (rc, n, ' TRUNCATED' if n > CAP else '', ' (killed at timeout)' if rc == -9 else '')
    except Exception as e:  # a failed capture is recorded, not fatal
        return 'error: %r' % (e,)


def listxattr_probe(path, timeout=10):
    """listxattr on the share in a child process: on a file system without native xattrs it goes through doubleagentd.
    Read-only. A child stuck in the kernel may survive SIGKILL; that is recorded, and it is left alone."""
    t0 = time.monotonic()   # /usr/bin/xattr with no option lists names: one listxattr (macOS Python has no os.listxattr)
    p = subprocess.Popen(['/usr/bin/xattr', path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        out, err = p.communicate(timeout=timeout)
        return {'path': path, 'returned': True, 'seconds': round(time.monotonic() - t0, 3), 'rc': p.returncode,
                'names': out.split(), 'stderr': err.strip()[-400:]}
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.wait(timeout=5)
            alive = False
        except subprocess.TimeoutExpired:
            alive = True
        return {'path': path, 'returned': False, 'timeout_s': timeout, 'pid': p.pid, 'alive_after_sigkill': alive}


def juicefs_debug_ports():
    """{pid: port} for each juicefs process listening on 127.0.0.1:60xx (its pprof port)."""
    ports = {}
    for pid in pid_of('juicefs'):
        r = subprocess.run(['lsof', '-nP', '-a', '-p', str(pid), '-iTCP', '-sTCP:LISTEN'], capture_output=True, text=True)
        for m in re.finditer(r'127\.0\.0\.1:(60\d\d) \(LISTEN\)', r.stdout):
            ports[pid] = int(m.group(1))
    return ports


def utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')


class Watcher:
    def __init__(self, root=ROOT, share=SHARE, keep=KEEP, spindump=True, project_dir=None):
        self.root, self.share, self.keep, self.spindump = root, share, keep, spindump
        self.project_dir = project_dir
        self.seen = set()            # (jm_pid, goroutine) already captured
        self.spindumped = set()      # jm pids a spindump was started for
        self.pending = []            # (incident dir, Popen) of sudo_run calls still open
        self.reachable = None
        self.stop = threading.Event()
        self._load_seen()

    def _incidents(self):
        try:
            names = sorted(n for n in os.listdir(self.root) if re.fullmatch(r'\d{8}T\d{6}Z', n))
        except FileNotFoundError:
            return []
        return [os.path.join(self.root, n) for n in names]

    def _load_seen(self):
        """Remember what earlier runs captured, so a restart does not capture the same stall again."""
        for d in self._incidents():
            try:
                with open(os.path.join(d, 'incident.json')) as f:
                    inc = json.load(f)
            except (OSError, ValueError):
                continue
            for r in inc.get('stuck', []):
                self.seen.add((inc.get('juicemount_pid'), r['goroutine']))
            if inc.get('spindump_started'):
                self.spindumped.add(inc.get('juicemount_pid'))
        # a .partial left by a crash holds no complete evidence
        if os.path.isdir(self.root):
            for n in os.listdir(self.root):
                if n.startswith('.partial-'):
                    shutil.rmtree(os.path.join(self.root, n), ignore_errors=True)

    def log(self, msg):
        print('%s %s' % (datetime.datetime.now().astimezone().isoformat(timespec='seconds'), msg), file=sys.stderr, flush=True)

    def check(self):
        jm = pid_of('JuiceMount')
        try:
            dump = fetch(JM_PPROF, 10)
        except Exception as e:
            if self.reachable is not False:
                self.log('JuiceMount pprof unreachable (%r); watching for it to return' % (e,))
            self.reachable = False
            return
        if self.reachable is False:
            self.log('JuiceMount pprof reachable again')
        self.reachable = True
        jm_pid = jm[0] if len(jm) == 1 else None
        stuck = stuck_requests(dump)
        new = [r for r in stuck if (jm_pid, r['goroutine']) not in self.seen]
        if new:
            self.capture(dump, stuck, new, jm_pid)
        self.pending = [(d, p) for d, p in self.pending if p.poll() is None]

    def capture(self, dump, stuck, new, jm_pid):
        stamp = utc_stamp()
        os.makedirs(self.root, exist_ok=True)
        part = os.path.join(self.root, '.partial-' + stamp)
        os.mkdir(part, 0o700)
        inc = {'captured_utc': stamp, 'juicemount_pid': jm_pid, 'stuck': stuck,
               'new_goroutines': [r['goroutine'] for r in new], 'trigger_minutes': MIN_MINUTES, 'files': {}}
        with open(os.path.join(part, 'juicemount_goroutines.txt'), 'w') as f:
            f.write(dump)
        # the share probe first: it says whether xattr reads through doubleagentd hang right now
        inc['share_listxattr'] = listxattr_probe(self.share)
        for pid, port in juicefs_debug_ports().items():
            name = 'juicefs_%d_goroutines.txt' % pid
            try:
                with open(os.path.join(part, name), 'w') as f:
                    f.write(fetch('http://127.0.0.1:%d/debug/pprof/goroutine?debug=2' % port, 20))
                inc['files'][name] = 'port %d' % port
            except Exception as e:
                inc['files'][name] = 'port %d error: %r' % (port, e)
        procs = [str(p) for p in ([jm_pid] if jm_pid else []) + pid_of('juicefs') + pid_of('doubleagentd')]
        window = min(max(r['minutes'] for r in stuck) + 5, 240)
        pred = ('process == "doubleagentd" OR (process == "kernel" AND (eventMessage CONTAINS[c] "fuse" OR '
                'eventMessage CONTAINS[c] "nfs" OR eventMessage CONTAINS "mbuf" OR eventMessage CONTAINS[c] "sandbox" OR '
                'eventMessage CONTAINS[c] "provenance" OR eventMessage CONTAINS[c] "doubleagent"))')
        for name, cmd, timeout in (
                ('ps_threads.txt', ['ps', '-M', '-o', 'pid,state,pri,time,command', '-p', ','.join(procs)], 20),
                ('lsof_juicemount.txt', ['lsof', '-nP', '-p', str(jm_pid)] if jm_pid else ['true'], 60),
                ('sysctl_macfuse.txt', ['sysctl', 'vfs.generic.macfuse'], 20),
                ('netstat_m.txt', ['netstat', '-m'], 20),
                ('nfsstat_m.txt', ['nfsstat', '-m'], 20),
                ('log_show.txt', ['log', 'show', '--style', 'compact', '--last', '%dm' % window, '--predicate', pred], 300)):
            inc['files'][name] = run_capped(cmd, os.path.join(part, name), timeout)
        final = os.path.join(self.root, stamp)
        if jm_pid and self.spindump and jm_pid not in self.spindumped:
            inc['spindump_started'] = True
        with open(os.path.join(part, 'incident.json'), 'w') as f:
            json.dump(inc, f, indent=1)
        os.rename(part, final)
        for r in new:
            self.seen.add((jm_pid, r['goroutine']))
        self.log('stuck NFS request(s) %s: captured %s' % (
            ', '.join('%s %s %d min' % (r['nfs_op'], r['syscall'], r['minutes']) for r in new), final))
        if inc.get('spindump_started'):
            self.spindumped.add(jm_pid)
            self.start_spindump(final, jm_pid)
        self.prune()

    def start_spindump(self, incident, jm_pid):
        env = dict(os.environ)
        if self.project_dir:
            env['CLAUDE_PROJECT_DIR'] = self.project_dir
        try:
            out = open(os.path.join(incident, 'spindump_run.log'), 'wb')
            p = subprocess.Popen([SUDO_RUN, SPINDUMP, incident, str(jm_pid)], stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, env=env)
            out.close()
            self.pending.append((incident, p))
        except Exception as e:
            self.log('spindump not started: %r' % (e,))

    def prune(self):
        busy = {d for d, p in self.pending if p.poll() is None}
        incidents = self._incidents()
        for d in incidents[:max(0, len(incidents) - self.keep)]:
            if d not in busy:
                shutil.rmtree(d, ignore_errors=True)

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        while not self.stop.is_set():
            try:
                self.check()
            except Exception as e:  # keep watching; a crash here would end the watch silently
                self.log('check failed: %r' % (e,))
            self.stop.wait(INTERVAL)


def default_project_dir():
    """The main checkout, whose .claude/sudo-allow pins the spindump script."""
    r = subprocess.run(['git', '-C', HERE, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                       capture_output=True, text=True)
    return os.path.dirname(r.stdout.strip()) if r.returncode == 0 else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dump', help='parse this saved goroutine dump instead of fetching (implies --once, writes nothing)')
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--no-spindump', action='store_true', help='capture the bundle but do not ask for the root spindump')
    ap.add_argument('--project-dir', default=None, help='project whose .claude/sudo-allow pins the spindump script')
    a = ap.parse_args()
    if a.dump:
        with open(a.dump, encoding='utf-8', errors='replace') as f:
            print(json.dumps(stuck_requests(f.read()), indent=1))
        return
    w = Watcher(spindump=not a.no_spindump, project_dir=a.project_dir or default_project_dir())
    if a.once:
        w.check()
    else:
        w.run()


if __name__ == '__main__':
    main()
