/*
 * libweston_frametime.so - keeps Weston running when the kernel reports a frame time that goes backwards.
 *
 * Weston 13 stops itself when a frame's time is earlier than the one before it, even by 1 us:
 *   weston_output_finish_frame: Assertion `timespec_sub_to_nsec(stamp, &output->frame_time) >= 0' failed.
 * The msm display driver works that time out from the scan line, so it can work out the same frame twice
 * and get two answers. Asked just before a frame ends, the 10-inch SD-X501F gave a second answer that was
 * a few us earlier in 72 of 590 tries (2026-12-19). The whole page then closed for 2-3 seconds.
 *
 * thinksmart-kiosk-session preloads this library into Weston only. It sits in front of the real
 * weston_output_finish_frame() and repeats the last time instead of passing on an earlier one.
 * Everything else goes through unchanged. Look for what it caught with:
 *   journalctl -t thinksmart-kiosk-session -g weston-frametime
 *
 * Build (no Linux headers needed, hence the prototypes below; libc.so.6 is a copy of the device's own):
 *   clang -target aarch64-linux-gnu -O2 -fPIC -ffreestanding -fno-stack-protector -fvisibility=hidden \
 *         -Wall -Wextra -Werror -c weston_frametime.c -o weston_frametime.o
 *   ld.lld -shared -soname libweston_frametime.so --hash-style=gnu -z now -z relro -z noexecstack \
 *         --no-undefined -s weston_frametime.o libc.so.6 -o libweston_frametime.so
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

struct timespec {
	long tv_sec;
	long tv_nsec;
};

extern void *dlsym(void *handle, const char *name);
extern int dprintf(int fd, const char *format, ...);
extern int unsetenv(const char *name);

#define RTLD_NEXT ((void *) -1L)
#define EXPORT __attribute__((visibility("default")))
#define FROM_IDLE (1u << 31)	/* WP_PRESENTATION_FEEDBACK_INVALID: Weston asked for the time itself when leaving idle */
#define MAX_OUTPUTS 8

typedef void (*finish_frame_fn)(void *output, const struct timespec *stamp, unsigned int flags);

static finish_frame_fn real_finish_frame;
static struct {
	const void *output;
	long long last_ns;
} outputs[MAX_OUTPUTS];
static unsigned int caught;

/* The time to hand to Weston: never earlier than the last one. */
EXPORT long long
weston_frametime_pick(long long last_ns, long long stamp_ns)
{
	return stamp_ns < last_ns ? last_ns : stamp_ns;
}

static long long *
last_time_of(const void *output)
{
	int i;

	for (i = 0; i < MAX_OUTPUTS; i++) {
		if (!outputs[i].output)
			outputs[i].output = output;
		if (outputs[i].output == output)
			return &outputs[i].last_ns;
	}
	return 0;
}

EXPORT void
weston_output_finish_frame(void *output, const struct timespec *stamp, unsigned int flags)
{
	long long *last = stamp ? last_time_of(output) : 0;
	struct timespec kept;

	if (last) {
		long long ns = stamp->tv_sec * 1000000000LL + stamp->tv_nsec;
		long long use = weston_frametime_pick(*last, ns);

		if (use != ns) {
			caught++;
			/* the first few, then only the 8th, 16th, 32nd ... */
			if (caught <= 5 || !(caught & (caught - 1)))
				dprintf(2, "weston-frametime: frame time went back %lld us (%s), kept the last one, %u so far\n",
					(use - ns + 999) / 1000, flags & FROM_IDLE ? "leaving idle" : "page flip", caught);
			kept.tv_sec = use / 1000000000LL;
			kept.tv_nsec = use % 1000000000LL;
			stamp = &kept;
		}
		*last = use;
	}
	real_finish_frame(output, stamp, flags);
}

__attribute__((constructor)) static void
setup(void)
{
	unsetenv("LD_PRELOAD");		/* for Weston only, not for the browser it starts */
	real_finish_frame = (finish_frame_fn) dlsym(RTLD_NEXT, "weston_output_finish_frame");
}
