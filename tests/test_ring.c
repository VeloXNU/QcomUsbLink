/* SPDX-License-Identifier: MIT */
#include "QulFwLog.h"
#include "qul/ring.h"
#include "qul_xnu_hooks.h"

#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>

static uint8_t shared_arena_mem[256u * 1024u];

struct thread_arg {
    struct qul_xnu_log_ctx *ctx;
    uint32_t cpu;
    int count;
};

static void *kern_writer_thread(void *arg)
{
    struct thread_arg *ta = (struct thread_arg *)arg;
    char msg[64];
    for (int i = 0; i < ta->count; ++i) {
        int n = snprintf(msg, sizeof(msg), "worker cpu=%u seq=%04d", ta->cpu, i);
        assert(n > 0);
        qul_kern_log_write(ta->ctx, ta->cpu, (uint64_t)(1000 + i), 0u, msg, (size_t)n);
    }
    return NULL;
}

static void test_fw_to_kernel_attach(void)
{
    QulFwLog fw;
    assert(qul_fw_log_init(&fw, shared_arena_mem, sizeof(shared_arena_mem),
                           UINT64_C(0x6ba0c1f9), 16384u, 65536u, 65536u));
    qul_fw_log_line(&fw, 12u, "UEFI Guard armed 30000/45000ms");
    qul_fw_log_line(&fw, 48u, "DarwinBoot kernelcache handoff");

    QulArena arena;
    assert(qul_arena_attach(&arena, shared_arena_mem, sizeof(shared_arena_mem)));
    assert(arena.hdr->boot_tag == UINT64_C(0x6ba0c1f9));

    char out[512];
    size_t got = qul_ring_read(arena.streams[QUL_STREAM_FW], arena.payloads[QUL_STREAM_FW],
                               out, sizeof(out) - 1u);
    out[got] = '\0';
    assert(strstr(out, "[FW +12ms] UEFI Guard armed 30000/45000ms\n") != NULL);
    assert(strstr(out, "[FW +48ms] DarwinBoot kernelcache handoff\n") != NULL);
    assert(qul_ring_available(arena.streams[QUL_STREAM_FW]) == 0u);
}

static void test_wraparound_and_stats(void)
{
    uint8_t small[8192];
    QulArena arena;
    assert(qul_arena_init(&arena, small, sizeof(small), 1u, 1024u, 1024u, 1024u));

    char chunk[600];
    memset(chunk, 'A', sizeof(chunk));
    assert(qul_ring_write_atomic(arena.streams[QUL_STREAM_KERN],
                                 arena.payloads[QUL_STREAM_KERN], chunk, sizeof(chunk)) == sizeof(chunk));
    memset(chunk, 'B', sizeof(chunk));
    assert(qul_ring_write_atomic(arena.streams[QUL_STREAM_KERN],
                                 arena.payloads[QUL_STREAM_KERN], chunk, sizeof(chunk)) == sizeof(chunk));

    QulRingStats st;
    qul_ring_stats(arena.streams[QUL_STREAM_KERN], &st);
    assert(st.overflow_events >= 1u);
    assert(st.dropped_bytes > 0u);
    assert((st.flags & QUL_RING_FLAG_WRAPPED) != 0u);
    assert(st.available == 1024u);

    uint8_t readback[1024];
    size_t n = qul_ring_read(arena.streams[QUL_STREAM_KERN],
                             arena.payloads[QUL_STREAM_KERN], readback, sizeof(readback));
    assert(n == 1024u);
    /* Tail 600 bytes must all be 'B' */
    for (size_t i = 424u; i < 1024u; ++i)
        assert(readback[i] == 'B');
}

static void test_multicore_atomicity_and_oslog_filter(void)
{
    QulArena arena;
    assert(qul_arena_init(&arena, shared_arena_mem, sizeof(shared_arena_mem),
                           UINT64_C(0x11223344), 16384u, 128u * 1024u, 65536u));

    struct qul_xnu_log_ctx ctx;
    qul_xnu_hooks_init(&ctx, &arena);

    /* Dedup test: same string from PE_kputc (1) and msgbuf (2) logs once */
    assert(qul_kern_log_write(&ctx, 0u, 100u, 1u, "NT01_BOOT_OK", 12u) > 0u);
    assert(qul_kern_log_write(&ctx, 0u, 100u, 2u, "NT01_BOOT_OK", 12u) == 0u);
    assert(ctx.kern_dedup_skipped == 1u);

    /* Drain first line before stress test */
    uint8_t drain[256];
    (void)qul_ring_read(arena.streams[QUL_STREAM_KERN], arena.payloads[QUL_STREAM_KERN], drain, sizeof(drain));

    /* 4 threads x 500 lines = 2000 lines; verify zero mid-line corruption */
    pthread_t threads[4];
    struct thread_arg args[4];
    for (int t = 0; t < 4; ++t) {
        args[t].ctx = &ctx;
        args[t].cpu = (uint32_t)t;
        args[t].count = 500;
        assert(pthread_create(&threads[t], NULL, kern_writer_thread, &args[t]) == 0);
    }
    for (int t = 0; t < 4; ++t)
        assert(pthread_join(threads[t], NULL) == 0);

    static char full[128u * 1024u];
    size_t got = qul_ring_read(arena.streams[QUL_STREAM_KERN], arena.payloads[QUL_STREAM_KERN],
                               full, sizeof(full) - 1u);
    full[got] = '\0';

    int line_count = 0;
    char *p = full;
    while (*p) {
        char *nl = strchr(p, '\n');
        assert(nl != NULL);
        *nl = '\0';
        assert(strstr(p, "worker cpu=") != NULL);
        assert(strstr(p, " seq=") != NULL);
        line_count++;
        p = nl + 1;
    }
    assert(line_count == 2000);

    /* os_log filtering tests */
    assert(qul_ios_oslog_tap(&ctx, 500, "noisy_daemon", QUL_OSLOG_DEFAULT, 2000u, "spam", 4u) == 0u);
    assert(qul_ios_oslog_tap(&ctx, 500, "noisy_daemon", QUL_OSLOG_ERROR, 2001u, "real error", 10u) > 0u);
    assert(qul_ios_oslog_tap(&ctx, 29, "SpringBoard", QUL_OSLOG_DEFAULT, 2002u, "home ready", 10u) > 0u);
    assert(ctx.ios_filtered == 1u);
    assert(ctx.ios_accepted == 2u);
}

int main(void)
{
    test_fw_to_kernel_attach();
    test_wraparound_and_stats();
    test_multicore_atomicity_and_oslog_filter();
    puts("PASS test_ring");
    return 0;
}
