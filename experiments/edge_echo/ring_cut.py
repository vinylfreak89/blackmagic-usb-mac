# usage: python3 ring_cut.py EXPERIMENTS_DIR CAPTURE PROGRAMME_BYTE BULLETIN_BYTE
# find the byte offset where the programme gives way to the bulletin pages, by single-unit reads (3 MiB each), bisecting
import sys, os, numpy as np
E = sys.argv[1]; sys.path.insert(0, E); from tpc_slice import find_boundary, HDR, valid_header
CAP = sys.argv[2]; UNIT = 756_048; MARK = b"\x00\x00\xff\xff"
def unit_at(f, off):
    b0 = find_boundary(f, off); f.seek(b0); buf = f.read(3 << 20); p = 0; v = bytearray()
    while p + HDR.size <= len(buf) and valid_header(buf[p:p + HDR.size]):
        _, kind, ep, _, _, _, _, alen = HDR.unpack_from(buf, p)
        if kind == 0 and ep == 0x83: v += buf[p + HDR.size:p + HDR.size + alen]
        p += HDR.size + alen
    i = v.find(MARK)
    while i >= 0 and i + UNIT + 4 <= len(v):
        if v[i + UNIT:i + UNIT + 4] == MARK and v[i + 6:i + 8] == b"\x01\xe8": return np.frombuffer(bytes(v[i + 48:i + UNIT]), np.uint8).reshape(525, 1440)[:, 1::2].astype(float) - 1.5
        i = v.find(MARK, i + 4)
    return None
def kind(y):                              # 'B' bulletin (two-step border), 'P' programme, '?' cannot tell
    if y is None: return '?'
    r = y[np.r_[40:240, 303:503]]; ref = r[:, 24:60].mean(1); ok = (ref > 60) & (r[:, 24:60].std(1) < 25)
    if ok.sum() < 20: return '?'
    m = (r[ok] / ref[ok, None]).mean(0); p = m[4:7].mean() / m[10:13].mean(); return ('B' if p < 0.45 else 'P'), round(float(p), 2), int(ok.sum())
lo, hi = int(sys.argv[3]), int(sys.argv[4]); n = 0        # a byte offset known to be programme, one known to be bulletin
with open(CAP, 'rb', buffering=0) as f:
    while hi - lo > 12_000_000 and n < 14:
        mid = (lo + hi) // 2; k = kind(unit_at(f, mid)); n += 1; step = 0
        while k == '?' and step < 3: step += 1; k = kind(unit_at(f, mid + step * 8_000_000)); n += 1
        print(mid, k, flush=True)
        if k == '?': break
        if k[0] == 'P': lo = mid
        else: hi = mid
print('cut between bytes', lo, hi, '(%.1f s apart); reads %d' % ((hi - lo) / 24.0e6, n)); open('cut.txt', 'w').write('%d %d\n' % (lo, hi))
