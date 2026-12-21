/* Exercise the real pixel conversion with no Wayland server or V4L2 device. */
#define main wlcap_main
#include "../desktop/wlcap.c"
#undef main
#include <assert.h>
#include <sys/socket.h>

static unsigned char picture[256 * 1024];

static void *produce(void *arg)
{
    write_buffer(arg, picture, sizeof(picture));
    return NULL;
}

static void camera_pause(void)
{
    /* Fill a real stream socket and leave the payload unread beyond the
     * watchdog interval, just as a head unit can do while reversing. */
    int pair[2], size = 4096;
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
    assert(setsockopt(pair[0], SOL_SOCKET, SO_SNDBUF, &size, sizeof(size)) == 0);
    struct app app = { .encoder.file_fd = pair[0], .slot_count = 1 };
    app.slots[0].fd = -1;
    app.slots[0].ready_since_ns = app.last_pipeline_progress_ns = now_ns();
    pthread_t thread;
    memset(picture, 0x5a, sizeof(picture));
    assert(pthread_create(&thread, NULL, produce, &app.encoder) == 0);
    uint32_t bytes;
    assert(recv(pair[1], &bytes, sizeof(bytes), MSG_WAITALL) == sizeof(bytes));
    assert(bytes == sizeof(picture));
    struct timespec pause = { .tv_sec = 2, .tv_nsec = 100000000 };
    nanosleep(&pause, NULL);
    assert(atomic_load(&app.encoder.writing));
    rgb_reap_and_drop(&app, now_ns());
    assert(!app.fatal);
    uint8_t received[sizeof(picture)];
    assert(recv(pair[1], received, sizeof(received), MSG_WAITALL) == sizeof(received));
    assert(pthread_join(thread, NULL) == 0);
    assert(!atomic_load(&app.encoder.writing) && !memcmp(picture, received, sizeof(picture)));
    close(pair[0]);
    close(pair[1]);
}

static void layout(unsigned width, unsigned stride, bool rgb, unsigned offset)
{
    struct app app = { .frame_width = (int)width, .frame_height = 480,
                       .offset_x = (int)offset, .offset_y = (int)offset,
                       .encoder.rgb_dmabuf = rgb };
    struct v4l2_format fmt = { 0 };
    fmt.fmt.pix_mp = (struct v4l2_pix_format_mplane){
        .width = width, .height = 480, .num_planes = 1, .field = V4L2_FIELD_NONE,
        .pixelformat = rgb ? V4L2_PIX_FMT_RGBA32 : V4L2_PIX_FMT_YUV420,
        .plane_fmt = {{ .bytesperline = stride, .sizeimage = stride * (rgb ? 480 : 720) }},
    };
    assert(encoder_check_format(&app, &fmt, true));
    assert(app.encoder.input_stride == stride);
    assert(app.frame_width == (int)width);
    if (rgb)
        return;

    uint32_t pixels[32 * 2];
    for (unsigned i = 0; i < 64; ++i)
        pixels[i] = 0x00ff0000;
    struct slot slot = { .width = 32, .height = 2, .pixels = pixels, .format = DRM_FORMAT_XRGB8888 };
    uint8_t *dst = malloc(app.encoder.input_sizeimage);
    assert(dst);
    convert_picture(&app, &slot, 0, dst, &app.painted);
    size_t start = offset * stride + offset;
    assert(dst[start - 1] == 16 && dst[start + 32] == 16);
    assert(dst[start] == luma(255, 0, 0) && dst[start + stride + 31] == dst[start]);
    assert(dst[start + 2 * stride] == 16 && dst[app.y_bytes - 1] == 16);
    assert(dst[app.y_bytes - 1 + app.uv_bytes] == 128);
    size_t chroma = app.y_bytes + offset / 2 * (stride / 2) + offset / 2;
    assert(dst[chroma] < 128 && dst[chroma + app.uv_bytes] > 128);
    free(dst);
}

int main(void)
{
    alarm(10);
    camera_pause();
    layout(800, 832, false, 2);
    layout(854, 896, false, 3);
    layout(854, 3456, true, 2);
    layout(1280, 1280, false, 4);
    return 0;
}
