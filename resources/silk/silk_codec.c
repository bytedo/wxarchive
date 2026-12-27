/* Local bounded SILK SDK adapter. No account paths, keys or network access.
 * SDK copyright and redistribution terms are in SILK-LICENSE.txt. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <io.h>
#include <fcntl.h>
#include "SKP_Silk_SDK_API.h"

#define SAMPLE_RATE 24000
#define FRAME_SAMPLES 480
#define MAX_PACKET_BYTES 5120
#define MAX_VOICE_SECONDS 1800
#define MAX_INPUT_BYTES (32 * 1024 * 1024)

static int decode_stream(void) {
    unsigned char header[9], packet[MAX_PACKET_BYTES];
    SKP_int16 pcm[FRAME_SAMPLES];
    SKP_int32 state_size;
    SKP_SILK_SDK_DecControlStruct control;
    void *state = NULL;
    size_t input_bytes = 0, output_samples = 0;
    int prefix, a, b, length, frames, rc = 3;
    prefix = fgetc(stdin);
    if (prefix == 2) prefix = fgetc(stdin);
    if (prefix != '#') return 2;
    header[0] = '#';
    if (fread(header + 1, 1, 8, stdin) != 8 || memcmp(header, "#!SILK_V3", 9)) return 2;
    if (SKP_Silk_SDK_Get_Decoder_Size(&state_size) || state_size <= 0 || state_size > 8 * 1024 * 1024) return 4;
    state = calloc(1, (size_t)state_size);
    if (!state || SKP_Silk_SDK_InitDecoder(state)) goto done;
    memset(&control, 0, sizeof(control));
    control.API_sampleRate = SAMPLE_RATE;
    control.framesPerPacket = 1;
    while ((a = fgetc(stdin)) != EOF) {
        b = fgetc(stdin);
        if (b == EOF) goto done;
        length = (int16_t)((unsigned int)a | ((unsigned int)b << 8));
        if (length == -1) {
            if (fgetc(stdin) != EOF) goto done;
            break;
        }
        if (length <= 0 || length > MAX_PACKET_BYTES || input_bytes + (size_t)length > MAX_INPUT_BYTES) goto done;
        if (fread(packet, 1, (size_t)length, stdin) != (size_t)length) goto done;
        input_bytes += (size_t)length;
        frames = 0;
        do {
            SKP_int16 sample_count = FRAME_SAMPLES;
            if (SKP_Silk_SDK_Decode(state, &control, 0, packet, length, pcm, &sample_count)
                    || sample_count <= 0 || sample_count > FRAME_SAMPLES || ++frames > SILK_MAX_FRAMES_PER_PACKET)
                goto done;
            output_samples += (size_t)sample_count;
            if (output_samples > (size_t)SAMPLE_RATE * MAX_VOICE_SECONDS
                    || fwrite(pcm, sizeof(SKP_int16), (size_t)sample_count, stdout) != (size_t)sample_count)
                goto done;
        } while (control.moreInternalDecoderFrames);
    }
    if (ferror(stdin) || !output_samples || fflush(stdout)) goto done;
    rc = 0;
done:
    free(state);
    return rc;
}

/* QA only: generate a synthetic Tencent-framed SILK stream from mono PCM16.
 * Round trips let the frozen helper exercise its actual codec without data. */
static int encode_qa(void) {
    SKP_int32 state_size;
    SKP_SILK_SDK_EncControlStruct control;
    SKP_int16 pcm[FRAME_SAMPLES];
    unsigned char packet[MAX_PACKET_BYTES];
    void *state = NULL;
    size_t samples, total = 0;
    int rc = 3;
    if (SKP_Silk_SDK_Get_Encoder_Size(&state_size) || state_size <= 0 || state_size > 8 * 1024 * 1024) return 4;
    state = calloc(1, (size_t)state_size);
    if (!state || SKP_Silk_SDK_InitEncoder(state, &control)) goto done;
    control.API_sampleRate = SAMPLE_RATE;
    control.maxInternalSampleRate = SAMPLE_RATE;
    control.packetSize = FRAME_SAMPLES;
    control.bitRate = 24000;
    control.packetLossPercentage = 0;
    control.complexity = 2;
    control.useInBandFEC = 0;
    control.useDTX = 0;
    if (fwrite("\x02#!SILK_V3", 1, 10, stdout) != 10) goto done;
    while ((samples = fread(pcm, sizeof(SKP_int16), FRAME_SAMPLES, stdin)) > 0) {
        SKP_int16 packet_size = MAX_PACKET_BYTES;
        total += samples;
        if (samples != FRAME_SAMPLES || total > SAMPLE_RATE * 10) goto done;
        if (SKP_Silk_SDK_Encode(state, &control, pcm, FRAME_SAMPLES, packet, &packet_size)
                || packet_size <= 0 || packet_size > MAX_PACKET_BYTES) goto done;
        if (fputc(packet_size & 255, stdout) == EOF || fputc((packet_size >> 8) & 255, stdout) == EOF
                || fwrite(packet, 1, (size_t)packet_size, stdout) != (size_t)packet_size) goto done;
    }
    if (ferror(stdin) || !total || fflush(stdout)) goto done;
    rc = 0;
done:
    free(state);
    return rc;
}

int main(int argc, char **argv) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    if (argc != 2) return 1;
    if (!strcmp(argv[1], "decode")) return decode_stream();
    if (!strcmp(argv[1], "encode-qa")) return encode_qa();
    return 1;
}
