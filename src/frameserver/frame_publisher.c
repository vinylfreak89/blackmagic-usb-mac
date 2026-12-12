#include "frame_publisher.h"
#include <stdlib.h>
#include <string.h>
#include <CoreFoundation/CoreFoundation.h>

struct fp_publisher {
    fp_sink sink;
    unsigned n;
    IOSurfaceRef *pool;
    fp_stats st;
    /* The last frame published, row by row as on the surface: rows a partial frame does not carry are taken from it, as a
     * deck in search leaves the rest of the picture standing (2026-11-18, owner: fill past the 00 bytes, never reject).
     * Allocated at open; have_last is 0 until a frame has been published. */
    uint8_t *last;
    int have_last;
    unsigned field_lines, height;   /* the aperture: FP_FIELD_LINES per field (480 rows), or FP_FULL_RASTER_FIELD_LINES (526) */
};

static void keep_last(fp_publisher *p, const uint8_t *base, size_t bpr){
    for (unsigned r = 0; r < p->height; r++) memcpy(p->last + (size_t)r * FP_LINE_BYTES, base + (size_t)r * bpr, FP_LINE_BYTES);
    p->have_last = 1;
}
/* A row the partial frame lacks: the last frame's row, or black before any frame has been shown. */
static void fill_row(const fp_publisher *p, uint8_t *out, unsigned row){
    if (p->have_last){ memcpy(out, p->last + (size_t)row * FP_LINE_BYTES, FP_LINE_BYTES); return; }
    for (unsigned x = 0; x < FP_LINE_BYTES; x += 2){ out[x] = 128; out[x + 1] = 16; }
}

static int clamp_offset(int start, int d){
    // keep start+d .. start+d+239 inside 0..524
    int lo = -start, hi = (int)FP_SOURCE_LINES - FP_FIELD_LINES - start;
    if (d < lo) return lo;
    if (d > hi) return hi;
    return d;
}

void fp_assemble(uint8_t *dst, const uint8_t *unit, int d1, int d2){
    const uint8_t *src = unit + FP_UNIT_HEADER;
    int f1 = FP_FIELD1_START + clamp_offset(FP_FIELD1_START, d1);
    int f2 = FP_FIELD2_START + clamp_offset(FP_FIELD2_START, d2);
    for (int k = 0; k < FP_FIELD_LINES; k++){
        memcpy(dst + (size_t)(2*k)   * FP_LINE_BYTES, src + (size_t)(f1 + k) * FP_LINE_BYTES, FP_LINE_BYTES);
        memcpy(dst + (size_t)(2*k+1) * FP_LINE_BYTES, src + (size_t)(f2 + k) * FP_LINE_BYTES, FP_LINE_BYTES);
    }
}
unsigned fp_assemble_placed(uint8_t *dst,const uint8_t *unit,int d1,int d2){
    return fp_assemble_placed_lines(dst,unit,d1,d2,FP_FIELD_LINES);
}
unsigned fp_assemble_placed_lines(uint8_t *dst,const uint8_t *unit,int d1,int d2,unsigned field_lines){
    unsigned missing=0;
    for(int k=0;k<(int)field_lines;k++)for(int f=0;f<2;f++){
        int row=(f?FP_FIELD2_START+d2:FP_FIELD1_START+d1)+k;
        uint8_t *out=dst+(2*k+f)*FP_LINE_BYTES;
        int lo=f?FP_FIELD2_FIRST_ROW:0,hi=f?(int)FP_SOURCE_LINES:FP_FIELD2_FIRST_ROW;
        if(row>=lo && row<hi)memcpy(out,unit+FP_UNIT_HEADER+row*FP_LINE_BYTES,FP_LINE_BYTES);
        else {for(unsigned x=0;x<FP_LINE_BYTES;x+=2){out[x]=128;out[x+1]=16;}missing++;}
    }
    return missing;
}

static IOSurfaceRef make_surface(unsigned height){
    int w = FP_FRAME_WIDTH, h = (int)height, bpe = 2, bpr = FP_LINE_BYTES;
    uint32_t fmt = '2vuy';
    CFNumberRef nw = CFNumberCreate(NULL, kCFNumberIntType, &w);
    CFNumberRef nh = CFNumberCreate(NULL, kCFNumberIntType, &h);
    CFNumberRef nb = CFNumberCreate(NULL, kCFNumberIntType, &bpe);
    CFNumberRef nr = CFNumberCreate(NULL, kCFNumberIntType, &bpr);
    CFNumberRef nf = CFNumberCreate(NULL, kCFNumberSInt32Type, &fmt);
    const void *keys[] = { kIOSurfaceWidth, kIOSurfaceHeight, kIOSurfaceBytesPerElement,
                           kIOSurfaceBytesPerRow, kIOSurfacePixelFormat };
    const void *vals[] = { nw, nh, nb, nr, nf };
    CFDictionaryRef d = CFDictionaryCreate(NULL, keys, vals, 5,
                          &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
    IOSurfaceRef s = IOSurfaceCreate(d);
    CFRelease(d); CFRelease(nw); CFRelease(nh); CFRelease(nb); CFRelease(nr); CFRelease(nf);
    return s;
}

int fp_open(fp_publisher **out, unsigned pool_size, const fp_sink *sink){
    return fp_open_aperture(out, pool_size, sink, FP_FIELD_LINES);
}
int fp_open_aperture(fp_publisher **out, unsigned pool_size, const fp_sink *sink, unsigned field_lines){
    if (!out || !sink || !sink->on_frame || pool_size == 0) return -1;
    if (field_lines != FP_FIELD_LINES && field_lines != FP_FULL_RASTER_FIELD_LINES) return -1;
    fp_publisher *p = calloc(1, sizeof *p);
    if (!p) return -1;
    p->sink = *sink; p->n = pool_size; p->field_lines = field_lines; p->height = 2 * field_lines;
    p->pool = calloc(pool_size, sizeof(IOSurfaceRef));
    p->last = malloc((size_t)p->height * FP_LINE_BYTES);
    if (!p->pool || !p->last){ free(p->pool); free(p->last); free(p); return -1; }
    for (unsigned i = 0; i < pool_size; i++){
        p->pool[i] = make_surface(p->height);
        if (!p->pool[i]){ fp_close(p); return -1; }
    }
    p->st.pool_size = pool_size;
    *out = p; return 0;
}

static int publish(fp_publisher *p, const uint8_t *unit, size_t unit_len,
               uint64_t counter_ext, int d1, int d2, uint8_t transport,
               int audio_pts_known, uint64_t audio_pts_num,int placed){
    if (!p || !unit || unit_len != FP_UNIT_BYTES || (placed && (d1<INT8_MIN||d1>INT8_MAX||d2<INT8_MIN||d2>INT8_MAX))
        || (!placed && p->field_lines != FP_FIELD_LINES)){ if (p) p->st.rejected_bad_args++; return -1; }   /* the clamped crop is the 480 aperture's */
    IOSurfaceRef s = NULL;
    unsigned in_use = 0;
    for (unsigned i = 0; i < p->n; i++){
        if (IOSurfaceGetUseCount(p->pool[i]) == 0){ if (!s) s = p->pool[i]; }
        else in_use++;
    }
    p->st.pool_in_use = in_use;
    if (!s){ p->st.dropped_no_free_surface++; return 1; }
    IOSurfaceLock(s, 0, NULL);
    unsigned missing=0;
    if(placed)missing=fp_assemble_placed_lines((uint8_t *)IOSurfaceGetBaseAddress(s),unit,d1,d2,p->field_lines);
    else fp_assemble((uint8_t *)IOSurfaceGetBaseAddress(s), unit, d1, d2);
    keep_last(p, (const uint8_t *)IOSurfaceGetBaseAddress(s), FP_LINE_BYTES);
    IOSurfaceUnlock(s, 0, NULL);
    fp_frame f = { s, counter_ext * 1001u, 30000u, counter_ext,
                   (int8_t)(placed?d1:clamp_offset(FP_FIELD1_START,d1)), (int8_t)(placed?d2:clamp_offset(FP_FIELD2_START,d2)), transport,
                   (uint8_t)(audio_pts_known != 0), audio_pts_num,missing };
    p->st.published++;
    p->sink.on_frame(p->sink.ctx, &f);
    return 0;
}
int fp_publish_partial(fp_publisher *p, const uint8_t *rows, unsigned n_lines, int d1, int d2, uint64_t counter_ext,
                       int audio_pts_known, uint64_t audio_pts_num){
    if (!p || !rows || !n_lines || d1 < INT8_MIN || d1 > INT8_MAX || d2 < INT8_MIN || d2 > INT8_MAX){ if (p) p->st.rejected_bad_args++; return -1; }
    IOSurfaceRef s = NULL;
    for (unsigned i = 0; i < p->n && !s; i++) if (IOSurfaceGetUseCount(p->pool[i]) == 0) s = p->pool[i];
    if (!s){ p->st.dropped_no_free_surface++; return 1; }
    IOSurfaceLock(s, 0, NULL);
    uint8_t *dst = IOSurfaceGetBaseAddress(s); size_t bpr = IOSurfaceGetBytesPerRow(s);
    if (n_lines > 300){
        /* Both fields, as a whole unit's rows: the same aperture a whole unit is published with. Stretching them showed
         * field 1's whole raster, padding and vertical interval included, over 480 rows: a squashed picture (2026-11-15). */
        for (int k = 0; k < (int)p->field_lines; k++){
            int r1 = FP_FIELD1_START + d1 + k, r2 = FP_FIELD2_START + d2 + k;
            int v1 = r1 >= 0 && r1 < FP_FIELD2_FIRST_ROW && (unsigned)r1 < n_lines;
            int v2 = r2 >= FP_FIELD2_FIRST_ROW && r2 < (int)FP_SOURCE_LINES && (unsigned)r2 < n_lines;
            for (int f = 0; f < 2; f++){
                uint8_t *out = dst + (size_t)(2 * k + f) * bpr;
                int r = f ? (v2 ? r2 : v1 ? r1 : -1) : (v1 ? r1 : v2 ? r2 : -1);   /* a line it lacks: the other field's */
                if (r >= 0) memcpy(out, rows + (size_t)r * FP_LINE_BYTES, FP_LINE_BYTES);
                else fill_row(p, out, 2 * (unsigned)k + (unsigned)f);         /* lacked by both: the last frame's */
            }
        }
    } else {
        /* One field (a unit framed at field rate, or one cut short): its rows in field 1's aperture, as a whole unit's
         * field 1 is placed, each line shown twice, the line between two of its lines their average (a bob). Stretching
         * its whole raster over 480 rows showed its padding and vertical interval as picture (2026-11-15). Rows past
         * the lines it carries are the last frame's. Units the Shuttle framed by field can carry fewer vertical-interval rows than a whole unit (0
         * to 11 measured, against 10), so their picture may sit a few lines off; only their picture would say how far. */
        for (int k = 0; k < (int)p->field_lines; k++){
            int r = FP_FIELD1_START + d1 + k, v = r >= 0 && (unsigned)r < n_lines, vn = v && (unsigned)(r + 1) < n_lines && k + 1 < (int)p->field_lines;
            uint8_t *o0 = dst + (size_t)(2 * k) * bpr, *o1 = dst + (size_t)(2 * k + 1) * bpr;
            if (!v){ fill_row(p, o0, 2 * (unsigned)k); fill_row(p, o1, 2 * (unsigned)k + 1); continue; }
            const uint8_t *a = rows + (size_t)r * FP_LINE_BYTES, *b = vn ? a + FP_LINE_BYTES : a;
            memcpy(o0, a, FP_LINE_BYTES);
            for (unsigned x = 0; x < FP_LINE_BYTES; x++) o1[x] = (uint8_t)((a[x] + b[x] + 1) / 2);
        }
    }
    keep_last(p, dst, bpr);
    IOSurfaceUnlock(s, 0, NULL);
    fp_frame f = { s, counter_ext * 1001u, 30000u, counter_ext, 0, 0, FP_TRANSPORT_SHORT, (uint8_t)(audio_pts_known != 0), audio_pts_num, 0 };
    p->st.published++;
    p->sink.on_frame(p->sink.ctx, &f);
    return 0;
}
int fp_publish(fp_publisher *p,const uint8_t *u,size_t n,uint64_t c,int d1,int d2,uint8_t tr,int known,uint64_t pts){
    return publish(p,u,n,c,d1,d2,tr,known,pts,0);
}
int fp_publish_placed(fp_publisher *p,const uint8_t *u,size_t n,uint64_t c,int d1,int d2,uint8_t tr,int known,uint64_t pts){
    return publish(p,u,n,c,d1,d2,tr,known,pts,1);
}

void fp_get_stats(const fp_publisher *p, fp_stats *o){ *o = p->st; }

void fp_close(fp_publisher *p){
    if (!p) return;
    for (unsigned i = 0; i < p->n; i++) if (p->pool[i]) CFRelease(p->pool[i]);
    free(p->pool); free(p->last); free(p);
}
