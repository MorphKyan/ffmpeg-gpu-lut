/* SPDX-License-Identifier: LGPL-2.1-or-later
 * Compare normalized HEVC/AV1 RPUs using the exact FFmpeg tree used to encode.
 * Protocol: alternating little-endian length + RPU body (excluding 0x19).
 */
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include "libavcodec/avcodec.h"
#include "libavcodec/dovi_rpu.h"
#include "libavutil/intreadwrite.h"
#include "libavutil/mem.h"

/* The RPU decoder can skip unknown extensions while returning success.
 * Do not certify normalized structs when their source syntax was unrecognized. */
static int parser_warning;

static void strict_log(void *avcl, int level, const char *fmt, va_list ap)
{
    if (level <= AV_LOG_WARNING) {
        parser_warning = 1;
        av_log_default_callback(avcl, level, fmt, ap);
    }
}

static int compare_stream(void)
{
    DOVIContext ctx[2] = { 0 };
    AVDOVIMetadata *meta[2] = { NULL, NULL };
    uint64_t frame = 0;
    int ret = 1;

    for (;;) {
        int sizes[2];
        for (int i = 0; i < 2; i++) {
            uint8_t header[4], buf[8192 + AV_INPUT_BUFFER_PADDING_SIZE] = { 0x19 };
            size_t got = fread(header, 1, sizeof(header), stdin);
            if (!got && i == 0 && feof(stdin) && !ferror(stdin) && frame) {
                ret = 0;
                goto done;
            }
            if (got != sizeof(header))
                goto done;
            uint32_t n = AV_RL32(header);
            if (!n || n > 8191 || fread(buf + 1, 1, n, stdin) != n)
                goto done;
            if (ff_dovi_rpu_parse(&ctx[i], buf, n + 1, AV_EF_CRCCHECK | AV_EF_EXPLODE) < 0 || parser_warning)
                goto done;
            sizes[i] = ff_dovi_get_metadata(&ctx[i], &meta[i]);
            if (sizes[i] <= 0)
                goto done;
        }
        /* Both structures are normalized by the same build into zero-initialized,
         * pointer-free storage; this covers every parsed extension block too. */
        if (sizes[0] != sizes[1] || memcmp(meta[0], meta[1], sizes[0])) {
            fprintf(stderr, "Full Dolby metadata mismatch at frame %"PRIu64"\n", frame);
            goto done;
        }
        av_freep(&meta[0]);
        av_freep(&meta[1]);
        frame++;
    }
done:
    if (ret)
        fprintf(stderr, "Invalid/incomplete RPU pair or mismatch at display frame %"PRIu64"\n", frame);
    for (int i = 0; i < 2; i++) {
        av_freep(&meta[i]);
        ff_dovi_ctx_unref(&ctx[i]);
    }
    return ret;
}

int main(void)
{
    av_log_set_callback(strict_log);
    return compare_stream();
}
