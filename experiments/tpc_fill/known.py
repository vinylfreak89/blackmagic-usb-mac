# Which of the capture's own structure problems a filled range may still show (plan.py's check).
def still_known(known, filled, audio_kept):
    """the capture's own problems that still pass the check of a filled range. Not those inside what the fill rebuilt: one there
    that matches the capture's (same counters, same length) would be the fill's own and pass unseen (2026-12-07 review). But a
    fill that put in picture only (a sound fill with no audio seam) keeps every sample and resync record of the capture, so a
    resync problem there is still the capture's: 2026-12-08, 15-13-23's 1603-sample intervals 58550 and 60217, the Shuttle's
    own at the very units the fills replaced, failed both fills."""
    hits = lambda c1, c2: any(((lo - c1) % 65536 <= (c2 - c1) % 65536) or ((c1 - lo) % 65536 <= (hi - lo) % 65536) for lo, hi in filled)
    return [k for k in known if not hits(k[1], k[2]) or (audio_kept and k[0] == 'resync')]
