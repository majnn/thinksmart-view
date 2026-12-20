/* SPDX-License-Identifier: GPL-3.0-or-later
 * Native, click-through Wayland spectrum for the two 1280 x 800 View desktops.
 * GTK owns the display and dispatches all callbacks on its main thread.
 * Build on ARM64 Linux with Wayland, EGL, GLES and Pango/Cairo development headers:
 * cc -O3 -std=c11 -fvisibility=hidden -shared -fPIC -o libthinksmart_spectrum.so \
 *    thinksmart_spectrum.c -lwayland-client -lwayland-egl -lEGL -lGLESv2 -lm \
 *    $(pkg-config --cflags --libs pangocairo)
 */
#define _GNU_SOURCE
#include <EGL/egl.h>
#include <GLES2/gl2.h>
#include <math.h>
#include <pango/pangocairo.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <wayland-egl.h>
#define EXPORT __attribute__((visibility("default")))
#define POINTS 84
#define LINES 56
#define HAZE 9
#define GLINTS 16
#define STARS 280
enum { SLOTS = 3, GEOMETRY = 7 };
typedef struct {
    struct wl_buffer *buffer;
    unsigned char *pixels;
    int busy;
} Slot;
typedef struct {
    struct wl_surface *surface;
    struct wl_subsurface *sub;
    int width, height, stride, rotation;
    size_t bytes;
    unsigned char *map;
    Slot slots[SLOTS];
} Panel;
typedef struct {
    Panel strip, words, needle;
    int box[GEOMETRY];
    int seconds, done;
    double cursor, ratio, elapsed;
    int pending, words_dirty;
    char current[2049], next[2049];
} Readout;

#define TAU 6.2831853071795864769f
typedef struct {
    int16_t x, y, edge, material;
} Vertex;
typedef struct {
    float a, r, size, w, speed;
} Star;
typedef struct {
    float x, y, r, dx, dz, depth, shift, wave, extra;
} Basis;
typedef struct {
    float x, y;
} Vec;
typedef struct {
    Vertex vertices[(2 * POINTS + 4) * (HAZE + LINES + GLINTS + 4) + 6 * STARS];
    Star stars[STARS];
    Basis basis[POINTS];
    GLuint buffer;
    GLint view;
    int count, dark, rotation;
    float opacity, phase, palette[15], scale, height, clip;
    float power[4];

    struct wl_shm *shm;
    int left, top;
    Readout *readout;
    struct wl_proxy *pres, *pending[4];
    unsigned shown, gaps, discarded;
    double start_ms, shown_ms, longest;
    struct wl_compositor *comp;
    struct wl_subcompositor *subcomp;
    struct wl_surface *surface;
    struct wl_subsurface *sub;
    struct wl_callback *cb;
    struct wl_egl_window *window;
    EGLDisplay dpy;
    EGLContext ctx;
    EGLSurface egl;
    int size;
    int failed, ready;
    unsigned frames, late;
    double begin, first, prev, worst, last, feed;
    float speed, impulse, rise, target[3], velocity[3];
} Halo;
static double now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000.0 + t.tv_nsec * 1e-6;
}
/*
 * The desktop already paints the diffuse aura. Only the changing strands and
 * sparks go on the transparent, input-free surface above it. Keep the shape
 * functions and palette projections in sync with device/home/web/spectrum.js.
 */
static const char vertex_src[] =
    "attribute vec4 v;"
    "uniform vec4 view;"
    "uniform vec4 turn;"
    "uniform vec3 palette[5];"
    "uniform vec3 rim;"
    "varying mediump vec4 ink;"
    "varying mediump vec2 edge;"
    "vec3 grad(float t){"
    " float p=4.*clamp(t,0.,1.);"
    " if(p<1.)return mix(palette[0],palette[1],p);"
    " if(p<2.)return mix(palette[1],palette[2],p-1.);"
    " if(p<3.)return mix(palette[2],palette[3],p-2.);"
    " return mix(palette[3],palette[4],p-3.);"
    "}"
    "void main(){"
    " vec2 p=v.xy/32.;"
    " float pass=floor(v.w/2048.);"
    " float alpha=(v.w-2048.*pass)/1024.;"
    " float d=v.z/256.;"
    " edge=vec2(d,d==0.?1.:abs(d));"
    " vec2 ray=vec2(522.,-351.);"
    " float t=dot(p-vec2(133.,556.),ray)/dot(ray,ray);"
    " if(pass==1.){ray=vec2(-260.,497.);t=1.-dot(p-vec2(490.,112.),ray)/dot(ray,ray);}"
    " p=mat2(view.x,view.y,-view.y,view.x)*p;"
    " p.y=(p.y+view.w)*view.z;"
    " float fade=clamp((turn.z-abs(p.y))/20.,0.,1.);"
    " fade*=clamp((351.-abs(p.x))/14.,0.,1.);"
    " ink=vec4(pass==2.?rim:grad(t),alpha*fade*turn.w);"
    " vec2 q=mat2(turn.x,turn.y,-turn.y,turn.x)*p;"
    " gl_Position=vec4(q.x,-q.y,0.,1.);"
    "}";
static const char fragment_src[] = "precision mediump float;"
                                   "varying vec4 ink;"
                                   "varying vec2 edge;"
                                   "void main(){"
                                   " float coverage=clamp(edge.y-abs(edge.x),0.,min(1.,2.*edge.y-1.));"
                                   " float a=ink.a*coverage;gl_FragColor=vec4(ink.rgb*a,a);"
                                   "}";
static int shader(GLuint program, GLenum type, const char *src) {
    GLuint obj = glCreateShader(type);
    if (!obj)
        return 0;
    glShaderSource(obj, 1, &src, NULL);
    glCompileShader(obj);
    GLint ok = 0;
    glGetShaderiv(obj, GL_COMPILE_STATUS, &ok);
    if (ok)
        glAttachShader(program, obj);
    glDeleteShader(obj);
    return !!ok;
}
static float random_unit(uint32_t *state) {
    *state = *state * 1664525u + 1013904223u;
    return (float)*state * (1.f / 4294967296.f);
}
static int init_gl(Halo *h) {
    GLuint program = glCreateProgram();
    if (!program || !shader(program, GL_VERTEX_SHADER, vertex_src) ||
        !shader(program, GL_FRAGMENT_SHADER, fragment_src))
        return 0;
    glBindAttribLocation(program, 0, "v");
    glLinkProgram(program);
    GLint ok = 0;
    glGetProgramiv(program, GL_LINK_STATUS, &ok);
    if (!ok)
        return 0;
    glUseProgram(program);
    h->view = glGetUniformLocation(program, "view");
    glUniform3fv(glGetUniformLocation(program, "palette"), 5, h->palette);
    glUniform3f(glGetUniformLocation(program, "rim"), h->dark ? .74f : 1, h->dark ? .93f : 1, 1);
    float scale = 2 * h->scale / h->size;
    float dx = h->rotation ? 0 : scale, dy = h->rotation * scale;
    glUniform4f(glGetUniformLocation(program, "turn"), dx, dy, h->clip, h->opacity);
    glGenBuffers(1, &h->buffer);
    glBindBuffer(GL_ARRAY_BUFFER, h->buffer);
    glBufferData(GL_ARRAY_BUFFER, sizeof(h->vertices), NULL, GL_STREAM_DRAW);
    glVertexAttribPointer(0, 4, GL_SHORT, GL_FALSE, sizeof(Vertex), 0);
    glEnableVertexAttribArray(0);
    glEnable(GL_BLEND);
    glBlendFunc(GL_ONE, h->dark ? GL_ONE : GL_ONE_MINUS_SRC_ALPHA);
    glViewport(0, 0, h->size, h->size);
    glClearColor(0, 0, 0, 0);
    uint32_t r = 746;
    for (int i = 0; i < STARS; i++) {
        Star *s = h->stars + i;
        s->a = TAU * random_unit(&r);
        s->r = 155 + 175 * random_unit(&r);
        float v = random_unit(&r);
        s->size = .22f + v * v * v * v * 1.3f;
        s->w = 6 * random_unit(&r);
        s->speed = .011f + .05f * random_unit(&r);
    }
    return glGetError() == GL_NO_ERROR;
}
static Vec position(const Basis *b, float u, float roll, float twist, int shine) {
    float radius = b->r + u * b->dx + roll * b->wave + (shine ? 13 * b->extra : 0);
    float z = u * b->dz + b->depth + twist;
    float f = 1 + z * .00078f;
    return (Vec){(b->x * radius + b->shift + z * .28f + (shine ? .41f * b->dz : 0)) * f,
                 (b->y * radius * .9f - z * .66f + 20 * b->extra + (shine ? .41f * b->dx : 0)) * f};
}
static void join(Halo *h, int start) {
    h->vertices[start] = start ? h->vertices[start - 1] : h->vertices[start + 2];
    h->vertices[start + 1] = h->vertices[start + 2];
}
static void strand(Halo *h, float u, float width, float opacity, int pass) {
    float s = 1 - u * u;
    float roll = 27 * s * sinf(u * 3.5f + h->phase * .71f);
    float twist = 34 * s * cosf(u * 2.9f + h->phase * .64f);
    Vec xy[POINTS + 3];
    for (int i = 0; i < POINTS; i++)
        xy[i + 1] = position(h->basis + i, u, roll, twist, pass == 1);
    xy[0] = xy[POINTS];
    xy[POINTS + 1] = xy[1];
    xy[POINTS + 2] = xy[2];
    float half = .5f * (1 + width * h->scale);
    float radius = half / h->scale;
    int16_t e = half * 256, mat = pass * 2048 + fminf(opacity, 1) * 1024;
    int start = h->count;
    Vertex *out = h->vertices + start + 2;
    for (int i = 1; i <= POINTS + 1; i++) {
        float tx = xy[i + 1].x - xy[i - 1].x, ty = xy[i + 1].y - xy[i - 1].y;
        float f = radius / sqrtf(.0001f + tx * tx + ty * ty);
        float dx = -ty * f, dy = tx * f;
        *out++ = (Vertex){(xy[i].x + dx) * 32, (xy[i].y + dy) * 32, e, mat};
        *out++ = (Vertex){(xy[i].x - dx) * 32, (xy[i].y - dy) * 32, -e, mat};
    }
    h->count += 2 * (POINTS + 1) + 2;
    join(h, start);
}
static void draw(Halo *h) {
    float m = h->phase, bass = h->power[0], mid = h->power[1], high = h->power[2], beat = h->power[3];
    float breath = sinf(m * .95f), tilt = -.28f + .1f * sinf(m * .55f);
    float st = sinf(tilt), ct = cosf(tilt);
    for (int i = 0; i < POINTS; i++) {
        float a = TAU * i / POINTS, s = sinf(3 * a + m);
        float amp = 1 + .065f * s + .025f * sinf(5 * a - 2 * m);
        float u = 2 * a + .6f * sinf(a + m * .53f) + m * .88f;
        h->basis[i] = (Basis){cosf(a),
                              sinf(a),
                              amp * (199 + 10 * bass + 12 * beat) + 12 * sinf(2 * a + m * 1.6f) +
                                  7 * high * sinf(9 * a + m),
                              cosf(u) * (87 + 12 * breath + 9 * mid),
                              sinf(u) * (84 + 15 * mid),
                              42 * cosf(3 * a - m * .82f),
                              23 * s,
                              cosf(3 * a + m * .45f),
                              sinf(2 * a - m * .71f)};
    }
    float lo = 1000, hi = -1000;
    for (int j = -5; j <= 5; j++) {
        float u = j * .2f, s = 1 - u * u;
        float roll = 27 * s * sinf(u * 3.5f + m * .71f);
        float twist = 34 * s * cosf(u * 2.9f + m * .64f);
        for (int i = 0; i < POINTS; i += 3) {
            Vec p = position(h->basis + i, u, roll, twist, 0);
            float y = st * p.x + ct * p.y;
            lo = fminf(lo, y);
            hi = fmaxf(hi, y);
        }
    }
    glUniform4f(h->view, ct, st, fminf(1.03f, h->height / (hi - lo)), -.5f * (lo + hi));
    h->count = 0;
    int dark = h->dark;
    for (int i = 0; i < HAZE; i++)
        strand(h, 2.f * i / (HAZE - 1) - 1, 12, (dark ? .042f : .075f) * 12 / HAZE, 0);
    for (int i = 0; i < LINES; i++) {
        float u = 2.f * i / (LINES - 1) - 1;
        float k = cosf(u * 5.4f - m * .62f), w = u * u * u * u;
        float a = (dark ? .35f : .61f) * (.92f + .33f * mid + .28f * beat) *
                  (.33f + .56f * k * k + 1.25f * w * w * w) * (i % 7 ? 1 : 1.65f);
        strand(h, u, i % 9 ? 1.1f : 1.73f, a * 1.08f, 0);
    }
    for (int i = 0; i < GLINTS; i++)
        strand(h, 2.f * i / (GLINTS - 1) - 1, .91f, (dark ? .13f : .24f) * (1 + high) * 1.09f, 1);
    strand(h, 1, 1.4f, dark ? .33f : .61f, 2);
    strand(h, -1, 1.6f, dark ? .33f : .61f, 2);
    strand(h, .88f, .76f, dark ? .33f : .61f, 2);
    strand(h, -.92f, .68f, dark ? .33f : .61f, 2);
    for (int i = 0; i < STARS; i++) {
        const Star *s = h->stars + i;
        float a = s->a + m * s->speed, r = s->r + 16 * cosf(3 * a + .6f * m) + 7 * sinf(s->w + m);
        float x = cosf(a) * r * 1.04f, y = sinf(a) * r * .91f;
        float alpha = (.38f + high * .29f + .27f * sinf(s->w + .84f * m)) * fminf(1, (358 - r) / 43);
        float d = fmaxf(1.25f, s->size), q = s->size / d;
        int16_t mat = alpha * q * q * 1024;
        Vertex *out = h->vertices + h->count + 2;
        out[0] = (Vertex){32 * x, 32 * y, 0, mat};
        out[1] = (Vertex){32 * x, 32 * (y + d), 0, mat};
        out[2] = (Vertex){32 * (x + d), 32 * y, 0, mat};
        out[3] = (Vertex){32 * (x + d), 32 * (y + d), 0, mat};
        join(h, h->count);
        h->count += 6;
    }
    glClear(GL_COLOR_BUFFER_BIT);
    glBufferSubData(GL_ARRAY_BUFFER, 0, h->count * sizeof(Vertex), h->vertices);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, h->count);
}

/* Optional presentation-time v1 feedback, only in the transparent diagnostic.
 * A frame callback permits another draw. "presented" reports actual delivery.
 * These two small protocol tables avoid a dependency on private Weston APIs. */
static const struct wl_interface *output_arg[] = {&wl_output_interface};
static const struct wl_message feedback_events[] = {
    {"sync_output", "o", output_arg}, {"presented", "uuuuuuu", NULL}, {"discarded", "", NULL}};
static const struct wl_interface feedback_iface = {
    "wp_presentation_feedback", 1, 0, NULL, 3, feedback_events};
static const struct wl_interface *feedback_args[] = {&wl_surface_interface, &feedback_iface};
static const struct wl_message pres_requests[] = {{"destroy", "", NULL},
                                                  {"feedback", "on", feedback_args}};
static const struct wl_message pres_events[] = {{"clock_id", "u", NULL}};
static const struct wl_interface pres_iface = {"wp_presentation", 1, 2, pres_requests, 1, pres_events};

static void drop_feedback(Halo *h, struct wl_proxy *fb) {
    for (int i = 0; i < 4; i++)
        if (h->pending[i] == fb)
            h->pending[i] = NULL;
    wl_proxy_destroy(fb);
}
static void discarded(void *data, struct wl_proxy *fb) {
    Halo *h = data;
    h->discarded++;
    drop_feedback(h, fb);
}
static void presented(void *data, struct wl_proxy *fb, uint32_t hi, uint32_t lo, uint32_t ns,
                      uint32_t refresh, uint32_t seq_hi, uint32_t seq_lo, uint32_t kind) {
    Halo *h = data;
    double now = ((uint64_t)hi << 32 | lo) * 1000.0 + ns * 1e-6;
    if (!h->shown)
        h->start_ms = now;
    else {
        double delta = now - h->shown_ms;
        if (delta > 25)
            h->gaps++;
        if (delta > h->longest)
            h->longest = delta;
    }
    h->shown_ms = now;
    h->shown++;
    drop_feedback(h, fb);
}
static void on_output(void *data, struct wl_proxy *fb, struct wl_output *output) {}
static void on_clock(void *data, struct wl_proxy *pres, uint32_t id) {}
typedef void (*Listener)(void);
static Listener clock_listener[] = {(Listener)on_clock};
static Listener feedback_listener[] = {(Listener)on_output, (Listener)presented, (Listener)discarded};
static void feedback(Halo *h) {
    for (int i = 0; i < 4; i++) {
        if (h->pending[i])
            continue;
        struct wl_proxy *fb = wl_proxy_marshal_flags(h->pres, 1, &feedback_iface, 1, 0, h->surface, NULL);
        if (fb) {
            h->pending[i] = fb;
            wl_proxy_add_listener(fb, feedback_listener, h);
        }
        return;
    }
}

/* Keep the text and transport separate from WebKit's full-size composited
 * surface. Children are synchronized to the next halo commit, take no input
 * and never write a shared buffer before the compositor releases it. */
static void buffer_released(void *data, struct wl_buffer *buffer) { ((Slot *)data)->busy = 0; }
static const struct wl_buffer_listener release_listener = {buffer_released};

static void close_panel(Panel *p) {
    if (p->sub)
        wl_subsurface_destroy(p->sub);
    if (p->surface)
        wl_surface_destroy(p->surface);
    for (int i = 0; i < SLOTS; i++)
        if (p->slots[i].buffer)
            wl_buffer_destroy(p->slots[i].buffer);
    if (p->map && p->map != MAP_FAILED)
        munmap(p->map, p->bytes);
}

static void close_readout(Halo *h) {
    Readout *r = h->readout;
    if (!r)
        return;
    close_panel(&r->strip);
    close_panel(&r->words);
    close_panel(&r->needle);
    free(r);
    h->readout = NULL;
}

static int position_panel(Halo *h, Panel *p, int x, int y) {
    int w = p->width, height = p->height;
    int left = h->rotation > 0 ? 1280 - y - height : h->rotation < 0 ? y : x;
    int top = h->rotation > 0 ? x : h->rotation < 0 ? 800 - x - w : y;
    if (left < 0 || top < 0 || left + (h->rotation ? height : w) > 1280 ||
        top + (h->rotation ? w : height) > 800)
        return 0;
    wl_subsurface_set_position(p->sub, left - h->left, top - h->top);
    return 1;
}

static int open_panel(Halo *h, Panel *p, int x, int y, int w, int height) {
    p->rotation = h->rotation;
    p->width = w;
    p->height = height;
    int pw = h->rotation ? height : w, ph = h->rotation ? w : height;
    p->surface = wl_compositor_create_surface(h->comp);
    if (!p->surface)
        return 0;
    p->sub = wl_subcompositor_get_subsurface(h->subcomp, p->surface, h->surface);
    if (!p->sub || !position_panel(h, p, x, y))
        return 0;
    struct wl_region *empty = wl_compositor_create_region(h->comp);
    if (!empty)
        return 0;
    wl_surface_set_input_region(p->surface, empty);
    wl_region_destroy(empty);
    p->stride = pw * 4;
    int bytes = ph * p->stride;
    p->bytes = SLOTS * bytes;
    int fd = memfd_create("spectrum-ui", MFD_CLOEXEC);
    if (fd < 0)
        return 0;
    if (ftruncate(fd, p->bytes) == 0)
        p->map = mmap(NULL, p->bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    struct wl_shm_pool *pool =
        p->map && p->map != MAP_FAILED ? wl_shm_create_pool(h->shm, fd, p->bytes) : NULL;
    close(fd);
    if (!pool)
        return 0;
    int ok = 1;
    for (int i = 0; i < SLOTS; i++) {
        Slot *s = &p->slots[i];
        s->pixels = p->map + bytes * i;
        s->buffer = wl_shm_pool_create_buffer(pool, bytes * i, pw, ph, p->stride, WL_SHM_FORMAT_ARGB8888);
        if (!s->buffer || wl_buffer_add_listener(s->buffer, &release_listener, s) < 0) {
            ok = 0;
            break;
        }
    }
    wl_shm_pool_destroy(pool);
    return ok;
}

static cairo_t *begin_panel(Panel *p, Slot **slot) {
    for (int i = 0; i < SLOTS; i++) {
        Slot *s = &p->slots[i];
        if (s->busy)
            continue;
        *slot = s;
        memset(s->pixels, 0, p->bytes / SLOTS);
        cairo_surface_t *image = cairo_image_surface_create_for_data(
            s->pixels, CAIRO_FORMAT_ARGB32, p->stride / 4, p->rotation ? p->width : p->height, p->stride);
        cairo_t *cr = cairo_create(image);
        cairo_surface_destroy(image);
        if (p->rotation) {
            cairo_translate(cr, p->rotation > 0 ? p->height : 0, p->rotation < 0 ? p->width : 0);
            cairo_rotate(cr, p->rotation * TAU * .25);
        }
        return cr;
    }
    return NULL; /* Back pressure: retry with the latest data on the next packet. */
}
/* Damage is a range of logical columns. All three buffers contain a
 * complete image, so it is safe for Weston to upload only that range. */
static void present_panel(Panel *p, Slot *slot, cairo_t *cr, int x, int end) {
    cairo_surface_flush(cairo_get_target(cr));
    cairo_destroy(cr);
    slot->busy = 1;
    wl_surface_attach(p->surface, slot->buffer, 0, 0);
    if (p->rotation)
        wl_surface_damage(p->surface, 0, p->rotation > 0 ? x : p->width - end, p->height, end - x);
    else
        wl_surface_damage(p->surface, x, 0, end - x, p->height);
    wl_surface_commit(p->surface);
}

static void label(cairo_t *cr, const char *text, int width, int center_y, int px, int min_px, int center,
                  int clock, int dark, int strong) {
    if (!*text)
        return;
    /* An ARGB overlay may rotate in either direction. RGB subpixel hinting
     * on a transparent buffer leaves coloured edges on the final display. */
    cairo_font_options_t *options = cairo_font_options_create();
    cairo_font_options_set_antialias(options, CAIRO_ANTIALIAS_GRAY);
    cairo_set_font_options(cr, options);
    cairo_font_options_destroy(options);
    PangoLayout *l = pango_cairo_create_layout(cr);
    pango_layout_set_single_paragraph_mode(l, TRUE);
    pango_layout_set_text(l, text, -1);
    PangoFontDescription *desc = pango_font_description_new();
    pango_font_description_set_family(
        desc,
        clock ? "Arial,sans-serif" : "Helvetica Neue,Arial,PingFang SC,Noto Sans CJK SC,sans-serif");
    pango_font_description_set_weight(desc, clock ? 460 : 480);
    int w;
    for (int pass = 0; pass < 2; pass++) {
        pango_font_description_set_absolute_size(desc, px * PANGO_SCALE);
        pango_layout_set_font_description(l, desc);
        PangoAttrList *attrs = pango_attr_list_new();
        pango_attr_list_insert(attrs, pango_attr_letter_spacing_new(px * .025 * PANGO_SCALE));
        pango_layout_set_attributes(l, attrs);
        pango_attr_list_unref(attrs);
        pango_layout_get_pixel_size(l, &w, NULL);
        if (w <= width || px <= min_px)
            break;
        px = fmaxf(min_px, floorf((float)px * width / w));
    }
    pango_font_description_free(desc);
    pango_layout_set_width(l, width * PANGO_SCALE);
    pango_layout_set_ellipsize(l, PANGO_ELLIPSIZE_END);
    pango_layout_set_alignment(l, center ? PANGO_ALIGN_CENTER : PANGO_ALIGN_LEFT);
    PangoRectangle logical;
    pango_layout_get_pixel_extents(l, NULL, &logical);
    cairo_move_to(cr, 0, center_y - logical.y - logical.height / 2);
    uint32_t color = dark ? (strong ? 0xf7f6ff : 0xb1b8d4) : (strong ? 0x131b36 : 0x34415d);
    cairo_set_source_rgb(cr, (color >> 16) / 255., ((color >> 8) & 255) / 255., (color & 255) / 255.);
    pango_cairo_show_layout(cr, l);
    g_object_unref(l);
}

/* The ticks use the same seed and spacing as ribbon() in spectrum.js. */
static void build_scale(Halo *h, Readout *r, cairo_t *cr, int seconds, int done) {
    int width = r->box[3], offset = r->box[2] - r->box[0], count = h->rotation ? 110 : 168;
    char buf[32];
    snprintf(buf, sizeof(buf), "%d:%02d", seconds / 60, seconds % 60);
    label(cr, buf, offset - 25, 44, 22, 16, 1, 1, h->dark, 0);
    uint32_t seed = 674;
    int previous = -2;
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_width(cr, 3);
    for (int i = 0; i < count; i++) {
        double y = (double)i / count;
        double v = sin(y * 14 + sin(y * 29) * 2);
        double height = round(6 + 45 * (.25 + .75 * v * v) * (.15 + random_unit(&seed) * .85));
        double x = offset + 1.5 + (width - 3.) * i / (count - 1);
        int ink = i < done ? (i * 10 / count < 4 ? i * 10 / count : 4) : -1;
        if (ink != previous) {
            if (i)
                cairo_stroke(cr);
            if (ink >= 0) {
                const float *col = h->palette + 3 * ink;
                cairo_set_source_rgb(cr, col[0], col[1], col[2]);
            } else if (h->dark)
                cairo_set_source_rgba(cr, 243 / 255., 236 / 255., 1, .25);
            else
                cairo_set_source_rgba(cr, 53 / 255., 64 / 255., 94 / 255., .25);
            previous = ink;
        }
        cairo_move_to(cr, x, 44 - (height - 3) * .5);
        cairo_line_to(cr, x, 44 + (height - 3) * .5);
    }
    cairo_stroke(cr);
    r->seconds = seconds;
    r->done = done;
}

static void paint_readout(Halo *h);

/* Geometry is measured by the page in logical pixels: strip left, centre Y,
 * band left, band width, lyric left, lyric top, lyric width. */
EXPORT int halo_readout(Halo *h, const int *box, double sec, double duration, const char *line,
                        const char *next) {
    if (!h)
        return 0;
    if (!box) {
        close_readout(h);
        return 0;
    }
    if (!h->shm || !line || !next || !isfinite(sec) || !isfinite(duration) || duration <= 0 || sec < 0 ||
        sec > 86400)
        return 0;
    size_t first_len = strnlen(line, sizeof(h->readout->current));
    size_t next_len = strnlen(next, sizeof(h->readout->next));
    if (first_len == sizeof(h->readout->current) || next_len == sizeof(h->readout->next))
        return 0;
    for (int i = 0; i < GEOMETRY; i++)
        if (box[i] < 0 || box[i] > 1280)
            return 0;
    int offset = box[2] - box[0];
    if (offset < 48 || box[3] < 100 || box[6] < 80 || box[2] + box[3] + 22 > (h->rotation ? 800 : 1280))
        return 0;
    if (h->readout && memcmp(h->readout->box, box, sizeof(h->readout->box)))
        close_readout(h);
    Readout *r = h->readout;
    if (!r) {
        r = h->readout = calloc(1, sizeof(*r));
        if (!r)
            return 0;
        memcpy(r->box, box, sizeof(r->box));
        r->cursor = -1;
        r->seconds = -1;
        if (!open_panel(h, &r->strip, box[0], box[1] - 44, offset + box[3], 88) ||
            !open_panel(h, &r->words, box[4], box[5] - 6, box[6], 108) ||
            !open_panel(h, &r->needle, box[2] - 18, box[1] - 44, 40, 88)) {
            close_readout(h);
            return 0;
        }
    }
    if (r->seconds < 0 || strcmp(line, r->current) || strcmp(next, r->next)) {
        memcpy(r->current, line, first_len + 1);
        memcpy(r->next, next, next_len + 1);
        r->words_dirty = 1;
    }
    r->pending = 1;
    r->ratio = fmin(1., sec / duration);
    r->elapsed = sec;
    if (r->seconds < 0)
        paint_readout(h); /* Ready before WebKit hides the original controls. */
    return 1;
}

/* Shape text after the GPU submission, leaving the next vblank deadline
 * free. Several packets before one draw coalesce to the latest position. */
static void paint_readout(Halo *h) {
    Readout *r = h->readout;
    if (!r || !r->pending)
        return;
    r->pending = 0;
    const int *box = r->box;
    Slot *slot;
    cairo_t *cr;
    if (r->words_dirty && (cr = begin_panel(&r->words, &slot))) {
        int tall = h->rotation != 0;
        label(cr, r->current, box[6], 27, tall ? 33 : 32, 21, tall, 0, h->dark, 1);
        label(cr, r->next, box[6], tall ? 76 : 79, tall ? 25 : 26, 18, tall, 0, h->dark, 0);
        present_panel(&r->words, slot, cr, 0, r->words.width);
        r->words_dirty = 0;
    }
    double cursor = box[2] + r->ratio * box[3] + 2;
    int count = h->rotation ? 110 : 168;
    int done = (int)(r->ratio * count), seconds = (int)round(r->elapsed);
    if ((r->seconds != seconds || r->done != done) && (cr = begin_panel(&r->strip, &slot))) {
        int offset = box[2] - box[0], left = 0, end = r->strip.width;
        if (r->seconds >= 0) {
            if (r->done == done)
                end = offset;
            else {
                double step = (box[3] - 3.) / (count - 1);
                if (r->seconds == seconds)
                    left = offset + (int)(step * fmin(done, r->done));
                end = offset + (int)ceil(step * (fmax(done, r->done) - 1)) + 3;
            }
        }
        build_scale(h, r, cr, seconds, done);
        present_panel(&r->strip, slot, cr, left, end);
    }
    /* Move a small independent surface in whole pixels and render its
     * fractional offset locally, without uploading the entire scale. */
    if (fabs(r->cursor - cursor) >= .1 && (cr = begin_panel(&r->needle, &slot))) {
        int left = (int)cursor - 20;
        if ((int)cursor != (int)r->cursor)
            position_panel(h, &r->needle, left, box[1] - 44);
        cairo_translate(cr, -left, 0);
        cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
        cairo_move_to(cr, cursor, 17);
        cairo_line_to(cr, cursor, 71);
        for (int i = 7; i > 0; i--) {
            double a = .048 * (8 - i) / 7.;
            if (h->dark)
                cairo_set_source_rgba(cr, .76, .92, 1, a);
            else
                cairo_set_source_rgba(cr, .01, .18, .41, a);
            cairo_set_line_width(cr, 4 + 4 * i);
            cairo_stroke_preserve(cr);
        }
        if (h->dark)
            cairo_set_source_rgb(cr, .965, .965, 1);
        else
            cairo_set_source_rgb(cr, .07, .102, .216);
        cairo_set_line_width(cr, 4);
        cairo_stroke(cr);
        present_panel(&r->needle, slot, cr, 0, r->needle.width);
        r->cursor = cursor;
    }
}

static void bind_global(void *data, struct wl_registry *reg, uint32_t id, const char *iface,
                        uint32_t ver) {
    Halo *h = data;
    if (!h->opacity && !strcmp(iface, "wp_presentation")) {
        h->pres = wl_registry_bind(reg, id, &pres_iface, 1);
        if (h->pres)
            wl_proxy_add_listener(h->pres, clock_listener, h);
    }
    if (!strcmp(iface, "wl_shm"))
        h->shm = wl_registry_bind(reg, id, &wl_shm_interface, 1);
    if (!strcmp(iface, "wl_compositor"))
        h->comp = wl_registry_bind(reg, id, &wl_compositor_interface, 1);
    if (!strcmp(iface, "wl_subcompositor"))
        h->subcomp = wl_registry_bind(reg, id, &wl_subcompositor_interface, 1);
}
static void noop(void *d, struct wl_registry *r, uint32_t id) {}
static const struct wl_registry_listener registry_listener = {bind_global, noop};
static void frame(void *data, struct wl_callback *cb, uint32_t stamp);
static const struct wl_callback_listener frame_listener = {frame};
/* Monotonic time and the audio meter are the only animation inputs. */
static void advance(Halo *h, double now) {
    float dt = fminf(.036f, fmaxf(0, (now - h->last) * .001f));
    h->last = now;
    for (int i = 0; i < 3; i++) {
        float k = i ? 18 : 23, err = h->power[i] - h->target[i], step = (h->velocity[i] + k * err) * dt;
        float decay = expf(-k * dt);
        h->power[i] = h->target[i] + (err + step) * decay;
        h->velocity[i] = (h->velocity[i] - k * step) * decay;
    }
    float x = dt * 20, decay = expf(-x);
    h->power[3] = (h->power[3] + x * (2 * h->rise + x * h->impulse)) * decay;
    h->rise = (h->rise + x * h->impulse) * decay;
    h->impulse *= decay;
    float energy = sqrtf(fmaxf(0, .3f * h->power[0] + .55f * h->power[1] + .15f * h->power[2]));
    h->speed += (energy - h->speed) * (1 - expf(-dt * 7));
    h->phase += dt * h->speed * .83f;
}

static void frame(void *data, struct wl_callback *cb, uint32_t stamp) {
    Halo *h = data;
    if (cb)
        wl_callback_destroy(cb);
    h->cb = NULL;
    double now = now_ms();
    if (h->failed || now - h->feed > 240)
        return;
    EGLContext saved = eglGetCurrentContext();
    EGLDisplay d = eglGetCurrentDisplay();
    EGLSurface a = eglGetCurrentSurface(EGL_DRAW), b = eglGetCurrentSurface(EGL_READ);
    EGLenum api = eglQueryAPI();
    if (!eglBindAPI(EGL_OPENGL_ES_API) || !eglMakeCurrent(h->dpy, h->egl, h->egl, h->ctx)) {
        h->failed = 1;
        eglBindAPI(api);
        return;
    }
    if (!h->ready) {
        /* Weston schedules the next frame. Do not wait for vblank in GTK. */
        eglSwapInterval(h->dpy, 0);
        h->ready = init_gl(h);
        if (!h->ready)
            h->failed = 1;
    }
    if (!h->failed) {
        advance(h, now);
        draw(h);
        if (h->pres && now - h->begin >= 750)
            feedback(h);
        h->cb = wl_surface_frame(h->surface);
        if (!h->cb || wl_callback_add_listener(h->cb, &frame_listener, h) < 0 ||
            !eglSwapBuffers(h->dpy, h->egl) || glGetError() != GL_NO_ERROR)
            h->failed = 1;
    }
    eglBindAPI(api);
    if (!eglMakeCurrent(saved ? d : h->dpy, a, b, saved))
        h->failed = 1;
    if (!h->failed)
        paint_readout(h);
    if (cb) {
        /* Count compositor callbacks, excluding initial shader warm-up. */
        if (now - h->begin >= 750) {
            if (!h->frames)
                h->first = now;
            else {
                double delta = now - h->prev;
                if (delta > h->worst)
                    h->worst = delta;
                if (delta > 25)
                    h->late++;
            }
            h->prev = now;
            h->frames++;
        }
    }
}
EXPORT int halo_feed(Halo *h, const float *levels) {
    if (!h || h->failed)
        return 0;
    double now = now_ms();
    if (h->cb && now - h->last > 400)
        return 0;
    h->feed = now;
    for (int i = 0; i < 3; i++)
        h->target[i] = levels[i];
    h->impulse = fmaxf(h->impulse, levels[3]);
    if (!h->cb)
        frame(h, NULL, 0);
    return !h->failed;
}
EXPORT void halo_stats(Halo *h, double *s) {
    s[0] = h->frames;
    s[1] = h->prev - h->first;
    s[2] = h->late;
    s[3] = h->worst;
    s[9] = h->shown;
    s[10] = h->shown_ms - h->start_ms;
    s[11] = h->gaps;
    s[12] = h->longest;
    s[13] = h->discarded;
    s[4] = h->phase;
    for (int i = 0; i < 4; i++)
        s[5 + i] = h->power[i];
}
EXPORT void halo_destroy(Halo *h) {
    if (!h)
        return;
    if (h->cb)
        wl_callback_destroy(h->cb);
    for (int i = 0; i < 4; i++)
        if (h->pending[i])
            wl_proxy_destroy(h->pending[i]);
    if (h->pres)
        wl_proxy_marshal_flags(h->pres, 0, NULL, 1, WL_MARSHAL_FLAG_DESTROY);
    close_readout(h);
    if (h->shm)
        wl_shm_destroy(h->shm);
    /* Never terminate GTK's shared EGL display. The private context owns all GL objects. */
    if (h->egl)
        eglDestroySurface(h->dpy, h->egl);
    if (h->ctx)
        eglDestroyContext(h->dpy, h->ctx);
    if (h->window)
        wl_egl_window_destroy(h->window);
    if (h->sub)
        wl_subsurface_destroy(h->sub);
    if (h->surface)
        wl_surface_destroy(h->surface);
    if (h->subcomp)
        wl_subcompositor_destroy(h->subcomp);
    if (h->comp)
        wl_compositor_destroy(h->comp);
    free(h);
}
#define CHECK(x)                                                                                         \
    do {                                                                                                 \
        if (!(x)) {                                                                                      \
            fprintf(stderr, "failed %d\n", __LINE__);                                                    \
            halo_destroy(h);                                                                             \
            return NULL;                                                                                 \
        }                                                                                                \
    } while (0)
EXPORT Halo *halo_create(struct wl_display *display, struct wl_surface *parent, int rotation, int glow,
                         int dark, const float *palette, const float *seed, int invisible) {
    if (rotation < -1 || rotation > 1 || !seed || !palette)
        return NULL;
    int portrait = rotation != 0;
    int x = portrait ? 400 : (glow ? 640 : 885);
    int y = portrait ? (glow ? 554 : 384) : (glow ? 349 : 325);
    int diameter = portrait ? (glow ? 865 : 702) : (glow ? 735 : 648);
    /* Match the centre after the host iframe's 90/270 degree transform.
       Trim transparent margins, keeping the logical canvas scale unchanged. */
    int size = portrait ? (glow ? 794 : 650) : (glow ? 682 : 602);
    if (portrait) {
        x = rotation > 0 ? 1280 - y : y;
        y = 400;
    }
    x -= size / 2;
    y -= size / 2;
    if (!display || !parent)
        return NULL;
    Halo *h = calloc(1, sizeof *h);
    if (!h)
        return NULL;
    h->size = size;
    h->left = x;
    h->top = y;
    h->scale = diameter / 768.f;
    h->height = glow ? 555 : (portrait ? 548 : 487);
    h->clip = glow ? 334 : (portrait ? 304 : 284);
    h->dark = dark;
    h->rotation = rotation;
    h->opacity = invisible ? 0 : 1;
    memcpy(h->palette, palette, sizeof(h->palette));
    h->phase = seed[0];
    memcpy(h->power, seed + 1, sizeof(h->power));
    h->speed = seed[5];
    struct wl_registry *reg = wl_display_get_registry(display);
    CHECK(reg);
    wl_registry_add_listener(reg, &registry_listener, h);
    wl_display_roundtrip(display);
    wl_registry_destroy(reg);
    CHECK(h->comp && h->subcomp);
    h->surface = wl_compositor_create_surface(h->comp);
    CHECK(h->surface);
    h->sub = wl_subcompositor_get_subsurface(h->subcomp, h->surface, parent);
    CHECK(h->sub);
    wl_subsurface_set_position(h->sub, x, y);
    wl_subsurface_set_desync(h->sub);
    struct wl_region *empty = wl_compositor_create_region(h->comp);
    CHECK(empty);
    wl_surface_set_input_region(h->surface, empty);
    wl_region_destroy(empty);
    h->window = wl_egl_window_create(h->surface, size, size);
    CHECK(h->window);
    h->dpy = eglGetDisplay((EGLNativeDisplayType)display);
    CHECK(h->dpy && eglInitialize(h->dpy, NULL, NULL));
    EGLConfig cfg;
    EGLint n;
    EGLint attrs[] = {EGL_SURFACE_TYPE,
                      EGL_WINDOW_BIT,
                      EGL_RENDERABLE_TYPE,
                      EGL_OPENGL_ES2_BIT,
                      EGL_RED_SIZE,
                      8,
                      EGL_BLUE_SIZE,
                      8,
                      EGL_GREEN_SIZE,
                      8,
                      EGL_ALPHA_SIZE,
                      8,
                      EGL_NONE};
    CHECK(eglChooseConfig(h->dpy, attrs, &cfg, 1, &n) && n > 0);
    EGLint ctx_attrs[] = {EGL_CONTEXT_CLIENT_VERSION, 2, EGL_NONE};
    EGLenum api = eglQueryAPI();
    eglBindAPI(EGL_OPENGL_ES_API);
    h->ctx = eglCreateContext(h->dpy, cfg, EGL_NO_CONTEXT, ctx_attrs);
    eglBindAPI(api);
    CHECK(h->ctx);
    h->egl = eglCreateWindowSurface(h->dpy, cfg, (EGLNativeWindowType)h->window, NULL);
    CHECK(h->egl);
    h->begin = h->last = now_ms();
    return h;
}
