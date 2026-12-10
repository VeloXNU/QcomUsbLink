/* SPDX-License-Identifier: MIT */
#include "qul/protocol.h"
#include "qul_lz4.h"
#include "qul_mux.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

struct rx_capture {
    uint8_t channels[64];
    uint16_t seqs[64];
    uint8_t flags[64];
    uint32_t lens[64];
    uint8_t payloads[64][512];
    size_t count;
};

static void on_frame_cap(void *cookie, const struct qul_wire_header *hdr, const uint8_t *payload)
{
    struct rx_capture *c = (struct rx_capture *)cookie;
    if (c->count >= 64u) return;
    size_t idx = c->count++;
    c->channels[idx] = hdr->channel;
    c->seqs[idx] = hdr->seq;
    c->flags[idx] = hdr->flags;
    c->lens[idx] = hdr->length;
    if (hdr->length && hdr->length <= 512u)
        memcpy(c->payloads[idx], payload, hdr->length);
}

static void test_crc32c_rfc3720(void)
{
    const char *vec = "123456789";
    uint32_t crc = qul_crc32c(0u, vec, 9u);
    assert(crc == UINT32_C(0xe3069283));
}

static void test_lz4_roundtrips(void)
{
    static uint8_t src[128u * 1024u];
    static uint8_t comp[140u * 1024u];
    static uint8_t dec[128u * 1024u];
    struct qul_lz4_scratch scratch;

    /* 1. Uniform screen-like buffer (high compression) */
    memset(src, 0x3cu, sizeof(src));
    size_t clen = qul_lz4_compress(src, sizeof(src), comp, sizeof(comp), &scratch);
    assert(clen > 0u && clen < 2048u);
    size_t dlen = qul_lz4_decompress(comp, clen, dec, sizeof(dec));
    assert(dlen == sizeof(src));
    assert(memcmp(src, dec, sizeof(src)) == 0);

    /* 2. Gradient + UI bars */
    for (size_t i = 0u; i < 65536u; ++i)
        src[i] = (uint8_t)((i / 128u) & 0xffu);
    clen = qul_lz4_compress(src, 65536u, comp, sizeof(comp), &scratch);
    assert(clen > 0u && clen < 65536u);
    dlen = qul_lz4_decompress(comp, clen, dec, sizeof(dec));
    assert(dlen == 65536u);
    assert(memcmp(src, dec, 65536u) == 0);

    /* 3. Random incompressible data (LCG) */
    uint32_t rng = 0x12345678u;
    for (size_t i = 0u; i < 4096u; ++i) {
        rng = rng * 1664525u + 1013904223u;
        src[i] = (uint8_t)(rng >> 24);
    }
    clen = qul_lz4_compress(src, 4096u, comp, sizeof(comp), &scratch);
    assert(clen > 0u);
    dlen = qul_lz4_decompress(comp, clen, dec, sizeof(dec));
    assert(dlen == 4096u);
    assert(memcmp(src, dec, 4096u) == 0);
}

static void test_decoder_resync_and_bad_crc(void)
{
    uint8_t stream[512];
    size_t pos = 0u;

    /* Prepend garbage noise */
    stream[pos++] = 0xffu;
    stream[pos++] = 'Q';
    stream[pos++] = 'U';
    stream[pos++] = 0x00u;

    /* Valid frame 1 */
    const char *msg1 = "hello-qul";
    pos += qul_mux_encode_frame(stream + pos, sizeof(stream) - pos,
                                QUL_CH_KERN_LOG, 0u, 7u, msg1, 9u);

    /* Corrupted frame 2 (bad CRC) */
    const char *msg2 = "corrupt";
    size_t bad_at = pos;
    pos += qul_mux_encode_frame(stream + pos, sizeof(stream) - pos,
                                QUL_CH_IOS_LOG, 0u, 8u, msg2, 7u);
    stream[bad_at + QUL_WIRE_HEADER_BYTES] ^= 0x01u;

    /* Valid frame 3 */
    const char *msg3 = "recovered";
    pos += qul_mux_encode_frame(stream + pos, sizeof(stream) - pos,
                                QUL_CH_FW_LOG, QUL_FLAG_EOF, 9u, msg3, 9u);

    struct qul_mux_decoder dec;
    struct rx_capture cap;
    memset(&cap, 0, sizeof(cap));
    qul_mux_decoder_init(&dec);

    /* Feed byte-by-byte to stress boundary handling */
    for (size_t i = 0u; i < pos; ++i)
        (void)qul_mux_decoder_feed(&dec, &stream[i], 1u, on_frame_cap, &cap);

    assert(dec.frames_ok == 2u);
    assert(dec.bad_crc == 1u);
    assert(dec.resyncs > 0u);
    assert(cap.count == 2u);
    assert(cap.channels[0] == QUL_CH_KERN_LOG && memcmp(cap.payloads[0], msg1, 9u) == 0);
    assert(cap.channels[1] == QUL_CH_FW_LOG && memcmp(cap.payloads[1], msg3, 9u) == 0);
}

struct buf_sink {
    uint8_t bytes[128u * 1024u];
    size_t used;
};

static size_t mem_sink(void *cookie, const void *bytes, size_t len)
{
    struct buf_sink *s = (struct buf_sink *)cookie;
    if (s->used + len > sizeof(s->bytes)) return 0u;
    memcpy(s->bytes + s->used, bytes, len);
    s->used += len;
    return len;
}

static void test_fair_scheduler_priority(void)
{
    static uint8_t arena_mem[64u * 1024u];
    QulArena arena;
    assert(qul_arena_init(&arena, arena_mem, sizeof(arena_mem), 1u, 4096u, 8192u, 8192u));

    qul_ring_write_atomic(arena.streams[QUL_STREAM_FW], arena.payloads[QUL_STREAM_FW], "fw-line\n", 8u);
    qul_ring_write_atomic(arena.streams[QUL_STREAM_KERN], arena.payloads[QUL_STREAM_KERN], "kern-line\n", 10u);
    qul_ring_write_atomic(arena.streams[QUL_STREAM_IOS], arena.payloads[QUL_STREAM_IOS], "ios-line\n", 9u);

    static uint8_t raw_fb[64 * 64 * 3];
    static uint8_t comp_buf[64 * 64 * 4];
    memset(raw_fb, 0x55u, sizeof(raw_fb));
    struct qul_snap_streamer ss;
    struct qul_lz4_scratch scratch;
    qul_snap_streamer_init(&ss);
    assert(qul_snap_streamer_prepare(&ss, 1u, 64u, 64u, QUL_PIX_RGB24,
                                     raw_fb, sizeof(raw_fb), comp_buf, sizeof(comp_buf), &scratch));

    struct qul_mux_scheduler sched;
    qul_mux_scheduler_init(&sched, &arena, &ss);
    uint8_t ctrl[12] = {1, 0, 0, 0};
    assert(qul_mux_enqueue_ctrl(&sched, QUL_CH_CTRL_RSP, QUL_FLAG_URGENT, ctrl, sizeof(ctrl)));

    struct buf_sink sink;
    sink.used = 0u;
    (void)qul_mux_scheduler_step(&sched, mem_sink, &sink, 65536u);

    struct qul_mux_decoder dec;
    struct rx_capture cap;
    memset(&cap, 0, sizeof(cap));
    qul_mux_decoder_init(&dec);
    (void)qul_mux_decoder_feed(&dec, sink.bytes, sink.used, on_frame_cap, &cap);

    assert(cap.count >= 6u);
    assert(cap.channels[0] == QUL_CH_CTRL_RSP);
    assert(cap.channels[1] == QUL_CH_FW_LOG);
    assert(cap.channels[2] == QUL_CH_FW_LOG && (cap.flags[2] & QUL_FLAG_EOF));
    assert(cap.channels[3] == QUL_CH_KERN_LOG);
    assert(cap.channels[4] == QUL_CH_IOS_LOG);
    assert(cap.channels[5] == QUL_CH_SNAP_META);
}

int main(void)
{
    test_crc32c_rfc3720();
    test_lz4_roundtrips();
    test_decoder_resync_and_bad_crc();
    test_fair_scheduler_priority();
    puts("PASS test_proto_lz4");
    return 0;
}
