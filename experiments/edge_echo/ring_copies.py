# A second capture (2026-12-11 19-55-07): the ring that follows sharp edges in the programme.  Run in a directory holding stretch.py's
# outputs named cut_luma.npy (the programme's last seconds), studio_luma.npy, text_luma.npy.  RESULT: this premise failed (README).
# Premise: the ring is a fixed train of delayed copies T apart, so adding back a few delayed copies of the captured picture (lags T, 2T, 3T,
# fixed weights) undoes it.  Falsifier: weights fitted on the hand-over stretch's left border do not flatten the border of the other two
# stretches, or the fitted weights change with the level the border rises to.
import numpy as np
np.set_printoptions(linewidth=250, precision=2, suppress=True)
PAD = 40; N0, N1 = 11, 56                                   # columns judged (the border's half height is near column 4.7)
def rows_of(name, frames, lo, hi):
    L = np.load(name + '_luma.npy', mmap_mode='r'); out = []
    for k in frames:
        y = L[k, :, :64].astype(float) - 1.5; ref = y[:, 30:62].mean(1); sd = y[:, 30:62].std(1); m = (sd < 11) & (ref >= lo) & (ref < hi) & (y.max(1) < 245)
        out.append(np.c_[y[m], ref[m]])
    return np.vstack(out)
def delayed(y, d):                                          # y delayed by d samples (fractional: linear between neighbours), along the last axis
    i = int(np.floor(d)); f = d - i; z = np.zeros_like(y); z[..., i:] = (1 - f) * y[..., :y.shape[-1] - i]; z[..., i + 1:] += f * y[..., :y.shape[-1] - i - 1]; return z
def correct(y, T, w):
    z = y.copy()
    for j, a in enumerate(w): z = z + a * delayed(y, (j + 1) * T)
    return z / (1 + np.sum(w))
def fit(R, J=3):
    y, L = R[:, :64], R[:, 64:]; d = np.concatenate([np.repeat(-L, PAD, 1), y - L], 1) / L; best = None
    for T in np.arange(3.0, 5.6, 0.1):
        A = np.stack([delayed(d, (j + 1) * T)[:, PAD + N0:PAD + N1].ravel() for j in range(J)], 1); b = -d[:, PAD + N0:PAD + N1].ravel(); w, *_ = np.linalg.lstsq(A, b, rcond=None); e = np.sqrt(((A @ w - b) ** 2).mean())
        if best is None or e < best[0]: best = (e, T, w)
    return best, np.sqrt((d[:, PAD + N0:PAD + N1] ** 2).mean())
def shape(R, T=None, w=None):
    y, L = R[:, :64], R[:, 64:]; yy = np.concatenate([np.zeros((len(y), PAD)), y], 1); z = yy if T is None else correct(yy, T, w); return np.median(z[:, PAD:] / L, 0)
if __name__ == '__main__':
    R = rows_of('cut', range(0, 78, 2), 90, 200); (e, T, w), e0 = fit(R); print('hand-over stretch, even frames, n=%d: spacing T=%.1f samples, weights %s; what is left on the judged columns %.3f (before %.3f)' % (len(R), T, w, e, e0))
    for J in (1, 2, 4): (e_, T_, w_), _ = fit(R, J); print('   with %d copies: T=%.1f weights %s left %.3f' % (J, T_, w_, e_))
    for nm, lo, hi in (('studio', 40, 90), ('studio', 90, 140), ('studio', 140, 200)):
        Rl = rows_of(nm, range(0, 600, 8), lo, hi); (e_, T_, w_), e0_ = fit(Rl); print('   fitted on %s level %d-%d (n=%d): T=%.1f weights %s left %.3f (before %.3f)' % (nm, lo, hi, len(Rl), T_, w_, e_, e0_))
    for nm, fr, lo, hi in (('hand-over odd frames', range(1, 78, 2), 90, 200), ('studio 90-200', range(0, 600, 6), 90, 200), ('studio 40-90', range(0, 600, 6), 40, 90), ('text 20-70', range(0, 480, 6), 20, 70), ('bulletin pages (no ring there)', range(112, 180, 3), 90, 250)):
        Rt = rows_of('cut' if nm[0] in 'hb' else nm.split()[0], fr, lo, hi); print('%s n=%d' % (nm, len(Rt))); print('   as captured', shape(Rt)[2:34]); print('   after      ', shape(Rt, T, w)[2:34])
    np.savez('g2.npz', T=T, w=w)
