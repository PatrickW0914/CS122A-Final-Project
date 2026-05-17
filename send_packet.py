"""
send_packet.py - send a single test packet to the Pico and print the response.

Usage:
    py send_packet.py                            # send default test packet
    py send_packet.py cpu=95                     # override CPU value (triggers alert)
    py send_packet.py cpu=50 ram=95 vram=98      # override several
    py send_packet.py --raw '{"ts":1,...}'       # send arbitrary raw JSON
    py send_packet.py --port COM5                # specify port
    py send_packet.py --listen 5                 # listen for 5 seconds afterward
                                                 # to see DISPLAY heartbeats / alerts
"""

import argparse
import json
import sys
import time

import serial
import serial.tools.list_ports

PICO_VID = "2E8A"

def find_pico():
    for p in serial.tools.list_ports.comports():
        if PICO_VID in (p.hwid or "").upper():
            return p.device
    return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("overrides", nargs="*",
                    help="key=value pairs to override (e.g. cpu=95)")
    ap.add_argument("--raw", help="Send a raw JSON string instead of building one")
    ap.add_argument("--port", help="COM port (auto-detect if omitted)")
    ap.add_argument("--listen", type=float, default=1.5,
                    help="Seconds to listen for responses (default 1.5)")
    args = ap.parse_args()

    port = args.port or find_pico()
    if port is None:
        print("Pico not found", file=sys.stderr)
        sys.exit(1)

    # Build the packet
    if args.raw:
        packet = args.raw.strip() + "\n"
    else:
        # Default values
        pkt = {
            "ts": int(time.time()),
            "cpu_pct": 25.0,
            "ram_pct": 60.0,
            "gpu_pct": 10,
            "vram_pct": 30.0,
            "wifi_pct": None,
            "wifi_dbm": None,
        }
        # Apply overrides like cpu=95
        for ov in args.overrides:
            if "=" not in ov:
                print(f"bad override: {ov}", file=sys.stderr); continue
            k, v = ov.split("=", 1)
            key = f"{k}_pct" if k in ("cpu", "ram", "gpu", "vram", "wifi") else k
            try:
                pkt[key] = None if v.lower() == "null" else float(v)
            except ValueError:
                print(f"bad value: {v}", file=sys.stderr); continue
        packet = json.dumps(pkt, separators=(",", ":")) + "\n"

    print(f">>> {packet.strip()}")
    s = serial.Serial(port, 115200, timeout=0.1)
    s.write(packet.encode())

    # Read whatever the Pico says for the listen window
    deadline = time.monotonic() + args.listen
    while time.monotonic() < deadline:
        line = s.readline()
        if line:
            print(f"<<< {line.decode(errors='replace').strip()}")

    s.close()

if __name__ == "__main__":
    main()