#!/bin/bash
# plain_render.sh [--replace] CAPTURE.tpc OUT.mov [WORKDIR]
#
# The plain review render: no overlays, no registration, no H-retiming. Used for the one-play tape
# (2026-10-17 13-48-05) and for test recordings.
#
#   1. frameserver_replay --offline (waits, never drops) with FS_REGISTRATION_OFF=1 FS_HRETIME=0 dumps the
#      published 720x480 UYVY frames, the PCM and the timing log. Picture units that are not whole (a deck in search,
#      unlocked or damaged playback) are shown with the lines they carry (FS_SHOW_PARTIAL=1, as OBS's "show partial"),
#      so picture the Shuttle could not frame is not replaced by fill; PLAIN_RENDER_SHOW_PARTIAL=0 turns that off.
#      A picture unit the Shuttle sent at the wrong length (bytes lost or inserted inside a line, or filler written over
#      lines while it recovered sync) is put back to a whole frame first (FS_REPAIR=1, src/frameserver/unit_repair.h): the
#      lines in place and the displaced lines where they belong, the lost lines rebuilt from the field around them;
#      repair is the frameserver's last stage and changes only the output (the decision log is the same as with repair off);
#      the render prints one "repair:" line per unit, put back or declined with its reason.
#      PLAIN_RENDER_REPAIR=0 turns that off.
#   2. relay.py places frames on the AUDIO clock: each frame goes to the 1001/30000 s slot nearest its unit's
#      audio-clock time (a unit counter is not time: in the Shuttle's other-format modes it runs ~50-70 per second);
#      a slot no frame reached becomes a flat no-signal frame, and of several frames in one slot the nearest is kept
#      (the others are counted as dropped). It writes schedule.json (start time, slot count) for the frame-count check.
#   3. audio_relay.py streams the audio as the device delivered it, continuous from the first frame's audio time
#      (a0.json, published by relay.py at its first frame). At a break it places the audio by the next anchor when that
#      anchor is trusted (the next three resync intervals are 1594-1609 samples and step by one), inserting silence to
#      reach it; otherwise the audio stays contiguous and the break is recorded.
#   4. ONE ffmpeg takes both: TFF, BT.601 limited range, yadif send_field (59.94p), crop 704x480 at x=8, SAR 10/11,
#      ProRes 422 on the VideoToolbox hardware encoder, PCM S24 audio, into a hidden file beside OUT with the index at the
#      end, as ffmpeg writes a .mov by default (and OBS does). Its frame count is checked against the relay's slots from
#      the index alone, then it takes OUT's name. Until 2026-10-22 the video went to a video-only file and a second pass
#      re-read it all to mux the audio in with the index at the front: a second full read and write of every render.
#
# Refuses to overwrite OUT unless --replace; with it, OUT is untouched until the new render has passed its checks. WORKDIR (default: a fresh temp dir) holds the FIFO, PCM and timing log;
# it is removed when the render succeeds.
# A capture on the JuiceFS share (/Volumes/zpool) is read through scripts/juicefs/checked_read.py, which passes the replay each
# piece only after proving it against the SHA-1 the object store lists (JuiceFS 1.4.1 can hand back another block's data as a
# successful read: juicedata/juicefs#7499); a piece that never matches fails the render. PLAIN_RENDER_CHECKED_READ=0 turns this off.
# A local copy of a capture on the share (same file name and exact size in /Volumes/zpool) is checked the same way: its bytes
# are proven against the share file's blocks, so nothing is downloaded and the copy itself is proven intact.
# CAPTURE.tpc may be a FIFO (the replay reads it as a stream). PLAIN_RENDER_DECISION_LOG=FILE also writes the replay's
# decision log (the sidecar's schema) from the same pass; it is not overwritten if it exists.
# PLAIN_RENDER_STALL_S=N: the replay's no-delivery deadline (default 120 s); raise it when the input can pause for longer,
# e.g. a FIFO fed from a cloud volume whose reader waits out dropouts. Reading through checked_read.py it defaults to the
# reader's own give-up time plus an hour: the reader waits out a store that refuses downloads (B2's daily cap) or a network
# dropout and carries on from the same piece, so the replay and the encoder wait with it instead of ending the render
# (2026-11-18: a render stopped at 81 of 86.5 GB on B2's cap and had to be redone).
# PLAIN_RENDER_FULL_RASTER=1: every row and sample the Shuttle delivered, to look outside the picture: the replay publishes
# 720x526 frames (FS_FULL_RASTER, frame_publisher.h: rows -1..261 / 262..524 woven TFF, row -1 filled black), nothing is
# cropped (all 720 samples, no first-line measurement), and the 526 rows are centred in a 720x576 frame on a mid-grey border so
# the raster's own edges stand out (its padding is Y16, its blanking ~Y1.5). Repair, holds, fill and audio as in the normal
# render. Not with PLAIN_RENDER_FILTER or PLAIN_RENDER_FIRST_LINE.
# PLAIN_RENDER_FILTER='COMMAND': a picture filter between the replay and the relay (bash -c, frames on stdin and stdout, 720x480
# UYVY, one frame out per frame in, so the audio-clock placement and the frame-count check hold); it fails the render if it
# exits non-zero. PLAIN_RENDER_DEINTERLACE replaces the yadif step (default yadif=mode=send_field:parity=tff): a filter whose
# two fields are not a weavable pair needs each field on its own, e.g. separatefields,scale=720:480,fps=60000/1001. The fps
# step is needed: on separatefields' own timestamps ffmpeg 9 with -shortest takes 4 frames and then waits for audio that
# cannot come until it takes more (measured 2026-10-24 at audio leads of 0.2-2 s). The recovery submodule's render.sh uses both.
# PLAIN_RENDER_NO_ENCODE=1: everything up to the encoder, with no encoder: the replay, the relay and the audio relay run as in a
# render and their logs (relay.log's fill and hold runs, schedule.json, the replay's repair lines) are written to WORKDIR, but
# the frames and audio are read and discarded. OUT is not touched and no partial is made (pass /dev/null). This is how
# analyze_render.py tells what a render would show at a stretch of a capture without rendering it.
set -u
# The whole script is one function, called on the last line: bash reads and parses all of it before running any of it.
# Run as plain lines, bash reads the file as it goes, so an edit during a render makes the running render execute
# the new file from the old byte offset (2026-10-21: an edit mid-render ended one with "unexpected EOF").
main() {
REPLACE=""; [ "${1:-}" = "--replace" ] && { REPLACE=--replace; shift; }
SRC=${1:?usage: plain_render.sh [--replace] CAPTURE.tpc OUT.mov [WORKDIR]}; OUT=${2:?usage: plain_render.sh [--replace] CAPTURE.tpc OUT.mov [WORKDIR]}
HERE=$(cd "$(dirname "$0")" && pwd); REPO=$(cd "$HERE/../.." && pwd)
NOENC=${PLAIN_RENDER_NO_ENCODE:-0}
RP="$REPO/src/frameserver/frameserver_replay"
D=${3:-$(mktemp -d "${TMPDIR:-/tmp}/plain_render.XXXXXX")}; mkdir -p "$D"
PART="$(dirname "$OUT")/.$(basename "$OUT" .mov).partial.mov"
# An existing output is never touched unless --replace is given; then it stays intact until the new render has passed its
# checks and takes its name.
[ "$NOENC" != 1 ] && [ -e "$OUT" ] && [ -z "$REPLACE" ] && { echo "REFUSE: output exists: $OUT (add --replace to overwrite it)"; exit 2; }
[ "$NOENC" != 1 ] && [ -e "$OUT" ] && [ ! -f "$OUT" ] && { echo "REFUSE: output exists and is not a file: $OUT"; exit 2; }
DLOG=${PLAIN_RENDER_DECISION_LOG:-}
[ -n "$DLOG" ] && [ -e "$DLOG" ] && { echo "REFUSE: decision log exists: $DLOG"; exit 2; }
[ -x "$RP" ] || { echo "REFUSE: build $RP first (make -C src/frameserver frameserver_replay)"; exit 2; }
make -C "$REPO/src/frameserver" -q frameserver_replay || { echo "REFUSE: $RP is older than its source; rebuild it"; exit 2; }
# The repo can sit in iCloud-synced ~/Documents: an evicted binary launched while it is still downloading is killed by
# macOS with "Code Signature Invalid" before it runs (2026-10-21). Read it in full first, then check its signature.
cat "$RP" > /dev/null || { echo "REFUSE: could not read $RP"; exit 2; }
codesign -v "$RP" 2>/dev/null || { echo "REFUSE: $RP fails its code-signature check"; exit 2; }
rm -f "$D/v.fifo" "$D/a.fifo" "$D/cap.fifo" "$D/a.s24" "$D/timing.csv" "$D/replay.done" "$D/a0.json" "$D/schedule.json" "$D/encode_watch.log" "$D/relay.ended" "$D/audio.json" "$D/lost_counters.txt" "$D/checked_read.rc" "$D/vraw.fifo" "$D/filter.rc"
mkfifo "$D/v.fifo" "$D/a.fifo"; date
# Outputs are emptied in place, never deleted and recreated: JuiceMount (0.4) keeps a deleted file's write handle and its size
# high-water mark per path, so a file recreated where one was deleted can receive writes into the deleted inode, or be reported at
# the old size and crawl while the client reads each block before writing it (2026-10-21, both seen). Creating and truncating to 0
# clears the mark; ffmpeg then writes into that same file (-y).
empty_in_place(){ : > "$1" && truncate -s 0 "$1" && [ "$(stat -f %z "$1")" = 0 ] || { echo "REFUSE: could not empty $1 in place"; exit 2; }; }
# Units the host lost, from the capture's own sidecar (<recording>.registration.csv beside <recording>.raw.tpc, or
# PLAIN_RENDER_SIDECAR when the source is a stream with no sidecar beside it, as capture_patch's render is): the relay
# never repeats a frame across them. Without a sidecar there is nothing to say which gaps are lost data, so holds are off
# (a patched render without one showed a seam's one-slot step as a blue flash, 2026-11-18 at 58:27).
SC="${PLAIN_RENDER_SIDECAR:-${SRC%.raw.tpc}.registration.csv}"; LOST=none
[ -n "${PLAIN_RENDER_SIDECAR:-}" ] && [ ! -f "$SC" ] && { echo "REFUSE: PLAIN_RENDER_SIDECAR names no file: $SC"; exit 2; }
if [ "$SC" != "$SRC" ] && [ -f "$SC" ]; then
  python3 - "$SC" "$D/lost_counters.txt" <<'PY' || { echo "REFUSE: could not read lost units from $SC"; exit 2; }
import sys
hdr = None; prev = None; lost = []
for line in open(sys.argv[1]):
    if line.startswith('#'): continue
    r = line.rstrip('\n').split(',')
    if hdr is None: hdr = {h: i for i, h in enumerate(r)}; DR, CE, OC = hdr['drop_reason'], hdr['counter_extended'], hdr['observed_counter']; continue
    c = int(r[CE]) if r[CE] else (int(r[OC]) if r[OC] not in ('', '0') else (prev + 1 if prev is not None else None))
    if r[DR] in ('Hole', 'PoolFull', 'PublisherFull', 'RingFullTail') and c is not None: lost.append(c % 65536)
    if c is not None: prev = c
open(sys.argv[2], 'w').write(''.join('%d\n' % c for c in lost)); print('lost units listed from the sidecar: %d' % len(lost))
PY
  LOST="$D/lost_counters.txt"
else echo "no sidecar beside the capture: single-slot holds are off"; fi
FULL=${PLAIN_RENDER_FULL_RASTER:-0}; ROWS=480; FS_FULL=0
case "$FULL" in 0) ;; 1) ROWS=526; FS_FULL=1
  { [ -n "${PLAIN_RENDER_FILTER:-}" ] || [ -n "${PLAIN_RENDER_FIRST_LINE:-}" ]; } && { echo "REFUSE: PLAIN_RENDER_FULL_RASTER=1 takes no PLAIN_RENDER_FILTER or PLAIN_RENDER_FIRST_LINE"; exit 2; };;
  *) echo "REFUSE: PLAIN_RENDER_FULL_RASTER must be 0 or 1"; exit 2;; esac
# The first picture line of each field, for the crop: PLAIN_RENDER_FIRST_LINE=F1,F2 (e.g. 21,284), or measured from the
# capture's first 15 s of picture by measure_first_line.py (the engine's waveform top scan, searching from line 21).
if [ "$FULL" = 1 ]; then FL=""; echo "full raster: 720x526, every row, no crop"
elif [ -n "${PLAIN_RENDER_FIRST_LINE:-}" ]; then FL="$PLAIN_RENDER_FIRST_LINE"; echo "first picture line: $FL (PLAIN_RENDER_FIRST_LINE)"
# A FIFO can be read once: measuring it would take its first 15 s from the replay, so its caller measures the capture
# file it comes from and passes the result in PLAIN_RENDER_FIRST_LINE.
elif [ -p "$SRC" ]; then echo "REFUSE: $SRC is a FIFO; measure the capture it comes from and pass PLAIN_RENDER_FIRST_LINE=F1,F2"; exit 2
else FL=$(python3 "$HERE/measure_first_line.py" "$SRC" "$D" 2>"$D/first_line.log") || { echo "REFUSE: could not measure the first picture line; see $D/first_line.log"; exit 2; }
  cat "$D/first_line.log"; fi
# The partial is made only now, when ffmpeg is about to write it: a refusal before this point (a sidecar or first line that
# cannot be read) leaves nothing on the share (2026-11-22: two 0-byte .partial.mov stubs from renders refused at the sidecar).
[ "$NOENC" != 1 ] && empty_in_place "$PART"
python3 "$HERE/audio_relay.py" "$D" "$D/a.fifo" 2>"$D/audio_relay.log" & AP=$!
if [ "$NOENC" = 1 ]; then
  # no encoder: the audio and the relay's frames are read and discarded; the relay's own exit status stands for the encoder's
  { cat "$D/a.fifo" > /dev/null & CP=$!; python3 "$HERE/relay.py" "$D/v.fifo" "$D/timing.csv" "$LOST" 2>"$D/relay.log" > /dev/null; r=$?
    touch "$D/relay.ended"; wait $CP; exit $r; } & PL=$!
else
# relay.ended: made when the relay's process exits, however it exits (killed included), so audio_relay.py, waiting for the
# relay's a0.json, can tell a relay still placing its first frame from one that never will
# The picture's aperture: 704x480 from x=8, or the whole 720x526 raster centred on a 720x576 mid-grey frame.
if [ "$FULL" = 1 ]; then APERTURE="pad=720:576:0:25:color=0x404040"; else APERTURE="crop=704:480:8:0"; fi
{ RELAY_FRAME_ROWS=$ROWS python3 "$HERE/relay.py" "$D/v.fifo" "$D/timing.csv" "$LOST" 2>"$D/relay.log"; touch "$D/relay.ended"; } | ffmpeg -hide_banner -loglevel warning -nostdin \
  -thread_queue_size 64 -f rawvideo -pix_fmt uyvy422 -s 720x$ROWS -r 30000/1001 -i pipe:0 \
  -thread_queue_size 4096 -f s24le -ar 48000 -ac 2 -i "$D/a.fifo" \
  -map 0:v -map 1:a \
  -vf "setparams=field_mode=tff:range=tv:color_primaries=smpte170m:color_trc=smpte170m:colorspace=smpte170m,${PLAIN_RENDER_DEINTERLACE:-yadif=mode=send_field:parity=tff},$APERTURE,setsar=10/11" \
  -c:v prores_videotoolbox -profile:v standard -c:a pcm_s24le -shortest -f mov -y "$PART" > "$D/ffmpeg.log" 2>&1 & PL=$!
# Once ffmpeg reports its output failed, the watcher ends it, so the render fails at once: after a write to the share failed,
# ffmpeg's next write can block for good, and everything behind it with it (2026-12-11: stuck 90 min, the job "running").
python3 "$HERE/encode_watch.py" "$D/ffmpeg.log" $PL 2>"$D/encode_watch.log" & EWP=$!
fi
# The replay's input: the capture itself, or a FIFO fed by the checked reader. If the checked reader ends without opening the
# FIFO (a setup error), the write end is opened once without blocking so the replay sees end of file instead of waiting forever.
RSRC="$SRC"; CRP=""
CHK="$SRC"; CRARGS=()
case "$SRC" in /Volumes/zpool/*) ;; *)
  POOL="/Volumes/zpool/$(basename "$SRC")"
  if [ -f "$POOL" ] && [ -f "$SRC" ] && [ "$(stat -f %z "$POOL")" = "$(stat -f %z "$SRC")" ]; then
    CHK="$POOL"; CRARGS=(--bytes-from "$SRC"); echo "local copy of $POOL: its blocks are checked against the share's"
  fi;; esac
case "$CHK" in /Volumes/zpool/*) if [ "${PLAIN_RENDER_CHECKED_READ:-1}" != 0 ]; then
  mkfifo "$D/cap.fifo"; RSRC="$D/cap.fifo"
  [ -z "${PLAIN_RENDER_STALL_S:-}" ] && PLAIN_RENDER_STALL_S=$(python3 -c 'import os; print(int(float(os.environ.get("CHECKED_READ_GIVE_UP_S", 90000)) + 3600))')
  { python3 "$REPO/scripts/juicefs/checked_read.py" "$CHK" ${CRARGS[@]+"${CRARGS[@]}"} --out "$D/cap.fifo" --report "$D/checked_read.json" 2>"$D/checked_read.log"
    echo $? > "$D/checked_read.rc"
    python3 -c 'import os, sys
try: os.close(os.open(sys.argv[1], os.O_WRONLY | os.O_NONBLOCK))
except OSError: pass' "$D/cap.fifo"; } & CRP=$!
fi;; esac
# With a filter the replay writes vraw.fifo, the filter reads it and writes v.fifo for the relay. Started here, after every
# refusal, so a refused render leaves no filter waiting on its FIFO.
VDUMP="$D/v.fifo"; FP=""
if [ -n "${PLAIN_RENDER_FILTER:-}" ]; then
  mkfifo "$D/vraw.fifo"; VDUMP="$D/vraw.fifo"; echo "picture filter: $PLAIN_RENDER_FILTER"
  { bash -c "$PLAIN_RENDER_FILTER" < "$D/vraw.fifo" > "$D/v.fifo" 2>"$D/filter.log"; echo $? > "$D/filter.rc"; } & FP=$!
fi
FS_FULL_RASTER=$FS_FULL FS_FIRST_LINE="$FL" FS_REGISTRATION_OFF=1 FS_HRETIME=0 FS_SHOW_PARTIAL=${PLAIN_RENDER_SHOW_PARTIAL:-1} FS_REPAIR=${PLAIN_RENDER_REPAIR:-1} "$RP" "$RSRC" ${DLOG:+"$DLOG"} --offline --pool 32 ${PLAIN_RENDER_STALL_S:+--stall-s "$PLAIN_RENDER_STALL_S"} --dump-uyvy "$VDUMP" --dump-pcm "$D/a.s24" --dump-log "$D/timing.csv" > "$D/replay.log" 2>&1
RC=$?; touch "$D/replay.done"
CRC=0; if [ -n "$CRP" ]; then wait $CRP; CRC=$(cat "$D/checked_read.rc" 2>/dev/null || echo 9); rm -f "$D/cap.fifo"; tail -1 "$D/checked_read.log"; fi
# A replay that died before opening the filter's FIFO leaves the filter blocked opening it: the same release, then the
# filter's exit status.
FLC=0; if [ -n "$FP" ]; then
  python3 -c 'import os, sys
try: os.close(os.open(sys.argv[1], os.O_WRONLY | os.O_NONBLOCK))
except OSError: pass' "$D/vraw.fifo"
  wait $FP; FLC=$(cat "$D/filter.rc" 2>/dev/null || echo 9); rm -f "$D/vraw.fifo"; tail -3 "$D/filter.log"; fi
# A replay (or filter) that died before opening the FIFO leaves the relay blocked opening it: open the write end once without
# blocking, so the relay sees end of file and the pipeline ends (fails) instead of waiting forever.
python3 -c 'import os, sys
try: os.close(os.open(sys.argv[1], os.O_WRONLY | os.O_NONBLOCK))
except OSError: pass' "$D/v.fifo"
wait $PL; FRC=$?; [ -n "${EWP:-}" ] && wait $EWP
# An ffmpeg that ended early leaves the audio relay blocked on its FIFO: open the read end once without blocking, so it ends (fails).
python3 -c 'import os, sys
try: os.close(os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK))
except OSError: pass' "$D/a.fifo"
wait $AP; ARC=$?; rm -f "$D/v.fifo" "$D/a.fifo"; date
echo "replay exit $RC, encode exit $FRC, audio exit $ARC${FP:+, filter exit $FLC}"; grep -E "video obs|published|audio|skipped|failed|put back|^repair:" "$D/replay.log"; cat "$D/relay.log" "$D/audio_relay.log"; [ -f "$D/encode_watch.log" ] && cat "$D/encode_watch.log"
if [ "$CRC" != 0 ]; then echo "CHECKED READ FAILED (exit $CRC): the capture was not proven intact; see $D/checked_read.log and $D/checked_read.json. Render not finished."; exit 1; fi
if [ $RC -ne 0 ] || [ $FRC -ne 0 ] || [ $ARC -ne 0 ] || [ "$FLC" != 0 ]; then
  if [ "$NOENC" = 1 ]; then echo "FAILED (no encode): logs in $D"; else echo "RENDER FAILED: logs in $D, the unfinished render kept at $PART"; fi; exit 1; fi
if [ "$NOENC" = 1 ]; then echo "NO ENCODE: nothing written (PLAIN_RENDER_NO_ENCODE=1); logs in $D"; date; echo ALL DONE; return 0; fi
python3 "$HERE/finish.py" "$D" "$PART" "$OUT" || { echo "RENDER FAILED: logs in $D, the unfinished render kept at $PART"; exit 1; }
[ -z "${3:-}" ] && rm -rf "$D"
date; echo ALL DONE
}
main "$@"; exit $?
