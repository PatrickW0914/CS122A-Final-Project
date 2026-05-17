/*
 * pico_telemetry v3 - Concurrent task architecture (Plan D)
 *
 * Implements the four-task architecture from the proposal using
 * cooperative scheduling via the Pico SDK's alarm pool. No RTOS.
 *
 * Tasks:
 *   - Serial RX (main loop)      : ingest JSON, update g_state
 *   - Alert Monitor (100ms timer): watch thresholds, raise alerts
 *   - Display     (50ms timer)   : render dashboard (stub for now)
 *   - WiFi        (later)        : HTTP server (deferred)
 *
 * Shared state is protected by a hardware spinlock so timer
 * callbacks and the main loop can't race.
 *
 * Build target: Raspberry Pi Pico 2 W
 */

#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <ctype.h>
#include "pico/stdlib.h"
#include "pico/cyw43_arch.h"
#include "hardware/sync.h"

#define LINE_BUF_LEN    512
#define LED_BLINK_MS    30
#define SENTINEL_UNAVAIL  -1

// ---- Thresholds (from proposal) ----
#define CPU_THRESHOLD_PCT    90
#define VRAM_THRESHOLD_PCT   95
#define RAM_THRESHOLD_PCT    90

// ---- Task periods ----
#define ALERT_PERIOD_MS      100
#define DISPLAY_PERIOD_MS    50
#define DISPLAY_LOG_EVERY    20    // log every 20 ticks = 1 second

// =====================================================================
// SHARED STATE
// =====================================================================
//
// Accessed by:
//   - Main loop (writer) when parsing a new packet
//   - Alert task  (reader) every 100ms
//   - Display task (reader) every 50ms
//
// Protected by a hardware spinlock. Use STATE_LOCK / STATE_UNLOCK
// around any access. Keep critical sections SHORT (no printf inside!).

typedef struct {
    uint32_t ts;
    int16_t  cpu_pct;
    int16_t  ram_pct;
    int16_t  gpu_pct;
    int16_t  vram_pct;
    int16_t  wifi_pct;
    int16_t  wifi_dbm;
    uint32_t last_update_ms;
    uint32_t packets_received;
    uint32_t parse_errors;
    bool     valid;

    // Alert state, written by alert task, read by display task.
    bool     alert_active;
    char     alert_reason[32];
} system_state_t;

static system_state_t g_state;

// Hardware spinlock. PICO_SPINLOCK_ID_USER0 is reserved for app use.
static uint g_state_spinlock_num;
static spin_lock_t *g_state_spinlock;

#define STATE_LOCK()   uint32_t __saved = spin_lock_blocking(g_state_spinlock)
#define STATE_UNLOCK() spin_unlock(g_state_spinlock, __saved)

// =====================================================================
// LED
// =====================================================================
static inline void led_on(void)  { cyw43_arch_gpio_put(CYW43_WL_GPIO_LED_PIN, 1); }
static inline void led_off(void) { cyw43_arch_gpio_put(CYW43_WL_GPIO_LED_PIN, 0); }

// =====================================================================
// JSON PARSER (unchanged from baseline)
// =====================================================================

typedef struct { const char *p; const char *end; } parser_t;

static void p_skip_ws(parser_t *p) {
    while (p->p < p->end && isspace((unsigned char)*p->p)) p->p++;
}

static bool p_expect(parser_t *p, char c) {
    p_skip_ws(p);
    if (p->p < p->end && *p->p == c) { p->p++; return true; }
    return false;
}

static bool p_parse_string(parser_t *p, char *out_buf, size_t out_len) {
    p_skip_ws(p);
    if (p->p >= p->end || *p->p != '"') return false;
    p->p++;
    size_t i = 0;
    while (p->p < p->end && *p->p != '"') {
        if (i + 1 >= out_len) return false;
        out_buf[i++] = *p->p++;
    }
    if (p->p >= p->end) return false;
    out_buf[i] = '\0'; p->p++;
    return true;
}

static bool p_parse_number_or_null(parser_t *p, int16_t *value, bool *is_null) {
    p_skip_ws(p);
    if (p->p >= p->end) return false;
    if (p->end - p->p >= 4 && strncmp(p->p, "null", 4) == 0) {
        p->p += 4; *is_null = true; *value = SENTINEL_UNAVAIL;
        return true;
    }
    bool neg = false;
    if (*p->p == '-') { neg = true; p->p++; }
    if (p->p >= p->end || !isdigit((unsigned char)*p->p)) return false;
    double n = 0.0;
    while (p->p < p->end && isdigit((unsigned char)*p->p)) {
        n = n * 10.0 + (*p->p - '0'); p->p++;
    }
    if (p->p < p->end && *p->p == '.') {
        p->p++;
        double frac = 0.0, div = 1.0;
        while (p->p < p->end && isdigit((unsigned char)*p->p)) {
            frac = frac * 10.0 + (*p->p - '0'); div *= 10.0; p->p++;
        }
        n += frac / div;
    }
    if (neg) n = -n;
    if (n > 32767.0)  n = 32767.0;
    if (n < -32768.0) n = -32768.0;
    *value = (int16_t)(n + (n >= 0 ? 0.5 : -0.5));
    *is_null = false;
    return true;
}

static bool p_parse_uint32(parser_t *p, uint32_t *value) {
    p_skip_ws(p);
    if (p->p >= p->end || !isdigit((unsigned char)*p->p)) return false;
    uint32_t n = 0;
    while (p->p < p->end && isdigit((unsigned char)*p->p)) {
        n = n * 10 + (*p->p - '0'); p->p++;
    }
    *value = n;
    return true;
}

static bool apply_field(system_state_t *s, const char *key,
                        int16_t value, bool is_null, parser_t *p) {
    if      (strcmp(key, "cpu_pct")  == 0) { s->cpu_pct  = value; return true; }
    else if (strcmp(key, "ram_pct")  == 0) { s->ram_pct  = value; return true; }
    else if (strcmp(key, "gpu_pct")  == 0) { s->gpu_pct  = value; return true; }
    else if (strcmp(key, "vram_pct") == 0) { s->vram_pct = value; return true; }
    else if (strcmp(key, "wifi_pct") == 0) { s->wifi_pct = value; return true; }
    else if (strcmp(key, "wifi_dbm") == 0) { s->wifi_dbm = value; return true; }
    (void)is_null; (void)p;
    return false;
}

static bool parse_packet(const char *line, size_t len,
                         system_state_t *out, const char **err_msg) {
    parser_t p = { .p = line, .end = line + len };
    out->ts = 0;
    out->cpu_pct = out->ram_pct = out->gpu_pct = SENTINEL_UNAVAIL;
    out->vram_pct = out->wifi_pct = out->wifi_dbm = SENTINEL_UNAVAIL;

    if (!p_expect(&p, '{')) { if (err_msg) *err_msg = "no '{'"; return false; }

    bool first = true;
    while (true) {
        p_skip_ws(&p);
        if (p.p < p.end && *p.p == '}') { p.p++; break; }
        if (!first) {
            if (!p_expect(&p, ',')) { if (err_msg) *err_msg = "expected ','"; return false; }
        }
        first = false;

        char key[24];
        if (!p_parse_string(&p, key, sizeof(key))) {
            if (err_msg) *err_msg = "bad key"; return false;
        }
        if (!p_expect(&p, ':')) {
            if (err_msg) *err_msg = "expected ':'"; return false;
        }

        if (strcmp(key, "ts") == 0) {
            if (!p_parse_uint32(&p, &out->ts)) {
                if (err_msg) *err_msg = "bad ts"; return false;
            }
        } else {
            int16_t value; bool is_null;
            if (!p_parse_number_or_null(&p, &value, &is_null)) {
                if (err_msg) *err_msg = "bad value"; return false;
            }
            apply_field(out, key, value, is_null, &p);
        }
    }
    return true;
}

// =====================================================================
// SERIAL RX (main loop "task")
// =====================================================================

static void handle_line(const char *line, size_t len) {
    system_state_t parsed;
    const char *err = NULL;

    if (parse_packet(line, len, &parsed, &err)) {
        // CRITICAL SECTION: update shared state. Keep it short!
        STATE_LOCK();
        g_state.ts             = parsed.ts;
        g_state.cpu_pct        = parsed.cpu_pct;
        g_state.ram_pct        = parsed.ram_pct;
        g_state.gpu_pct        = parsed.gpu_pct;
        g_state.vram_pct       = parsed.vram_pct;
        g_state.wifi_pct       = parsed.wifi_pct;
        g_state.wifi_dbm       = parsed.wifi_dbm;
        g_state.last_update_ms = to_ms_since_boot(get_absolute_time());
        g_state.packets_received++;
        g_state.valid = true;
        uint32_t pkts = g_state.packets_received;
        STATE_UNLOCK();

        // Print and blink OUTSIDE the lock — these are slow.
        printf("OK ts=%lu cpu=%d ram=%d gpu=%d vram=%d wifi=%d dbm=%d pkts=%lu\n",
               (unsigned long)parsed.ts,
               parsed.cpu_pct, parsed.ram_pct,
               parsed.gpu_pct, parsed.vram_pct,
               parsed.wifi_pct, parsed.wifi_dbm,
               (unsigned long)pkts);

        led_on();
        sleep_ms(LED_BLINK_MS);
        led_off();
    } else {
        STATE_LOCK();
        g_state.parse_errors++;
        uint32_t errs = g_state.parse_errors;
        STATE_UNLOCK();

        printf("ERR parse_failed: %s (errs=%lu)\n",
               err ? err : "unknown", (unsigned long)errs);
    }
}

// =====================================================================
// ALERT MONITOR TASK (runs every 100ms)
// =====================================================================
//
// Reads g_state, evaluates thresholds, raises alerts. The display
// task will react to alert_active by drawing the alert overlay.

static bool alert_monitor_cb(repeating_timer_t *rt) {
    (void)rt;

    int16_t cpu, ram, vram;
    bool valid;

    STATE_LOCK();
    valid = g_state.valid;
    cpu   = g_state.cpu_pct;
    ram   = g_state.ram_pct;
    vram  = g_state.vram_pct;
    STATE_UNLOCK();

    if (!valid) return true;

    bool new_alert = false;
    const char *reason = "";

    if (cpu  >= 0 && cpu  > CPU_THRESHOLD_PCT)  { new_alert = true; reason = "CPU";  }
    if (ram  >= 0 && ram  > RAM_THRESHOLD_PCT)  { new_alert = true; reason = "RAM";  }
    if (vram >= 0 && vram > VRAM_THRESHOLD_PCT) { new_alert = true; reason = "VRAM"; }

    bool was_active;
    {
        STATE_LOCK();
        was_active = g_state.alert_active;
        g_state.alert_active = new_alert;
        if (new_alert) {
            strncpy(g_state.alert_reason, reason, sizeof(g_state.alert_reason) - 1);
            g_state.alert_reason[sizeof(g_state.alert_reason) - 1] = '\0';
        } else {
            g_state.alert_reason[0] = '\0';
        }
        STATE_UNLOCK();
    }

    if (new_alert && !was_active) {
        printf("ALERT: %s threshold exceeded\n", reason);
    } else if (!new_alert && was_active) {
        printf("ALERT: cleared\n");
    }

    return true;
}

// =====================================================================
// DISPLAY TASK (runs every 50ms, stub for now)
// =====================================================================
//
// In the final version, this will issue SPI commands to the FPGA
// to update gauges, charts, and alert overlays. For now, it just
// emits a debug heartbeat every 1 second so we can verify it's
// actually running concurrently with serial RX.

static volatile uint32_t g_display_ticks = 0;

static bool display_cb(repeating_timer_t *rt) {
    (void)rt;
    g_display_ticks++;

    // Every 20 ticks (1 second), print a heartbeat with current state.
    if (g_display_ticks % DISPLAY_LOG_EVERY == 0) {
        int16_t cpu, gpu, ram;
        bool valid, alert;
        char reason[32];

        STATE_LOCK();
        valid  = g_state.valid;
        cpu    = g_state.cpu_pct;
        gpu    = g_state.gpu_pct;
        ram    = g_state.ram_pct;
        alert  = g_state.alert_active;
        strncpy(reason, g_state.alert_reason, sizeof(reason) - 1);
        reason[sizeof(reason) - 1] = '\0';
        STATE_UNLOCK();

        if (valid) {
            printf("DISPLAY tick=%lu cpu=%d gpu=%d ram=%d alert=%s%s%s\n",
                   (unsigned long)g_display_ticks,
                   cpu, gpu, ram,
                   alert ? "[" : "off",
                   alert ? reason : "",
                   alert ? "]" : "");
        }
    }

    return true;
}

// =====================================================================
// MAIN
// =====================================================================

int main(void) {
    stdio_init_all();
    if (cyw43_arch_init()) { /* continue without LED */ }

    for (int i = 0; i < 3; i++) {
        led_on();  sleep_ms(80);
        led_off(); sleep_ms(80);
    }

    // Initialize shared state.
    memset((void *)&g_state, 0, sizeof(g_state));
    g_state.cpu_pct = g_state.ram_pct = g_state.gpu_pct = SENTINEL_UNAVAIL;
    g_state.vram_pct = g_state.wifi_pct = g_state.wifi_dbm = SENTINEL_UNAVAIL;

    // Claim a hardware spinlock from the user-available pool.
    g_state_spinlock_num = spin_lock_claim_unused(true);
    g_state_spinlock = spin_lock_init(g_state_spinlock_num);

    // Start the two concurrent timer-driven tasks.
    static repeating_timer_t alert_timer;
    static repeating_timer_t display_timer;
    // Negative delay_ms = absolute period (next fire = last fire + period).
    add_repeating_timer_ms(-ALERT_PERIOD_MS,
                           alert_monitor_cb, NULL, &alert_timer);
    add_repeating_timer_ms(-DISPLAY_PERIOD_MS,
                           display_cb, NULL, &display_timer);

    sleep_ms(500);
    printf("READY pico_telemetry v3 (concurrent tasks)\n");
    printf("  Tasks: serial_rx (main loop), alert_monitor (%dms), display (%dms)\n",
           ALERT_PERIOD_MS, DISPLAY_PERIOD_MS);

    char buf[LINE_BUF_LEN];
    size_t idx = 0;

    while (true) {
        int c = getchar_timeout_us(1000);
        if (c == PICO_ERROR_TIMEOUT) continue;
        if (c < 0 || c > 127) continue;

        if (c == '\n' || c == '\r') {
            if (idx > 0) {
                buf[idx] = '\0';
                handle_line(buf, idx);
                idx = 0;
            }
        } else if (idx < LINE_BUF_LEN - 1) {
            buf[idx++] = (char)c;
        } else {
            idx = 0;
            printf("ERR line_too_long\n");
        }
    }
    return 0;
}