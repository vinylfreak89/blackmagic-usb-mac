# Text screens, second trial: take away only what FOLLOWS a stroke (lags LAG0.. on), with taps that sum to zero, so flat areas and the
# stroke itself keep their level exactly.  Fitted on the even line ends, judged on the odd ones; the strokes' darkness is checked on a frame.
import numpy as np, ring_tail as T, sys
np.set_printoptions(linewidth=250, precision=3, suppress=True)
def fit(D, KS, ridge=0.01):
    A = np.stack([D[:, 64 - k:96 - k].ravel() for k in KS], 1); b = -D[:, 64:96].ravel(); n = len(KS); big = 1e3 * np.sqrt(len(b))
    g, *_ = np.linalg.lstsq(np.vstack([A, np.sqrt(ridge * len(b)) * np.eye(n), big * np.ones((1, n))]), np.r_[b, np.zeros(n), 0], rcond=None); return g
def apply(Y, KS, g):
    Z = Y.astype(float).copy()
    for k, a in zip(KS, g): Z[..., k:] += a * Y[..., :Y.shape[-1] - k]
    return Z
if __name__ == '__main__':
    A = np.load('text_avg.npy'); ends = T.line_ends(A); D = np.array([A[r, c - 60:c + 90] - A[r, c + 40:c + 90].mean() for r, c in ends]); D = D / np.array([-D[i, 52:61].min() for i in range(len(D))])[:, None]; half = np.arange(len(ends)) % 2 == 0
    L = np.load('text_luma.npy', mmap_mode='r'); Y = L[300].astype(float); reg = (slice(20, 200), slice(40, 560)); rms = lambda X: np.sqrt((X[:, 64:96] ** 2).mean())
    print('as captured: ripple after line ends (held-out half) %.3f; frame: darkest 2%% %.1f, brightest 2%% %.1f' % (rms(D[~half]), np.percentile(Y[reg], 2), np.percentile(Y[reg], 98)))
    for lag0 in (3, 4, 5, 6, 7):
        KS = np.arange(lag0, 29); g = fit(D[half], KS); Z = apply(D, KS, g); F = np.clip(apply(Y - 1.5, KS, g) + 1.5, 0, 255)
        print('lags %d..28: sum of taps %+.4f; ripple held-out %.3f; frame: mean %.1f, darkest 2%% %.1f, brightest 2%% %.1f; after the line end +4..+15: %s' % (lag0, g.sum(), rms(Z[~half]), F.mean(), np.percentile(F[reg], 2), np.percentile(F[reg], 98), np.median(Z[~half], 0)[64:76].round(2)))
        np.savez('keep_%d.npz' % lag0, KS=KS, g=g)
