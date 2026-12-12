# Known answer for ring_eq.py: made-up lines (a clean band-limited step from blanking to a random level), a KNOWN fault applied, noise added
# after it, black clipping as in the capture; the fault is then read back from the border exactly as on the capture and the equaliser built.
# Pass: the equaliser's gain is the opposite of the known fault within 0.5 dB from 0.2 to 2.3 MHz, and the equalised border is within 0.02
# of what the equaliser built from the true fault gives.  The equaliser does not bring back what a fault removes above 2.3 MHz, so
# the distance to the clean step itself is printed apart: that part stays.
import numpy as np, ring_eq as E
np.set_printoptions(linewidth=250, precision=2, suppress=True)
rng = np.random.default_rng(5); F = E.F
def peak_db(f0, q, db): x = (F / f0 - f0 / np.maximum(F, 1e-6)) * q; return db / (1 + x * x)
def lowpass_db(fc, order): return -10 * np.log10(1 + (F / fc) ** (2 * order))
def run(name, fault_db, noise):
    h, _ = E.minimum_phase(np.maximum(fault_db, -40), 96); n = 4000; L = rng.uniform(90, 200, n); t = np.arange(120) - 44.7; clean = np.clip(t / 3 + 0.5, 0, 1); clean = np.convolve(clean, np.hanning(5) / np.hanning(5).sum(), 'same'); X = L[:, None] * clean[None]
    Y = E.apply(X, h) + noise * rng.standard_normal(X.shape); Y = np.clip(np.rint(Y + 1.5), 1, 255) - 1.5; y = Y[:, 40:120]; ref = y[:, 34:70].mean(1); s = np.median(y / ref[:, None], 0)[:64]
    m = E.response(s) - E.response(clean[40:104]); g, _ = E.design(m); got = 20 * np.log10(np.abs(np.fft.rfft(g, E.NF))); band = (F >= 0.2) & (F <= 2.3); want = np.minimum(-fault_db, E.CAP)
    z = E.apply(np.r_[np.zeros(40), s, np.ones(40)], g)[40:104]; c = clean[40:104]; gerr = np.abs(got - want)[band].max(); gi, _ = E.design(fault_db)
    zi = E.apply(E.apply(np.r_[np.zeros(40), clean[40:], np.ones(40)], h), gi)[40:104]; err = np.abs(z[8:40] / z[40:60].mean() - zi[8:40] / zi[40:60].mean()).max(); left = np.abs(z[8:40] / z[40:60].mean() - c[8:40]).max()
    print('%-34s noise %2d: gain error up to %.2f dB in 0.2-2.3 MHz; border after the edge (largest): fault %.3f from clean; equalised %.3f from the true-fault equaliser\'s result, %.3f from clean  %s' % (name, noise, gerr, np.abs(s[8:40] - c[8:40]).max(), err, left, 'PASS' if gerr < 0.5 and err < 0.02 else 'FAIL'))
if __name__ == '__main__':
    meas = E.response(E.step_of('studio', range(0, 600, 8)))
    for noise in (0, 8, 14):
        run('the fault as measured', meas, noise); run('another: +6 dB at 1.4 MHz, cut 2.6', peak_db(1.4, 1.5, 6) + lowpass_db(2.6, 6), noise); run('no fault at all', np.zeros_like(F), noise)
