#!/usr/bin/env python3
"""known.still_known: which of the capture's own structure problems a filled range may still show. The case it was written
for, 2026-12-08: a sound fill of 15-13-23 put in units 58538 and 58550 only (picture), and the capture's own 1603-sample
resync interval 58550 -> 58551 failed it."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from known import still_known

FILLED = [[58538, 58538], [58550, 58550]]
OWN = [('resync', 58550, 58551, 1603), ('unit', 58549, 58551, 1512096), ('resync', 58700, 58701, 1603), ('unit', 58700, 58702, 900000)]

# picture-only fill: the capture's resync problem inside the fill is still the capture's; its unit problem there is the fill's
k = still_known(OWN, FILLED, audio_kept=True)
assert ('resync', 58550, 58551, 1603) in k, k
assert ('unit', 58549, 58551, 1512096) not in k, k
# a fill that rebuilt the sound: the same interval inside it would be the fill's own, and must fail the check
k = still_known(OWN, FILLED, audio_kept=False)
assert ('resync', 58550, 58551, 1603) not in k and ('unit', 58549, 58551, 1512096) not in k, k
# outside every filled range nothing changes either way
for kept in (True, False):
    k = still_known(OWN, FILLED, audio_kept=kept)
    assert ('resync', 58700, 58701, 1603) in k and ('unit', 58700, 58702, 900000) in k, k
# across the counter wrap
k = still_known([('resync', 65535, 0, 1603), ('unit', 65534, 1, 9)], [[65535, 0]], audio_kept=True)
assert k == [('resync', 65535, 0, 1603)], k
print('known: OK')
