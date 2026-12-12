# Same capture and inputs as ring_copies.py.  RESULT: this premise failed its own test too, though it removes about half the ripple (README).
# Premise: the ring is one resonant peak (a frequency, a width, a height), so the matching cut (a peaking equaliser with the opposite gain)
# flattens what follows the left border.  Falsifier: on held-out frames the ripple after the border is not at least halved, or the three
# numbers fitted on rows of different level disagree.
import numpy as np, sys
from ring_copies import rows_of
np.set_printoptions(linewidth=250, precision=2, suppress=True)
PAD = 60; N0, N1 = 8, 56; FS = 13.5
def cut(y, f0, q, db):                       # RBJ peaking equaliser, gain db (negative: a cut), along the last axis
    A = 10 ** (db / 40); w = 2 * np.pi * f0 / FS; al = np.sin(w) / (2 * q); b = np.array([1 + al * A, -2 * np.cos(w), 1 - al * A]); a = np.array([1 + al / A, -2 * np.cos(w), 1 - al / A]); b, a = b / a[0], a / a[0]
    z = np.zeros_like(y)
    for n in range(y.shape[-1]):
        z[..., n] = b[0] * y[..., n] + (b[1] * y[..., n - 1] - a[1] * z[..., n - 1] if n > 0 else 0) + (b[2] * y[..., n - 2] - a[2] * z[..., n - 2] if n > 1 else 0)
    return z
def norm(R): y, L = R[:, :64], R[:, 64:]; return np.concatenate([np.zeros((len(y), PAD)), y / L], 1)
def ripple(z): return np.sqrt(((z[:, PAD + N0:PAD + N1] - 1) ** 2).mean())
def fit(R):
    d = norm(R)[::max(1, len(R) // 1500)]; best = (ripple(d), 0, 0, 0)
    for f0 in np.arange(1.2, 2.21, 0.05):
        for q in (0.7, 1.0, 1.4, 2.0, 2.8, 4.0):
            for db in (-3, -5, -7, -9, -11, -13, -15):
                e = ripple(cut(d, f0, q, db))
                if e < best[0]: best = (e, f0, q, db)
    return best, ripple(d)
if __name__ == '__main__':
    R = rows_of('cut', range(0, 78, 2), 90, 200); (e, f0, q, db), e0 = fit(R); print('hand-over stretch even frames n=%d: peak at %.2f MHz, Q %.1f, %d dB; ripple after the border %.3f -> %.3f' % (len(R), f0, q, -db, e0, e))
    for nm, lo, hi in (('studio', 40, 90), ('studio', 90, 140), ('studio', 140, 200)):
        Rl = rows_of(nm, range(0, 600, 8), lo, hi); (e_, f_, q_, d_), e0_ = fit(Rl); print('   fitted on %s level %d-%d (n=%d): %.2f MHz, Q %.1f, %d dB; ripple %.3f -> %.3f' % (nm, lo, hi, len(Rl), f_, q_, -d_, e0_, e_))
    for nm, src, fr, lo, hi in (('hand-over odd frames', 'cut', range(1, 78, 2), 90, 200), ('studio 140-200', 'studio', range(3, 600, 6), 140, 200), ('studio 90-140', 'studio', range(3, 600, 6), 90, 140), ('studio 40-90', 'studio', range(3, 600, 6), 40, 90)):
        d = norm(rows_of(src, fr, lo, hi)); z = cut(d, f0, q, db); print('%s n=%d: ripple %.3f -> %.3f' % (nm, len(d), ripple(d), ripple(z))); print('   as captured', np.median(d, 0)[PAD + 2:PAD + 34]); print('   after      ', np.median(z, 0)[PAD + 2:PAD + 34])
    np.savez('g3.npz', f0=f0, q=q, db=db)
