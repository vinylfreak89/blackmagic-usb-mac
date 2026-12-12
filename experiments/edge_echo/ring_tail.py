# A gauge for the text screens, which have no usable border: after the LAST character of a text line the screen is flat, so whatever
# follows it there is the fault.  The camera-shot equaliser's gain curve is scaled in strength (a) and moved in frequency (b); the right
# pair leaves the least ripple after the line ends.  Too strong a cut leaves the opposite ripple, so blurring cannot win.
# text_avg.npy: the mean of the still text screen's frames (stretch.py's text_luma.npy, frames 0..479) minus 1.5.
import numpy as np, ring_eq as E
np.set_printoptions(linewidth=250, precision=3, suppress=True)
def line_ends(A, depth=50):
    out = []
    for r in range(A.shape[0]):
        y = A[r]; bg = np.median(y[60:660]); dark = np.nonzero(y[60:600] < bg - depth)[0] + 60
        if len(dark) < 6 or bg < 150: continue
        c = dark[-1]
        if c > 560 or (y[c + 30:c + 90] < bg - 12).any() or y[c + 40:c + 90].std() > 3: continue
        out.append((r, c))
    return out
def tails(A, ends, g=None):
    t = []
    for r, c in ends:
        y = A[r, c - 60:c + 90]; z = y if g is None else E.apply(y, g); bg = z[100:150].mean(); t.append((z[64:96] - bg) / (bg - y[52:61].min()))
    return np.array(t)
def curve(base_db, a, b): return a * np.interp(E.F / b, E.F, base_db)
if __name__ == '__main__':
    A = np.load('text_avg.npy'); ends = line_ends(A); print('text-line ends used:', len(ends), ' rows', sorted({r for r, c in ends})[:40])
    base = E.gain_db(E.response(E.step_of('studio', range(0, 600, 4)))); t0 = tails(A, ends); half = np.arange(len(ends)) % 2 == 0
    print('as captured: after the line end, samples +4..+35 (median over line ends):'); print(np.median(t0, 0))
    print('ripple left after the line ends (rms), rows = strength a, columns = frequency scale b:'); bs = (0.8, 0.9, 1.0, 1.1, 1.2); print('  a\\b  ' + ' '.join('%6.2f' % b for b in bs) + '      (as captured %.3f)' % np.sqrt((t0 ** 2).mean()))
    best = None
    for a in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0):
        row = []
        for b in bs:
            g, _ = E.minimum_phase(curve(base, a, b)); t = tails(A, ends, g); e = np.sqrt((t[half] ** 2).mean()); row.append(e)
            if best is None or e < best[0]: best = (e, a, b)
        print(' %4.1f  ' % a + ' '.join('%6.3f' % x for x in row))
    e, a, b = best; g, _ = E.minimum_phase(curve(base, a, b)); t = tails(A, ends, g); print('least on the even line ends: strength %.1f, frequency scale %.1f; on the odd line ends: %.3f -> %.3f' % (a, b, np.sqrt((t0[~half] ** 2).mean()), np.sqrt((t[~half] ** 2).mean())))
    print('after the line end with that setting:'); print(np.median(t, 0)); np.savez('tail_fit.npz', a=a, b=b, g=g)
