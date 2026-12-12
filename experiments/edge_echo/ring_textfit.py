# Text screens: delayed copies of the picture (lags LAG0..28) added back so that the background after each text line's last character is
# flat.  Fitted on the even line ends, judged on the odd ones.  The last characters differ from line to line, so the fit sees many shapes.
import numpy as np, ring_eq as E, ring_tail as T, sys
np.set_printoptions(linewidth=250, precision=3, suppress=True)
LAG0 = int(sys.argv[1]) if len(sys.argv) > 1 else 3; KS = np.arange(LAG0, 29); RIDGE = 0.01
def rows(A, ends): return np.array([A[r, c - 60:c + 90] - A[r, c + 40:c + 90].mean() for r, c in ends]), np.array([A[r, c + 40:c + 90].mean() - A[r, c - 8:c + 1].min() for r, c in ends])
def fit(D):
    A = np.stack([D[:, 64 - k:96 - k].ravel() for k in KS], 1); b = -D[:, 64:96].ravel(); g, *_ = np.linalg.lstsq(np.vstack([A, np.sqrt(RIDGE * len(b)) * np.eye(len(KS))]), np.r_[b, np.zeros(len(KS))], rcond=None); return g
def apply(Y, g):
    Z = Y.astype(float).copy()
    for k, a in zip(KS, g): Z[..., k:] += a * Y[..., :Y.shape[-1] - k]
    return Z
if __name__ == '__main__':
    A = np.load('text_avg.npy'); ends = T.line_ends(A); D, dep = rows(A, ends); D = D / dep[:, None]; half = np.arange(len(ends)) % 2 == 0; g = fit(D[half]); Z = apply(D, g)
    rms = lambda X: np.sqrt((X[:, 64:96] ** 2).mean())
    print('lags %d..28, taps:' % LAG0, g); print('sum of taps %.3f' % g.sum())
    print('ripple after the line end: fitted half %.3f -> %.3f; held-out half %.3f -> %.3f' % (rms(D[half]), rms(Z[half]), rms(D[~half]), rms(Z[~half])))
    print('held-out, median after the line end +4..+35:'); print('  captured', np.median(D[~half], 0)[64:96]); print('  after   ', np.median(Z[~half], 0)[64:96])
    H = np.fft.rfft(np.r_[1, np.zeros(LAG0 - 1), g], E.NF); ed = np.arange(0, 4.4, 0.2); print('gain by frequency (dB), 0..4.2 MHz in 0.2 steps:'); print(np.array([20 * np.log10(np.abs(H[(E.F >= a) & (E.F < a + 0.2)]).mean()) for a in ed[:-1]]).round(1))
    np.savez('textfit_%d.npz' % LAG0, g=g, KS=KS)
