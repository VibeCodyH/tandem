/* wl-inject: single-connection wlr virtual-pointer injector for the rig.
 *
 * Stock wlrctl opens one Wayland connection per invocation, so a move and
 * the click after it never share pointer focus and the click is dropped.
 * This holds one connection and executes stdin commands in order:
 *
 *   move X Y               absolute warp (layout coordinates)
 *   click left|middle|right
 *   down left|middle|right
 *   up left|middle|right
 *   scroll DX DY           axis ticks, +DY scrolls down like button 5
 *   sleep MS
 *
 * Every command is flushed and round-tripped before the next runs; EOF
 * exits 0. Built by the Containerfile into /usr/local/bin/wl-inject.
 */

#include <linux/input-event-codes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "wlr-virtual-pointer-client.h"

static struct wl_display *g_display;
static struct wl_seat *g_seat;
static struct wl_output *g_output;
static struct zwlr_virtual_pointer_v1 *g_pointer;
static int g_width, g_height;

static uint32_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000 + ts.tv_nsec / 1000000);
}

static void output_geometry(void *data, struct wl_output *o, int32_t x,
                            int32_t y, int32_t pw, int32_t ph, int32_t sub,
                            const char *make, const char *model,
                            int32_t tr) {
    (void)data;
    (void)o;
    (void)x;
    (void)y;
    (void)pw;
    (void)ph;
    (void)sub;
    (void)make;
    (void)model;
    (void)tr;
}

static void output_mode(void *data, struct wl_output *o, uint32_t flags,
                        int32_t w, int32_t h, int32_t refresh) {
    (void)data;
    (void)o;
    (void)refresh;
    if (flags & WL_OUTPUT_MODE_CURRENT) {
        g_width = w;
        g_height = h;
    }
}

static void output_done(void *data, struct wl_output *o) {
    (void)data;
    (void)o;
}

static void output_scale(void *data, struct wl_output *o, int32_t s) {
    (void)data;
    (void)o;
    (void)s;
}

static void output_name(void *data, struct wl_output *o, const char *name) {
    (void)data;
    (void)o;
    (void)name;
}

static void output_desc(void *data, struct wl_output *o, const char *desc) {
    (void)data;
    (void)o;
    (void)desc;
}

static const struct wl_output_listener g_output_listener = {
    .geometry = output_geometry,
    .mode = output_mode,
    .done = output_done,
    .scale = output_scale,
    .name = output_name,
    .description = output_desc,
};

static struct zwlr_virtual_pointer_manager_v1 *g_manager;

static void registry_global(void *data, struct wl_registry *reg, uint32_t id,
                            const char *iface, uint32_t ver) {
    (void)data;
    if (!g_seat && !strcmp(iface, wl_seat_interface.name))
        g_seat = wl_registry_bind(reg, id, &wl_seat_interface, 1);
    else if (!g_output && !strcmp(iface, wl_output_interface.name)) {
        g_output = wl_registry_bind(reg, id, &wl_output_interface,
                                    ver < 4 ? ver : 4);
        wl_output_add_listener(g_output, &g_output_listener, NULL);
    } else if (!g_manager &&
               !strcmp(iface,
                        zwlr_virtual_pointer_manager_v1_interface.name)) {
        if (ver < 2) {
            fprintf(stderr, "wl-inject: virtual-pointer v2 unavailable\n");
            exit(1);
        }
        g_manager = wl_registry_bind(
            reg, id, &zwlr_virtual_pointer_manager_v1_interface, 2);
    }
}

static void registry_remove(void *data, struct wl_registry *reg,
                            uint32_t id) {
    (void)data;
    (void)reg;
    (void)id;
}

static const struct wl_registry_listener g_registry_listener = {
    .global = registry_global,
    .global_remove = registry_remove,
};

static int button_code(const char *name) {
    if (!strcmp(name, "left"))
        return BTN_LEFT;
    if (!strcmp(name, "middle"))
        return BTN_MIDDLE;
    if (!strcmp(name, "right"))
        return BTN_RIGHT;
    return 0;
}

static void flush_sync(void) {
    wl_display_flush(g_display);
    wl_display_roundtrip(g_display);
}

int main(void) {
    g_display = wl_display_connect(NULL);
    if (!g_display) {
        fprintf(stderr, "wl-inject: no Wayland display\n");
        return 1;
    }
    struct wl_registry *reg = wl_display_get_registry(g_display);
    wl_registry_add_listener(reg, &g_registry_listener, NULL);
    wl_display_roundtrip(g_display);
    wl_display_roundtrip(g_display);
    if (!g_seat || !g_output || !g_manager) {
        fprintf(stderr, "wl-inject: missing seat/output/pointer manager\n");
        return 1;
    }
    if (g_width <= 0 || g_height <= 0) {
        fprintf(stderr, "wl-inject: output never advertised a mode\n");
        return 1;
    }
    g_pointer =
        zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(
            g_manager, g_seat, g_output);
    if (!g_pointer) {
        fprintf(stderr, "wl-inject: virtual pointer refused\n");
        return 1;
    }
    flush_sync();

    char line[256];
    while (fgets(line, sizeof line, stdin)) {
        char arg1[64] = "", arg2[64] = "", arg3[64] = "";
        if (sscanf(line, "%63s %63s %63s", arg1, arg2, arg3) < 1)
            continue;
        if (!strcmp(arg1, "move") && arg2[0] && arg3[0]) {
            // motion_absolute takes plain uints (axis values are fixed).
            zwlr_virtual_pointer_v1_motion_absolute(
                g_pointer, now_ms(), (uint32_t)atoi(arg2),
                (uint32_t)atoi(arg3), (uint32_t)g_width,
                (uint32_t)g_height);
            zwlr_virtual_pointer_v1_frame(g_pointer);
            flush_sync();
        } else if ((!strcmp(arg1, "click") || !strcmp(arg1, "down") ||
                    !strcmp(arg1, "up")) &&
                   button_code(arg2)) {
            int code = button_code(arg2);
            if (strcmp(arg1, "up")) {
                zwlr_virtual_pointer_v1_button(g_pointer, now_ms(),
                                               (uint32_t)code,
                                               WL_POINTER_BUTTON_STATE_PRESSED);
                zwlr_virtual_pointer_v1_frame(g_pointer);
                flush_sync();
            }
            if (strcmp(arg1, "down")) {
                if (!strcmp(arg1, "click"))
                    usleep(5000);
                zwlr_virtual_pointer_v1_button(
                    g_pointer, now_ms(), (uint32_t)code,
                    WL_POINTER_BUTTON_STATE_RELEASED);
                zwlr_virtual_pointer_v1_frame(g_pointer);
                flush_sync();
            }
        } else if (!strcmp(arg1, "scroll") && arg2[0] && arg3[0]) {
            zwlr_virtual_pointer_v1_axis(
                g_pointer, now_ms(), WL_POINTER_AXIS_VERTICAL_SCROLL,
                wl_fixed_from_int(atoi(arg3)));
            zwlr_virtual_pointer_v1_axis(
                g_pointer, now_ms(), WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                wl_fixed_from_int(atoi(arg2)));
            zwlr_virtual_pointer_v1_frame(g_pointer);
            flush_sync();
        } else if (!strcmp(arg1, "sleep") && arg2[0]) {
            usleep((useconds_t)(atoi(arg2) * 1000));
        } else {
            fprintf(stderr, "wl-inject: bad command: %s", line);
            return 2;
        }
    }

    zwlr_virtual_pointer_v1_destroy(g_pointer);
    wl_display_disconnect(g_display);
    return 0;
}
