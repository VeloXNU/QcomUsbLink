/* SPDX-License-Identifier: MIT */
/*
 * Emulates a full NT01 boot emitting firmware.log, kernel.log, ios.log,
 * an LZ4-compressed binary screenshot, and a QUL_CH_HANDOFF notice to stdout
 * so Python tests can verify cross-language C -> Python end-to-end decoding.
 */
#include "QulFwLog.h"
#include "qul_mux.h"
#include "qul_xnu_hooks.h"

#include <stdio.h>
#include <string.h>

static size_t stdout_sink(void *cookie, const void *bytes, size_t len)
{
    (void)cookie;
    return fwrite(bytes, 1u, len, stdout);
}

int main(void)
{
    static uint8_t arena_mem[128u * 1024u];
    QulFwLog fw;
    if (!qul_fw_log_init(&fw, arena_mem, sizeof(arena_mem), UINT64_C(0xdeadbeef),
                         8192u, 32768u, 32768u)) {
        return 1;
    }

    qul_fw_log_line(&fw, 5u, "UEFI Guard ok WDT=30000/45000");
    qul_fw_log_line(&fw, 33u, "DarwinBoot jumping to XNU");

    QulArena arena;
    if (!qul_arena_attach(&arena, arena_mem, sizeof(arena_mem)))
        return 2;

    struct qul_xnu_log_ctx log_ctx;
    qul_xnu_hooks_init(&log_ctx, &arena);

    qul_kern_log_write(&log_ctx, 0u, 100u, 1u, "arm_init t=0.0001s", 18u);
    qul_kern_log_write(&log_ctx, 0u, 100u, 2u, "arm_init t=0.0001s", 18u); /* dedup */
    qul_kern_log_write(&log_ctx, 1u, 15200u, 1u, "QcomUsbLink online", 18u);

    qul_ios_oslog_tap(&log_ctx, 99, "spam", QUL_OSLOG_DEFAULT, 20000u, "ignored", 7u);
    qul_ios_oslog_tap(&log_ctx, 29, "SpringBoard", QUL_OSLOG_DEFAULT, 25000u, "Home visible", 12u);
    qul_ios_oslog_tap(&log_ctx, 64, "backboardd", QUL_OSLOG_ERROR, 26000u, "Display active", 14u);

    /* 32x32 RGB24 synthetic screenshot */
    enum { W = 32, H = 32 };
    static uint8_t pixels[W * H * 3];
    static uint8_t comp[W * H * 4];
    for (int y = 0; y < H; ++y) {
        for (int x = 0; x < W; ++x) {
            size_t idx = (size_t)(y * W + x) * 3u;
            pixels[idx + 0] = (uint8_t)(x * 8);
            pixels[idx + 1] = (uint8_t)(y * 8);
            pixels[idx + 2] = 0x80u;
        }
    }

    struct qul_snap_streamer ss;
    struct qul_lz4_scratch scratch;
    qul_snap_streamer_init(&ss);
    if (!qul_snap_streamer_prepare(&ss, 7u, W, H, QUL_PIX_RGB24,
                                   pixels, sizeof(pixels), comp, sizeof(comp), &scratch)) {
        return 3;
    }

    struct qul_mux_scheduler sched;
    qul_mux_scheduler_init(&sched, &arena, &ss);

    uint8_t notice[16];
    qul_put_le32(notice + 0, 3u);
    qul_put_le32(notice + 4, 1u);
    qul_put_le32(notice + 8, 0x05acu);
    qul_put_le32(notice + 12, 0x12abu);

    /* First pump fw/kern/ios/snap, then handoff */
    for (int i = 0; i < 8; ++i)
        (void)qul_mux_scheduler_step(&sched, stdout_sink, NULL, 65536u);

    (void)qul_mux_enqueue_ctrl(&sched, QUL_CH_HANDOFF, QUL_FLAG_URGENT | QUL_FLAG_EOF,
                               notice, sizeof(notice));
    (void)qul_mux_scheduler_step(&sched, stdout_sink, NULL, 65536u);
    fflush(stdout);
    return 0;
}
