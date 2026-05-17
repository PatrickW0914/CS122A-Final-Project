import sys

print(f"Python version: {sys.version}")
print(f"Python executable: {sys.executable}")
print("-" * 50)

# Check psutil
try:
    import psutil
    print(f"✓ psutil {psutil.__version__}")
    print(f"  CPU: {psutil.cpu_percent(interval=0.5)}%")
    print(f"  RAM: {psutil.virtual_memory().percent}%")
except ImportError:
    print("✗ psutil NOT installed — run: pip install psutil")
except Exception as e:
    print(f"✗ psutil installed but errored: {e}")

# Check pynvml
try:
    from pynvml import (
        nvmlInit, nvmlDeviceGetHandleByIndex, nvmlDeviceGetName,
        nvmlDeviceGetUtilizationRates, nvmlDeviceGetMemoryInfo, nvmlShutdown
    )
    nvmlInit()
    h = nvmlDeviceGetHandleByIndex(0)
    name = nvmlDeviceGetName(h)
    if isinstance(name, bytes):
        name = name.decode()
    util = nvmlDeviceGetUtilizationRates(h)
    mem = nvmlDeviceGetMemoryInfo(h)
    print(f"✓ pynvml working")
    print(f"  GPU: {name}")
    print(f"  GPU util: {util.gpu}%")
    print(f"  VRAM: {mem.used / mem.total * 100:.1f}%")
    nvmlShutdown()
except ImportError:
    print("✗ pynvml NOT installed — run: pip install pynvml")
except Exception as e:
    print(f"✗ pynvml installed but errored: {e}")
    print("  (Is the NVIDIA driver installed and the GPU present?)")

# Check pyserial
try:
    import serial
    import serial.tools.list_ports
    print(f"✓ pyserial {serial.__version__}")
    ports = list(serial.tools.list_ports.comports())
    if ports:
        print(f"  COM ports detected ({len(ports)}):")
        for p in ports:
            pico_marker = "  ← looks like Pico" if "2E8A" in (p.hwid or "").upper() else ""
            print(f"    {p.device}: {p.description}{pico_marker}")
    else:
        print("  No COM ports found (Pico not plugged in yet — that's OK for now)")
except ImportError:
    print("✗ pyserial NOT installed — run: pip install pyserial")
except Exception as e:
    print(f"✗ pyserial installed but errored: {e}")

# Check netsh for WiFi
import subprocess
try:
    result = subprocess.run(
        ["netsh", "wlan", "show", "interfaces"],
        capture_output=True, text=True, timeout=5
    )
    if "Signal" in result.stdout:
        for line in result.stdout.splitlines():
            if "Signal" in line or "SSID" in line and "BSSID" not in line:
                print(f"✓ WiFi via netsh: {line.strip()}")
    else:
        print("? netsh ran but no WiFi info (disconnected? or wired only?)")
except Exception as e:
    print(f"✗ netsh failed: {e}")

print("-" * 50)
print("Done.")