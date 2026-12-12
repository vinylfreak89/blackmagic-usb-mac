# The programme's fault as a frequency response, read from its left border (a step from blanking), and the equaliser that flattens it.
#   response(step)        magnitude of the step's slope, 0 dB at the lowest frequencies
#   design(mag_db)        the equaliser: the opposite gain up to FLAT MHz (boost capped at CAP dB), back to no change by STOP MHz,
#                         minimum phase (an analogue peak and its cure are both minimum phase), as TAPS taps
#   apply(Y, g)           along the lines
# Nothing above about 2.5 MHz can be brought back: the programme has almost nothing there, and what the tape added there is noise.
import numpy as np
NF = 1024; FS = 13.5; F = np.fft.rfftfreq(NF, 1 / FS); FLAT, STOP, CAP, TAPS = 2.3, 3.0, 3.0, 48
def response(step): return 20 * np.log10(np.abs(np.fft.rfft(np.diff(np.r_[0, step / step[-20:].mean()]), NF)) + 1e-9)
def gain_db(mag_db, flat=FLAT, stop=STOP, cap=CAP):
    g = np.minimum(-mag_db, cap); fade = np.clip((stop - F) / (stop - flat), 0, 1); fade = 0.5 - 0.5 * np.cos(np.pi * fade); return g * fade
def minimum_phase(gdb, taps=TAPS):
    lm = np.log(10 ** (gdb / 20)); full = np.r_[lm, lm[-2:0:-1]]; c = np.fft.ifft(full).real; n = len(full); c[1:n // 2] *= 2; c[n // 2 + 1:] = 0; h = np.fft.ifft(np.exp(np.fft.fft(c))).real; return h[:taps], float((h[taps:] ** 2).sum() / (h ** 2).sum())
def design(mag_db, **kw): return minimum_phase(gain_db(mag_db, **kw))
def apply(Y, g):
    Z = np.zeros_like(Y, dtype=float)
    for k, a in enumerate(g): Z[..., k:] += a * Y[..., :Y.shape[-1] - k]
    return Z
def step_of(name, frames, lo=90, hi=200):
    L = np.load(name + '_luma.npy', mmap_mode='r'); acc = []
    for k in frames:
        y = L[k, :, :80].astype(float) - 1.5; ref = y[:, 34:70].mean(1); ok = (y[:, 34:70].std(1) < 11) & (ref > lo) & (ref < hi); acc.append(y[ok] / ref[ok, None])
    return np.median(np.vstack(acc), 0)[:64]
if __name__ == '__main__':
    np.set_printoptions(linewidth=250, precision=2, suppress=True)
    sS = step_of('studio', range(0, 600, 4)); sC = step_of('cut', range(0, 78)); mS, mC = response(sS), response(sC)
    g, lost = design(mS); print('equaliser from the studio stretch: %d taps, energy cut off %.1e; first 24:' % (len(g), lost)); print(g[:24])
    ed = np.arange(0, 4.4, 0.2); row = lambda v: ' '.join('%5.1f' % v[(F >= a) & (F < a + 0.2)].mean() for a in ed[:-1])
    print('MHz               ' + ' '.join('%5.1f' % e for e in ed[:-1])); print('studio border     ' + row(mS)); print('programme end     ' + row(mC)); print('equaliser gain    ' + row(20 * np.log10(np.abs(np.fft.rfft(g, NF)))))
    for nm, s in (('studio border', sS), ('programme-end border (not used for the design)', sC)):
        pad = np.r_[np.zeros(40), s, np.ones(40) * s[-20:].mean()]; z = apply(pad, g)[40:]
        print(nm); print('   as captured', s[:36]); print('   equalised  ', z[:36]); print('   ripple after the edge (samples 8..40, rms): %.3f -> %.3f' % (np.sqrt(((s[8:40] / s[-20:].mean() - 1) ** 2).mean()), np.sqrt(((z[8:40] / z[40:60].mean() - 1) ** 2).mean())))
    np.save('eq.npy', g)
