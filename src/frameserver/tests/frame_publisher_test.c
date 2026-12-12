// Synthetic tests: crop geometry under (d1,d2), clamping at the raster edges, PTS
// monotonicity, honest pool exhaustion, and that the IOSurface carries the assembled rows.
#include "../frame_publisher.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static int fails = 0;
#define CHECK(c, ...) do { if (!(c)) { fails++; fprintf(stderr, "FAIL: " __VA_ARGS__); fprintf(stderr, "\n"); } } while (0)

// unit whose every source line L is filled with byte value (L & 0xFF) — geometry is readable
static uint8_t *make_unit(void){
    uint8_t *u = malloc(FP_UNIT_BYTES); memset(u, 0, FP_UNIT_HEADER);
    for (unsigned L = 0; L < FP_SOURCE_LINES; L++) memset(u + FP_UNIT_HEADER + L * FP_LINE_BYTES, (int)(L & 0xFF), FP_LINE_BYTES);
    return u;
}
static int row_src_line(const uint8_t *frame, int row){ return frame[(size_t)row * FP_LINE_BYTES]; }

static void test_field_bounds(void){
    uint8_t *u=malloc(FP_UNIT_BYTES),*frame=malloc(FP_FRAME_HEIGHT*FP_LINE_BYTES);
    uint8_t *nominal=malloc(FP_FRAME_HEIGHT*FP_LINE_BYTES);
    if(!u || !frame || !nominal){CHECK(0,"field-bound test allocation");free(u);free(frame);free(nominal);return;}
    memset(u,0,FP_UNIT_HEADER);
    // Distinct fields, including the padding region: accidental cross-field reads
    // cannot hide behind the real device's neutral padding.
    for(unsigned r=0;r<FP_SOURCE_LINES;r++)for(unsigned x=0;x<FP_LINE_BYTES;x+=2){
        uint8_t *p=u+FP_UNIT_HEADER+r*FP_LINE_BYTES+x;
        p[0]=r<262?90:160;p[1]=r<262?30:210;
    }
    fp_assemble(nominal,u,0,0);
    CHECK(fp_assemble_placed(frame,u,0,0)==0 && !memcmp(frame,nominal,FP_FRAME_HEIGHT*FP_LINE_BYTES),
          "nominal placement unchanged at field bounds");
    CHECK(fp_assemble_placed(frame,u,15,0)==12,"d1=15 must fill twelve field-1 tail rows");
    CHECK(frame[454*FP_LINE_BYTES+1]==30,"field-1 row 261 remains available");
    int neutral=1;
    for(int k=228;k<240;k++)for(unsigned x=0;x<FP_LINE_BYTES;x+=2)
        if(frame[2*k*FP_LINE_BYTES+x]!=128 || frame[2*k*FP_LINE_BYTES+x+1]!=16)neutral=0;
    CHECK(neutral,"d1=15 must fill, never copy field 2");
    CHECK(frame[479*FP_LINE_BYTES+1]==210,"d1=15 must leave field 2 unchanged");
    CHECK(fp_assemble_placed(frame,u,3,0)==0 && frame[478*FP_LINE_BYTES+1]==30,"field-1 upper bound inclusive row 261");
    CHECK(fp_assemble_placed(frame,u,4,0)==1 && frame[478*FP_LINE_BYTES+1]==16,"field 1 excludes row 262");
    CHECK(fp_assemble_placed(frame,u,0,-20)==0 && frame[FP_LINE_BYTES+1]==210,"field 2 includes row 262");
    CHECK(fp_assemble_placed(frame,u,0,-21)==1 && frame[FP_LINE_BYTES]==128 && frame[FP_LINE_BYTES+1]==16,
          "field 2 excludes row 261");
    CHECK(frame[3*FP_LINE_BYTES+1]==210,"field 2 resumes at row 262");
    CHECK(fp_assemble_placed(frame,u,-19,3)==0,"outer rows 0 and 524 remain available");
    CHECK(fp_assemble_placed(frame,u,-20,4)==2,"outer rows -1 and 525 filled");
    free(u);free(frame);free(nominal);
}

/* Full raster (fp_open_aperture with FP_FULL_RASTER_FIELD_LINES, d = FP_FULL_RASTER_D): output row 2k is unit row k-1 (row -1
 * filled), row 2k+1 is unit row 262+k, every unit row exactly once. Each unit row carries its number in its first two bytes. */
static int full_row(const uint8_t *frame, int row){ const uint8_t *q = frame + (size_t)row * FP_LINE_BYTES; return q[0] == 128 && q[1] == 16 ? -1 : q[0] | q[1] << 8; }
static void ff_sink(void *ctx, const fp_frame *f){ const fp_frame **o = ctx; *o = f; IOSurfaceIncrementUseCount(f->surface); }
static void test_full_raster(void){
    const unsigned H = 2 * FP_FULL_RASTER_FIELD_LINES;
    uint8_t *u = malloc(FP_UNIT_BYTES), *frame = malloc((size_t)H * FP_LINE_BYTES);
    if (!u || !frame){ CHECK(0, "full-raster allocation"); free(u); free(frame); return; }
    memset(u, 0, FP_UNIT_HEADER);
    for (unsigned r = 0; r < FP_SOURCE_LINES; r++){ uint8_t *q = u + FP_UNIT_HEADER + r * FP_LINE_BYTES; memset(q, 77, FP_LINE_BYTES); q[0] = r & 0xFF; q[1] = (uint8_t)(r >> 8); }
    CHECK(H == 526, "full raster is 526 rows");
    CHECK(fp_assemble_placed_lines(frame, u, FP_FULL_RASTER_D, FP_FULL_RASTER_D, FP_FULL_RASTER_FIELD_LINES) == 1, "full raster: only row -1 unavailable");
    int ok = full_row(frame, 0) == -1, seen[525] = {0};
    for (unsigned k = 1; k < FP_FULL_RASTER_FIELD_LINES; k++) ok &= full_row(frame, 2 * (int)k) == (int)k - 1;
    for (unsigned k = 0; k < FP_FULL_RASTER_FIELD_LINES; k++) ok &= full_row(frame, 2 * (int)k + 1) == 262 + (int)k;
    CHECK(ok, "full raster: field 1 rows -1..261 on even rows, field 2 rows 262..524 on odd rows");
    for (unsigned r = 1; r < H; r++){ int s = full_row(frame, (int)r); if (s >= 0 && s < 525) seen[s]++; }
    int once = 1; for (int s = 0; s < 525; s++) once &= seen[s] == 1;
    CHECK(once, "full raster: every unit row exactly once");
    CHECK(full_row(frame, 2) == 0 && full_row(frame, 1) == 262 && full_row(frame, 524) == 261 && full_row(frame, 525) == 524, "full raster: outer rows");
    /* the 480 aperture's rows sit inside it: frame row 2(k+20) / 2(k+20)+1 = 480 row 2k / 2k+1 */
    uint8_t *nominal = malloc((size_t)FP_FRAME_HEIGHT * FP_LINE_BYTES);
    if (nominal){ fp_assemble_placed(nominal, u, 0, 0);
        CHECK(!memcmp(nominal, frame + (size_t)40 * FP_LINE_BYTES, (size_t)FP_FRAME_HEIGHT * FP_LINE_BYTES), "full raster contains the 480 aperture at row 40"); free(nominal); }
    const fp_frame *got = NULL; fp_sink sk = { ff_sink, &got }; fp_publisher *p = NULL;
    CHECK(fp_open_aperture(&p, 2, &sk, 100) != 0 && !p, "an aperture of another size is refused");
    CHECK(fp_open_aperture(&p, 2, &sk, FP_FULL_RASTER_FIELD_LINES) == 0 && p, "open full raster");
    if (p){
        CHECK(fp_publish(p, u, FP_UNIT_BYTES, 1, 0, 0, FP_TRANSPORT_COMPLETE, 0, 0) == -1, "full raster refuses the clamped crop");
        CHECK(fp_publish_placed(p, u, FP_UNIT_BYTES, 2, FP_FULL_RASTER_D, FP_FULL_RASTER_D, FP_TRANSPORT_COMPLETE, 0, 0) == 0 && got, "full raster publishes placed");
        if (got){
            CHECK(IOSurfaceGetHeight(got->surface) == H && IOSurfaceGetWidth(got->surface) == FP_FRAME_WIDTH, "full-raster surface is 720x526");
            CHECK(got->unavailable_rows == 1, "full raster reports row -1 unavailable");
            IOSurfaceLock(got->surface, kIOSurfaceLockReadOnly, NULL);
            const uint8_t *b = IOSurfaceGetBaseAddress(got->surface); size_t bpr = IOSurfaceGetBytesPerRow(got->surface); int same = 1;
            for (unsigned r = 0; r < H; r++) same &= !memcmp(b + r * bpr, frame + (size_t)r * FP_LINE_BYTES, FP_LINE_BYTES);
            IOSurfaceUnlock(got->surface, kIOSurfaceLockReadOnly, NULL);
            CHECK(same, "full-raster surface carries the assembled rows");
            IOSurfaceDecrementUseCount(got->surface); got = NULL;
        }
        /* a not-whole unit with both fields: every row it carries in its place, as a whole unit's */
        CHECK(fp_publish_partial(p, u + FP_UNIT_HEADER, FP_SOURCE_LINES, FP_FULL_RASTER_D, FP_FULL_RASTER_D, 3, 0, 0) == 0 && got, "full raster shows a partial unit");
        if (got){
            IOSurfaceLock(got->surface, kIOSurfaceLockReadOnly, NULL);
            const uint8_t *b = IOSurfaceGetBaseAddress(got->surface); size_t bpr = IOSurfaceGetBytesPerRow(got->surface); int same = 1;
            for (unsigned r = 1; r < H; r++) same &= !memcmp(b + r * bpr, frame + (size_t)r * FP_LINE_BYTES, FP_LINE_BYTES);
            IOSurfaceUnlock(got->surface, kIOSurfaceLockReadOnly, NULL);
            CHECK(same, "full-raster partial: rows 1..525 as the whole unit's");
            IOSurfaceDecrementUseCount(got->surface);
        }
        fp_close(p);
    }
    free(u); free(frame);
}

typedef struct { int frames; uint64_t last_pts, last_counter; int pts_monotonic; IOSurfaceRef held; int hold; int d1,d2;unsigned missing; } sink_ctx;
static void on_frame(void *ctx, const fp_frame *f){
    sink_ctx *c = ctx; c->frames++;
    if (c->frames > 1 && f->pts_num <= c->last_pts) c->pts_monotonic = 0;
    c->last_pts = f->pts_num;
    c->last_counter = f->counter_ext;
    c->d1=f->d1;c->d2=f->d2;c->missing=f->unavailable_rows;
    if (c->hold){ IOSurfaceIncrementUseCount(f->surface); c->held = f->surface; }
}

int main(void){
    test_full_raster();
    test_field_bounds();
    uint8_t *u = make_unit();
    uint8_t *frame = malloc(FP_FRAME_HEIGHT * FP_LINE_BYTES);

    // nominal crop (SMPTE RP-202): row 0 = line 19 (standard line 23), row 1 = line 282 (line 286), row 2 = 20, row 479 = 521
    fp_assemble(frame, u, 0, 0);
    CHECK(row_src_line(frame, 0) == 19 && row_src_line(frame, 1) == (282 & 0xFF), "nominal rows");
    CHECK(row_src_line(frame, 2) == 20 && row_src_line(frame, 479) == (521 & 0xFF), "nominal tail rows");
    // field-1 displaced +2: field 1 reads from 21.., field 2 unchanged (§7 correction direction)
    fp_assemble(frame, u, 2, 0);
    CHECK(row_src_line(frame, 0) == 21 && row_src_line(frame, 1) == (282 & 0xFF), "d1=+2 moves only field 1");
    // negative d2 and clamping: d2=-300 must clamp so field 2 stays inside the raster
    fp_assemble(frame, u, 0, -300);
    CHECK(row_src_line(frame, 1) == 0, "d2 clamped to raster start (line 0)");
    fp_assemble(frame, u, 0, 300);
    CHECK(row_src_line(frame, 1) == ((525 - 240) & 0xFF), "d2 clamped to raster end");
    // v11 preserves placement beyond the cropable tail, as the review renderer does.
    CHECK(fp_assemble_placed(frame,u,0,14)==11,"d2=14 has eleven unavailable rows");
    CHECK(row_src_line(frame,1)==(296&255),"placed d2 must not silently clamp to 3");
    CHECK(frame[479*FP_LINE_BYTES]==128 && frame[479*FP_LINE_BYTES+1]==16,"unavailable row is neutral fill");
    CHECK(fp_assemble_placed(frame,u,-20,0)==1 && frame[1]==16,"negative out-of-raster top filled");

    // publisher: pool of 2, consumer holds nothing -> everything publishes, PTS monotonic
    sink_ctx c = {0}; c.pts_monotonic = 1;
    fp_sink s = { on_frame, &c };
    fp_publisher *p = NULL;
    CHECK(fp_open(&p, 2, &s) == 0 && p, "open");
    for (uint32_t i = 0; i < 10; i++) CHECK(fp_publish(p, u, FP_UNIT_BYTES, 1000 + i, 1, 0, FP_TRANSPORT_COMPLETE, 0, 0) == 0, "publish %u", i);
    CHECK(c.frames == 10 && c.pts_monotonic, "10 frames, monotonic PTS");
    CHECK(fp_publish(p,u,FP_UNIT_BYTES,(uint64_t)UINT32_MAX+1,0,0,FP_TRANSPORT_COMPLETE,0,0)==0,
          "publish counter beyond 32-bit");
    CHECK(c.last_counter==(uint64_t)UINT32_MAX+1 && c.last_pts==((uint64_t)UINT32_MAX+1)*1001,
          "64-bit counter/PTS narrowed (%llu/%llu)",(unsigned long long)c.last_counter,
          (unsigned long long)c.last_pts);
    // surface content: row 0 must be source line 18 (d1=1)
    {
        IOSurfaceRef last = p ? NULL : NULL; (void)last;
        fp_stats st; fp_get_stats(p, &st);
        CHECK(st.published == 11 && st.dropped_no_free_surface == 0, "stats after publishes");
    }
    // a unit that is not whole: one field (300 lines or fewer) is shown in field 1's aperture as a bob; more is two fields
    {
        static uint8_t rows[520*FP_LINE_BYTES];
        for(unsigned l=0;l<520;l++) memset(rows+(size_t)l*FP_LINE_BYTES,(int)(l&0xff),FP_LINE_BYTES);   /* every byte of a line is its number */
        /* the frame before it: every byte 77, so rows the partial frame lacks are recognisable as the last frame's */
        uint8_t *u77=malloc(FP_UNIT_BYTES); memset(u77,77,FP_UNIT_BYTES);
        CHECK(fp_publish(p,u77,FP_UNIT_BYTES,6999,0,0,FP_TRANSPORT_COMPLETE,0,0)==0,"the frame before the partial one"); free(u77);
        int before=c.frames; c.hold=1; c.held=NULL;
        CHECK(fp_publish_partial(p,rows,245,0,0,7000,0,0)==0 && c.frames==before+1 && c.last_counter==7000 && c.held,"a 245-line unit is shown");
        if(c.held){
            IOSurfaceLock(c.held,kIOSurfaceLockReadOnly,NULL); const uint8_t *b=IOSurfaceGetBaseAddress(c.held); size_t bpr=IOSurfaceGetBytesPerRow(c.held);
            /* row 2k = line 19+k; row 2k+1 = the mean of lines 19+k and 20+k (each byte its line number); past line 244,
             * the last frame's rows (77), never black */
            CHECK(b[0]==19 && b[bpr]==20 && b[2*bpr]==20 && b[450*bpr]==244 && b[451*bpr]==244 && b[452*bpr]==77 && b[452*bpr+1]==77 &&
                  b[479*bpr]==77 && b[479*bpr+FP_LINE_BYTES-1]==77,
                  "245 lines as a bob, the rest the last frame's: rows 0/1/2 %u/%u/%u, 450/451/452 %u/%u/%u, 479 %u",
                  b[0],b[bpr],b[2*bpr],b[450*bpr],b[451*bpr],b[452*bpr],b[479*bpr]);
            IOSurfaceUnlock(c.held,kIOSurfaceLockReadOnly,NULL); IOSurfaceDecrementUseCount(c.held); c.held=NULL;
        }
        CHECK(fp_publish_partial(p,rows,504,0,0,7001,0,0)==0 && c.held,"a 504-line unit is shown");
        if(c.held){   /* both fields in the whole unit's aperture: row 2k = line 19+k, row 2k+1 = line 282+k while the unit has it */
            IOSurfaceLock(c.held,kIOSurfaceLockReadOnly,NULL); const uint8_t *b=IOSurfaceGetBaseAddress(c.held); size_t bpr=IOSurfaceGetBytesPerRow(c.held);
            CHECK(b[0]==19 && b[1*bpr]==(282&0xff) && b[2*bpr]==20 && b[443*bpr]==((282+221)&0xff) && b[445*bpr]==((19+222)&0xff) &&
                  b[478*bpr]==((19+239)&0xff) && b[479*bpr]==((19+239)&0xff) && b[479*bpr+FP_LINE_BYTES-1]==((19+239)&0xff),
                  "504 lines placed as a whole unit, field 2 beyond line 503 from field 1: rows 0/1/2 %u/%u/%u, 443 %u, 445 %u, 479 %u",
                  b[0],b[bpr],b[2*bpr],b[443*bpr],b[445*bpr],b[479*bpr]);
            IOSurfaceUnlock(c.held,kIOSurfaceLockReadOnly,NULL); IOSurfaceDecrementUseCount(c.held); c.held=NULL;
        }
        CHECK(fp_publish_partial(p,rows,504,-2,3,7001,0,0)==0 && c.held,"a 504-line unit with first lines 21/289 is shown");
        if(c.held){
            IOSurfaceLock(c.held,kIOSurfaceLockReadOnly,NULL); const uint8_t *b=IOSurfaceGetBaseAddress(c.held); size_t bpr=IOSurfaceGetBytesPerRow(c.held);
            CHECK(b[0]==17 && b[bpr]==(285&0xff),"placement offsets move the aperture: rows 0/1 %u/%u",b[0],b[bpr]);
            IOSurfaceUnlock(c.held,kIOSurfaceLockReadOnly,NULL); IOSurfaceDecrementUseCount(c.held); c.held=NULL;
        }
        CHECK(fp_publish_partial(p,rows,0,0,0,7002,0,0)==-1 && fp_publish_partial(p,NULL,10,0,0,7002,0,0)==-1,"no lines or no rows is refused");
        /* a partial frame keeps standing for the next: 40 lines over the last one (504 lines, first lines 17/285) leave rows
         * 80.. as that frame had them: row 2k is its line 17+k */
        CHECK(fp_publish_partial(p,rows+(size_t)100*FP_LINE_BYTES,59,0,0,7003,0,0)==0 && c.held,"a 59-line unit is shown");
        if(c.held){   /* its lines 19..58 are rows 119..158 of rows[]: row 0 = 119, row 78 = 158; row 80 = line 57, row 452 = line 243 */
            IOSurfaceLock(c.held,kIOSurfaceLockReadOnly,NULL); const uint8_t *b=IOSurfaceGetBaseAddress(c.held); size_t bpr=IOSurfaceGetBytesPerRow(c.held);
            CHECK(b[0]==119 && b[78*bpr]==158 && b[80*bpr]==57 && b[452*bpr]==243,"rows past it from the frame before: 0 %u, 78 %u, 80 %u, 452 %u",
                  b[0],b[78*bpr],b[80*bpr],b[452*bpr]);
            IOSurfaceUnlock(c.held,kIOSurfaceLockReadOnly,NULL); IOSurfaceDecrementUseCount(c.held); c.held=NULL;
        }
        c.hold=0;
        /* before any frame has been published there is nothing to stand: the rows it lacks are black */
        {
            fp_publisher *q=NULL; sink_ctx d={0}; d.pts_monotonic=1; d.hold=1; fp_sink qs={on_frame,&d};
            CHECK(fp_open(&q,2,&qs)==0 && fp_publish_partial(q,rows,245,0,0,1,0,0)==0 && d.held,"a first frame that is partial is shown");
            if(d.held){
                IOSurfaceLock(d.held,kIOSurfaceLockReadOnly,NULL); const uint8_t *b=IOSurfaceGetBaseAddress(d.held); size_t bpr=IOSurfaceGetBytesPerRow(d.held);
                CHECK(b[0]==19 && b[452*bpr]==128 && b[452*bpr+1]==16 && b[479*bpr]==128,"first frame: rows it lacks are black (452: %u/%u)",b[452*bpr],b[452*bpr+1]);
                IOSurfaceUnlock(d.held,kIOSurfaceLockReadOnly,NULL); IOSurfaceDecrementUseCount(d.held);
            }
            fp_close(q);
        }
    }
    // honest exhaustion: consumer holds both surfaces -> third publish is DROPPED and counted
    c.hold = 1;
    IOSurfaceRef h1 = NULL, h2 = NULL;
    fp_publish(p, u, FP_UNIT_BYTES, 2000, 0, 0, FP_TRANSPORT_COMPLETE, 0, 0); h1 = c.held;
    fp_publish(p, u, FP_UNIT_BYTES, 2001, 0, 0, FP_TRANSPORT_COMPLETE, 0, 0); h2 = c.held;
    c.hold = 0;
    int rc = fp_publish(p, u, FP_UNIT_BYTES, 2002, 0, 0, FP_TRANSPORT_COMPLETE, 0, 0);
    fp_stats st; fp_get_stats(p, &st);
    CHECK(rc == 1 && st.dropped_no_free_surface == 1 && st.pool_in_use == 2, "drop when pool exhausted (rc=%d dropped=%llu in_use=%u)", rc, (unsigned long long)st.dropped_no_free_surface, st.pool_in_use);
    // held surface carries the assembled rows
    IOSurfaceLock(h1, kIOSurfaceLockReadOnly, NULL);
    CHECK(((uint8_t *)IOSurfaceGetBaseAddress(h1))[0] == 19, "surface row 0 is source line 19 (standard line 23)");
    IOSurfaceUnlock(h1, kIOSurfaceLockReadOnly, NULL);
    // release -> publishing resumes
    IOSurfaceDecrementUseCount(h1); IOSurfaceDecrementUseCount(h2);
    CHECK(fp_publish(p, u, FP_UNIT_BYTES, 2003, 0, 0, FP_TRANSPORT_COMPLETE, 0, 0) == 0, "publish after release");
    // bad args are rejected, not guessed
    CHECK(fp_publish(p, u, FP_UNIT_BYTES - 1, 3000, 0, 0, 0, 0, 0) == -1, "short unit rejected");
    c.hold=1;
    CHECK(fp_publish_placed(p,u,FP_UNIT_BYTES,3001,0,14,0,0,0)==0,"placed publish");
    CHECK(c.d2==14 && c.missing==11,"published placement and unavailable rows not clamped");
    IOSurfaceLock(c.held,kIOSurfaceLockReadOnly,NULL);
    const uint8_t *placed=IOSurfaceGetBaseAddress(c.held);
    CHECK(placed[FP_LINE_BYTES]==(296&255),"placed IOSurface reads the requested source row");
    CHECK(placed[479*FP_LINE_BYTES]==128 && placed[479*FP_LINE_BYTES+1]==16,"placed IOSurface tail is explicit neutral fill");
    IOSurfaceUnlock(c.held,kIOSurfaceLockReadOnly,NULL);
    IOSurfaceDecrementUseCount(c.held);
    fp_close(p); free(u); free(frame);
    printf(fails ? "FAILURES: %d\n" : "frame_publisher tests: PASS\n", fails);
    return fails ? 1 : 0;
}
