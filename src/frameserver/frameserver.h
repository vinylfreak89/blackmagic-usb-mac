// frameserver — assembly (design doc §8, §11 P3, docs/geometry_engine.md).
//
//   capture_core (device or replay) --on_packet--> unit_parser --on_video--> [pool slot + SPSC ring]
//     --> processing worker: signal_state_classify -> geometry_engine
//         -> frame_publisher -> decision-log row
//
// Approved v11 is the default for tools and OBS. Aligned fields publish immediately;
// reversed pairing delays one unit to finish its own-field offsets.
// This is a transport-unit publisher, not a temporal field re-pairer. Consumers of
// reversed-pair material must pair next-unit field 1 over current-unit field 2,
// as geometry_render.py --pair-next does. Decision rows remain unit-keyed.
//
// Threading: the parser runs on capture_core's delivery thread, snapshots bounded audio
// correlation evidence for the log, and copies an eligible unit
// into a free pool slot and pushes an item onto the SPSC ring; if no slot is free the unit is
// DROPPED and counted — never blocked (§8 property 7) — but its observation still reaches the
// worker and the sidecar (drop_reason=PoolFull), so a later re-render sees a marked hole, never an
// unmarked one. The worker does all analysis and I/O. Lifecycle: open -> start -> stop -> close;
// fs_stop is idempotent and fs_close performs it if the caller did not.
// No per-unit allocation anywhere: pool, engine, classifier and parser are allocated at open.
#ifndef FRAMESERVER_H
#define FRAMESERVER_H
#include <stdint.h>
#include <stddef.h>
#include "../capture_core/capture_core.h"
#include "frame_publisher.h"
#include "audio_publisher.h"
#include "../field_registration/geometry_engine.h"
#include "../signal_state/signal_state.h"
#include "unit_repair.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct frameserver frameserver;

#define FS_GEOMETRY_LOG_SCHEMA 28
#define FS_HRETIME_LOG_SCHEMA 36

typedef struct {
    cc_config capture;          // device input or replay_path
    unsigned pool_units;        // unit slots between delivery thread and worker (0 => as many as the capture ring holds: 355 at 256 MB)
    unsigned surface_pool;      // IOSurface pool for the publisher (0 => 6)
    const char *decision_log;   // schema 28 CSV (35 with hretime), or NULL;
                                // opened exclusively (must not exist).
    fp_sink sink;               // consumer of published frames (may be {NULL,NULL} => count only)
    ap_sink audio_sink;         // consumer of PCM blocks on the device timebase ({NULL,NULL} => count only)
    unsigned audio_block_frames; // audio publisher block buffer (0 => 4096 stereo frames, > 2 units)
    unsigned audio_queue_blocks; // bounded queue between the publisher and the sink (0 => 32 blocks, ~1 s)
    void (*on_end)(void *ctx, enum cc_end reason);   // optional; fires once BOTH the video and audio workers have drained
                                                     // (no media callback of either kind follows it); never call fs_stop/fs_close from any callback
    void *end_ctx;
    /* Reversed pairing buffers one source unit, not an unbounded lookahead. Published units retain
     * their own fields; downstream weaving must use the same pairing parameter. */
    const ge_config *geometry_config; /* NULL: approved defaults; copied by fs_open */
    const signal_state_config *signal_config; /* NULL: classifier defaults; copied by fs_open */
    int geometry_pair_next;
    const char *pairing_schedule; // CSV snapshot loaded by fs_open;
                                 // excludes geometry_pair_next. First row starts at 0.
    int hretime;               // default 0; post-placement horizontal repair only
    int registration_off;      // default 0; 1 publishes every field at the nominal (0,0) placement.
                               // The engine still runs and logs its evaluation; applied/frame offsets
                               // in the sidecar are the published 0. H-retiming uses that placement.
    int first_line_f1, first_line_f2; // default 0 = the nominal aperture (NTSC 23 / 286). Otherwise, with registration_off only
                               // (fs_open refuses it with registration on, where the engine places the fields), the first
                               // published line of each field (19..27 / 282..290): it becomes the published placement, so
                               // the sidecar's applied offsets, H-retiming and the pixels agree (21 / 284 = offsets -2 / -2).
    int full_raster;           // default 0; 1 publishes every row of the unit (720x526: FP_FULL_RASTER_FIELD_LINES per field,
                               // frame_publisher.h) at the fixed placement FP_FULL_RASTER_D, to look at what the Shuttle
                               // delivered outside the picture. Registration off only, and not with first_line_f1/f2.
    int offline_backpressure;  // default 0; replay only (fs_open refuses it for a device). Offline render: a full frame
                               // pool, work ring or audio queue makes the producer WAIT for the worker instead of shedding,
                               // and the capture core's replay waits too (replay_block_when_full). Output can then be as
                               // slow as it likes: the render runs slower and loses nothing. Live capture never waits.
    int show_partial;          // default 0; 1 also shows picture units that are not whole (a deck in search or an
                               // unlocked source sends one short field per unit): stretched to the frame, no
                               // placement, transport FP_TRANSPORT_SHORT. The log row says ShortShown / OtherShown.
    int repair_units;          // default 0; 1 puts back a 0xe801 unit the Shuttle sent at the wrong length (bytes deleted or
                               // inserted inside a line, or filler written over lines while it recovered sync: unit_repair.h)
                               // as the LAST stage: after the classifier, registration, H-timing and the decision log have
                               // handled the unit exactly as it arrived, the frame it puts back (transport
                               // FP_TRANSPORT_REPAIRED) is published in place of that unit's own output (its partial frame,
                               // or nothing). It changes no observation, flag or log row, and no count of what arrived or
                               // was published by an earlier stage (partial_shown counts only partial frames actually
                               // shown). Offline the decision log is the same byte for byte with repair on or off. Live,
                               // its work shares the video worker (a few ms per repair, rare): the pool absorbs it (busiest
                               // measured stretch, 26 repairs in 25 s: pool high-water 1 at 1x, 8 and no drop at 16x); only
                               // a pool drop, which a slower machine could reach, would reach the log. A ShortShown row is
                               // written without the publisher's answer for a frame repair replaced. Repaired frames are
                               // not H-retimed (it runs after H-timing). A run of two units whose middle marker a stall
                               // overwrote (confirmed by a successor two on) gives two frames (counters c and c + 1), or the
                               // one the bytes put back. Only units the parser confirmed (counter_confirmed) are tried; a
                               // unit the evidence does not settle keeps its own output, counted in repair_declined.
                               // Registration off only (fs_open refuses it with registration on): a repaired frame is
                               // published at the fixed first-line placement, not the engine's. The OBS plugin turns it
                               // on whenever registration is off.
    void (*on_repair)(void *ctx, const unit_video_observation *unit, const ur_result *result);
    void *repair_ctx;          // optional; every repair attempt and its outcome (video worker, never blocks: print and return)
    /* optional: every unit the video worker takes, in input order, once any earlier unit's frame has been published and
     * before this unit's own frame (if it yields one): its observation (format, kind, transport, counter) and whether the
     * host lost data just before it (ring drops) or its bytes (pool full). unit NULL: units the host lost at the end of the
     * capture ring. A renderer can then tell why no frame came between two frames (the Shuttle's own no-signal units, or
     * loss). Video worker, never blocks: print and return. */
    void (*on_unit)(void *ctx, const unit_video_observation *unit, int host_lost);
    void *unit_ctx;
} fs_config;

// Audio: every PCM record the parser emits is published through audio_publisher as bounded
// blocks with sample-contiguous device-timebase pts (see audio_publisher.h). The publisher runs
// on the capture delivery thread; its blocks are COPIED into a bounded preallocated queue and
// handed to the user's audio sink by a dedicated audio worker (never the video worker, never
// the delivery thread), so a slow or blocking consumer can only cause an explicit downstream
// drop (audio_dropped_blocks, and AP_FLAG_DROPPED_BEFORE on the next delivered block) —
// never upstream HostLoss (§8 properties 7 and 10). Video frames carry the audio-clock time of
// their unit (fp_frame.audio_pts_*) when the unit's resync has been seen, for audio-as-master
// consumers.
// Decision-log audio evidence has a deterministic input-order cutoff: the parser's
// video-unit callback. The same delivery thread owns audio correlation writes;
// the snapshot travels with the unit through the bounded queue/reversed pairing.
// A resync not yet observed at that cutoff (or outside the correlation history)
// produces empty audio-evidence cells, even if it arrives before publication.
// No video is deferred and no thread waits for audio. Live audio_pts_known/num
// retain their separate, publication-time best-effort lookup semantics; offline
// (offline_backpressure) they take the same input-order snapshot as the log, so
// repeated offline replays stamp identical frame times.

typedef struct {
    uint64_t video_observations, exact_units, short_units, holes, unframed, other_format, no_signal_0800;
    uint64_t audio_records, audio_resync;
    uint64_t audio_pcm_records, audio_blocks, audio_frames_published, audio_discontinuities, audio_blocks_unanchored;
    uint64_t audio_counter_gaps; int64_t audio_residual_min, audio_residual_max;   // A/V correlation provenance
    uint64_t audio_blocks_delivered, audio_frames_delivered, audio_dropped_blocks, audio_dropped_frames;   // sink side
    uint64_t audio_master_frames;     // video frames published with a known audio-clock pts
    // Invariants after fs_stop: audio_frames_published == audio_pcm_records (publisher never invents/drops);
    //   audio_frames_delivered + audio_dropped_frames == audio_frames_published (queue accounts every block).
    uint64_t eligible_observations;   // fixed-raster-eligible units seen at ingress (the denominator)
    uint64_t published, dropped_pool_full, dropped_ring_full, publisher_dropped, ring_drops_logged;
    uint64_t partial_shown;     // frames shown from units that were not whole (show_partial)
    uint64_t partial_not_shown; // show_partial: units that were not whole and found no free slot (live only; offline waits)
    uint64_t repaired_units;    // repair_units: units put back to a whole raster and published (output only: never in exact_units,
                                // published or the conservation counts; a run of two units counts two)
    uint64_t repair_rows;       // repair_units: raster rows rebuilt in them (from the same field or the other field)
    uint64_t repair_declined;   // repair_units: units of the wrong length the evidence did not settle (own output kept; a run of two counts each)
    uint64_t repair_skipped;    // repair_units: units not put back in the output: no raw slot free (live only), or put back
                                // while fields were paired one unit on (reversed pairing: never published on its own;
                                // decided per frame by its own counter)
    uint64_t repair_publisher_dropped; // repair_units: frames put back that the publisher refused
    uint64_t backpressure_waits; // offline_backpressure: times the producer waited for the worker (frames kept, not shed)
    uint64_t replay_space_waits; // offline_backpressure: times the capture core's replay waited for the delivery ring
    uint64_t unscheduled_events, unscheduled_packets[2], unscheduled_late; // capture core: USB slots never read (explicit HostLoss); late: found after their data went by
    int rt_event_thread, rt_libusb_threads, rt_event_at_stop, rt_priority_at_stop, rt_priority_min; // capture core: real-time USB threads
    int capture_teardown_incomplete;  // capture core: its stop could not prove its USB callbacks finished; the session is leaked by design
    uint64_t schedule_shifts, schedule_shift_frames; // capture core: completions persistently later than its model
    uint64_t eligible_ring_drops, ring_gap_rows;
    // dropped_pool_full: eligible unit, no free slot -> bytes shed, observation still logged (drop_reason=PoolFull).
    // dropped_ring_full: item ring full -> observation never reaches the worker; counted, and folded
    //   into the next sidecar row's preceding_ring_drops column. Tail loss gets one synthetic
    //   RingFullTail row, so every missing range remains chronologically locatable.
    // Invariants: published + dropped_pool_full + publisher_dropped == exact_units;
    //             exact_units + eligible ring drops == eligible_observations.
    uint64_t unsettled_units, begin_segment_calls, discontinuity_calls;
    uint64_t log_rows;                // cumulative over every attached log file
    uint64_t log_files;               // decision-log files opened (cfg.decision_log + fs_log_start)
    uint64_t log_write_errors;        // rows whose fprintf failed (NOT counted in log_rows): the sidecar is incomplete
    uint64_t log_close_errors;        // fclose failures at detach/stop: the tail of that file may be missing
    uint64_t log_last_file_errors;    // write+close errors of the most recently CLOSED log file (fs_log_stop or fs_stop): 0 => that file is complete
    unsigned pool_high_water;
    unsigned pool_units;        // slots actually allocated (after defaulting)
} fs_stats;

int  fs_open (frameserver **out, const fs_config *cfg);   // 0, or negative: cc_open's cc_err when the capture core refused (CC_ERR_BUSY,
                                                         // CC_ERR_NODEVICE, ...), else -1
int  fs_start(frameserver *f);
int  fs_stop (frameserver *f);            // stops capture, drains the worker, closes the log
// Runtime decision-log attachment, for a recorder that aligns the sidecar to its own recording
// rather than to the session: rows are written only while a log is attached; the first row after
// fs_log_start is the first unit the worker processed after the call (it anchors the recording on
// the device clock via counter_extended). Same schema and header as cfg.decision_log. One log at
// a time. For v11 reversed pairing this means the first COMPLETED decision after
// attachment; its source unit may have arrived one unit earlier.
// Start fails (-1) while one is attached (including cfg.decision_log) — stop it first.
// Refused from the worker/audio callbacks and after stop. fs_stop closes an attached log.
// The path must not exist (opened exclusively: a sidecar is evidence and is never truncated).
// Control-thread ownership: fs_open/start/stop/close and fs_log_start/stop are serialized
// against each other internally (life_m/log_m), but the sidecar's PATH policy is the caller's —
// a growing file must not live in a cloud-synced root (CLAUDE.md writer output rule).
// Rows reach the disk on a writer thread (async_file.h): the video worker only copies a finished
// row into a 64 MiB ring, so a stalled disk never delays delivery (disk-hang test). Measured before
// this, 2026-09-28: row writes of 280-943 ms under fsync'd disk load, each a late frame handoff. A
// ring overflow or a failed write makes the file incomplete (every later row fails, fs_log_stop
// returns -1), never silently thinner. log_rows counts rows handed to the stream; whether they all
// reached the disk is the close's verdict. fs_log_stop drains the ring and fsyncs, so it can block.
int  fs_log_start(frameserver *f, const char *path);
int  fs_log_stop (frameserver *f);        // -1 if none attached, the close failed, or any row write failed in this file (it is then incomplete: do not publish it as complete)
// fs_log_stop without the close: detach the log (no further rows) and hand the stream to the caller,
// who fcloses it on a thread of its choosing (the close drains and fsyncs, so it can block). The file
// is complete only if *row_errors is 0 AND fclose returns 0. NULL if none attached or from a worker.
FILE *fs_log_detach(frameserver *f, uint64_t *row_errors);
// Runtime raw-transport tee: every packet, loss and error record the capture core delivers is
// also written to `path` as a .tpc (the shuttle-capture format), through cc_async_sink: the
// capture delivery thread only copies into a bounded ring (ring_bytes) and a writer thread
// writes in <=1 MiB pieces, so a stalled destination never blocks acquisition -- it loses tee
// packets instead, confessed as exact HostLoss records in the file. The file is created
// exclusively and grows at its final path (owner, 2026-09-28: a LucidLink volume takes growing
// files). The first records are mid-unit: a tee starts wherever the stream is. One at a time.
// The ring's memory follows its backlog (cc_async_sink hands drained pages back), so ring_bytes may be far larger
// than what a recording normally holds; it must be a whole number of pages for that.
// spill_dir: a local, non-synced directory where the backlog goes when the destination falls behind (see
// cc_async_sink_open_spill; NULL for none, and a destination on that same volume gets none).
int  fs_tee_start(frameserver *f, const char *path, const char *session_note, size_t ring_bytes, const char *spill_dir);
// The attached tee's spill: 1 on, 0 none (not configured, or same volume), -errno unusable; -EINVAL with no tee.
int  fs_tee_spill_state(frameserver *f);
// The attached tee's spill room above its floor at open, and stale segment files of writers that are gone (cc_async_sink_spill_room/_stale).
int  fs_tee_spill_info(frameserver *f, int64_t *room, uint64_t *stale_files, uint64_t *stale_bytes);
// The mode word the device start-up sent (cc_start_info; cc_open sends it, so it is known from fs_open on); -1 for a replay or without an open device session.
int  fs_device_start_info(const frameserver *f, uint32_t *mode_word);
// Detach and hand the writer back; the caller closes it (cc_async_sink_close drains and may
// block). NULL if none. fs_stop closes a still-attached tee itself.
cc_async_sink *fs_tee_detach(frameserver *f);
// Video-worker time accounting between consecutive frame handoffs (ns, CLOCK_UPTIME_RAW), to
// attribute a late handoff: did the unit arrive late (idle), wait behind a busy worker
// (queue_wait), or did a stage stall? Covers the time since the previous handoff returned, so the
// previous unit's sidecar row write counts here. Valid only on the worker thread, i.e. called
// from inside the frame sink; values are the worker's own, never shared.
typedef struct {
    uint64_t since_prev_ns;   // since the previous handoff returned
    uint64_t idle_ns;         // worker waiting on an empty input queue
    uint64_t queue_wait_ns;   // this unit: parser enqueue -> worker pickup
    uint64_t classify_ns, geometry_ns, hretime_ns, log_ns, other_ns;
    uint32_t items;           // input items processed since the previous handoff
    // Whether a slow stage was slow or the worker was not running: its own CPU time over the same span
    // (CLOCK_THREAD_CPUTIME_ID). Busy wall time (since_prev - idle) far above it means it was descheduled.
    uint64_t cpu_ns;
    // Upstream of this unit, measured on the capture delivery thread (the parser's) when it queued the unit: the
    // time since it queued the previous video unit, its own CPU time in that span, and the bytes waiting in the
    // capture ring then. A long gap with much in the ring: the delivery thread was behind; with little: the data
    // reached the host late.
    uint64_t up_gap_ns, up_cpu_ns, up_ring_bytes;
} fs_handoff_timing;
void fs_handoff_timing_get(const frameserver *f, fs_handoff_timing *out);
// Authoritative after fs_stop. During streaming worker-owned members are diagnostic only and
// may be momentarily inconsistent; atomic ingress counters remain individually safe.
void fs_get_stats(const frameserver *f, fs_stats *out);
// The capture core's completed packet deliveries (both endpoints, including empty packets).
// Race-free while streaming; independent of whether the parser emits an observation.
uint64_t fs_packets_delivered(const frameserver *f);
// Replay only: hold (paused != 0) or resume delivery; see cc_replay_pause. -1 for a device session.
int fs_replay_pause(frameserver *f, int paused);
// Replay only: 1 when the paused replay holds (cc_replay_held) and the video worker has processed every unit queued
// before it, sink calls included. Nothing more is published until a resume. 0 otherwise.
int fs_replay_held(const frameserver *f);
void fs_close(frameserver *f);

#ifdef __cplusplus
}
#endif
#endif
