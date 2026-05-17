"""
Laptop System Monitor - Telemetry Sender (v4: parser-aware verification)

Captures CPU, GPU, VRAM, RAM, and WiFi metrics once per second
and sends them as JSON over USB Serial to the Raspberry Pi Pico 2 W.

The Pico now parses each packet and echoes a summary like:
    OK ts=1747200000 cpu=12 ram=78 gpu=4 vram=18 wifi=87 dbm=-57 pkts=42
or on failure:
    ERR parse_failed: <reason> (errs=N)

This script reads those summaries, parses them, and verifies that
the Pico's parsed values match what we sent (after rounding/null-mapping).

Usage:
    py telemetry.py                  # auto-detect Pico, verify parsing
    py telemetry.py --port COM5      # specify port manually
    py telemetry.py --no-verify      # send only
    py telemetry.py --dry-run        # print JSON to console (no serial)
    py telemetry.py --quiet          # suppress per-packet output
    py telemetry.py --gpu-debug      # verbose GPU error logging
"""

import argparse
import json
import math
import re
import subprocess
import sys
import threading
import time
from queue import Queue, Empty

import psutil
import serial
import serial.tools.list_ports
from pynvml import (
    nvmlInit, nvmlShutdown,
    nvmlDeviceGetHandleByIndex, nvmlDeviceGetName,
    nvmlDeviceGetUtilizationRates, nvmlDeviceGetMemoryInfo,
    NVMLError,
)

# ----- Configuration -----
PICO_VID = "2E8A"
SAMPLE_INTERVAL = 1.0
DEFAULT_BAUD = 115200
SENTINEL_UNAVAIL = -1   # matches firmware's SENTINEL_UNAVAIL


# ----- GPU Monitor -----

class GpuMonitor:
    """NVML wrapper that survives Optimus dGPU sleep."""

    def __init__(self, debug=False):
        self.debug = debug
        self.handle = None
        self.name = None
        self.initialized = False
        self.last_error_logged = None
        self._init()

    def _init(self):
        try:
            nvmlInit()
            self.handle = nvmlDeviceGetHandleByIndex(0)
            name = nvmlDeviceGetName(self.handle)
            if isinstance(name, bytes):
                name = name.decode()
            self.name = name
            self.initialized = True
            if self.debug:
                print(f"[gpu] (re)initialized: {self.name}", file=sys.stderr)
            return True
        except NVMLError as e:
            self.handle = None
            self.initialized = False
            if self.debug:
                print(f"[gpu] init failed: {e}", file=sys.stderr)
            return False

    def _shutdown_quiet(self):
        try:
            nvmlShutdown()
        except NVMLError:
            pass
        self.handle = None
        self.initialized = False

    def sample(self):
        if not self.initialized:
            if not self._init():
                return None, None
        try:
            util = nvmlDeviceGetUtilizationRates(self.handle)
            mem = nvmlDeviceGetMemoryInfo(self.handle)
            return util.gpu, round(mem.used / mem.total * 100, 1)
        except NVMLError as e:
            err_str = str(e)
            if err_str != self.last_error_logged:
                print(f"[gpu] sampling failed: {err_str} "
                      f"(GPU may be asleep; will retry)",
                      file=sys.stderr)
                self.last_error_logged = err_str
            self._shutdown_quiet()
            return None, None

    def close(self):
        self._shutdown_quiet()


# ----- Helpers -----

def find_pico_port():
    for p in serial.tools.list_ports.comports():
        if PICO_VID in (p.hwid or "").upper():
            return p.device
    return None


def read_wifi_signal():
    try:
        result = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True, text=True, timeout=3
        )
    except Exception:
        return None

    signal_pct = None
    for line in result.stdout.splitlines():
        stripped = line.strip()
        m = re.match(r"^Signal\s*:\s*(\d+)%", stripped)
        if m:
            signal_pct = int(m.group(1))
            break

    if signal_pct is None:
        return None

    return {
        "signal_pct": signal_pct,
        "rssi_dbm": round(-100 + (signal_pct / 2), 1),
    }


def sample_metrics(gpu_monitor):
    cpu_pct = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()
    gpu_pct, vram_pct = gpu_monitor.sample()

    sample = {
        "ts": int(time.time()),
        "cpu_pct": round(cpu_pct, 1),
        "ram_pct": round(ram.percent, 1),
        "gpu_pct": gpu_pct,
        "vram_pct": vram_pct,
    }

    wifi = read_wifi_signal()
    if wifi:
        sample["wifi_pct"] = wifi["signal_pct"]
        sample["wifi_dbm"] = wifi["rssi_dbm"]
    else:
        sample["wifi_pct"] = None
        sample["wifi_dbm"] = None

    return sample


def reader_thread(ser, rx_queue, stop_event):
    """Read newline-terminated lines from serial, push to queue."""
    buf = bytearray()
    while not stop_event.is_set():
        try:
            chunk = ser.read(64)
        except serial.SerialException:
            break
        if not chunk:
            continue
        buf.extend(chunk)
        while b"\n" in buf:
            line, _, rest = buf.partition(b"\n")
            buf = bytearray(rest)
            text = line.decode("utf-8", errors="replace").strip("\r\n ")
            if text:
                rx_queue.put(text)


# ----- Pico echo parser -----

# Matches lines like:
#   OK ts=1747200000 cpu=12 ram=78 gpu=4 vram=18 wifi=-1 dbm=-1 pkts=42
_OK_RE = re.compile(
    r"OK\s+ts=(\d+)\s+cpu=(-?\d+)\s+ram=(-?\d+)\s+gpu=(-?\d+)\s+"
    r"vram=(-?\d+)\s+wifi=(-?\d+)\s+dbm=(-?\d+)\s+pkts=(\d+)"
)

def parse_pico_ok(line):
    """Parse an OK status line from the Pico. Returns dict or None."""
    m = _OK_RE.match(line)
    if not m:
        return None
    return {
        "ts":       int(m.group(1)),
        "cpu_pct":  int(m.group(2)),
        "ram_pct":  int(m.group(3)),
        "gpu_pct":  int(m.group(4)),
        "vram_pct": int(m.group(5)),
        "wifi_pct": int(m.group(6)),
        "wifi_dbm": int(m.group(7)),
        "pkts":     int(m.group(8)),
    }


def expected_from_sent(sample):
    """
    Compute what the Pico *should* report after parsing our packet.
    The Pico rounds floats to int16 (round half away from zero) and
    maps null → -1 (SENTINEL_UNAVAIL).

    NOTE: Python's built-in round() uses banker's rounding (half to
    even), which disagrees with the Pico's C-style rounding on .5
    values. We reimplement the Pico's rule here so verification works.
    """
    def to_pico(v):
        if v is None:
            return SENTINEL_UNAVAIL
        # Match firmware: (int)(n + 0.5) for n >= 0, (int)(n - 0.5) for n < 0
        if v >= 0:
            return math.floor(v + 0.5)
        else:
            return math.ceil(v - 0.5)

    return {
        "ts":       sample["ts"],
        "cpu_pct":  to_pico(sample["cpu_pct"]),
        "ram_pct":  to_pico(sample["ram_pct"]),
        "gpu_pct":  to_pico(sample["gpu_pct"]),
        "vram_pct": to_pico(sample["vram_pct"]),
        "wifi_pct": to_pico(sample["wifi_pct"]),
        "wifi_dbm": to_pico(sample["wifi_dbm"]),
    }


def compare_parsed(expected, got):
    """Return list of field names that disagree."""
    diffs = []
    for k in ("ts", "cpu_pct", "ram_pct", "gpu_pct",
              "vram_pct", "wifi_pct", "wifi_dbm"):
        if expected[k] != got[k]:
            diffs.append(f"{k}({expected[k]}!={got[k]})")
    return diffs


def main():
    parser = argparse.ArgumentParser(description="Laptop telemetry sender")
    parser.add_argument("--port", help="COM port (auto-detected if omitted)")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--interval", type=float, default=SAMPLE_INTERVAL)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--gpu-debug", action="store_true")
    args = parser.parse_args()

    verify = not args.no_verify and not args.dry_run

    gpu = GpuMonitor(debug=args.gpu_debug)
    if gpu.initialized:
        print(f"[init] GPU detected: {gpu.name}", file=sys.stderr)
    else:
        print("[init] No GPU available; GPU metrics will be null.",
              file=sys.stderr)

    psutil.cpu_percent(interval=None)
    time.sleep(0.1)

    ser = None
    rx_queue = Queue()
    stop_event = threading.Event()
    reader = None

    if not args.dry_run:
        port = args.port or find_pico_port()
        if port is None:
            print("[error] Pico not found. Plug it in or use --port COMx.",
                  file=sys.stderr)
            sys.exit(1)

        try:
            ser = serial.Serial(port, args.baud, timeout=0.1)
        except serial.SerialException as e:
            print(f"[error] Could not open {port}: {e}", file=sys.stderr)
            sys.exit(1)

        print(f"[init] Opened {port} @ {args.baud} baud", file=sys.stderr)

        if verify:
            reader = threading.Thread(
                target=reader_thread,
                args=(ser, rx_queue, stop_event),
                daemon=True,
            )
            reader.start()
            print("[init] Echo reader thread started", file=sys.stderr)

            time.sleep(0.3)
            while not rx_queue.empty():
                try:
                    msg = rx_queue.get_nowait()
                    print(f"[pico] {msg}", file=sys.stderr)
                except Empty:
                    break

    print("[run] Streaming telemetry. Press Ctrl+C to stop.", file=sys.stderr)

    sent = 0
    ok_count = 0
    err_count = 0
    missing = 0
    mismatches = 0

    try:
        next_tick = time.monotonic()
        while True:
            sample = sample_metrics(gpu)
            packet = json.dumps(sample, separators=(",", ":")) + "\n"

            if args.dry_run:
                print(packet, end="")
            else:
                try:
                    ser.write(packet.encode("utf-8"))
                    sent += 1
                except serial.SerialException as e:
                    print(f"[error] Serial write failed: {e}", file=sys.stderr)
                    break

                if verify:
                    expected = expected_from_sent(sample)
                    deadline = time.monotonic() + 0.5
                    got_response = False

                    while time.monotonic() < deadline:
                        try:
                            msg = rx_queue.get(timeout=0.05)
                        except Empty:
                            continue

                        if msg.startswith("OK "):
                            parsed = parse_pico_ok(msg)
                            if parsed is None:
                                # Unparseable OK line — log raw
                                print(f"[pico?] {msg}", file=sys.stderr)
                                continue

                            got_response = True
                            ok_count += 1
                            diffs = compare_parsed(expected, parsed)
                            if diffs:
                                mismatches += 1

                            if not args.quiet:
                                gpu_disp = (f"{sample['gpu_pct']}%"
                                            if sample['gpu_pct'] is not None
                                            else "slp")
                                if diffs:
                                    print(f"#{sent:04d} MISMATCH: {', '.join(diffs)}",
                                          file=sys.stderr)
                                else:
                                    print(f"#{sent:04d} OK "
                                          f"cpu={sample['cpu_pct']}% "
                                          f"gpu={gpu_disp} "
                                          f"ram={sample['ram_pct']}% "
                                          f"pico_pkts={parsed['pkts']}",
                                          file=sys.stderr)
                            break

                        elif msg.startswith("ERR"):
                            got_response = True
                            err_count += 1
                            print(f"#{sent:04d} PICO_ERR: {msg}",
                                  file=sys.stderr)
                            break

                        else:
                            # Banner ("READY") or unrecognized line
                            print(f"[pico] {msg}", file=sys.stderr)

                    if not got_response:
                        missing += 1
                        if not args.quiet:
                            print(f"#{sent:04d} no response within deadline",
                                  file=sys.stderr)

            next_tick += args.interval
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                next_tick = time.monotonic()

    except KeyboardInterrupt:
        print("\n[exit] Stopped by user.", file=sys.stderr)
    finally:
        if verify:
            print(f"[stats] sent={sent} ok={ok_count} pico_err={err_count} "
                  f"missing={missing} mismatched={mismatches}",
                  file=sys.stderr)
        stop_event.set()
        if reader is not None:
            reader.join(timeout=1.0)
        if ser is not None:
            ser.close()
        gpu.close()


if __name__ == "__main__":
    main()