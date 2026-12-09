# Fill the device gaps in one saved stretch of the target's raw file from the donor capture.
# Output: for each gap cluster, the file range to replace, its new bytes, and how many transfers were added per endpoint.
import sys, os, json, bisect, numpy as np
import renum
sys.path.insert(0, '.')
from region import *
from donor import load_donor
from synth import synth_rows, unit_bytes, PAD
from gaps import unwrap, cluster_gaps, find_gaps as _find_gaps
OFF = int(os.environ['FILL_OFF'])  # donor counter = target counter + OFF for the unit holding the target's second-slot field (measured per capture pair)
# FILL_PAIRING=same: the donor pairs fields as the target does, so target unit c is donor unit c + OFF row for row (measured per capture pair);
# the default, shifted, is the one-field-apart pairing of synth.py.
PAIRING = os.environ.get('FILL_PAIRING', 'shifted'); assert PAIRING in ('shifted', 'same'), PAIRING
# FILL_APPEND_AT=<byte>: the gap whose after side starts at or past this offset of the (joined) capture is an append seam:
# after it the sound is the donor's own pass, not the target's, so both sides are lined up by ear and nothing is split as
# drift; the resync intervals inside it absorb the two passes' different audio offsets (hundreds of samples, a few ms)
APPEND_AT = int(os.environ['FILL_APPEND_AT']) if os.environ.get('FILL_APPEND_AT') else None
APPEND_BY_PICTURE = os.environ.get('FILL_APPEND_BY_PICTURE') == '1'   # the append's unit was placed by the picture, not the sound alone
# FILL_OFF_AFTER=<n>: the offset after a glitch whose counters ran ahead of the tape (the Shuttle losing lock counts its
# no-signal and other-format units: 2026-10-26, 44 counters across 16 units of sound). The gap whose counters say more units
# than its sound is that glitch: it is filled with the units its sound says, from the donor at FILL_OFF, numbered on from
# the unit before it; the capture's own samples are kept and only its resync records are put back on the cadence. Counters
# at and after the glitch's end are FILL_OFF_AFTER from the donor's; the two must differ by the run-ahead the sound
# measures. From the glitch's end on, every counter is lowered by that run-ahead (renum.py; the range gives the position as
# counter_shift, and the assembler carries it to the end of the capture): the parser takes a unit only at counter + 1, so a
# jump kept in the file cost the unit on each side of it (2026-10-26), and the counters then count the tape's units.
OFF_AFTER = int(os.environ['FILL_OFF_AFTER']) if os.environ.get('FILL_OFF_AFTER') else None
JUMP_DONE = False     # the glitch has been built: the stretch's later clusters (built in order) are all at FILL_OFF_AFTER
OFF_MAP = None        # counter -> offset, set only while build_by_sound builds: each gap at the clip unit its own sound lines up with
F_LONG = 0.5124                   # usual share of 2848-byte video packets
F_EIGHT = 0.50094                 # usual share of 8-record audio packets
VREQ, AREQ = 15360, 192

def rec24(arr):   # (n,24) uint8 -> list of bytes
    return [bytes(r) for r in arr]
def npk_of(blocks, ep):
    """packets per transfer on this endpoint: the most common count among its transfers (libusb: 128 video / 80 audio; IOUSBHost: 128 / 128)"""
    import collections
    c = collections.Counter(k1 - k0 + 1 for e, seq, k0, k1 in blocks if e == ep); return c.most_common(1)[0][0] if c else None
def whole_tx(npk, n_old, k):
    """packet count of a rebuilt window of k more transfers than the fewest whole transfers that hold its n_old packets"""
    return npk * (-(-n_old // npk) + k)
def spread(n_big, n):
    """n flags with n_big True, spread evenly"""
    return [((i + 1) * n_big) // n > (i * n_big) // n for i in range(n)]

class Stretch:
    def __init__(self, R, log):
        self.R = R; self.log = log; self.cache = {}
        R.tx = {}                                    # (ep, seq) -> [first rec, last rec, block index]
        for bi, (ep, seq, k0, k1) in enumerate(R.blocks):
            assert (ep, seq) not in R.tx, 'a transfer is split in the file: %s' % ((ep, seq),)
            R.tx[(ep, seq)] = [k0, k1, bi]
        self.vseqs = sorted(s for e, s in R.tx if e == 0x83); self.aseqs = sorted(s for e, s in R.tx if e == 0x84)
        self.vnpk = npk_of(R.blocks, 0x83); self.anpk = npk_of(R.blocks, 0x84)
        # an audio transfer's usual bytes: 6 records of 24 a packet, or 4 records more (one more packet of 8 than of 4). Taken
        # from the packets a transfer holds, which the capture core sets (80 until 2026-10-16, 128 since): fixed at 80's
        # 11520/11616, every transfer of a 128-packet capture looked unusual and each audio window ran to the stretch's edges
        self.a_usual = (144 * self.anpk, 144 * self.anpk + 96)
        self.L, self.Rr = R.pcm(); self.mono = (self.L + self.Rr).astype(np.float64)
        self.samp_rec = np.nonzero(~R.isr)[0]         # record index of each sample
    # ---- helpers on the target's region
    def vseq_of_stream(self, off): return self.R.recs[self.R.vpk[self.R.vrec_of(off)][1]][4]
    def aseq_of_rec(self, ri): return self.R.recs[self.R.apk[self.R.arec_of(ri)][1]][4]
    # A transfer number with no DATA records in the stretch is a transfer that delivered nothing, or a number a join or a
    # host-loss record left unused; its statistics are zero packets. (Before a real disconnect the failed transfers do keep
    # DATA records: 128 zero-length, error-status packets each, plus two TransferError records.)
    def vstats(self, seq):
        if (0x83, seq) not in self.R.tx: return (0, 0, 0, 0)
        if ('v', seq) not in self.cache:
            k0, k1, _ = self.R.tx[(0x83, seq)]; ls = [self.R.recs[k][7] for k in range(k0, k1 + 1)]
            self.cache[('v', seq)] = (len(ls), sum(ls), sum(1 for x in ls if x == 2848), sum(1 for x in ls if x not in (2816, 2848)))
        return self.cache[('v', seq)]
    def astats(self, seq):
        if (0x84, seq) not in self.R.tx: return (0, 0, 0)
        if ('a', seq) not in self.cache:
            k0, k1, _ = self.R.tx[(0x84, seq)]; ls = [self.R.recs[k][7] for k in range(k0, k1 + 1)]
            self.cache[('a', seq)] = (len(ls), sum(ls), sum(1 for x in ls if x not in (96, 192)))
        return self.cache[('a', seq)]

AUDIO_EXCESS_MAX = 16      # samples: a stretch may hold this many too many (the Shuttle's own); a unit out is ~1600

def find_gaps(S): return _find_gaps(S.R)

def interval_table(S):
    """samples between resync c and c+1, by (unwrapped counter mod 5), learned from the normal intervals of the stretch"""
    R = S.R; cs = unwrap([c for _, _, c in R.resyncs]); tab = {}; bad = 0
    for j in range(len(cs) - 1):
        n = R.resyncs[j + 1][1] - R.resyncs[j][1]
        if cs[j + 1] - cs[j] == 1 and n in (1601, 1602):
            if tab.setdefault(cs[j] % 5, n) != n: bad += 1
    return tab, cs, bad

def align(S, D_mono, seg0, seg1, around=None, reach=8000):
    """donor index - target index for target samples [seg0, seg1), by normalised cross-correlation, within `reach` samples of
    delta `around` if given; returns (delta, correlation). (Until 2026-10-24 the peak of the raw correlation was taken: it
    favours the loudest stretch of the donor, and a seam with louder sound after it lined up nowhere, r 0.24/0.31; with
    both captures from one pass the unit clocks were exact and the fine search hid it.)"""
    x = S.mono[seg0:seg1]; x = x - x.mean(); lo = 0 if around is None else max(0, seg0 + around - reach)
    hi = len(D_mono) if around is None else min(len(D_mono), seg1 + around + reach)
    y = D_mono[lo:hi]; y = y - y.mean()
    if len(y) < len(x): return 0, -1.0
    n = 1 << int(np.ceil(np.log2(len(y) + len(x))))
    c = np.fft.irfft(np.fft.rfft(y, n) * np.conj(np.fft.rfft(x, n)), n)[:len(y) - len(x) + 1]
    e = np.concatenate([[0.0], np.cumsum(y * y)]); ey = e[len(x):] - e[:len(e) - len(x)]
    ex = (x * x).sum()
    if ex <= 0: return 0, -1.0                                      # a silent target stretch matches nothing
    r = np.where(ey > 1e-6 * ex, c / np.sqrt(ex * np.maximum(ey, 1e-6 * ex)), 0.0)   # donor silence (or rounding) matches nothing
    k = int(np.argmax(r))
    return lo + k - seg0, float(r[k])

class ClipHasNothing(AssertionError):
    """a gap of the cluster where the clip has no unit whole: it would put in only the clip's own damage, so the cluster is left
    as it is (listed with its reason), not filled and not a failure of the patch"""

def picture_rows(b):
    """1440-byte rows of video bytes that are not one 4-byte word repeated (stall words, zeros and padding all are; a
    48-byte unit header keeps the word phase). A measure of how much picture a stretch of bytes carries, from the bytes."""
    n = len(b) // 1440
    if not n: return 0
    w = np.frombuffer(bytes(b[:n * 1440]), '<u4').reshape(n, 360)
    return int((w != w[:, :1]).any(1).sum())

def build_cluster(S, vgs, ags, est_off, name, k_limit=1 << 60):
    R = S.R; rep = dict(name=name, video_gaps=[(g['c1'], g['c2']) for g in vgs], audio_gaps=[(g['c1'], g['c2'], g['n']) for g in ags])
    rec_at = lambda so: R.recs[R.vpk[R.vrec_of(so)][1]][0]        # file offset of the record holding video stream byte so
    seam_vg = [g for g in vgs if APPEND_AT is not None and rec_at(g['s_from'] - 1) < APPEND_AT <= rec_at(g['s_to'])]
    append = bool(seam_vg); rep['append_seam'] = append
    # the audio gap of that seam (only it: an ordinary gap in the same cluster keeps the cadence rules)
    at_seam = lambda a: any((a['c1'] - v['c1']) % 65536 <= v['n'] + 2 or (v['c1'] - a['c1']) % 65536 <= 2 for v in seam_vg)
    rep['append_audio_gaps'] = [(a['c1'], a['c2']) for a in ags if at_seam(a)]
    cs_all = [g['c1'] for g in vgs + ags] + [g['c2'] for g in vgs + ags]
    c_lo = min(unwrap(cs_all)); n_span = max(unwrap(cs_all)) - c_lo
    D = load_donor((c_lo + OFF - 3) % 65536, n_span + 6, est_off)
    if D.meta: rep['donor_has_loss_records'] = len(D.meta)
    DL, DR = D.pcm(); D_mono = (DL + DR).astype(np.float64); D_samp_rec = np.nonzero(~D.isr)[0]
    DU = D.whole_units(); dv = D.v
    def donor_rows(a): 
        o = DU[a % 65536]; return np.frombuffer(bytes(dv[o + 48:o + UNIT]), np.uint8).reshape(525, 1440)
    global JUMP_DONE
    jump = {}                                                   # the run-ahead glitch: c1, c2 (whole units either side), k (its units)
    past = OFF_AFTER is not None and JUMP_DONE                  # a cluster after the glitch: every counter is at FILL_OFF_AFTER
    after_jump = lambda c: bool(jump) and ((c - jump['c2']) % 65536) < 32768
    def off_for(c):
        if OFF_MAP is not None: return OFF_MAP[c % 65536]
        return OFF_AFTER if past or after_jump(c) else OFF
    def new_c(c): return (c - jump['ahead']) % 65536 if after_jump(c) and 'ahead' in jump else c % 65536   # a counter as the patched capture has it
    # the clip's picture units that are not whole (its own device damage: a stall, a unit a line short), counter -> the span of
    # its bytes from its marker to the next. A gap is filled unit by unit: from the clip's whole unit where it has one; with
    # pairing 'same', where the clip's unit at that moment is broken, from that unit as the Shuttle sent it (its counter set to
    # the capture's), which the render repairs as it repairs any; where the clip has no unit there, with none, which the
    # render covers as it covers a lost unit. Until 2026-12-07 one unit the clip lacked whole refused its whole cluster: two
    # passes of a weak tape stall at the same moments, and at 2:00, 2:14 and 3:16 of one the clip had 2 of 3, 2 of 3 and
    # 1 of 2 of the capture's lost units whole or repairable, and none was used.
    # A broken unit is taken as the Shuttle sent it: every byte from its header to the next picture header numbered 1-3 on,
    # whatever lies between (a stall's stale words and headers, a no-signal unit), so the replay's parser reads the same bytes
    # in the same order and decides them as it did in the clip; the counters it skipped there stay skipped. Not taken where a
    # host-loss or transfer-error record lies among those packets: bytes the host lost, joined around, would pass for the
    # Shuttle's own (CLAUDE.md §8 property 1).
    DM = {}
    lossk = sorted(k for k, r in enumerate(D.recs) if r[1] in (1, 2))
    for i, (o, c, fm, ok) in enumerate(D.marks):
        if fm != 0xe801 or ok or c in DM: continue
        nx = next(((o2, c2) for o2, c2, fm2, _ in D.marks[i + 1:] if fm2 == 0xe801 and 0 < (c2 - c) % 65536 <= 3), None)
        if nx is None: continue
        k0 = D.vpk[D.vrec_of(o)][1]; k1 = D.vpk[D.vrec_of(nx[0] - 1)][1]; j = bisect.bisect_left(lossk, k0)
        if j < len(lossk) and lossk[j] <= k1: continue
        DM[c] = (o, nx[0], (nx[1] - c) % 65536)
    def make_rows(c, row7, o=None):
        o = off_for(c) if o is None else o
        if PAIRING == 'same':
            u = donor_rows(c + o).copy(); u[PAD, 0::2] = 128; u[PAD, 1::2] = 16; return u
        return synth_rows(donor_rows(c + o - 1), donor_rows(c + o), row7)
    TU = R.whole_units()
    def t_rows(c):
        o = TU[c % 65536]; return np.frombuffer(bytes(R.v[o + 48:o + UNIT]), np.uint8).reshape(525, 1440)
    # ================= video
    vnew = None; kv = 0; vwin = None
    if vgs:
        rsa = {c: smp for _, smp, c in R.resyncs}
        def by_sound(g):
            """the units the sound says lie between g's whole units: samples from the resync of the unit after c1 to c2's"""
            a, b = (g['c1'] + 1) % 65536, g['c2'] % 65536
            return (rsa[b] - rsa[a]) / 1601.6 if a in rsa and b in rsa else None
        if OFF_AFTER is not None and not past:
            # ahead or behind: a gap whose counters say more units than its sound (the Shuttle counted units the tape never had)
            # or fewer (2026-12-07: one counter step over 3202 samples, two units of picture and sound under one count)
            want = (OFF - OFF_AFTER + 32768) % 65536 - 32768        # the run the two offsets measure (negative: behind)
            cand = [g for g in vgs if by_sound(g) is not None and round(g['n'] - by_sound(g)) == want != 0]
            assert len(cand) <= 1, ('FILL_OFF_AFTER: %d gaps whose counters run ahead of their sound, not one' % len(cand), [(g['c1'], g['c2'], by_sound(g)) for g in vgs])
            if cand: jump.update(c1=cand[0]['c1'], c2=cand[0]['c2'], g=cand[0])   # c2 decides which offset a counter takes; widening below may move both edges
        # widen each gap over neighbouring whole units that do not match what the donor shows at that moment (torn units)
        for g in vgs:
            def damaged(c):
                """rows of the capture's unit c that differ from the donor's moment (and the worst), each field compared at
                its best vertical shift up to 16 lines: a field the DONOR shows jumped (its own vertical instability) is the
                same picture moved, not damage in the capture (2026-10-26: a re-record jumping 12-16 lines next to a glitch)"""
                try: s = make_rows(c, t_rows(c)[7]); t = t_rows(c)
                except KeyError: return None
                s16, t16 = s.astype(np.int16), t.astype(np.int16); rows = []
                for f0, f1 in ((30, 240), (292, 505)):            # each field's picture rows, 16 clear of the raster's ends
                    best = min((np.abs(s16[f0:f1] - t16[f0 + k:f1 + k]).mean(1) for k in range(-16, 17)), key=lambda d: d.mean())
                    rows.append(best)
                d = np.concatenate(rows); return int((d > 14).sum()), float(d.max())
            g['checked'] = {}
            for side, c in (('before', g['c1']), ('after', g['c2'])):
                step = -1 if side == 'before' else 1; moved = 0
                # a sound fill takes only the missing units: beside these glitches (17-41-39 2604, 2652) the units either side
                # differed from the clip by a tape noise band that differs on every pass (48-88 rows), the same picture
                if OFF_MAP is not None: continue
                while moved < 3:
                    r = damaged(c)
                    if r is None: break
                    g['checked'][c] = r
                    if r[0] < 20: break
                    c += step; moved += 1
                if moved:
                    if side == 'before': g['c1'] = c; g['s_from'] = TU[c % 65536] + UNIT
                    else: g['c2'] = c; g['s_to'] = TU[c % 65536]
                    g['n'] = (g['c2'] - g['c1']) % 65536 - 1; g['widened_' + side] = moved
        if jump:
            g = jump['g']; real = by_sound(g); k = int(round(real))
            assert abs(real - k) < 0.05, ('the glitch\'s sound is not a whole number of units', real)
            ahead = (OFF - OFF_AFTER + 32768) % 65536 - 32768
            assert g['n'] - k == ahead, ('the counters run %d units ahead across the glitch, the two offsets say %d' % (g['n'] - k, ahead))
            jump.update(c1=g['c1'], c2=g['c2'], k=k, ahead=ahead); g['n'] = k; g['jump'] = True
            rep['counter_jump'] = dict(after_unit=(g['c1'] + k) % 65536, to=g['c2'], ahead=ahead, renumbered_to=(g['c2'] - ahead) % 65536, units_by_sound=round(real, 3))
            S.log('  %s: counters run %d %s across units %d-%d; filled with %d units by the sound; %d and every counter after it %s by %d' % (
                name, abs(ahead), 'ahead' if ahead > 0 else 'behind', g['c1'], g['c2'], k, g['c2'], 'lowered' if ahead > 0 else 'raised', abs(ahead)))
        rep['video_gaps_final'] = [(g['c1'], g['c2'], g['n'], g.get('checked')) for g in vgs]
        s_first = vgs[0]['s_from']; s_last = vgs[-1]['s_to']
        q0 = S.vseq_of_stream(s_first); q1 = S.vseq_of_stream(s_last)
        # include transfers with unusual packets nearby, and the run of all-long transfers the device sends after a gap
        while q0 - 1 in S.vseqs[1:] and S.vstats(q0 - 1)[3]: q0 -= 1
        while q1 + 1 in S.vseqs[:-1] and (S.vstats(q1 + 1)[2] == S.vnpk or S.vstats(q1 + 1)[3]) and R.tx[(0x83, q1 + 1)][1] < k_limit: q1 += 1
        fseqs = [s for s in S.vseqs if q0 - 6 <= s <= q0 - 1 and S.vstats(s)[0] == S.vnpk]
        # new stream of the window
        k0 = R.tx[(0x83, q0)][0]; so0 = [s for s, k in R.vpk if k == k0][0]
        def win_stream(q_last):
            k1 = R.tx[(0x83, q_last)][1]; so1 = [s for s, k in R.vpk if k == k1][0] + R.recs[k1][7]; return so1
        # each gap's new units, unit by unit (see DM): the capture's counter c from the clip's unit c + its offset. A run-ahead
        # (or run-behind) glitch's units all come at FILL_OFF: they are the tape's units before the counters after it, which a
        # run-behind fill numbers up to and past c2 (its own counter c2 then moves on by the run-behind)
        # Where the clip has no unit at all, the capture's own unit at that counter is kept as it is (a stall the render covers).
        # Where neither has one, the counter is left out only after a broken unit, as the Shuttle leaves one out: after a whole
        # unit the parser takes a skipped counter for a broken stream and drops the unit before it too (2026-12-07 preview:
        # 38987 then 38989 cost 38987 and 80 frames' audio times, 2 slots blue), so such a gap is left as it is.
        clip_broken = []; clip_absent = []; capture_kept = []
        T_OWN = {}
        for i, (o, c, fm, ok) in enumerate(R.marks):
            if fm == 0xe801 and i + 1 < len(R.marks): T_OWN.setdefault(c, []).append((o, R.marks[i + 1][0]))
        def fill(g):
            row7 = t_rows(g['c1'])[7]; o_g = OFF if g.get('jump') else None; units = []; whole = 0; prev_broken = False; skip = 0
            nb_fill = len(clip_broken)
            for j in range(1, g['n'] + 1):
                c = g['c1'] + j; o = off_for(c) if o_g is None else o_g; a = (c + o) % 65536
                num = c % 65536 if g.get('jump') else new_c(c)              # the counter as the patched capture has it
                own = [x for x in T_OWN.get(c % 65536, []) if g['s_from'] <= x[0] < g['s_to']]
                if skip:                                                   # inside a clip span put in whole: the Shuttle skipped it
                    skip -= 1; clip_absent.append(num); continue
                if a in DM and (DM[a][2] - 1 > g['n'] - j or g.get('jump') and DM[a][2] > 1):
                    return None, 'the clip\'s broken unit %d runs past the gap' % a     # its span would swallow a unit after the gap
                if a in DU or PAIRING != 'same':
                    units.append(unit_bytes(c, make_rows(c, row7, o_g))); whole += 1; prev_broken = False
                elif a in DM:
                    # every picture header in the span moves into the capture's numbering, the inner ones too (a stall's stale
                    # header): the parser weighs a marker by its counter's step from the run's, which must stay the clip's
                    u = bytearray(dv[DM[a][0]:DM[a][1]])
                    for mo, mc, mfm, _ in D.marks:
                        if DM[a][0] <= mo < DM[a][1] and (mfm & 0xff00) == 0xe800:
                            q = mo - DM[a][0]; u[q + 4:q + 6] = ((mc - a + c) % 65536).to_bytes(2, 'little')
                    units.append(bytes(u)); clip_broken.append(num)
                    prev_broken = True; skip = DM[a][2] - 1
                elif g.get('jump'):
                    # a run-ahead or run-behind glitch's units come from the clip, every one: the renumbering after it counts them
                    raise ClipHasNothing('the clip has no unit %d of the counter glitch %d-%d' % (c % 65536, g['c1'], g['c2']))
                elif own:
                    o0, o1 = own[0]; units.append(bytes(R.v[o0:o1])); capture_kept.append(num); prev_broken = o1 - o0 != UNIT
                elif prev_broken: clip_absent.append(num)
                else: return None, 'neither capture has unit %d, after a whole unit' % (c % 65536)
            if not whole:
                # no whole unit from the clip: its broken ones are taken only when they hold more picture than the capture's
                # own bytes there (2026-12-08, 13-11-20 at 1:32:53: the recapture's stall kept both frames' field 1 whole,
                # 702 picture rows, the capture 105; the render rebuilds a lost field from the one that arrived)
                mine, theirs = picture_rows(R.v[g['s_from']:g['s_to']]), sum(picture_rows(u) for u in units)
                if g.get('jump') or not clip_broken[nb_fill:] or theirs <= mine:
                    return None, 'the clip has none of units %d-%d whole (its broken ones hold %d picture rows, the capture %d)' % (
                        (g['c1'] + 1) % 65536, (g['c1'] + g['n']) % 65536, theirs, mine)
                S.log('  %s: gap %d-%d from the clip\'s broken units: %d picture rows against the capture\'s %d' % (name, g['c1'], g['c2'], theirs, mine))
            return units, None
        # each gap is filled or, where the clip has nothing for it, left as the capture has it (its own bytes, listed); the
        # broken/absent/kept lists hold only the filled gaps' units. A cluster with no gap filled is left as it is.
        fills = []; gaps_left = []
        for g in vgs:
            nb0, nc0, nk0 = len(clip_broken), len(clip_absent), len(capture_kept)
            units, why = fill(g)
            if units is None:
                del clip_broken[nb0:], clip_absent[nc0:], capture_kept[nk0:]
                units = [bytes(R.v[g['s_from']:g['s_to']])]; gaps_left.append((g['c1'], g['c2'], why)); g['left'] = True
                S.log('  %s: gap %d-%d left as it is: %s' % (name, g['c1'], g['c2'], why))
            fills.append(units)
        if len(gaps_left) == len(vgs): raise ClipHasNothing('; '.join(w for _, _, w in gaps_left))
        rep['video_gaps_left'] = gaps_left
        def assemble(q_last):
            so1 = win_stream(q_last); out = bytearray(); pos = so0
            for g, units in zip(vgs, fills):
                out += R.v[pos:g['s_from']]
                for u in units: out += u
                pos = g['s_to']
            out += R.v[pos:so1]; return out
        # extend the window until the packet-size mix is near the usual one (by arithmetic; the stream is assembled once)
        delta = sum(sum(len(u) for u in units) - (g['s_to'] - g['s_from']) for g, units in zip(vgs, fills))
        nb = sum(S.vstats(s)[1] for s in range(q0, q1 + 1)) + delta; n_old = sum(S.vstats(s)[0] for s in range(q0, q1 + 1))
        while True:
            best = None
            # every packet holds 2816 or 2848 bytes, so the packet count P lies in [nb/2848, nb/2816]: the transfers to try
            # follow from the bytes (a fixed 0-39 extra transfers capped a rebuilt hole at ~18 units; a disconnect's is hundreds)
            base = -(-n_old // S.vnpk); fit_lo = max(0, -(-nb // (2848 * S.vnpk)) - base - 1); fit_hi = max(fit_lo, nb // (2816 * S.vnpk) - base + 1)
            for k in range(fit_lo, fit_hi + 1):
                P = whole_tx(S.vnpk, n_old, k); rem = nb - 2816 * P
                if rem < 0: break
                if rem > 32 * P: continue
                f = rem / 32 / P
                if best is None or abs(f - F_LONG) < abs(best[1] - F_LONG): best = (k, f, P, rem)
            if best and abs(best[1] - F_LONG) <= 0.02: break
            # at the limits the window stops, fitted or not: one that never fits fails below, by name, instead of running on
            # into the next cluster or past the stretch (2026-12-07 review)
            if q1 - q0 >= 700 or q1 + 1 not in S.vseqs[:-3] or R.tx[(0x83, q1 + 1)][1] >= k_limit: break
            q1 += 1; nb += S.vstats(q1)[1]; n_old += S.vstats(q1)[0]
        ns = assemble(q1); assert len(ns) == nb, (len(ns), nb)
        assert best, 'no whole number of video transfers fits'
        k, f, P, rem = best; n_long, odd = divmod(rem, 32)
        # transfers added = the rebuilt window's count minus the original's; it is k only when the original window's packets
        # filled whole transfers (partial transfers either side of a host loss make it one or more fewer)
        kv = P // S.vnpk - (q1 - q0 + 1)
        sizes = [2848 if b else 2816 for b in spread(n_long, P)]
        if odd: sizes[-1] += odd if sizes[-1] == 2816 else odd - 32 if False else odd
        assert sum(sizes) == len(ns), (sum(sizes), len(ns))
        vnew = (ns, sizes); vwin = (q0, q1)
        rep.update(video_window=[q0, q1], video_added_transfers=kv, video_long_share=round(f, 4), video_odd_bytes=odd, video_bytes_added=len(ns) - (win_stream(q1) - so0),
                   video_units_filled=[[(g['c1'] + 1) % 65536, (g['c1'] + g['n']) % 65536] if g.get('jump') else [new_c(g['c1'] + 1), new_c(g['c1'] + g['n'])] for g in vgs if not g.get('left')],
                   clip_broken=sorted(clip_broken + clip_absent + capture_kept), clip_broken_kept=sorted(clip_broken), clip_absent=sorted(clip_absent),
                   capture_kept=sorted(capture_kept))
        if clip_broken or clip_absent or capture_kept:
            S.log('  %s: the clip\'s own damage in the gaps: units %s as the Shuttle sent them, units %s in neither; units %s the capture\'s own, kept' % (
                name, sorted(clip_broken), sorted(clip_absent), sorted(capture_kept)))
    # ================= audio
    anew = None; ka = 0; awin = None
    if ags:
        tab, cs_un, bad = interval_table(S)
        rep['cadence_table'] = tab; rep['cadence_conflicts'] = bad
        res_un = {R.resyncs[j][0]: cs_un[j] for j in range(len(cs_un))}
        if jump:
            # While the Shuttle loses lock its resyncs can drift a few samples before the glitch: an interval short, normal ones,
            # then the glitch's long by as much (2026-11-18: 6400 samples for 4 units, three normal intervals, 3210 for 2).
            # Every sample is the tape's; only the resyncs moved. The glitch is taken together with the gaps before it when
            # the whole span then holds its units' samples on the cadence, and its own samples are kept.
            last = (jump['c1'] + jump['k']) % 65536
            within = lambda g: 0 < (jump['c2'] - g['c1']) % 65536 <= (g['c2'] - g['c1']) % 65536
            fits = lambda a, b: 1601 * ((last - a['c1']) % 65536 + 1) <= b['sB'] - a['sA'] <= 1602 * ((last - a['c1']) % 65536 + 1)
            js = [i for i, g in enumerate(ags) if within(g)]
            if len(js) == 1 and not fits(ags[js[0]], ags[js[0]]):
                j = js[0]
                for a in range(j - 1, -1, -1):
                    if (last - ags[a]['c1']) % 65536 > 16: break
                    if fits(ags[a], ags[j]):
                        g, h = ags[a], ags[j]
                        rep['audio_gaps_taken_with_the_glitch'] = [(x['c1'], x['c2'], x['n']) for x in ags[a:j + 1]]
                        g.update(c2=h['c2'], n=h['sB'] - g['sA'], kc=(h['c2'] - g['c1']) % 65536, r2=h['r2'], sB=h['sB'])
                        del ags[a + 1:j + 1]
                        S.log('  %s: the resyncs before the glitch drifted (%s): its sound is kept whole from unit %d' % (
                            name, ', '.join('%d samples for %d units' % (x[2], (x[1] - x[0]) % 65536) for x in rep['audio_gaps_taken_with_the_glitch']), g['c1']))
                        break
        r_first = ags[0]['r1']; r_last = ags[-1]['r2']
        p0 = S.aseq_of_rec(r_first) - 1; p1 = S.aseq_of_rec(r_last) + 1
        while (0x84, p0) not in R.tx and p0 > S.aseqs[0]: p0 -= 1     # window edges on transfers that delivered something
        while (0x84, p1) not in R.tx and p1 < S.aseqs[-1]: p1 += 1
        assert p0 > S.aseqs[1] and p1 < S.aseqs[-2], 'audio gap too close to the edge of the saved stretch'
        for _ in range(2):
            while p0 - 1 in S.aseqs[2:] and any(S.astats(s)[1] not in S.a_usual or S.astats(s)[2] for s in range(max(S.aseqs[2], p0 - 3), p0)): p0 -= 1
            while p1 + 1 in S.aseqs[:-2] and any(S.astats(s)[1] not in S.a_usual or S.astats(s)[2] for s in range(p1 + 1, min(S.aseqs[-2], p1 + 4))): p1 += 1
        kA = R.tx[(0x84, p0)][0]; kB = R.tx[(0x84, p1)][1]
        ra0 = [s for s, k in R.apk if k == kA][0] // 24; ra1 = ([s for s, k in R.apk if k == kB][0] + R.recs[kB][7]) // 24
        s0 = int(R.sidx[ra0]); s1 = int(R.sidx[ra1 - 1]) + (0 if R.isr[ra1 - 1] else 1)      # samples [s0, s1) are in the window
        # pieces of the new sample stream, and where each resync goes (new sample index, counter)
        pieces = []; shift = 0; pos = s0; seams = []; new_res = []
        t_recs = R.arec[~R.isr]; d_recs = D.arec[~D.isr]
        for g in ags:
            sA, sB = g['sA'], g['sB']; ga = at_seam(g)
            span = (g['c2'] - g['c1']) % 65536
            if jump and 0 < (jump['c2'] - g['c1']) % 65536 <= span:
                # the run-ahead glitch: the capture's own samples are kept (the tape played on; only the Shuttle's counting
                # broke), and its resyncs from c1+1 to the last unit filled go back on the cadence; c2's resync stays put
                last = (jump['c1'] + jump['k']) % 65536; new_n = (last - g['c1']) % 65536; steps = new_n + 1; n = sB - sA
                if 1601 * steps <= n <= 1602 * steps:
                    ints = [1602 if b else 1601 for b in spread(n - 1601 * steps, steps)]
                    p = sA + shift
                    for j in range(steps - 1): p += ints[j]; new_res.append((p, (g['c1'] + j + 1) % 65536))
                    g.update(M=0, cp=sB, shift_before=shift, intervals=ints, kc=steps, jump=True)
                    seams.append(dict(counter_jump=True, kept_samples=n, resyncs_on_cadence=new_n, jump=[last, g['c2']]))
                    continue
                # its own samples do not fit the units the tape played (2026-11-18: 3210 for 2, the Shuttle's sound a few
                # samples long while it lost lock): the stretch's sound comes from the clip, as at any audio gap, over the
                # units the tape played; c2's resync and every counter after it are lowered with the rest
                assert abs(n - 1601.6 * steps) <= AUDIO_EXCESS_MAX, ('the glitch\'s %d samples are far from %d unit intervals' % (n, steps), name)
                g.update(kc=steps, jump=True); span = steps
                seams.append(dict(counter_jump=True, sound_from_clip=True, own_samples=n, jump=[last, g['c2']]))
            c1u = res_un[g['r1']]; exp = sum(tab[(c1u + j) % 5] for j in range(g['kc'])) if all((c1u + j) % 5 in tab for j in range(g['kc'])) else None
            # where the donor capture should be, from the two captures' unit clocks: the target's resync c sits 800 samples after the donor's resync c+OFF-1
            dres = {c: s for _, s, c in D.resyncs}
            def predicted(s_t, c):
                o = off_for(c)                                       # a gap after a run-ahead glitch sits at FILL_OFF_AFTER
                if PAIRING == 'same':
                    a = (c + o) % 65536; return dres[a] - s_t if a in dres else None
                a = (c + o - 1) % 65536
                return dres[a] + 800 - s_t if a in dres else None
            pr1 = predicted(sA, g['c1']); pr2 = predicted(sB, g['c2'])
            assert pr1 is not None and pr2 is not None, ('the donor capture has no resync for this moment', name)
            if True:
                # Every pairing, every seam (until 2026-10-24 only 'same' and an append seam): the unit clocks assume a
                # one-field shift puts the sound 800 samples off, but real passes measured 513-517 and 703 (the
                # 2026-10-23 second disconnect: the fine ±96 search then missed by ~100 and the plan refused).
                # two plays of one tape: the linear audio sits a few hundred samples off the unit clocks and drifts with tape speed
                # (measured 2026-10-20: -280 to -253 samples over 40 units), so the unit clocks only bound a full cross-correlation
                for side, (seg0, seg1) in (('before', (max(0, sA - 14000), sA - 2000)), ('after', (sB + 2000, min(sB + 14000, len(S.mono))))):
                    pr = pr1 if side == 'before' else pr2; dd, rr = align(S, D_mono, seg0, seg1, around=pr)
                    rep.setdefault('audio_coarse', []).append(dict(side=side, from_unit_clock=dd - pr, r=round(rr, 4)))
                    if rr > 0.8 and abs(dd - pr) < 8000:
                        if side == 'before': pr1 = dd
                        else: pr2 = dd
            def refine(seg0, seg1, pred):
                x = S.mono[seg0:seg1]; x = x - x.mean(); best = (-2, 0)
                for dd in range(-96, 97):
                    y = D_mono[seg0 + pred + dd:seg1 + pred + dd]; y = y - y.mean(); r = float((x * y).sum() / (np.sqrt((x * x).sum() * (y * y).sum()) + 1e-9))
                    if r > best[0]: best = (r, dd)
                return pred + best[1], best[0], 20 * np.log10(np.sqrt((x * x).mean()) / (1 << 24) + 1e-12)
            d1, r1, lv1 = refine(max(0, sA - 14000), sA - 2000, pr1); d2, r2, lv2 = refine(sB + 2000, min(sB + 14000, len(S.mono)), pr2)
            g['levels_db'] = [round(lv1, 1), round(lv2, 1)]
            if ga:
                # after an append seam the sound is the donor's own: both line-ups are exact, and the samples between are M
                assert r1 > 0.9 and r2 > 0.9, ('the sound either side of the append seam does not line up with the donor', name, r1, r2, rep.get('audio_coarse'), pr1, pr2)
                M = d2 - d1
                # how far the donor's sound sits off the capture's against the units: two passes measured +372 and -205; half
                # a unit or more means the donor is placed a unit out when the sound alone placed it. Where the picture placed
                # it, the unit is known and the offset is the passes' own (2026-11-18: +1112, a hard cut on the unit with 12
                # times the margin, while the other clip of that morning sat -390 off the same capture): only a whole unit or
                # more is refused, the intervals would then hide a unit the picture did not place.
                av = M + g['n'] - 1601.6 * g['kc']; rep['append_av_shift_samples'] = round(av); rep['append_placed_by_picture'] = APPEND_BY_PICTURE
                if APPEND_BY_PICTURE: assert abs(av) < 1601, ('the append seam would take up %d samples, a unit or more, though the picture placed the donor' % av, name)
                else: assert abs(av) <= 800, ('the append seam would take up %d samples: the donor is placed a unit out' % av, name)
            elif r1 > 0.9 and r2 > 0.9 and exp is not None:     # any pairing: drift between two plays has nothing to do with it
                # two plays differ in tape speed, so the line-up on each side also carries the drift between them; the device's
                # clock gives the count, and the difference is split between the two seams
                M = exp - g['n']; e = (d2 - d1) - M
                assert abs(e) <= 24, ('the two plays drift too far apart across the gap', name, e)
                d1 += e // 2; d2 = d1 + M; g['drift_split'] = e
            elif r1 > 0.9 and r2 > 0.9: M = d2 - d1
            elif exp is not None:
                # too little signal on one side to line up by ear: the cadence gives the count, the side with signal (or the unit clocks) the position
                M = exp - g['n']
                if r1 > 0.9: d2 = d1 + M
                elif r2 > 0.9: d1 = d2 - M
                else: d1 = pr1; d2 = d1 + M
                assert abs(d1 - pr1) <= 4 and abs(d2 - pr2) <= 4, ('unit clocks and cadence disagree', name, d1 - pr1, d2 - pr2)
                assert max(lv1 if r1 <= 0.9 else -200, lv2 if r2 <= 0.9 else -200) < -50, ('audio present but it does not line up with the donor capture', name, r1, r2, lv1, lv2)
            else: raise AssertionError(('audio does not line up and the cadence is unknown here', name, r1, r2))
            g.update(d1=d1, d2=d2, r1c=r1, r2c=r2, M=M, expected=exp)
            # M < 0: the Shuttle sent a few samples too many (2026-11-18: a 1603-sample interval beside a +512 unit, and a run-ahead
            # glitch 7 long); the clip's sound replaces the stretch with the right count. More than a few is a misplaced clip.
            assert M > -AUDIO_EXCESS_MAX, ('the stretch has %d samples more than the clip\'s sound: the clip is not placed here' % -M, name)
            # the device's cadence may restart at a gap; the missing samples come from the line-up, the intervals must then fit
            n1602 = g['n'] + M - 1601 * g['kc']
            if not ga: assert 0 <= n1602 <= g['kc'], ('intervals cannot hold the samples', g['n'], M, g['kc'])
            # change point between the two alignments
            lo = max(300, sA - 3000); hi = min(len(S.mono) - 300, sB + 3000); idx = np.arange(lo, hi)
            e1 = np.abs(S.mono[idx] - D_mono[idx + d1]); e2 = np.abs(S.mono[idx] - D_mono[idx + d2])
            cost = np.concatenate([[0], np.cumsum(e1)]) + (e2.sum() - np.concatenate([[0], np.cumsum(e2)]))
            # the samples are missing between the resyncs either side (sA, sB), so the splice is too: searched over the whole
            # window, a weak match between two plays put it before sA (2026-10-26: 2 samples went into the interval before
            # a 1600-sample one, making it 1604)
            in_lo, in_hi = max(lo + 80, sA + 80), min(hi - 80, sB - 80)
            assert in_lo < in_hi, ('the gap\'s interval is too short to splice in', name, sA, sB)
            cp = int(np.argmin(cost[in_lo - lo:in_hi - lo + 1])) + in_lo
            box = lambda x: np.convolve(x, np.ones(48) / 48, 'same')
            e1s, e2s = box(e1), box(e2); base = np.median(np.concatenate([e1s[:max(50, cp - lo - 400)], e2s[min(len(e2s) - 50, cp - lo + 400):]])) + 1
            b1 = cp
            while b1 - 1 > in_lo and e1s[b1 - 1 - lo] > 4 * base: b1 -= 1
            b2 = cp
            while b2 + 1 < in_hi and e2s[b2 - lo] > 4 * base: b2 += 1
            w1 = np.arange(b1 - 72, b1 - 8); j1 = w1[np.argmin(np.abs(S.mono[w1 - 1] - D_mono[w1 - 1 + d1]) + np.abs(S.mono[w1] - D_mono[w1 + d1]))]
            w2 = np.arange(b2 + 8, b2 + 72); j2 = w2[np.argmin(np.abs(S.mono[w2 - 1] - D_mono[w2 - 1 + d2]) + np.abs(S.mono[w2] - D_mono[w2 + d2]))]
            cut1, cut2 = int(j1), int(j2)
            assert pos <= cut1 < cut2, (pos, cut1, cut2)
            pieces.append(('t', pos, cut1)); pieces.append(('d', cut1 + d1, cut2 + d2)); pos = cut2
            seams.append(dict(drift_split=g.get('drift_split'), levels_db=g['levels_db'], change_point=cp, corrupt_span=[int(b1), int(b2)], cut1=cut1, cut2=cut2, donor=[cut1 + d1, cut2 + d2], replaced=cut2 - cut1, inserted=cut2 + d2 - cut1 - d1, M=M, r=[round(r1, 4), round(r2, 4)],
                              expected_from_cadence=exp, got=g['n'] + M))
            # new resyncs between c1 and c2, on the cadence continuing from c1 (the last intervals absorb a cadence restart)
            ints = [tab.get((c1u + j) % 5, 1602) for j in range(g['kc'])]; need = g['n'] + M; j = g['kc'] - 1
            if ga:                                       # the two passes' offset spread over the seam's intervals
                q, rm = divmod(need, g['kc']); ints = [q + (1 if i < rm else 0) for i in range(g['kc'])]
                assert all(abs(x - 1601.6) <= 800 for x in ints), ('an append seam interval would be more than half a unit off', ints)
            while sum(ints) != need:
                ints[j] += 1 if sum(ints) < need else -1; assert ints[j] in (1601, 1602), ('cadence cannot be met', ints, need); j -= 1
            p = sA + shift
            for j in range(g['kc'] - 1):
                p += ints[j]; new_res.append((p, (g['c1'] + j + 1) % 65536))
            g['cp'] = cp; g['shift_before'] = shift; shift += M; g['intervals'] = ints
        # extend the window until the packet-size mix is near the usual one
        inserted = shift + sum(g['kc'] - 1 - sum(1 for ri, _, _ in R.resyncs if g['r1'] < ri < g['r2']) for g in ags)
        n_old = sum(S.astats(s)[0] for s in range(p0, p1 + 1)); r_old = sum(S.astats(s)[1] for s in range(p0, p1 + 1)) // 24
        def best_fit(n_old, Rn):
            best = None
            # every packet holds 4 or 8 records, so P lies in [Rn/8, Rn/4] (a fixed 0-59 extra transfers capped a hole at ~0.6 s)
            base = -(-n_old // S.anpk); fit_lo = max(0, -(-Rn // (8 * S.anpk)) - base - 1); fit_hi = max(fit_lo, Rn // (4 * S.anpk) - base + 1)
            for k in range(fit_lo, fit_hi + 1):
                P = whole_tx(S.anpk, n_old, k); eights = (Rn - 4 * P) // 4
                if eights < 0: break
                if eights > P: continue
                f = eights / P
                if best is None or abs(f - F_EIGHT) < abs(best[1] - F_EIGHT): best = (k, f, P, eights)
            return best
        while True:
            best = best_fit(n_old, r_old + inserted)
            if best and p1 - p0 + 1 >= 40 and (abs(best[1] - F_EIGHT) <= 0.002 or p1 - p0 >= 500 or p1 + 1 not in S.aseqs[:-3]): break
            if p1 + 1 not in S.aseqs[:-3] or R.tx[(0x84, p1 + 1)][1] >= k_limit: break
            p1 += 1; n_old += S.astats(p1)[0]; r_old += S.astats(p1)[1] // 24
        kB = R.tx[(0x84, p1)][1]; ra1 = ([s for s, k in R.apk if k == kB][0] + R.recs[kB][7]) // 24
        s1 = int(R.sidx[ra1 - 1]) + (0 if R.isr[ra1 - 1] else 1)
        assert pos <= s1 and ra1 - ra0 == r_old, (pos, s1, ra1 - ra0, r_old)
        pieces.append(('t', pos, s1))
        # existing resyncs of the window: same place before a gap's change point, moved by the samples inserted before it
        for ri, sidx, c in R.resyncs:
            if ra0 <= ri < ra1:
                if any(g['r1'] < ri < g['r2'] for g in ags): continue
                sh = 0
                for g in ags:
                    if sidx > g['cp'] or (sidx == g['sB']): sh = g['shift_before'] + g['M']
                new_res.append((sidx + sh, c))
        new_res.sort(); assert len(set(p for p, c in new_res)) == len(new_res)
        samples = []
        for kind, a, b in pieces: samples += rec24(t_recs[a:b]) if kind == 't' else rec24(d_recs[a:b])
        nsamp = len(samples); assert nsamp == (s1 - s0) + shift
        out = []; ri = 0; rr = [(p - s0, c) for p, c in new_res]
        for i in range(nsamp + 1):
            while ri < len(rr) and rr[ri][0] == i: out.append(SYNC + int(rr[ri][1]).to_bytes(2, 'little') + b'en'); ri += 1
            if i < nsamp: out.append(samples[i])
        assert ri == len(rr), ('a resync fell outside the window', rr[ri:], nsamp)
        # packets
        Rn = len(out); assert Rn == r_old + inserted, (Rn, r_old, inserted)
        best = best_fit(n_old, Rn)
        assert best, 'no whole number of audio transfers fits'
        k, f, P, eights = best; odd = Rn - 4 * P - 4 * eights
        ka = P // S.anpk - (p1 - p0 + 1)          # as for video: the rebuilt count minus the original's
        prev_al = R.recs[R.tx[(0x84, max(s for s in S.aseqs if s < p0))][1]][7]
        flags = spread(eights, P)
        if abs(f - 0.5) < 0.02 and flags[0] == (prev_al == 192): flags = flags[1:] + flags[:1]      # keep the 192/96 alternation going across the window start
        sizes = [8 if b else 4 for b in flags]
        if odd:
            j = max(i for i, x in enumerate(sizes) if x == 4); sizes[j] += odd
        assert sum(sizes) == Rn
        anew = (out, sizes); awin = (p0, p1)
        rep.update(audio_window=[p0, p1], audio_added_transfers=ka, audio_eight_share=round(f, 4), audio_odd_records=odd, audio_records_added=Rn - (ra1 - ra0), seams=seams,
                   resyncs_added=[c for g in ags for c in [(g['c1'] + j + 1) % 65536 for j in range(g['kc'] - 1)]])
    # ================= file range and transfer order
    bis = []
    if vwin: bis += [R.tx[(0x83, vwin[0])][2], R.tx[(0x83, vwin[1])][2]]
    if awin: bis += [R.tx[(0x84, awin[0])][2], R.tx[(0x84, awin[1])][2]]
    b_lo, b_hi = min(bis), max(bis)
    assert b_lo > 2 and b_hi < len(R.blocks) - 3, 'window touches the edge of the saved stretch'
    k_lo = R.blocks[b_lo][2]; k_hi = R.blocks[b_hi][3]
    f_lo = R.recs[k_lo][0]; f_hi = R.recs[k_hi][0] + 24 + R.recs[k_hi][7]
    def transfers(ep, win, new, k_add, npk, req):
        """list of transfer byte strings for this endpoint inside the file range, in order"""
        seqs = [seq for e, seq, k0, k1 in R.blocks[b_lo:b_hi + 1] if e == ep]; outl = []
        if not seqs: return outl
        if win is None:
            for s in seqs:
                k0, k1, _ = R.tx[(ep, s)]; outl.append(bytes(R.b[R.recs[k0][0] - R.p0:R.recs[k1][0] + 24 + R.recs[k1][7] - R.p0]))
            return outl
        for s in seqs:
            if s < win[0]:
                k0, k1, _ = R.tx[(ep, s)]; outl.append(bytes(R.b[R.recs[k0][0] - R.p0:R.recs[k1][0] + 24 + R.recs[k1][7] - R.p0]))
        data, sizes = new; n_tx = len(sizes) // npk; assert n_tx * npk == len(sizes); o = 0; i = 0
        for t in range(n_tx):
            bb = bytearray()
            for pi in range(npk):
                L = sizes[i] * (24 if ep == 0x84 else 1); i += 1
                pay = b''.join(data[o:o + L // 24]) if ep == 0x84 else bytes(data[o:o + L]); o += (L // 24 if ep == 0x84 else L)
                bb += H.pack(MAGIC, 0, ep, pi, win[0] + t, 0, req, L) + pay
            outl.append(bytes(bb))
        assert o == len(data)
        for s in seqs:
            if s > win[1]:
                k0, k1, _ = R.tx[(ep, s)]; bb = bytearray(R.b[R.recs[k0][0] - R.p0:R.recs[k1][0] + 24 + R.recs[k1][7] - R.p0]); p = 0
                while p < len(bb):
                    m, t_, e_, pi, sq, st, rq, al = H.unpack_from(bb, p); struct.pack_into('<I', bb, p + 8, sq + k_add); p += 24 + al
                outl.append(bytes(bb))
        return outl
    VT = transfers(0x83, vwin, vnew, kv, S.vnpk, VREQ); AT = transfers(0x84, awin, anew, ka, S.anpk, AREQ)
    # order: both endpoints spread evenly through the range, as the device's callbacks arrive
    ev = sorted([((j + 0.5) / len(VT), 0, j) for j in range(len(VT))] + [((j + 0.5) / len(AT), 1, j) for j in range(len(AT))])
    # ticks and other notes keep their place by the share of data records before them
    # a host-loss record names slots that were never read; inside a range whose gap on that endpoint is now filled it no longer describes the file
    filled_eps = ({0x83} if vwin else set()) | ({0x84} if awin else set())
    # so does a transfer-error record: the transfer it describes is replaced. The once-per-session 'control truth lost'
    # marker (TransferError, pkt_index 0xFFFE) describes the session, not a transfer, and is always kept.
    gone = lambda r: r[2] in filled_eps and (r[1] == 1 or (r[1] == 2 and r[3] != 0xFFFE))
    dropped = [R.recs[k] for k in range(k_lo, k_hi + 1) if gone(R.recs[k])]
    rep['host_loss_records_removed'] = [dict(ep=r[2], seq=r[4], slots=r[6]) for r in dropped if r[1] == 1]
    rep['transfer_error_records_removed'] = [dict(ep=r[2], seq=r[4], pkt_index=r[3], status=r[5]) for r in dropped if r[1] == 2]
    notes = [(k, R.recs[k]) for k in range(k_lo, k_hi + 1) if R.recs[k][1] != 0 and not gone(R.recs[k])]
    n_data = (k_hi - k_lo + 1) - len(notes); done_frac = []
    for k, r in notes: done_frac.append(((k - k_lo - sum(1 for kk, _ in notes if kk < k)) / max(1, n_data), bytes(R.b[r[0] - R.p0:r[0] - R.p0 + 24 + (r[7] if r[1] == 3 else 0)])))
    out = bytearray(); total_new = sum(len(x) for x in VT) + sum(len(x) for x in AT); ni = 0; first_ep = R.blocks[b_lo][0]
    if (ev[0][1] == 0) != (first_ep == 0x83) and len(ev) > 1 and ev[1][1] != ev[0][1]: ev[0], ev[1] = ev[1], ev[0]
    for _, e, j in ev:
        while ni < len(done_frac) and done_frac[ni][0] <= len(out) / total_new: out += done_frac[ni][1]; ni += 1
        out += VT[j] if e == 0 else AT[j]
    while ni < len(done_frac): out += done_frac[ni][1]; ni += 1
    rep.update(file_from=f_lo, file_to=f_hi, old_bytes=f_hi - f_lo, new_bytes=len(out), order=''.join('V' if e == 0 else 'A' for _, e, j in ev)[:80])
    cshift = None
    if jump:
        # where the renumbering starts: the first header or resync from the glitch's end on; every one before it is earlier
        # A run-behind fill numbers its last units c2, c2+1, ... as the capture's own units from c2 on are numbered until they
        # are moved on: of each such counter, the first header and the first resync (in file order) are the fill's.
        extra = {(jump['c2'] + i) % 65536 for i in range(max(0, -jump['ahead']))}; seen = set(); pre = []; post = []
        for p, c, kind in sorted(renum.items(out)):
            if c in extra and (c, kind) not in seen: seen.add((c, kind)); pre.append(p)
            elif after_jump(c): post.append(p)
            else: pre.append(p)
        assert post and (not pre or max(pre) < min(post)), ('the units and resyncs either side of the glitch interleave in the file', name)
        cshift = dict(at=min(post), counts=jump['ahead']); rep['counter_shift'] = cshift; JUMP_DONE = True
    return dict(file_from=f_lo, file_to=f_hi, data=bytes(out), kv=kv, ka=ka, rep=rep, counter_shift=cshift)

SOUND_SLACK = 0.05     # a gap's sound is complete when it holds the units its counters count, to within this share of a unit
SOUND_PHASE = 400      # samples: the clip unit must land this close to where the sound puts it (a quarter unit; two plays drift by tens)
SOUND_R = 0.8          # the cross-correlation a line-up by ear needs

def build_by_sound(S, vgs, anchor, est_off, name, k_limit=1 << 60):
    """The gaps of a cluster the whole-cluster build refuses (2026-11-19: half-unit run-ahead glitches, a clip with its own lock
    loss inside) that can still be filled one by one: a gap whose sound holds exactly the units its counters count (the picture is
    missing, the sound is all there), from the clip unit the sound lines up with. anchor (c, off): a whole unit on a side of the
    cluster the picture placed, and its clip offset; it calibrates where the clip's resyncs sit against the sound (two plays sit a
    few hundred samples apart against their units). Each gap is then placed by the sound around it, cross-correlated with the
    clip's, so glitches between it and the anchor (run-ahead in either capture, a field slip) cannot carry a wrong offset to it:
    the clip unit must land within SOUND_PHASE of where the sound puts it, at both of the gap's edges. Run-ahead gaps, and gaps
    the sound cannot place, are left as they are, by name. The capture's samples are kept: only picture units are put in."""
    global OFF_MAP, OFF_AFTER, JUMP_DONE, OFF
    R = S.R; rsa = {c: s for _, s, c in R.resyncs}; ca, oa = anchor
    cs = unwrap([ca] + [g[k] for g in vgs for k in ('c1', 'c2')]); lo, hi = min(cs), max(cs)
    D = load_donor((lo + oa - 3) % 65536, hi - lo + 6, est_off)
    drs = {c: s for _, s, c in D.resyncs}; DU = D.whole_units(); DL, DR = D.pcm(); Dm = (DL + DR).astype(np.float64)
    dk = sorted(drs, key=lambda c: drs[c]); dpos = np.array([drs[c] for c in dk])
    def by_ear(s_t, around):
        d, r = align(S, Dm, max(0, s_t - 6000), min(len(S.mono), s_t + 6000), around=around, reach=4000 if around is not None else 8000)
        return (d, r) if r >= SOUND_R else (None, r)
    assert ca in rsa and (ca + oa) % 65536 in drs, ('the anchor unit has no resync in one of the captures', name, ca)
    da, ra = by_ear(rsa[ca], None)
    assert da is not None, ('the sound at the anchor does not line up with the clip', name, round(ra, 3))
    phase = drs[(ca + oa) % 65536] - (rsa[ca] + da)          # the clip's resync for the anchor's picture, against the same sound
    def clip_unit(s_t, d):
        """the clip counter whose resync sits where the sound puts target sample s_t's unit, and how far off it lands"""
        want = s_t + d + phase; i = int(np.argmin(np.abs(dpos - want))); return dk[i], int(dpos[i] - want)
    take = []; left = []
    for g in vgs:
        a, b = (g['c1'] + 1) % 65536, g['c2'] % 65536
        if a not in rsa or b not in rsa or g['c1'] % 65536 not in rsa: left.append((g['c1'], g['c2'], 'a resync is missing at its edges')); continue
        units = (rsa[b] - rsa[a]) / 1601.6
        if abs(units - g['n']) > SOUND_SLACK:
            left.append((g['c1'], g['c2'], 'its sound holds %.2f units for %d counted (the counters ran ahead)' % (units, g['n']))); continue
        d, r = by_ear(rsa[g['c1'] % 65536], da)
        if d is None: left.append((g['c1'], g['c2'], 'its sound does not line up with the clip (r %.2f)' % r)); continue
        k1, e1 = clip_unit(rsa[g['c1'] % 65536], d); k2, e2 = clip_unit(rsa[b], d)
        off = ((k1 - g['c1']) + 32768) % 65536 - 32768
        if abs(e1) > SOUND_PHASE or abs(e2) > SOUND_PHASE or (k2 - k1) % 65536 != (b - g['c1']) % 65536:
            left.append((g['c1'], g['c2'], 'no run of clip units lands on it (%+d and %+d samples off, clip %d-%d)' % (e1, e2, k1, k2))); continue
        need = [(c + off + dd) % 65536 for c in range(g['c1'] + 1, g['c1'] + g['n'] + 1) for dd in ((0,) if PAIRING == 'same' else (-1, 0))]
        if not all(u in DU for u in need): left.append((g['c1'], g['c2'], 'the clip has no whole picture unit for it at %+d' % off)); continue
        take.append((g, off)); S.log('  %s: gap %d-%d by the sound at %+d (the clip\'s units land %+d and %+d samples off)' % (name, g['c1'], g['c2'], off, e1, e2))
    for c1, c2, why in left: S.log('  %s: gap %d-%d left as it is: %s' % (name, c1, c2, why))
    assert take, ('no gap of the cluster can be filled by its sound', [(c1, c2, why) for c1, c2, why in left])
    offs = [off for _, off in take]
    assert max(offs) - min(offs) < 90, ('the gaps\' offsets spread over more than the clip read', offs)
    m = {}
    for g, off in take:                                     # the units either side (widening looks up to 3) take the gap's offset,
        for c in range(g['c1'] - 3, g['c2'] + 4): m.setdefault(c % 65536, off)
    for g, off in take:                                     # and each gap's own units always its own
        for c in range(g['c1'], g['c2'] + 1): m[c % 65536] = off
    saved = (OFF, OFF_AFTER)
    OFF_MAP = m; OFF_AFTER = None; JUMP_DONE = False; OFF = min(offs)
    try: res = build_cluster(S, [g for g, _ in take], [], est_off, name, k_limit)
    finally: OFF_MAP = None; OFF, OFF_AFTER = saved
    res['rep']['by_sound'] = dict(anchor=[ca, oa], phase=phase, gaps=[dict(c1=g['c1'], c2=g['c2'], off=off) for g, off in take], left=left)
    return res

def apply(R, mods):
    """the stretch with every modification applied and later sequence numbers shifted"""
    out = bytearray(); pos = R.p0; ov = oa = 0
    def copy(a, b, ov, oa):
        bb = bytearray(R.b[a - R.p0:b - R.p0])
        if ov or oa:
            p = 0
            while p < len(bb):
                m, t, ep, pi, sq, st, rq, al = H.unpack_from(bb, p)
                if t in (0, 2): struct.pack_into('<I', bb, p + 8, sq + (ov if ep == 0x83 else oa if ep == 0x84 else 0))
                p += 24 + (al if t in (0, 3) else 0)
        return bb
    for m in sorted(mods, key=lambda m: m['file_from']):
        out += copy(pos, m['file_from'], ov, oa)
        d = bytearray(m['data'])
        if ov or oa:
            p = 0
            while p < len(d):
                mg, t, ep, pi, sq, st, rq, al = H.unpack_from(d, p)
                if t in (0, 2): struct.pack_into('<I', d, p + 8, sq + (ov if ep == 0x83 else oa if ep == 0x84 else 0))
                p += 24 + (al if t in (0, 3) else 0)
        out += d; pos = m['file_to']; ov += m['kv']; oa += m['ka']
    out += copy(pos, R.p0 + len(R.b), ov, oa)
    return bytes(out)

def check(b, p0, log, seam_units=(), found=None, known=(), clip=()):
    """structural check of a filled stretch: sequence continuity, whole transfers, every unit, every resync interval.
    seam_units: counters c whose interval c -> c+1 lies in an append seam, where the two passes' different audio offsets
    are taken up: such an interval may be anything within half a unit of 1601.6.
    found: a list given to collect the unit and resync problems, by counters; known: such problems the capture already had
    and a fill left alone (a sound fill leaves its cluster's other glitches as they are), which do not fail the check;
    clip: counters the fill put in as the clip had them, broken or not at all: a break whose every unit between is one of
    them is the clip's own damage, logged, and does not fail the check"""
    N = Region(b, p0); ok = True; last = {}
    for pos, t, ep, pi, seq, st, req, al in N.recs:
        if t != 0: continue
        if ep in last:
            ls, lp = last[ep]
            if not ((seq == ls and pi == lp + 1) or (seq == ls + 1 and pi == 0)): ok = False; log('  sequence break at %d: ep %#x %d/%d -> %d/%d' % (pos, ep, ls, lp, seq, pi))
        last[ep] = (seq, pi)
        if al > req: ok = False; log('  packet longer than its request at %d' % pos)
    npk = {e: npk_of(N.blocks, e) for e in (0x83, 0x84)}
    for e, seq, k0, k1 in N.blocks[1:-1]:
        if k1 - k0 + 1 != npk[e]: ok = False; log('  transfer %#x %d has %d packets' % (e, seq, k1 - k0 + 1))
    for r in N.recs:
        if r[1] == 1: log('  host-loss record left in the stretch: ep %#x seq %d, %d slots' % (r[2], r[4], r[6]))
    whole = [(off, c) for off, c, fm, okk in N.marks if okk and fm == 0xe801]
    for (o1, c1), (o2, c2) in zip(whole, whole[1:]):
        if o2 - o1 != UNIT or (c2 - c1) % 65536 != 1:
            key = ('unit', c1, c2, o2 - o1)
            if found is not None: found.append(key)
            between = [(c1 + i) % 65536 for i in range(1, (c2 - c1) % 65536)]
            if key in known: pass
            elif between and all(c in clip for c in between): log('  the clip\'s own damage after %d: next whole %d, %d bytes apart' % (c1, c2, o2 - o1))
            else: ok = False; log('  unit problem after %d: next %d, %d bytes apart' % (c1, c2, o2 - o1))
    for (i1, s1, c1), (i2, s2, c2) in zip(N.resyncs, N.resyncs[1:]):
        seam = c1 % 65536 in seam_units and abs(s2 - s1 - 1601.6) <= 800
        if (c2 - c1) % 65536 != 1 or (s2 - s1 not in (1601, 1602) and not seam):
            key = ('resync', c1, c2, s2 - s1)
            if found is not None: found.append(key)
            if key not in known: ok = False; log('  resync problem %d -> %d: %d samples' % (c1, c2, s2 - s1))
    return ok, N
