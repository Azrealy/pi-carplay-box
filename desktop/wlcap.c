/*
 * wlcap captures a Wayland output and encodes H.264 on the Pi 4.
 * Each output buffer starts with a 32-bit little-endian length for link/video.py.
 * In RGB DMA-BUF mode the compositor writes into the visible area of the
 * encoder's input frame, leaving black borders around it.
 *
 * A slot is reusable only after wl_buffer.release and after the CPU or
 * the V4L2 OUTPUT queue has finished reading it.
 */
#define _POSIX_C_SOURCE 200809L

#include <pthread.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <time.h>
#include <sys/time.h>
#include <linux/dma-buf.h>
#include <linux/dma-heap.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <wayland-client.h>

#include "wlr-screencopy-unstable-v1-client-protocol.h"
#include "linux-dmabuf-v1-client-protocol.h"

#if !defined(__BYTE_ORDER__) || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "wlcap's packed RGB loads require a little-endian target (Pi aarch64)."
#endif

/* DRM UAPI values, kept here so building does not require libdrm headers. */
#define FOURCC(a, b, c, d) ((uint32_t)(a) | ((uint32_t)(b) << 8) | \
                          ((uint32_t)(c) << 16) | ((uint32_t)(d) << 24))
#define DRM_FORMAT_XRGB8888 FOURCC('X', 'R', '2', '4')
#define DRM_FORMAT_ARGB8888 FOURCC('A', 'R', '2', '4')
#define DRM_FORMAT_XBGR8888 FOURCC('X', 'B', '2', '4')
#define DRM_FORMAT_ABGR8888 FOURCC('A', 'B', '2', '4')
#define DRM_FORMAT_MOD_LINEAR UINT64_C(0)
#define NS_PER_SEC UINT64_C(1000000000)
#define RETRY_NS UINT64_C(100000000)
#define RGB_FENCE_TIMEOUT_NS UINT64_C(250000000)
#define RGB_ENCODER_LATE_NS UINT64_C(500000000)
#define NO_PROGRESS_NS (UINT64_C(2) * NS_PER_SEC)
#define COMPOSITOR_CHECK_NS UINT64_C(500000000)
#define STATS_NS (UINT64_C(5) * NS_PER_SEC)
/* A copy_with_damage that has waited this long means the screen is still: take a plain copy
 * instead, so a still screen gives 2.5 frames a second and not none. The car ends CarPlay's
 * picture 10 s after its last video frame, and after a cold start nothing is drawn for about
 * 12 s while the browser is still starting. */
#define STILL_NS UINT64_C(400000000)
/* copy_with_damage completes only on the compositor's NEXT output commit. A commit that falls in the
 * gap between a finished frame and a request held back by --max-fps may reach the encoder late. A request that was held back gives up after LATE_STILL_NS and
 * takes a plain copy instead; a request after a quiet frame is not held back at all. */
#define LATE_STILL_NS UINT64_C(40000000)
#define LATE_GAP_NS UINT64_C(2000000)
#define ENCODER_OUTPUT_BUFFERS 3
#define ENCODER_CAPTURE_BUFFERS 4
#define RGB_CAPTURE_SLOTS 3

struct painted_size {
    uint32_t width, height;
};

struct encoder_buffer {
    uint8_t *data;
    size_t length;
    struct painted_size painted;
    uint64_t queued_at;         /* OUTPUT only; owned by the main thread. */
    bool late;
};

struct encoder {
    const char *file, *device;
    int fd, file_fd;
    int bitrate, gop, profile;
    int max_qp, min_qp;         /* 0 = leave the firmware default (20..51) */
    bool cbr, even_pts;
    uint64_t submitted;
    struct encoder_buffer output[ENCODER_OUTPUT_BUFFERS];
    unsigned output_count;
    uint32_t input_stride, input_sizeimage, capture_sizeimage;
    atomic_bool writing;
    bool rgb_dmabuf;
    bool thread_started;
    /* Configuration is immutable after pthread_create. The worker owns all
     * CAPTURE buffers/queue operations and writes; the main thread owns OUTPUT
     * and its queued/painted state. Only these fields are shared mutable. */
    pthread_mutex_t lock;
    pthread_cond_t cond;
    bool ready;
    uint64_t frames, bytes;
};

struct slot {
    struct wl_buffer *buffer;
    int fd;
    uint32_t *pixels;
    size_t bytes;
    uint32_t width, height, format, stride;
    bool busy;                  /* Until wl_buffer.release, not merely ready. */
    uint64_t ready_since_ns;    /* RGB: compositor ready, GPU fence may still be pending. */
    bool discard;
};

struct app;
struct capture {
    struct app *app;
    struct zwlr_screencopy_frame_v1 *object;
    struct slot *slot;
    uint32_t width, height, format, flags;
    bool have_dmabuf, buffer_done, copied;
    bool plain;                 /* Copied without waiting for damage (still screen). */
    bool late;                  /* Requested well after the previous frame (see LATE_STILL_NS). */
    uint64_t copied_ns;
};

struct app {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_output *output;
    struct wl_callback *heartbeat;
    uint64_t last_heartbeat_ns, last_pipeline_progress_ns;
    bool still;                 /* The next copy does not wait for damage. */
    bool quiet;                 /* The last frame waited for damage (or was a still copy). */
    uint64_t last_ready_seen_ns;
    uint64_t stats_still;
    struct zwlr_screencopy_manager_v1 *manager;
    struct zwp_linux_dmabuf_v1 *dmabuf;
    uint32_t output_name, manager_name, dmabuf_name;
    int heap_fd;
    struct slot slots[RGB_CAPTURE_SLOTS];
    unsigned slot_count, next_slot;
    struct capture *capture;
    struct slot *finished;
    uint32_t finished_flags;
    int frame_width, frame_height, offset_x, offset_y;
    uint8_t *i420_buf;
    struct painted_size painted;
    size_t y_bytes, uv_bytes;
    struct encoder encoder;
    uint64_t interval_ns, next_request_ns, retry_ns, last_ready_ns;
    unsigned fps;
    bool fatal, want_write, stats, pace;
    uint64_t stats_cadence[3];   /* <30 ms, 30–36 ms, >36 ms between presented frames. */
    uint64_t stats_start_ns, stats_frames, stats_convert_ns;
    uint64_t stats_fence_ns, stats_sync_ns, stats_write_ns;
    uint64_t stats_output_wait_ns;
    uint64_t stats_gpu_drops, stats_encoder_drops, stats_late_encoder;
};

/* Signals may be delivered to either thread. A lock-free atomic is safe in
 * the handler and avoids a data race with the main thread's shutdown checks. */
_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "signal flag requires lock-free atomic int");
static atomic_int interrupted;
static void handle_signal(int sig)
{
    (void)sig;
    atomic_store_explicit(&interrupted, 1, memory_order_relaxed);
}

static uint64_t now_ns(void)
{
    struct timespec ts;
    /* CLOCK_MONOTONIC is always available on the target Linux system. */
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0) {
        perror("wlcap: clock_gettime");
        exit(EXIT_FAILURE);
    }
    return (uint64_t)ts.tv_sec * NS_PER_SEC + (uint64_t)ts.tv_nsec;
}

static void fail(struct app *app, const char *fmt, ...)
{
    if (!app->fatal) {
        va_list ap;
        fputs("wlcap: ", stderr);
        va_start(ap, fmt);
        vfprintf(stderr, fmt, ap);
        va_end(ap);
        fputc('\n', stderr);
    }
    app->fatal = true;
}

static void fail_errno(struct app *app, const char *what)
{
    int error = errno;
    fail(app, "%s: %s", what, strerror(error));
}

static int retry_ioctl(int fd, unsigned long request, void *arg)
{
    int result;
    do {
        result = ioctl(fd, request, arg);
    } while (result < 0 && errno == EINTR);
    return result;
}

static void display_error(struct app *app, const char *what)
{
    int error = wl_display_get_error(app->display);
    if (error == EPROTO) {
        const struct wl_interface *interface = NULL;
        uint32_t id = 0;
        uint32_t code = wl_display_get_protocol_error(app->display, &interface, &id);
        fail(app, "%s: %s@%" PRIu32 " protocol error %" PRIu32,
             what, interface ? interface->name : "unknown", id, code);
    } else {
        fail(app, "%s: %s", what, strerror(error ? error : errno));
    }
}

static void flush_requests(struct app *app)
{
    if (app->fatal)
        return;
    app->want_write = false;
    if (wl_display_flush(app->display) < 0) {
        if (errno == EAGAIN)
            app->want_write = true;
        else
            display_error(app, "flush Wayland requests");
    }
}

static bool supported_format(uint32_t format)
{
    return format == DRM_FORMAT_XRGB8888 || format == DRM_FORMAT_ARGB8888 ||
           format == DRM_FORMAT_XBGR8888 || format == DRM_FORMAT_ABGR8888;
}

static void buffer_release(void *data, struct wl_buffer *buffer)
{
    (void)buffer;
    struct slot *slot = data;
    slot->busy = false;
}

static const struct wl_buffer_listener buffer_listener = {
    .release = buffer_release,
};

static void destroy_slot(struct slot *slot)
{
    if (slot->buffer)
        wl_buffer_destroy(slot->buffer);
    if (slot->pixels)
        munmap(slot->pixels, slot->bytes);
    if (slot->fd >= 0)
        close(slot->fd);
    *slot = (struct slot){ .fd = -1 };
}

static bool dma_buf_sync(struct app *app, int fd, uint64_t flags);

static bool slot_available(const struct app *app, const struct slot *slot)
{
    return !slot->busy && slot != app->finished && !slot->ready_since_ns &&
           (!app->encoder.rgb_dmabuf || !app->encoder.output[slot - app->slots].queued_at);
}

static bool allocate_slot(struct app *app, struct slot *slot,
                          uint32_t width, uint32_t height, uint32_t format)
{
    if (slot->buffer && slot->width == width && slot->height == height &&
        slot->format == format)
        return true;

    destroy_slot(slot);
    uint32_t stride = width * 4;
    uint32_t offset = 0;
    size_t bytes = (size_t)stride * height;
    if (app->encoder.rgb_dmabuf) {
        stride = app->encoder.input_stride;
        offset = (uint32_t)app->offset_y * stride + (uint32_t)app->offset_x * 4;
        /* wlroots checks offset + stride * height against the allocation.
         * The encoder reads the full frame from byte zero at the same stride. */
        bytes = (size_t)stride * height + offset;
        if (bytes < app->encoder.input_sizeimage)
            bytes = app->encoder.input_sizeimage;
        if (bytes > UINT32_MAX) {
            fail(app, "padded DMA-BUF exceeds V4L2's plane length");
            return false;
        }
    }
    struct dma_heap_allocation_data allocation = {
        .len = bytes,
        .fd_flags = O_RDWR | O_CLOEXEC,
    };
    int result = retry_ioctl(app->heap_fd, DMA_HEAP_IOCTL_ALLOC, &allocation);
    if (result < 0) {
        fail_errno(app, "DMA_HEAP_IOCTL_ALLOC");
        return false;
    }
    slot->fd = (int)allocation.fd;
    slot->bytes = bytes;
    void *mapping = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED,
                         slot->fd, 0);
    if (mapping == MAP_FAILED) {
        fail_errno(app, "mmap DMA-BUF");
        destroy_slot(slot);
        return false;
    }
    slot->pixels = mapping;
    if (app->encoder.rgb_dmabuf) {
        if (!dma_buf_sync(app, slot->fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE)) {
            destroy_slot(slot);
            return false;
        }
        memset(mapping, 0, bytes);
        if (!dma_buf_sync(app, slot->fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE)) {
            destroy_slot(slot);
            return false;
        }
        munmap(mapping, bytes);
        slot->pixels = NULL;
    }
    slot->width = width;
    slot->height = height;
    slot->format = format;
    slot->stride = stride;

    struct zwp_linux_buffer_params_v1 *params =
        zwp_linux_dmabuf_v1_create_params(app->dmabuf);
    if (!params) {
        fail(app, "create DMA-BUF parameters: out of memory");
        destroy_slot(slot);
        return false;
    }
    zwp_linux_buffer_params_v1_add(params, slot->fd, 0, offset, stride,
                                  (uint32_t)(DRM_FORMAT_MOD_LINEAR >> 32),
                                  (uint32_t)DRM_FORMAT_MOD_LINEAR);
    /* create_immed sends neither 'created' nor 'failed'; import failure is a
     * fatal Wayland protocol error, detected by the main event loop. */
    slot->buffer = zwp_linux_buffer_params_v1_create_immed(
        params, (int32_t)width, (int32_t)height, format, 0);
    zwp_linux_buffer_params_v1_destroy(params);
    if (!slot->buffer ||
        wl_buffer_add_listener(slot->buffer, &buffer_listener, slot) < 0) {
        fail(app, "create/listen to wl_buffer: out of memory");
        destroy_slot(slot);
        return false;
    }
    fprintf(stderr, "wlcap: buffer %u: %" PRIu32 "x%" PRIu32
            ", fourcc 0x%08" PRIx32 ", linear stride %" PRIu32 "\n",
            (unsigned)(slot - app->slots), width, height, format, stride);
    return true;
}

static void destroy_capture(struct app *app)
{
    if (app->capture) {
        zwlr_screencopy_frame_v1_destroy(app->capture->object);
        free(app->capture);
        app->capture = NULL;
    }
}

static void maybe_request(struct app *app);

/* All v3 frame events are installed, including the SHM offer we don't use. */
static void frame_buffer(void *data, struct zwlr_screencopy_frame_v1 *object,
                         uint32_t format, uint32_t width, uint32_t height,
                         uint32_t stride)
{
    (void)data; (void)object; (void)format;
    (void)width; (void)height; (void)stride;
}

static void frame_flags(void *data, struct zwlr_screencopy_frame_v1 *object,
                        uint32_t flags)
{
    (void)object;
    struct capture *capture = data;
    capture->flags = flags;
}

static void frame_ready(void *data, struct zwlr_screencopy_frame_v1 *object,
                        uint32_t sec_hi, uint32_t sec_lo, uint32_t nsec)
{
    (void)object;
    struct capture *capture = data;
    struct app *app = capture->app;
    if (app->fatal)
        return;
    if (!capture->copied || app->finished) {
        fail(app, "unexpected or overlapping screencopy ready event");
        return;
    }
    uint64_t ready_ns = (((uint64_t)sec_hi << 32) | sec_lo) * NS_PER_SEC + nsec;
    if (app->stats && app->last_ready_ns && ready_ns > app->last_ready_ns) {
        uint64_t gap = ready_ns - app->last_ready_ns;
        unsigned bin = gap < 30000000 ? 0 : gap <= 36000000 ? 1 : 2;
        ++app->stats_cadence[bin];
    }
    app->last_ready_ns = ready_ns;

    if (app->pace) {
        /* On a 60 Hz output, request between the first and second refresh
         * after the copy. Anchor to the compositor's monotonic timestamp,
         * so time spent processing the frame cannot accumulate phase drift. */
        app->next_request_ns = ready_ns + app->interval_ns * 2 / 3;
    }
    if (app->encoder.rgb_dmabuf) {
        if (capture->flags & ZWLR_SCREENCOPY_FRAME_V1_FLAGS_Y_INVERT) {
            fail(app, "RGB encoder cannot consume upside-down screencopy input");
            return;
        }
        capture->slot->ready_since_ns = now_ns();
    } else {
        app->finished = capture->slot;
        app->finished_flags = capture->flags;
    }
    uint64_t seen = now_ns();
    app->quiet = !app->pace && (capture->plain || seen - capture->copied_ns >= app->interval_ns);
    app->last_ready_seen_ns = seen;
    app->next_slot = ((unsigned)(capture->slot - app->slots) + 1) % app->slot_count;
    destroy_capture(app);

    /* Request and flush BEFORE any fence wait or CPU work. v3's buffer_done
     * must still arrive before we can issue the next copy_with_damage. */
    maybe_request(app);
    flush_requests(app);
}

static void frame_failed(void *data, struct zwlr_screencopy_frame_v1 *object)
{
    (void)object;
    struct capture *capture = data;
    struct app *app = capture->app;
    fprintf(stderr, "wlcap: screencopy failed; retrying after 100 ms\n");
    app->retry_ns = now_ns() + RETRY_NS;
    /* A submitted buffer stays busy until its independent release event. */
    destroy_capture(app);
}

static void frame_damage(void *data, struct zwlr_screencopy_frame_v1 *object,
                         uint32_t x, uint32_t y, uint32_t width, uint32_t height)
{
    (void)data; (void)object; (void)x; (void)y; (void)width; (void)height;
    /* Each successful copy contains the full picture; convert the full frame. */
}

static void frame_linux_dmabuf(void *data,
                               struct zwlr_screencopy_frame_v1 *object,
                               uint32_t format, uint32_t width, uint32_t height)
{
    (void)object;
    struct capture *capture = data;
    if (capture->have_dmabuf || capture->buffer_done) {
        fail(capture->app, "unexpected duplicate/late linux_dmabuf event");
        return;
    }
    capture->have_dmabuf = true;
    capture->format = format;
    capture->width = width;
    capture->height = height;
}

static void frame_buffer_done(void *data,
                              struct zwlr_screencopy_frame_v1 *object)
{
    (void)object;
    struct capture *capture = data;
    struct app *app = capture->app;
    if (capture->buffer_done) {
        fail(app, "duplicate screencopy buffer_done");
        return;
    }
    capture->buffer_done = true;
    if (!capture->have_dmabuf) {
        fail(app, "screencopy offered no DMA-BUF (no SHM fallback)");
        return;
    }
    if (app->encoder.rgb_dmabuf && capture->format != DRM_FORMAT_XRGB8888 &&
        capture->format != DRM_FORMAT_ARGB8888) {
        fail(app, "RGB encoder needs XRGB8888 or ARGB8888 screencopy input");
        return;
    }
    if (!supported_format(capture->format)) {
        fail(app, "unsupported screencopy fourcc 0x%08" PRIx32,
             capture->format);
        return;
    }
    uint32_t width = capture->width, height = capture->height;
    if (!width || !height || width > INT32_MAX / 4 || height > INT32_MAX ||
        (uint64_t)width * 4 * height > SIZE_MAX) {
        fail(app, "invalid/overflowing capture dimensions %" PRIu32 "x%" PRIu32,
             width, height);
        return;
    }
    if (width > (uint32_t)(app->frame_width - app->offset_x) ||
        height > (uint32_t)(app->frame_height - app->offset_y)) {
        fail(app, "capture %" PRIu32 "x%" PRIu32
             " at %d,%d does not fit --frame %dx%d",
             width, height, app->offset_x, app->offset_y,
             app->frame_width, app->frame_height);
    }
}

static const struct zwlr_screencopy_frame_v1_listener frame_listener = {
    .buffer = frame_buffer,
    .flags = frame_flags,
    .ready = frame_ready,
    .failed = frame_failed,
    .damage = frame_damage,
    .linux_dmabuf = frame_linux_dmabuf,
    .buffer_done = frame_buffer_done,
};

static void maybe_request(struct app *app)
{
    if (app->fatal || interrupted || app->capture)
        return;
    uint64_t now = now_ns();
    /* After a quiet frame the screen has just started changing (a touch): do not hold the request
     * back for --max-fps, so that change goes out at once. */
    if (now < app->retry_ns || (now < app->next_request_ns && !app->quiet))
        return;
    struct capture *capture = calloc(1, sizeof(*capture));
    if (!capture) {
        fail_errno(app, "allocate capture state");
        return;
    }
    capture->app = app;
    capture->slot = &app->slots[app->next_slot];
    capture->late = !app->quiet && !app->pace && app->last_ready_seen_ns &&
                    now - app->last_ready_seen_ns > LATE_GAP_NS;
    app->quiet = false;
    capture->object = zwlr_screencopy_manager_v1_capture_output(
        app->manager, 0, app->output);
    if (!capture->object) {
        free(capture);
        fail(app, "request screencopy: out of memory");
        return;
    }
    app->capture = capture;
    if (zwlr_screencopy_frame_v1_add_listener(capture->object,
                                             &frame_listener, capture) < 0) {
        fail(app, "listen to screencopy: out of memory");
        return;
    }
    app->next_request_ns = now_ns() + app->interval_ns;
    app->retry_ns = 0;

}

static void maybe_copy(struct app *app)
{
    struct capture *capture = app->capture;
    if (app->fatal || !capture || !capture->buffer_done || capture->copied)
        return;
    struct slot *slot = capture->slot;
    if (app->encoder.rgb_dmabuf && !slot_available(app, slot)) {
        for (unsigned i = 0; i < app->slot_count; i++) {
            if (slot_available(app, &app->slots[i])) {
                slot = capture->slot = &app->slots[i];
                break;
            }
        }
    }
    if (!slot_available(app, slot))
        return;
    if (!allocate_slot(app, slot, capture->width, capture->height,
                       capture->format))
        return;
    /* Allocate both on the first offer. During resize the other slot may
     * still hold the completed picture, so replace that one on its next use. */
    if (!app->encoder.rgb_dmabuf) {
        struct slot *other = &app->slots[1u - (unsigned)(slot - app->slots)];
        if (slot_available(app, other) &&
            !allocate_slot(app, other, capture->width, capture->height, capture->format))
            return;
    }
    slot->busy = true;
    capture->copied = true;
    capture->copied_ns = now_ns();

    if (app->still) {
        app->still = false;
        capture->plain = true;
        ++app->stats_still;
        zwlr_screencopy_frame_v1_copy(capture->object, slot->buffer);
    } else {
        zwlr_screencopy_frame_v1_copy_with_damage(capture->object, slot->buffer);
    }
}

/* The screen has not changed since the pending copy_with_damage was sent: give that request up
 * (the compositor releases its buffer, see buffer_release) and ask for a plain copy. */
static uint64_t still_wait(const struct capture *capture)
{
    return capture->late ? LATE_STILL_NS : STILL_NS;
}

static void still_screen(struct app *app, uint64_t now)
{
    struct capture *capture = app->capture;
    if (app->fatal || app->pace || !capture || !capture->copied || capture->plain ||
        now - capture->copied_ns < still_wait(capture))
        return;
    destroy_capture(app);
    app->still = true;
    app->next_request_ns = now;
}

/* Ignore output metadata: screencopy's linux_dmabuf offer is authoritative. */
static void output_geometry(void *data, struct wl_output *output,
                            int32_t x, int32_t y, int32_t pw, int32_t ph,
                            int32_t subpixel, const char *make,
                            const char *model, int32_t transform)
{
    (void)data; (void)output; (void)x; (void)y; (void)pw; (void)ph;
    (void)subpixel; (void)make; (void)model; (void)transform;
}
static void output_mode(void *data, struct wl_output *output, uint32_t flags,
                        int32_t width, int32_t height, int32_t refresh)
{
    (void)data; (void)output; (void)flags;
    (void)width; (void)height; (void)refresh;
}
static void output_done(void *data, struct wl_output *output)
{ (void)data; (void)output; }
static void output_scale(void *data, struct wl_output *output, int32_t factor)
{ (void)data; (void)output; (void)factor; }
static void output_name(void *data, struct wl_output *output, const char *name)
{ (void)data; (void)output; (void)name; }
static void output_description(void *data, struct wl_output *output,
                               const char *description)
{ (void)data; (void)output; (void)description; }

static const struct wl_output_listener output_listener = {
    .geometry = output_geometry,
    .mode = output_mode,
    .done = output_done,
    .scale = output_scale,
    .name = output_name,
    .description = output_description,
};

static void dmabuf_format(void *data, struct zwp_linux_dmabuf_v1 *dmabuf,
                          uint32_t format)
{ (void)data; (void)dmabuf; (void)format; }
static void dmabuf_modifier(void *data, struct zwp_linux_dmabuf_v1 *dmabuf,
                            uint32_t format, uint32_t hi, uint32_t lo)
{ (void)data; (void)dmabuf; (void)format; (void)hi; (void)lo; }

static const struct zwp_linux_dmabuf_v1_listener dmabuf_listener = {
    .format = dmabuf_format,
    .modifier = dmabuf_modifier,
};

static void registry_global(void *data, struct wl_registry *registry,
                            uint32_t name, const char *interface,
                            uint32_t version)
{
    struct app *app = data;
    if (app->fatal)
        return;
    if (!strcmp(interface, wl_output_interface.name) && !app->output) {
        app->output_name = name;
        app->output = wl_registry_bind(registry, name, &wl_output_interface,
                                       version < 4 ? version : 4);
        if (!app->output ||
            wl_output_add_listener(app->output, &output_listener, app) < 0)
            fail(app, "bind/listen to first wl_output: out of memory");
    } else if (!strcmp(interface, zwlr_screencopy_manager_v1_interface.name) &&
               !app->manager) {
        if (version < 3) {
            fail(app, "wlr-screencopy version 3 is required (offered %" PRIu32 ")",
                 version);
            return;
        }
        app->manager_name = name;
        app->manager = wl_registry_bind(registry, name,
                         &zwlr_screencopy_manager_v1_interface, 3);
        if (!app->manager)
            fail(app, "bind screencopy manager: out of memory");
    } else if (!strcmp(interface, zwp_linux_dmabuf_v1_interface.name) &&
               !app->dmabuf) {
        /* Bind v3 so the legacy format/modifier events are still sent;
         * feedback objects introduced in v4 are not needed for this client. */
        if (version < 3) {
            fail(app, "linux-dmabuf version 3 is required (offered %" PRIu32 ")",
                 version);
            return;
        }
        app->dmabuf_name = name;
        app->dmabuf = wl_registry_bind(registry, name,
                                       &zwp_linux_dmabuf_v1_interface, 3);
        if (!app->dmabuf ||
            zwp_linux_dmabuf_v1_add_listener(app->dmabuf,
                                            &dmabuf_listener, app) < 0)
            fail(app, "bind/listen to linux-dmabuf: out of memory");
    }
}

static void registry_remove(void *data, struct wl_registry *registry,
                            uint32_t name)
{
    (void)registry;
    struct app *app = data;
    if ((app->output && name == app->output_name) ||
        (app->manager && name == app->manager_name) ||
        (app->dmabuf && name == app->dmabuf_name))
        fail(app, "a required Wayland global was removed");
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_remove,
};

static inline int red(uint32_t pixel, unsigned shift)
{ return (int)((pixel >> shift) & 255u); }
static inline int green(uint32_t pixel)
{ return (int)((pixel >> 8) & 255u); }
static inline int blue(uint32_t pixel, unsigned shift)
{ return (int)((pixel >> shift) & 255u); }
static inline uint8_t luma(int r, int g, int b)
{ return (uint8_t)(16 + ((66 * r + 129 * g + 25 * b + 128) >> 8)); }
static inline uint8_t chroma_u(int r_sum, int g_sum, int b_sum)
{ return (uint8_t)(128 + ((-38 * r_sum - 74 * g_sum + 112 * b_sum + 512) >> 10)); }
static inline uint8_t chroma_v(int r_sum, int g_sum, int b_sum)
{ return (uint8_t)(128 + ((112 * r_sum - 94 * g_sum - 18 * b_sum + 512) >> 10)); }

#if defined(__aarch64__)
#include <arm_neon.h>
/* 8 pixels of one row -> 8 luma bytes (same formula as luma()). */
static inline uint8x8_t neon_luma(uint8x8_t r, uint8x8_t g, uint8x8_t b)
{
    uint16x8_t acc = vmull_u8(r, vdup_n_u8(66));
    acc = vmlal_u8(acc, g, vdup_n_u8(129));
    acc = vmlal_u8(acc, b, vdup_n_u8(25));
    return vadd_u8(vrshrn_n_u16(acc, 8), vdup_n_u8(16));
}
#endif

/* Two source rows -> two luma rows and one chroma row (2x2 average). The scalar loop measured about
 * 30 ms per 1620x1080 frame on the Pi 4 (not auto-vectorised), so aarch64 gets NEON: 16 pixels per
 * step. Chroma there uses the rounded 2x2 average, then the matrix. The scalar tail and fallback keep
 * all four samples' precision. */
static inline void convert_row_pair(
    const uint32_t *restrict s0, const uint32_t *restrict s1,
    uint8_t *restrict y0, uint8_t *restrict y1,
    uint8_t *restrict u, uint8_t *restrict v,
    uint32_t pairs, unsigned r_shift, unsigned b_shift)
{
    uint32_t i = 0;
#if defined(__aarch64__)
    const unsigned ri = r_shift / 8, bi = b_shift / 8;
    for (; i + 8 <= pairs; i += 8) {
        uint8x16x4_t p0 = vld4q_u8((const uint8_t *)(s0 + 2 * i));
        uint8x16x4_t p1 = vld4q_u8((const uint8_t *)(s1 + 2 * i));
        uint8x16_t r0 = p0.val[ri], g0 = p0.val[1], b0 = p0.val[bi];
        uint8x16_t r1 = p1.val[ri], g1 = p1.val[1], b1 = p1.val[bi];
        vst1q_u8(y0 + 2 * i, vcombine_u8(
            neon_luma(vget_low_u8(r0), vget_low_u8(g0), vget_low_u8(b0)),
            neon_luma(vget_high_u8(r0), vget_high_u8(g0), vget_high_u8(b0))));
        vst1q_u8(y1 + 2 * i, vcombine_u8(
            neon_luma(vget_low_u8(r1), vget_low_u8(g1), vget_low_u8(b1)),
            neon_luma(vget_high_u8(r1), vget_high_u8(g1), vget_high_u8(b1))));
        int16x8_t ra = vreinterpretq_s16_u16(vrshrq_n_u16(vpadalq_u8(vpaddlq_u8(r0), r1), 2));
        int16x8_t ga = vreinterpretq_s16_u16(vrshrq_n_u16(vpadalq_u8(vpaddlq_u8(g0), g1), 2));
        int16x8_t ba = vreinterpretq_s16_u16(vrshrq_n_u16(vpadalq_u8(vpaddlq_u8(b0), b1), 2));
        int16x8_t uu = vmulq_n_s16(ba, 112);
        uu = vmlsq_n_s16(uu, ra, 38);
        uu = vmlsq_n_s16(uu, ga, 74);
        int16x8_t vv = vmulq_n_s16(ra, 112);
        vv = vmlsq_n_s16(vv, ga, 94);
        vv = vmlsq_n_s16(vv, ba, 18);
        vst1_u8(u + i, vqmovun_s16(vaddq_s16(vrshrq_n_s16(uu, 8), vdupq_n_s16(128))));
        vst1_u8(v + i, vqmovun_s16(vaddq_s16(vrshrq_n_s16(vv, 8), vdupq_n_s16(128))));
    }
#endif
    for (; i < pairs; ++i) {
        uint32_t a = s0[2 * i], b = s0[2 * i + 1];
        uint32_t c = s1[2 * i], d = s1[2 * i + 1];
        int ar = red(a, r_shift), ag = green(a), ab = blue(a, b_shift);
        int br = red(b, r_shift), bg = green(b), bb = blue(b, b_shift);
        int cr = red(c, r_shift), cg = green(c), cb = blue(c, b_shift);
        int dr = red(d, r_shift), dg = green(d), db = blue(d, b_shift);
        y0[2 * i] = luma(ar, ag, ab);
        y0[2 * i + 1] = luma(br, bg, bb);
        y1[2 * i] = luma(cr, cg, cb);
        y1[2 * i + 1] = luma(dr, dg, db);
        int rs = ar + br + cr + dr, gs = ag + bg + cg + dg;
        int bs = ab + bb + cb + db;
        u[i] = chroma_u(rs, gs, bs);
        v[i] = chroma_v(rs, gs, bs);
    }
}

static void convert_picture(const struct app *app, const struct slot *slot,
                            uint32_t flags, uint8_t *destination,
                            struct painted_size *painted)
{
    uint32_t w = slot->width, h = slot->height;
    size_t fw = app->encoder.input_stride, uv_stride = fw / 2;
    uint8_t *yp = destination, *up = yp + app->y_bytes;
    uint8_t *vp = up + app->uv_bytes;
    unsigned ox = (unsigned)app->offset_x, oy = (unsigned)app->offset_y;
    bool invert = (flags & ZWLR_SCREENCOPY_FRAME_V1_FLAGS_Y_INVERT) != 0;
    bool bgr = slot->format == DRM_FORMAT_XRGB8888 ||
               slot->format == DRM_FORMAT_ARGB8888;

    /* Padding remains black between frames. Clear again after a size change
     * so a smaller output cannot leave old pixels/chroma in the padding. */
    if (w != painted->width || h != painted->height) {
        memset(yp, 16, app->y_bytes);
        memset(up, 128, 2 * app->uv_bytes);
        painted->width = w;
        painted->height = h;
    }

    if (((w | h | ox | oy) & 1u) == 0) {
        for (uint32_t y = 0; y < h; y += 2) {
            size_t sy0 = invert ? h - 1 - y : y;
            size_t sy1 = invert ? h - 2 - y : y + 1;
            const uint32_t *s0 = slot->pixels + sy0 * w;
            const uint32_t *s1 = slot->pixels + sy1 * w;
            uint8_t *y0 = yp + (oy + y) * fw + ox;
            uint8_t *y1 = y0 + fw;
            uint8_t *u = up + ((oy + y) / 2) * uv_stride + ox / 2;
            uint8_t *v = vp + ((oy + y) / 2) * uv_stride + ox / 2;
            if (bgr)
                convert_row_pair(s0, s1, y0, y1, u, v, w / 2, 16, 0);
            else
                convert_row_pair(s0, s1, y0, y1, u, v, w / 2, 0, 16);
        }
        return;
    }

    /* Unusual odd source dimensions/offsets: average chroma on the OUTPUT
     * 2x2 grid, including RGB black for padding samples at the boundary. */
    unsigned r_shift = bgr ? 16 : 0, b_shift = bgr ? 0 : 16;
    for (unsigned cy = oy / 2; cy < (oy + h + 1) / 2; ++cy) {
        for (unsigned cx = ox / 2; cx < (ox + w + 1) / 2; ++cx) {
            int rs = 0, gs = 0, bs = 0;
            for (unsigned dy = 0; dy < 2; ++dy) {
                for (unsigned dx = 0; dx < 2; ++dx) {
                    unsigned x = 2 * cx + dx, y = 2 * cy + dy;
                    if (x < ox || y < oy || x - ox >= w || y - oy >= h)
                        continue;
                    unsigned sy = invert ? h - 1 - (y - oy) : y - oy;
                    uint32_t pixel = slot->pixels[(size_t)sy * w + x - ox];
                    int r = red(pixel, r_shift), g = green(pixel);
                    int b = blue(pixel, b_shift);
                    yp[(size_t)y * fw + x] = luma(r, g, b);
                    rs += r; gs += g; bs += b;
                }
            }
            up[(size_t)cy * uv_stride + cx] = chroma_u(rs, gs, bs);
            vp[(size_t)cy * uv_stride + cx] = chroma_v(rs, gs, bs);
        }
    }
}

static bool wait_fence(struct app *app, int fd)
{
    uint64_t deadline = now_ns() + RETRY_NS;
    struct pollfd pfd = { .fd = fd, .events = POLLIN };
    while (!interrupted) {
        uint64_t now = now_ns();
        if (now >= deadline)
            break;
        int ms = (int)((deadline - now + 999999) / 1000000);
        int result = poll(&pfd, 1, ms);
        if (result < 0) {
            if (errno == EINTR)
                continue;
            fail_errno(app, "poll DMA-BUF fence");
            return false;
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
            fail(app, "DMA-BUF fence poll error (revents=0x%x)",
                 (unsigned)pfd.revents);
            return false;
        }
        if (result > 0 && (pfd.revents & POLLIN))
            return true;
        if (result == 0)
            break;
    }
    if (!interrupted)
        fail(app, "DMA-BUF GPU fence timed out after 100 ms");
    return false;
}

static bool dma_buf_sync(struct app *app, int fd, uint64_t flags)
{
    struct dma_buf_sync sync = { .flags = flags };
    int result;
    do {
        result = ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync);
    } while (result < 0 && (errno == EINTR || errno == EAGAIN));
    if (result < 0) {
        fail(app, "DMA_BUF_IOCTL_SYNC (flags %#" PRIx64 "): %s", flags, strerror(errno));
        return false;
    }
    return true;
}

static void encoder_control(struct encoder *encoder, uint32_t id, int value,
                             const char *name)
{
    struct v4l2_control control = { .id = id, .value = value };
    if (retry_ioctl(encoder->fd, VIDIOC_S_CTRL, &control) < 0)
        fprintf(stderr, "wlcap: encoder control %s=%d rejected: %s\n",
                name, value, strerror(errno));
}

static bool encoder_check_format(struct app *app, const struct v4l2_format *format,
                                 bool raw)
{
    const struct v4l2_pix_format_mplane *p = &format->fmt.pix_mp;
    bool valid = p->width == (uint32_t)app->frame_width &&
                 p->height == (uint32_t)app->frame_height &&
                 p->num_planes == 1 && p->field == V4L2_FIELD_NONE;
    if (raw) {
        /* The Pi may align each row to 64 bytes. The crop and H.264 canvas
         * still use the requested width. Follow the driver's final pitch
         * for both the DMA-BUF offset and the planar conversion. */
        bool rgb = app->encoder.rgb_dmabuf;
        uint32_t stride = p->plane_fmt[0].bytesperline;
        uint64_t plane = (uint64_t)stride * p->height;
        valid = valid && p->pixelformat == (rgb ? V4L2_PIX_FMT_RGBA32 : V4L2_PIX_FMT_YUV420) &&
                stride >= p->width * (rgb ? 4 : 1) && stride <= 8192 &&
                stride % (rgb ? 4 : 2) == 0 &&
                p->plane_fmt[0].sizeimage == (rgb ? plane : plane + plane / 2);
        if (valid) {
            app->encoder.input_stride = stride;
            app->encoder.input_sizeimage = p->plane_fmt[0].sizeimage;
            app->y_bytes = (size_t)plane;
            app->uv_bytes = app->y_bytes / 4;
        }
    } else
        valid = valid && p->pixelformat == V4L2_PIX_FMT_H264 &&
                p->plane_fmt[0].bytesperline == 0 &&
                p->plane_fmt[0].sizeimage > 0;
    if (!valid) {
        fail(app, "encoder %s layout: %" PRIu32 "x%" PRIu32
             ", fourcc 0x%08" PRIx32 ", planes %u, stride %" PRIu32
             ", sizeimage %" PRIu32 ", field %u; need %dx%d %s",
             raw ? "OUTPUT" : "CAPTURE", p->width, p->height,
             p->pixelformat, (unsigned)p->num_planes,
             p->plane_fmt[0].bytesperline, p->plane_fmt[0].sizeimage,
             (unsigned)p->field, app->frame_width, app->frame_height,
             raw ? (app->encoder.rgb_dmabuf ? "AB24" : "I420") :
                   "H.264 (one plane, nonzero sizeimage, zero stride)");
        return false;
    }
    return true;
}

/* Each queue's owner allocates and maps its buffers. Report through the caller
 * so a worker error always uses _exit, without touching main-thread state. */
static bool encoder_map_buffers(int fd, enum v4l2_buf_type type,
                                struct encoder_buffer *buffers, unsigned capacity,
                                unsigned *count, uint32_t sizeimage,
                                char *error, size_t error_bytes)
{
    const char *name = type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE ? "OUTPUT" : "CAPTURE";
    struct v4l2_requestbuffers request = {
        .count = capacity, .type = type, .memory = V4L2_MEMORY_MMAP,
    };
    if (retry_ioctl(fd, VIDIOC_REQBUFS, &request) < 0) {
        snprintf(error, error_bytes, "%s REQBUFS: %s", name, strerror(errno));
        return false;
    }
    if (!request.count || request.count > capacity) {
        snprintf(error, error_bytes, "%s REQBUFS returned %u buffers (requested %u)",
                 name, request.count, capacity);
        return false;
    }
    *count = request.count;
    for (unsigned i = 0; i < *count; ++i) {
        struct v4l2_plane planes[1] = { { 0 } };
        struct v4l2_buffer buffer = {
            .type = type, .memory = V4L2_MEMORY_MMAP, .index = i,
            .m.planes = planes, .length = 1,
        };
        if (retry_ioctl(fd, VIDIOC_QUERYBUF, &buffer) < 0) {
            snprintf(error, error_bytes, "%s QUERYBUF: %s", name, strerror(errno));
            return false;
        }
        if (buffer.length != 1 || planes[0].length < sizeimage) {
            snprintf(error, error_bytes, "%s buffer %u: planes %u, length %u < sizeimage %u",
                     name, i, buffer.length, planes[0].length, sizeimage);
            return false;
        }
        void *mapping = mmap(NULL, planes[0].length, PROT_READ | PROT_WRITE,
                             MAP_SHARED, fd, planes[0].m.mem_offset);
        if (mapping == MAP_FAILED) {
            snprintf(error, error_bytes, "%s mmap: %s", name, strerror(errno));
            return false;
        }
        buffers[i].data = mapping;
        buffers[i].length = planes[0].length;
    }
    return true;
}

static _Noreturn void encoder_thread_fail(const char *fmt, ...)
{
    va_list ap;
    fputs("wlcap: encoder: ", stderr);
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    _exit(1);
}

static void encoder_queue_capture(struct encoder *encoder,
                                  const struct encoder_buffer *capture, unsigned index)
{
    struct v4l2_plane planes[1] = {
        { .length = (uint32_t)capture[index].length },
    };
    struct v4l2_buffer buffer = {
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, .memory = V4L2_MEMORY_MMAP,
        .index = index, .m.planes = planes, .length = 1,
    };
    if (retry_ioctl(encoder->fd, VIDIOC_QBUF, &buffer) < 0)
        encoder_thread_fail("CAPTURE QBUF: %s", strerror(errno));
}

/* AB24 is converted to limited BT.601 in the Pi 4 firmware, but the
 * encoder writes BT.709 matrix coefficients in its SPS. Correct the VUI
 * on each repeated SPS so the decoder interprets the actual samples. */
struct sps_reader {
    uint8_t rbsp[256];
    size_t length, bit;
    bool invalid;
};

static uint32_t sps_read(struct sps_reader *reader, unsigned count)
{
    if (count > 32 || reader->bit + count > reader->length * 8) {
        reader->invalid = true;
        return 0;
    }
    uint32_t value = 0;
    while (count--) {
        size_t bit = reader->bit++;
        value = (value << 1) | ((reader->rbsp[bit / 8] >> (7 - bit % 8)) & 1);
    }
    return value;
}

static uint32_t sps_ue(struct sps_reader *reader)
{
    unsigned zeros = 0;
    while (!reader->invalid && sps_read(reader, 1) == 0) {
        if (++zeros >= 31) {
            reader->invalid = true;
            return 0;
        }
    }
    return (UINT32_C(1) << zeros) - 1 + sps_read(reader, zeros);
}

static bool sps_set_matrix(struct sps_reader *reader)
{
    unsigned profile = sps_read(reader, 8);
    sps_read(reader, 16);                 /* constraints, level */
    sps_ue(reader);                       /* seq_parameter_set_id */
    if (profile == 100) {
        if (sps_ue(reader) == 3)
            sps_read(reader, 1);         /* separate_colour_plane_flag */
        sps_ue(reader);                  /* bit_depth_luma_minus8 */
        sps_ue(reader);                  /* bit_depth_chroma_minus8 */
        sps_read(reader, 1);             /* qpprime_y_zero_transform_bypass_flag */
        if (sps_read(reader, 1))         /* Pi encoder does not emit scaling lists */
            return false;
    } else if (profile != 66 && profile != 77) {
        return false;
    }
    sps_ue(reader);                       /* log2_max_frame_num_minus4 */
    unsigned pic_order = sps_ue(reader);
    if (pic_order == 0) {
        sps_ue(reader);                   /* log2_max_pic_order_cnt_lsb_minus4 */
    } else if (pic_order == 1) {
        sps_read(reader, 1);
        sps_ue(reader);                   /* signed Exp-Golomb has the same length */
        sps_ue(reader);
        unsigned cycle = sps_ue(reader);
        if (cycle > 255)
            return false;
        while (cycle-- && !reader->invalid)
            sps_ue(reader);
    } else if (pic_order != 2) {
        return false;
    }
    sps_ue(reader);                       /* max_num_ref_frames */
    sps_read(reader, 1);                 /* gaps_in_frame_num_value_allowed_flag */
    sps_ue(reader);                       /* pic_width_in_mbs_minus1 */
    sps_ue(reader);                       /* pic_height_in_map_units_minus1 */
    if (!sps_read(reader, 1))            /* frame_mbs_only_flag */
        sps_read(reader, 1);             /* mb_adaptive_frame_field_flag */
    sps_read(reader, 1);                 /* direct_8x8_inference_flag */
    if (sps_read(reader, 1))             /* frame_cropping_flag */
        for (unsigned i = 0; i < 4; i++)
            sps_ue(reader);
    if (!sps_read(reader, 1))            /* vui_parameters_present_flag */
        return false;
    if (sps_read(reader, 1) && sps_read(reader, 8) == 255)
        sps_read(reader, 32);            /* extended aspect ratio */
    if (sps_read(reader, 1))
        sps_read(reader, 1);             /* overscan_appropriate_flag */
    if (!sps_read(reader, 1))            /* video_signal_type_present_flag */
        return false;
    sps_read(reader, 3);                 /* video_format */
    if (sps_read(reader, 1))             /* require limited range */
        return false;
    if (!sps_read(reader, 1))            /* colour_description_present_flag */
        return false;
    sps_read(reader, 16);                /* colour_primaries, transfer_characteristics */
    size_t matrix_offset = reader->bit;
    unsigned matrix = sps_read(reader, 8);
    if (reader->invalid || (matrix != 1 && matrix != 6))
        return false;
    for (unsigned i = 0; i < 8; i++) {
        size_t pos = matrix_offset + i;
        unsigned shift = 7 - pos % 8;
        uint8_t mask = (uint8_t)(1u << shift);
        uint8_t bit = ((6u >> (7 - i)) & 1u) ? mask : 0;
        reader->rbsp[pos / 8] = (reader->rbsp[pos / 8] & ~mask) | bit;
    }
    return true;
}

static bool rewrite_sps(uint8_t *data, size_t capacity, size_t *length, size_t start, size_t end)
{
    struct sps_reader reader = { 0 };
    unsigned zeros = 0;
    for (size_t i = start; i < end; i++) {
        uint8_t byte = data[i];
        if (zeros == 2 && byte == 3) {
            zeros = 0;
            continue;
        }
        if (reader.length >= sizeof(reader.rbsp))
            return false;
        reader.rbsp[reader.length++] = byte;
        zeros = byte == 0 ? zeros + 1 : 0;
    }
    if (!sps_set_matrix(&reader))
        return false;

    uint8_t escaped[sizeof(reader.rbsp) * 2];
    size_t size = 0;
    zeros = 0;
    for (size_t i = 0; i < reader.length; i++) {
        uint8_t byte = reader.rbsp[i];
        if (zeros == 2 && byte <= 3) {
            escaped[size++] = 3;
            zeros = 0;
        }
        escaped[size++] = byte;
        zeros = byte == 0 ? zeros + 1 : 0;
    }
    if (size > capacity - (*length - (end - start)))
        return false;
    memmove(data + start + size, data + end, *length - end);
    memcpy(data + start, escaped, size);
    *length = *length - (end - start) + size;
    return true;
}

static size_t annex_b_prefix(const uint8_t *data, size_t length, size_t offset)
{
    for (size_t i = offset; i + 2 < length; i++)
        if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 1)
            return i;
    return length;
}

static bool set_rgb_color_matrix(uint8_t *data, size_t capacity, size_t *length)
{
    size_t prefix = annex_b_prefix(data, *length, 0);
    while (prefix + 3 < *length) {
        unsigned type = data[prefix + 3] & 0x1f;
        if (type >= 1 && type <= 5)
            break;                       /* no SPS after the coded picture */
        size_t payload = prefix + 4;
        size_t next = annex_b_prefix(data, *length, payload);
        if (type == 7) {
            size_t end = next;
            while (end > payload && data[end - 1] == 0)
                --end;                   /* Annex B padding, not SPS data */
            return rewrite_sps(data, capacity, length, payload, end);
        }
        prefix = next;
    }
    return true;
}

static void write_all(int fd, const void *data, size_t bytes)
{
    const uint8_t *p = data;
    while (bytes) {
        ssize_t n = write(fd, p, bytes);
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0 && (errno == EPIPE || errno == ECONNRESET))
            _exit(EXIT_SUCCESS);  /* the car disconnected */
        if (n <= 0)
            encoder_thread_fail("write video: %s", n < 0 ? strerror(errno) : "returned zero");
        p += n;
        bytes -= (size_t)n;
    }
}

static void write_buffer(struct encoder *encoder, const uint8_t *data, uint32_t bytes)
{
    /* Preserve every V4L2 boundary, including header-only buffers. The car
     * can stop reading for as long as its reversing camera owns the screen. */
    atomic_store(&encoder->writing, true);
    write_all(encoder->file_fd, &bytes, sizeof(bytes));
    write_all(encoder->file_fd, data, bytes);
    atomic_store(&encoder->writing, false);
}

static void *encoder_main(void *arg)
{
    struct encoder *encoder = arg;
    struct encoder_buffer capture[ENCODER_CAPTURE_BUFFERS] = { { 0 } };
    unsigned capture_count = 0;
    char error[256];
    if (!encoder_map_buffers(encoder->fd, V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,
                             capture, ENCODER_CAPTURE_BUFFERS, &capture_count,
                             encoder->capture_sizeimage, error, sizeof(error)))
        encoder_thread_fail("%s", error);
    for (unsigned i = 0; i < capture_count; ++i)
        encoder_queue_capture(encoder, capture, i);
    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
    if (retry_ioctl(encoder->fd, VIDIOC_STREAMON, &type) < 0)
        encoder_thread_fail("CAPTURE STREAMON: %s", strerror(errno));
    pthread_mutex_lock(&encoder->lock);
    encoder->ready = true;
    pthread_cond_signal(&encoder->cond);
    pthread_mutex_unlock(&encoder->lock);

    for (;;) {
        struct pollfd pfd = { .fd = encoder->fd, .events = POLLIN };
        int result = poll(&pfd, 1, -1);
        if (result < 0) {
            if (errno == EINTR)
                continue;
            encoder_thread_fail("poll CAPTURE: %s", strerror(errno));
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))
            encoder_thread_fail("CAPTURE poll error (revents=0x%x)",
                                (unsigned)pfd.revents);
        if (!(pfd.revents & POLLIN))
            continue;
        struct v4l2_plane planes[1] = { { 0 } };
        struct v4l2_buffer buffer = {
            .type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, .memory = V4L2_MEMORY_MMAP,
            .m.planes = planes, .length = 1,
        };
        if (retry_ioctl(encoder->fd, VIDIOC_DQBUF, &buffer) < 0) {
            if (errno == EAGAIN)
                continue;
            encoder_thread_fail("CAPTURE DQBUF: %s", strerror(errno));
        }
        if (buffer.index >= capture_count || buffer.length != 1 ||
            (buffer.flags & (V4L2_BUF_FLAG_ERROR | V4L2_BUF_FLAG_LAST)))
            encoder_thread_fail("invalid/failed CAPTURE buffer (index %u, planes %u, flags 0x%x)",
                                buffer.index, buffer.length, buffer.flags);
        const struct encoder_buffer *mapped = &capture[buffer.index];
        if (planes[0].bytesused > mapped->length ||
            planes[0].data_offset > planes[0].bytesused)
            encoder_thread_fail("CAPTURE payload exceeds its mapping");
        size_t bytes = planes[0].bytesused - planes[0].data_offset;
        uint8_t *p = mapped->data + planes[0].data_offset;
        if (encoder->rgb_dmabuf && !set_rgb_color_matrix(p,
                mapped->length - planes[0].data_offset, &bytes))
            encoder_thread_fail("unexpected RGB encoder SPS color metadata");
        if (bytes) {
            write_buffer(encoder, p, (uint32_t)bytes);
            pthread_mutex_lock(&encoder->lock);
            ++encoder->frames;
            encoder->bytes += bytes;
            pthread_mutex_unlock(&encoder->lock);
        }
        encoder_queue_capture(encoder, capture, buffer.index);
    }
    return NULL;
}

static bool encoder_setup(struct app *app)
{
    struct encoder *encoder = &app->encoder;
    encoder->fd = open(encoder->device, O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (encoder->fd < 0) {
        fail(app, "open encoder %s: %s", encoder->device, strerror(errno));
        return false;
    }
    struct v4l2_format output = { .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE };
    output.fmt.pix_mp = (struct v4l2_pix_format_mplane){
        .width = (uint32_t)app->frame_width, .height = (uint32_t)app->frame_height,
        /* Pi 4 AB24 consumes Wayland's B,G,R,X bytes. BGR4 swaps red and blue. */
        .pixelformat = encoder->rgb_dmabuf ? V4L2_PIX_FMT_RGBA32 : V4L2_PIX_FMT_YUV420,
        .field = V4L2_FIELD_NONE,
        .colorspace = V4L2_COLORSPACE_SMPTE170M, .num_planes = 1,
        .ycbcr_enc = V4L2_YCBCR_ENC_601, .quantization = V4L2_QUANTIZATION_LIM_RANGE,
        .plane_fmt = { { .bytesperline = (uint32_t)app->frame_width * (encoder->rgb_dmabuf ? 4 : 1) } },
    };
    if (retry_ioctl(encoder->fd, VIDIOC_S_FMT, &output) < 0) {
        fail_errno(app, "encoder OUTPUT S_FMT");
        return false;
    }
    if (!encoder_check_format(app, &output, true))
        return false;
    struct v4l2_format capture = { .type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE };
    capture.fmt.pix_mp = (struct v4l2_pix_format_mplane){
        .width = (uint32_t)app->frame_width, .height = (uint32_t)app->frame_height,
        .pixelformat = V4L2_PIX_FMT_H264, .field = V4L2_FIELD_NONE, .num_planes = 1,
        /* bcm2835-codec shares colorimetry between its two queues. Preserve
         * the BT.601 limited-range description when setting CAPTURE too. */
        .colorspace = output.fmt.pix_mp.colorspace,
        .ycbcr_enc = output.fmt.pix_mp.ycbcr_enc,
        .quantization = output.fmt.pix_mp.quantization,
        .xfer_func = output.fmt.pix_mp.xfer_func,
    };
    if (retry_ioctl(encoder->fd, VIDIOC_S_FMT, &capture) < 0) {
        fail_errno(app, "encoder CAPTURE S_FMT");
        return false;
    }
    if (!encoder_check_format(app, &capture, false))
        return false;
    /* CAPTURE S_FMT is allowed to change OUTPUT; validate the final layout. */
    if (retry_ioctl(encoder->fd, VIDIOC_G_FMT, &output) < 0) {
        fail_errno(app, "encoder OUTPUT G_FMT");
        return false;
    }
    if (!encoder_check_format(app, &output, true))
        return false;
    if (!encoder->rgb_dmabuf) {
        app->i420_buf = malloc(encoder->input_sizeimage);
        if (!app->i420_buf) {
            fail_errno(app, "allocate I420 frame");
            return false;
        }
    }
    if (encoder->cbr)
        encoder_control(encoder, V4L2_CID_MPEG_VIDEO_BITRATE_MODE,
                        V4L2_MPEG_VIDEO_BITRATE_MODE_CBR, "video_bitrate_mode");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_BITRATE, encoder->bitrate, "bitrate");
    /* Without a ceiling the firmware's rate control was seen at QP 46..51 (blocky picture)
     * while producing 1.6 of the 8 Mbit/s asked for. */
    if (encoder->min_qp)
        encoder_control(encoder, V4L2_CID_MPEG_VIDEO_H264_MIN_QP, encoder->min_qp, "h264_minimum_qp_value");
    if (encoder->max_qp)
        encoder_control(encoder, V4L2_CID_MPEG_VIDEO_H264_MAX_QP, encoder->max_qp, "h264_maximum_qp_value");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_H264_I_PERIOD, encoder->gop, "h264_i_frame_period");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_REPEAT_SEQ_HEADER, 1, "repeat_sequence_header");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_H264_PROFILE, encoder->profile, "h264_profile");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_H264_LEVEL, V4L2_MPEG_VIDEO_H264_LEVEL_4_0, "h264_level");
    encoder_control(encoder, V4L2_CID_MPEG_VIDEO_B_FRAMES, 0, "b_frames");
    struct v4l2_streamparm parm = { .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE };
    parm.parm.output.timeperframe = (struct v4l2_fract){ .numerator = 1, .denominator = app->fps };
    if (retry_ioctl(encoder->fd, VIDIOC_S_PARM, &parm) < 0) {
        fail_errno(app, "encoder OUTPUT S_PARM");
        return false;
    }
    encoder->capture_sizeimage = capture.fmt.pix_mp.plane_fmt[0].sizeimage;
    char mapping_error[256];
    if (encoder->rgb_dmabuf) {
        const unsigned slots = app->slot_count;
        struct v4l2_requestbuffers request = {
            .count = slots, .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
            .memory = V4L2_MEMORY_DMABUF,
        };
        if (retry_ioctl(encoder->fd, VIDIOC_REQBUFS, &request) < 0) {
            fail_errno(app, "encoder OUTPUT REQBUFS DMA-BUF");
            return false;
        }
        if (request.count < slots) {
            fail(app, "encoder returned %u DMA-BUF slots; need %u", request.count, slots);
            return false;
        }
        encoder->output_count = slots;
    } else if (!encoder_map_buffers(encoder->fd, V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
                                    encoder->output, ENCODER_OUTPUT_BUFFERS,
                                    &encoder->output_count, encoder->input_sizeimage,
                                    mapping_error, sizeof(mapping_error))) {
        fail(app, "encoder: %s", mapping_error);
        return false;
    }
    /* The launcher passes a connected private socket as standard output. */
    encoder->file_fd = !strcmp(encoder->file, "-") ? STDOUT_FILENO :
        open(encoder->file, O_WRONLY | O_NOFOLLOW | O_CLOEXEC);
    if (encoder->file_fd < 0) {
        if (!interrupted)
            fail(app, "open encoded output %s: %s", encoder->file, strerror(errno));
        return false;
    }
    pthread_t thread;
    int error = pthread_create(&thread, NULL, encoder_main, encoder);
    if (error) {
        fail(app, "create encoder thread: %s", strerror(error));
        return false;
    }
    encoder->thread_started = true;
    pthread_mutex_lock(&encoder->lock);
    while (!encoder->ready && !interrupted) {
        struct timespec deadline;
        if (clock_gettime(CLOCK_REALTIME, &deadline) < 0) {
            fail_errno(app, "encoder startup clock_gettime");
            break;
        }
        deadline.tv_nsec += 100000000;
        if (deadline.tv_nsec >= (long)NS_PER_SEC) {
            ++deadline.tv_sec;
            deadline.tv_nsec -= (long)NS_PER_SEC;
        }
        error = pthread_cond_timedwait(&encoder->cond, &encoder->lock, &deadline);
        if (error && error != ETIMEDOUT) {
            fail(app, "wait for encoder thread: %s", strerror(error));
            break;
        }
    }
    pthread_mutex_unlock(&encoder->lock);
    if (app->fatal || interrupted)
        return false;
    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
    if (retry_ioctl(encoder->fd, VIDIOC_STREAMON, &type) < 0) {
        fail_errno(app, "encoder OUTPUT STREAMON");
        return false;
    }
    fprintf(stderr, "wlcap: encoder %s: %dx%d %s -> H.264, requested bitrate %d, GOP %d, profile %d, level 4.0\n",
            encoder->device, app->frame_width, app->frame_height,
            encoder->rgb_dmabuf ? "RGB DMA-BUF (AB24)" : "I420",
            encoder->bitrate, encoder->gop, encoder->profile);
    return true;
}

static struct encoder_buffer *encoder_dequeue_output(struct app *app)
{
    struct encoder *encoder = &app->encoder;
    struct v4l2_plane planes[1] = { { 0 } };
    struct v4l2_buffer buffer = {
        .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
        .memory = encoder->rgb_dmabuf ? V4L2_MEMORY_DMABUF : V4L2_MEMORY_MMAP,
        .m.planes = planes, .length = 1,
    };
    if (retry_ioctl(encoder->fd, VIDIOC_DQBUF, &buffer) < 0) {
        if (errno != EAGAIN)
            fail_errno(app, "encoder OUTPUT DQBUF");
        return NULL;
    }
    if (buffer.index >= encoder->output_count || buffer.length != 1 ||
        !encoder->output[buffer.index].queued_at || (buffer.flags & V4L2_BUF_FLAG_ERROR)) {
        fail(app, "invalid/failed encoder OUTPUT DQBUF (index %u, planes %u, flags 0x%x)",
             buffer.index, buffer.length, buffer.flags);
        return NULL;
    }
    encoder->output[buffer.index].queued_at = 0;
    encoder->output[buffer.index].late = false;
    return &encoder->output[buffer.index];
}

static struct encoder_buffer *encoder_take_output(struct app *app, uint64_t *wait_ns)
{
    struct encoder *encoder = &app->encoder;
    *wait_ns = 0;
    for (unsigned i = 0; i < encoder->output_count; ++i)
        if (!encoder->output[i].queued_at)
            return &encoder->output[i];

    /* A buffer marked queued is never free until OUTPUT DQBUF returns its
     * actual index. CAPTURE completion does not release an OUTPUT mapping. */
    uint64_t start = now_ns();
    while (!interrupted) {
        struct encoder_buffer *completed = encoder_dequeue_output(app);
        if (completed) {
            *wait_ns = now_ns() - start;
            return completed;
        }
        if (app->fatal)
            return NULL;
        struct pollfd pfd = { .fd = encoder->fd, .events = POLLOUT };
        int result = poll(&pfd, 1, 100);
        if (result < 0 && errno != EINTR) {
            fail_errno(app, "poll encoder OUTPUT");
            return NULL;
        }
        if (result > 0 && (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))) {
            fail(app, "encoder OUTPUT poll error (revents=0x%x)", (unsigned)pfd.revents);
            return NULL;
        }
    }
    return NULL;
}

static bool encoder_submit(struct app *app, struct encoder_buffer *buffer_slot,
                           const struct slot *rgb)
{
    uint64_t timestamp = now_ns();
    struct v4l2_plane planes[1] = {
        { .length = (uint32_t)(rgb ? rgb->bytes : buffer_slot->length),
          .bytesused = app->encoder.input_sizeimage },
    };
    if (rgb)
        planes[0].m.fd = rgb->fd;
    struct v4l2_buffer buffer = {
        .type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,
        .memory = rgb ? V4L2_MEMORY_DMABUF : V4L2_MEMORY_MMAP,
        .index = (uint32_t)(buffer_slot - app->encoder.output), .field = V4L2_FIELD_NONE,
        .m.planes = planes, .length = 1,
        .flags = V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC,
    };
    uint64_t pts = timestamp;
    if (app->encoder.even_pts)
        pts = app->encoder.submitted * (NS_PER_SEC / app->fps);
    ++app->encoder.submitted;
    buffer.timestamp.tv_sec = (time_t)(pts / NS_PER_SEC);
    buffer.timestamp.tv_usec = (suseconds_t)((pts % NS_PER_SEC) / 1000);
    if (retry_ioctl(app->encoder.fd, VIDIOC_QBUF, &buffer) < 0) {
        fail_errno(app, "encoder OUTPUT QBUF");
        return false;
    }
    buffer_slot->queued_at = timestamp;
    return true;
}

static struct slot *oldest_rgb_frame(struct app *app)
{
    struct slot *oldest = NULL;
    if (!app->encoder.rgb_dmabuf)
        return NULL;
    for (unsigned i = 0; i < app->slot_count; i++) {
        struct slot *slot = &app->slots[i];
        if (slot->ready_since_ns && !slot->discard &&
            (!oldest || slot->ready_since_ns < oldest->ready_since_ns))
            oldest = slot;
    }
    return oldest;
}

static bool submit_rgb_if_fenced(struct app *app, struct slot *slot)
{
    struct pollfd fence = { .fd = slot->fd, .events = POLLIN };
    int result = poll(&fence, 1, 0);
    if (result < 0) {
        if (errno != EINTR)
            fail_errno(app, "poll RGB DMA-BUF fence");
        return false;
    }
    if (fence.revents & (POLLERR | POLLHUP | POLLNVAL)) {
        fail(app, "RGB DMA-BUF GPU fence failed (revents=0x%x)", (unsigned)fence.revents);
        return false;
    }
    uint64_t now = now_ns();
    if (!(fence.revents & POLLIN))
        return false;

    if (!encoder_submit(app, &app->encoder.output[slot - app->slots], slot))
        return false;

    ++app->stats_frames;
    app->stats_fence_ns += now - slot->ready_since_ns;
    app->stats_write_ns += now_ns() - now;
    slot->ready_since_ns = 0;
    app->last_pipeline_progress_ns = now;
    return true;
}

static void rgb_reap_and_drop(struct app *app, uint64_t now)
{
    struct encoder *encoder = &app->encoder;
    bool queued = false;
    for (unsigned i = 0; i < encoder->output_count; i++)
        queued = queued || encoder->output[i].queued_at;
    if (queued) {
        while (encoder_dequeue_output(app))
            app->last_pipeline_progress_ns = now;
    }
    bool blocked = false, encoder_late = false;
    for (unsigned i = 0; i < encoder->output_count; i++) {
        struct encoder_buffer *buffer = &encoder->output[i];
        if (!buffer->queued_at)
            continue;
        blocked = true;
        if (now - buffer->queued_at >= RGB_ENCODER_LATE_NS) {
            if (!buffer->late)
                ++app->stats_late_encoder;
            buffer->late = true;
            encoder_late = true;
        }
    }
    for (unsigned i = 0; i < app->slot_count; i++) {
        struct slot *slot = &app->slots[i];
        if (!slot->ready_since_ns)
            continue;
        if (!slot->discard) {
            if (encoder_late) {
                /* Drop raw frames before encode. An already encoded frame can
                 * be a reference for the rest of its H.264 GOP. */
                slot->discard = true;
                ++app->stats_encoder_drops;
            } else if (now - slot->ready_since_ns >= RGB_FENCE_TIMEOUT_NS) {
                slot->discard = true;
                ++app->stats_gpu_drops;
            }
        }
        if (slot->discard) {
            /* Retire the slot only after the compositor has completed its
             * GPU write. The independent wl_buffer.release still applies. */
            struct pollfd fence = { .fd = slot->fd, .events = POLLIN };
            if (poll(&fence, 1, 0) > 0 && (fence.revents & POLLIN)) {
                slot->ready_since_ns = 0;
                slot->discard = false;
            }
        }
        blocked = blocked || slot->ready_since_ns;
    }
    if (!blocked || atomic_load(&encoder->writing))
        app->last_pipeline_progress_ns = now;
    else if (now - app->last_pipeline_progress_ns >= NO_PROGRESS_NS) {
        fail(app, "RGB pipeline made no progress for 2 s (GPU drops %" PRIu64
                  ", backpressure drops %" PRIu64 ", late encoder buffers %" PRIu64 ")",
             app->stats_gpu_drops, app->stats_encoder_drops, app->stats_late_encoder);
    }
}

static void heartbeat_done(void *data, struct wl_callback *callback, uint32_t serial)
{
    (void)serial;
    struct app *app = data;
    wl_callback_destroy(callback);
    app->heartbeat = NULL;
}

static const struct wl_callback_listener heartbeat_listener = {
    .done = heartbeat_done,
};

static void check_compositor(struct app *app, uint64_t now)
{
    uint64_t elapsed = now - app->last_heartbeat_ns;
    if (app->heartbeat) {
        if (elapsed >= NO_PROGRESS_NS)
            fail(app, "Wayland compositor did not respond for 2 s");
        return;
    }
    if (elapsed < COMPOSITOR_CHECK_NS)
        return;
    app->last_heartbeat_ns = now;
    app->heartbeat = wl_display_sync(app->display);
    if (!app->heartbeat ||
        wl_callback_add_listener(app->heartbeat, &heartbeat_listener, app) < 0)
        fail(app, "could not request Wayland heartbeat");
}

static void process_finished(struct app *app)
{
    struct slot *slot = app->finished;
    uint64_t output_wait_ns = 0;
    struct encoder_buffer *encoded = encoder_take_output(app, &output_wait_ns);
    if (!encoded)
        return;
    /* The encoder mapping is uncached. Convert in normal memory, then make
     * one sequential copy instead of scattered writes into the mapping. */
    uint8_t *destination = app->i420_buf;
    struct painted_size *painted = &app->painted;
    uint64_t t0 = now_ns();
    if (!wait_fence(app, slot->fd))
        return;
    uint64_t t1 = now_ns();
    if (!dma_buf_sync(app, slot->fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ))
        return;
    uint64_t start = now_ns();
    convert_picture(app, slot, app->finished_flags, destination, painted);
    uint64_t elapsed = now_ns() - start;
    memcpy(encoded->data, destination, app->encoder.input_sizeimage);
    uint64_t copied = now_ns() - start - elapsed;
    if (!dma_buf_sync(app, slot->fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ))
        return;
    app->finished = NULL;       /* No CPU access to this slot after SYNC_END. */
    uint64_t t2 = now_ns();
    if (encoder_submit(app, encoded, NULL)) {
        ++app->stats_frames;
        app->stats_convert_ns += elapsed;
        app->stats_fence_ns += t1 - t0;
        app->stats_sync_ns += start - t1;
        app->stats_write_ns += now_ns() - t2 + copied;      /* in --encode mode: mostly the memcpy */
        app->stats_output_wait_ns += output_wait_ns;
    }
}

static void report_stats(struct app *app)
{
    if (!app->stats)
        return;
    uint64_t now = now_ns(), elapsed = now - app->stats_start_ns;
    if (elapsed < STATS_NS)
        return;
    double fps = (double)app->stats_frames * (double)NS_PER_SEC / (double)elapsed;
    double ms = app->stats_frames ?
        (double)app->stats_convert_ns / (double)app->stats_frames / 1000000.0 : 0;
    double n = app->stats_frames ? (double)app->stats_frames * 1000000.0 : 1;
    fprintf(stderr, "wlcap: %.2f fps, average convert %.3f ms, fence %.1f, sync %.1f, write %.1f (%" PRIu64
            " frames)", fps, ms, (double)app->stats_fence_ns / n, (double)app->stats_sync_ns / n,
            (double)app->stats_write_ns / n, app->stats_frames);
    if (app->encoder.file) {
        pthread_mutex_lock(&app->encoder.lock);
        uint64_t frames = app->encoder.frames, bytes = app->encoder.bytes;
        app->encoder.frames = app->encoder.bytes = 0;
        pthread_mutex_unlock(&app->encoder.lock);
        fprintf(stderr, ", encoded %.2f fps, average %.0f bytes/frame, OUTPUT wait %.1f ms",
                (double)frames * (double)NS_PER_SEC / (double)elapsed,
                frames ? (double)bytes / (double)frames : 0,
                (double)app->stats_output_wait_ns / n);
    }
    fprintf(stderr, ", presentation gap <30/30-36/>36 ms: %" PRIu64 "/%" PRIu64 "/%" PRIu64,
            app->stats_cadence[0], app->stats_cadence[1], app->stats_cadence[2]);
    if (app->encoder.rgb_dmabuf)
        fprintf(stderr, ", late drops GPU/encoder: %" PRIu64 "/%" PRIu64 ", late encoder buffers: %" PRIu64,
                app->stats_gpu_drops, app->stats_encoder_drops, app->stats_late_encoder);
    fprintf(stderr, ", still-screen copies: %" PRIu64, app->stats_still);
    app->stats_still = 0;
    fputc('\n', stderr);
    app->stats_gpu_drops = app->stats_encoder_drops = app->stats_late_encoder = 0;
    memset(app->stats_cadence, 0, sizeof(app->stats_cadence));
    app->stats_fence_ns = app->stats_sync_ns = app->stats_write_ns = 0;
    app->stats_start_ns = now;
    app->stats_frames = app->stats_convert_ns = 0;
    app->stats_output_wait_ns = 0;
}

static int event_timeout(struct app *app, const struct slot *pending)
{
    uint64_t deadline = UINT64_MAX;
    if (!app->capture)
        deadline = app->next_request_ns > app->retry_ns ?
                   app->next_request_ns : app->retry_ns;
    else if (app->capture->copied && !app->capture->plain && !app->pace)
        deadline = app->capture->copied_ns + still_wait(app->capture);
    if (app->stats && app->stats_start_ns + STATS_NS < deadline)
        deadline = app->stats_start_ns + STATS_NS;
    if (pending && pending->ready_since_ns + RGB_FENCE_TIMEOUT_NS < deadline)
        deadline = pending->ready_since_ns + RGB_FENCE_TIMEOUT_NS;
    /* Also bound idle waits to close the signal-handler-before-poll race. */
    if (deadline == UINT64_MAX)
        return 100;
    uint64_t now = now_ns();
    if (deadline <= now)
        return 0;
    uint64_t ms = (deadline - now + 999999) / 1000000;
    return ms > 100 ? 100 : (int)ms;
}

static void run(struct app *app)
{
    int display_fd = wl_display_get_fd(app->display);
    app->stats_start_ns = now_ns();
    app->last_heartbeat_ns = app->last_pipeline_progress_ns = app->stats_start_ns;
    while (!app->fatal && !interrupted) {
        if (wl_display_dispatch_pending(app->display) < 0) {
            display_error(app, "dispatch Wayland events");
            break;
        }
        uint64_t now = now_ns();
        check_compositor(app, now);
        if (app->encoder.rgb_dmabuf)
            rgb_reap_and_drop(app, now);
        still_screen(app, now);
        maybe_request(app);
        maybe_copy(app);
        flush_requests(app);
        /* Submit in capture order. Waiting for a fence does not delay
         * issuing the next Wayland capture request. */
        struct slot *pending = NULL;
        while (!app->fatal && (pending = oldest_rgb_frame(app)) &&
               submit_rgb_if_fenced(app, pending)) { }
        report_stats(app);
        if (app->fatal || interrupted)
            break;

        /* First receive the next frame's metadata and flush its copy request,
         * then convert the previous buffer. The rate-limit timer also comes
         * before conversion, preserving that order at the default 30 Hz.
         * Don't hold a completed picture through a failed request's retry;
         * nor wait for release of the other slot before doing CPU work. */
        /* flush_requests already attempted the send. On socket backpressure,
         * consume this picture before reading another ready event; otherwise
         * two completions could accumulate while waiting for POLLOUT. */
        if (app->finished &&
            (app->pace || (app->capture && app->capture->buffer_done) ||
             (!app->capture && app->retry_ns))) {
            process_finished(app);
            continue;
        }

        if (wl_display_prepare_read(app->display) < 0) {
            if (errno != EAGAIN)
                display_error(app, "prepare Wayland read");
            continue;
        }
        flush_requests(app);
        if (app->fatal) {
            wl_display_cancel_read(app->display);
            break;
        }
        bool wait_encoder = app->encoder.rgb_dmabuf && app->capture &&
                            app->capture->buffer_done && !app->capture->copied &&
                            app->encoder.output[app->capture->slot - app->slots].queued_at;
        struct pollfd fds[] = {
            { .fd = display_fd, .events = POLLIN | (app->want_write ? POLLOUT : 0) },
            { .fd = wait_encoder ? app->encoder.fd : -1, .events = POLLOUT },
            { .fd = pending ? pending->fd : -1, .events = POLLIN },
        };
        int result = poll(fds, sizeof(fds) / sizeof(fds[0]), event_timeout(app, pending));
        if (result < 0) {
            wl_display_cancel_read(app->display);
            if (errno != EINTR)
                fail_errno(app, "poll Wayland display");
            continue;
        }
        if (fds[1].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            wl_display_cancel_read(app->display);
            fail(app, "RGB encoder OUTPUT poll failed (revents=0x%x)", (unsigned)fds[1].revents);
            break;
        }
        if (fds[0].revents & POLLIN) {
            if (wl_display_read_events(app->display) < 0)
                display_error(app, "read Wayland events");
        } else {
            wl_display_cancel_read(app->display);
            if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL))
                fail(app, "Wayland display disconnected (revents=0x%x)",
                     (unsigned)fds[0].revents);
        }
    }
}

static bool parse_pair(const char *text, char separator, int *first, int *second)
{
    char *end;
    if (*text < '0' || *text > '9')
        return false;
    errno = 0;
    long a = strtol(text, &end, 10);
    if (errno || a > INT32_MAX || *end != separator)
        return false;
    text = end + 1;
    if (*text < '0' || *text > '9')
        return false;
    errno = 0;
    long b = strtol(text, &end, 10);
    if (errno || b > INT32_MAX || *end)
        return false;
    *first = (int)a;
    *second = (int)b;
    return true;
}

static bool parse_positive_int(const char *text, int *value)
{
    char *end;
    if (*text < '0' || *text > '9')
        return false;
    errno = 0;
    long number = strtol(text, &end, 10);
    if (errno || *end || number <= 0 || number > INT_MAX)
        return false;
    *value = (int)number;
    return true;
}

static void usage(const char *program)
{
    fprintf(stderr, "Usage: %s --frame WxH [--offset X,Y] [--max-fps N] [--stats]\n"
            "          --encode FILE [--encoder DEV] [--bitrate N] [--gop N]\n"
            "          [--profile baseline|main|high] [--rgb-dmabuf] [--pace-30]\n"
            "  Defaults: --offset 0,0 --max-fps 30\n"
            "            --encoder /dev/video11 --bitrate 8000000 --gop 30 --profile baseline\n"
            "  --encode is required. Use - for size-prefixed H.264 buffers on stdout.\n"
            "  --rgb-dmabuf shares the padded capture buffer with the encoder.\n"
            "  --pace-30 times capture for every other refresh of a 60 Hz output.\n"
            "  Frame dimensions must be positive and even; offsets nonnegative.\n"
            "  The whole output must fit in the frame. Frame rate must be 1–30.\n",
            program);
}

static bool parse_options(struct app *app, int argc, char **argv)
{
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--stats")) {
            app->stats = true;
        } else if (!strcmp(argv[i], "--rgb-dmabuf")) {
            app->encoder.rgb_dmabuf = true;
        } else if (!strcmp(argv[i], "--pace-30")) {
            app->pace = true;
        } else if (!strcmp(argv[i], "--encode") && i + 1 < argc) {
            app->encoder.file = argv[++i];
            if (!*app->encoder.file)
                return false;
        } else if (!strcmp(argv[i], "--encoder") && i + 1 < argc) {
            app->encoder.device = argv[++i];
            if (!*app->encoder.device)
                return false;
        } else if (!strcmp(argv[i], "--bitrate") && i + 1 < argc) {
            if (!parse_positive_int(argv[++i], &app->encoder.bitrate))
                return false;
        } else if (!strcmp(argv[i], "--max-qp") && i + 1 < argc) {
            if (!parse_positive_int(argv[++i], &app->encoder.max_qp) || app->encoder.max_qp > 51)
                return false;
        } else if (!strcmp(argv[i], "--min-qp") && i + 1 < argc) {
            if (!parse_positive_int(argv[++i], &app->encoder.min_qp) || app->encoder.min_qp > 51)
                return false;
        } else if (!strcmp(argv[i], "--cbr")) {
            app->encoder.cbr = true;
        } else if (!strcmp(argv[i], "--even-pts")) {
            app->encoder.even_pts = true;
        } else if (!strcmp(argv[i], "--gop") && i + 1 < argc) {
            if (!parse_positive_int(argv[++i], &app->encoder.gop))
                return false;
        } else if (!strcmp(argv[i], "--profile") && i + 1 < argc) {
            const char *profile = argv[++i];
            if (!strcmp(profile, "baseline"))
                app->encoder.profile = V4L2_MPEG_VIDEO_H264_PROFILE_BASELINE;
            else if (!strcmp(profile, "main"))
                app->encoder.profile = V4L2_MPEG_VIDEO_H264_PROFILE_MAIN;
            else if (!strcmp(profile, "high"))
                app->encoder.profile = V4L2_MPEG_VIDEO_H264_PROFILE_HIGH;
            else
                return false;
        } else if (!strcmp(argv[i], "--frame") && i + 1 < argc) {
            if (!parse_pair(argv[++i], 'x', &app->frame_width, &app->frame_height))
                return false;
        } else if (!strcmp(argv[i], "--offset") && i + 1 < argc) {
            if (!parse_pair(argv[++i], ',', &app->offset_x, &app->offset_y))
                return false;
        } else if (!strcmp(argv[i], "--max-fps") && i + 1 < argc) {
            const char *text = argv[++i];
            char *end;
            if (*text < '0' || *text > '9')
                return false;
            errno = 0;
            unsigned long fps = strtoul(text, &end, 10);
            if (errno || *end || !fps || fps > 30)
                return false;
            app->fps = (unsigned)fps;
            app->interval_ns = (NS_PER_SEC + fps - 1) / fps;
        } else {
            return false;
        }
    }
    return app->encoder.file &&
           (!app->pace || app->interval_ns == (NS_PER_SEC + 29) / 30) &&
           app->frame_width > 0 && app->frame_width <= 1920 &&
           app->frame_height > 0 && app->frame_height <= 1080 &&
           !(app->frame_width & 1) && !(app->frame_height & 1) &&
           app->offset_x < app->frame_width && app->offset_y < app->frame_height;
}

static void cleanup(struct app *app)
{
    /* No worker has been started on this path. Once either thread exists,
     * main exits the process instead of freeing buffers it may still use. */
    for (unsigned i = 0; i < app->encoder.output_count; ++i)
        if (app->encoder.output[i].data)
            munmap(app->encoder.output[i].data, app->encoder.output[i].length);
    if (app->encoder.file_fd >= 0)
        close(app->encoder.file_fd);
    if (app->encoder.fd >= 0)
        close(app->encoder.fd);
    destroy_capture(app);
    if (app->heartbeat)
        wl_callback_destroy(app->heartbeat);
    for (unsigned i = 0; i < app->slot_count; ++i)
        destroy_slot(&app->slots[i]);
    if (app->manager)
        zwlr_screencopy_manager_v1_destroy(app->manager);
    if (app->dmabuf)
        zwp_linux_dmabuf_v1_destroy(app->dmabuf);
    if (app->output) {
        if (wl_output_get_version(app->output) >= 3)
            wl_output_release(app->output);
        else
            wl_output_destroy(app->output);
    }
    if (app->registry)
        wl_registry_destroy(app->registry);
    if (app->display)
        wl_display_disconnect(app->display);
    if (app->heap_fd >= 0)
        close(app->heap_fd);
    free(app->i420_buf);
}

int main(int argc, char **argv)
{
    struct app app = {
        .heap_fd = -1,
        .slots = { { .fd = -1 }, { .fd = -1 }, { .fd = -1 } },
        .slot_count = 2,
        .fps = 30,
        .interval_ns = (NS_PER_SEC + 29) / 30,
        .encoder = {
            .device = "/dev/video11", .fd = -1, .file_fd = -1,
            .bitrate = 8000000, .gop = 30,
            .profile = V4L2_MPEG_VIDEO_H264_PROFILE_BASELINE,
            .lock = PTHREAD_MUTEX_INITIALIZER, .cond = PTHREAD_COND_INITIALIZER,
        },
    };
    if (argc == 2 && !strcmp(argv[1], "--help")) {
        usage(argv[0]);
        return EXIT_SUCCESS;
    }
    if (!parse_options(&app, argc, argv)) {
        usage(argv[0]);
        return EXIT_FAILURE;
    }
    if (app.encoder.rgb_dmabuf)
        app.slot_count = RGB_CAPTURE_SLOTS;
    struct sigaction action = { .sa_handler = handle_signal };
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, NULL) < 0 ||
        sigaction(SIGTERM, &action, NULL) < 0) {
        fail_errno(&app, "install signal handlers");
        goto done;
    }
    action.sa_handler = SIG_IGN;
    if (sigaction(SIGPIPE, &action, NULL) < 0) {
        fail_errno(&app, "ignore SIGPIPE");
        goto done;
    }
    app.heap_fd = open("/dev/dma_heap/linux,cma", O_RDWR | O_CLOEXEC);
    if (app.heap_fd < 0) {
        fail_errno(&app, "open /dev/dma_heap/linux,cma");
        goto done;
    }
    app.display = wl_display_connect(NULL);
    if (!app.display) {
        fail_errno(&app, "connect to Wayland display");
        goto done;
    }
    app.registry = wl_display_get_registry(app.display);
    if (!app.registry ||
        wl_registry_add_listener(app.registry, &registry_listener, &app) < 0) {
        fail(&app, "get/listen to registry: out of memory");
        goto done;
    }
    /* First: globals and binds. Second: events from those binds. */
    if (wl_display_roundtrip(app.display) < 0) {
        display_error(&app, "registry roundtrip");
        goto done;
    }
    if (app.fatal)
        goto done;
    if (!app.output || !app.manager || !app.dmabuf) {
        fail(&app, "need wl_output, wlr-screencopy v3 and linux-dmabuf v3");
        goto done;
    }
    if (wl_display_roundtrip(app.display) < 0) {
        display_error(&app, "bound globals roundtrip");
        goto done;
    }
    if (!app.fatal && encoder_setup(&app))
        run(&app);
done:
    /* A socket write can block forever if its reader stalls. Do not join that
     * thread or unmap live buffers: process exit closes the encoder/socket and
     * releases both V4L2 queues. This also covers interrupted encoder startup. */
    if (app.encoder.thread_started)
        _exit(app.fatal ? EXIT_FAILURE : EXIT_SUCCESS);
    cleanup(&app);
    return app.fatal ? EXIT_FAILURE : EXIT_SUCCESS;
}
