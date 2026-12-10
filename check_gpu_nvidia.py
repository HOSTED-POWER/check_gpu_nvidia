#!/usr/bin/env python3
"""
Nagios-compatible GPU monitoring plugin using nvidia-smi.
Supports local and remote (SSH) monitoring.
"""

import argparse
import subprocess
import sys
import json
import re
from pathlib import Path
from dataclasses import dataclass
from typing import Optional, List, Tuple
from enum import IntEnum


class NagiosStatus(IntEnum):
    OK = 0
    WARNING = 1
    CRITICAL = 2
    UNKNOWN = 3


@dataclass
class GPUInfo:
    index: int
    name: str
    driver_version: str
    memory_total: int  # MiB
    memory_used: int   # MiB
    memory_free: int   # MiB
    temperature: Optional[float]  # Celsius
    power_draw: Optional[float]  # Watts
    power_limit: Optional[float]  # Watts
    utilization_gpu: Optional[int]  # Percent
    utilization_memory: Optional[int]  # Percent
    fan_speed: Optional[int]  # Percent
    temp_headroom: Optional[float] = None  # Celsius left before max operating temperature

    @property
    def memory_usage_percent(self) -> float:
        return (self.memory_used / self.memory_total * 100) if self.memory_total > 0 else 0

    @property
    def power_usage_percent(self) -> Optional[float]:
        if self.power_limit and self.power_limit > 0 and self.power_draw is not None:
            return (self.power_draw / self.power_limit * 100)
        return None


def parse_nvidia_smi_output(output: str) -> List[GPUInfo]:
    """Parse nvidia-smi --query-gpu output (CSV format)."""
    gpus = []
    lines = output.strip().split('\n')
    
    # Skip header line if present (when not using noheader)
    start_idx = 1 if lines and 'index' in lines[0].lower() else 0
    
    for i, line in enumerate(lines[start_idx:], start_idx):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split(',')]
        try:
            gpu = GPUInfo(
                index=int(parts[0]),
                name=parts[1],
                driver_version=parts[2],
                memory_total=int(parts[3].replace(' MiB', '')),
                memory_used=int(parts[4].replace(' MiB', '')),
                memory_free=int(parts[5].replace(' MiB', '')),
                temperature=float(parts[6]) if parts[6] not in ('[Not Supported]', '[N/A]') else None,
                power_draw=float(parts[7].replace(' W', '')) if parts[7] not in ('[Not Supported]', '[N/A]') else None,
                power_limit=float(parts[8].replace(' W', '')) if parts[8] not in ('[Not Supported]', '[N/A]') else None,
                utilization_gpu=int(parts[9].replace(' %', '')) if parts[9] not in ('[Not Supported]', '[N/A]') else None,
                utilization_memory=int(parts[10].replace(' %', '')) if parts[10] not in ('[Not Supported]', '[N/A]') else None,
                fan_speed=int(parts[11].replace(' %', '')) if len(parts) > 11 and parts[11] not in ('[Not Supported]', '[N/A]') else None,
                temp_headroom=float(parts[12]) if len(parts) > 12 and parts[12] not in ('[Not Supported]', '[N/A]') else None,
            )
            gpus.append(gpu)
        except (ValueError, IndexError):
            # A field nvidia-smi could not read ([Unknown Error], ...) means the
            # GPU is unhealthy: never drop it and report the remaining GPUs as OK.
            raise RuntimeError(f"cannot read GPU telemetry: {line}")

    return gpus


def nvidia_gpus_on_pci_bus() -> int:
    """Count the NVIDIA display/3D controllers that sysfs exposes."""
    count = 0
    for vendor_path in Path("/sys/bus/pci/devices").glob("*/vendor"):
        try:
            class_path = vendor_path.with_name("class")
            if (
                vendor_path.read_text().strip().lower() == "0x10de"
                and class_path.read_text().strip().lower().startswith("0x03")
            ):
                count += 1
        except OSError:
            continue
    return count


# Degrees left before the GPU's own maximum operating temperature (T.Limit).
HEADROOM_FIELD = "temperature.gpu.tlimit"


def run_nvidia_smi(timeout: int = 30, headroom: bool = True) -> str:
    """Run nvidia-smi locally."""
    query = (
        "index,name,driver_version,memory.total,memory.used,memory.free,"
        "temperature.gpu,power.draw,power.limit,utilization.gpu,utilization.memory,fan.speed"
    )
    if headroom:
        query += "," + HEADROOM_FIELD
    cmd = ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"]
    
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or "no diagnostic output"
            # Drivers that predate the headroom field reject the whole query.
            if headroom and HEADROOM_FIELD in detail and "not a valid field" in detail.lower():
                return run_nvidia_smi(timeout, headroom=False)
            raise RuntimeError(
                f"nvidia-smi failed (exit {result.returncode}): {detail}"
            )
        return result.stdout
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"nvidia-smi timed out after {timeout}s")
    except FileNotFoundError:
        raise RuntimeError("nvidia-smi not found. Is NVIDIA driver installed?")


def evaluate_thresholds(gpus: List[GPUInfo], warn_mem: int, crit_mem: int,
                        warn_temp: int, crit_temp: int,
                        warn_power: int, crit_power: int,
                        warn_util: int, crit_util: int,
                        warn_headroom: Optional[float] = None,
                        crit_headroom: Optional[float] = None) -> Tuple[NagiosStatus, List[str]]:
    """Evaluate all GPUs against thresholds. Returns (worst_status, messages)."""
    worst_status = NagiosStatus.OK
    messages = []
    
    for gpu in gpus:
        gpu_msgs = []
        gpu_status = NagiosStatus.OK
        
        # Memory usage
        mem_pct = gpu.memory_usage_percent
        if mem_pct >= crit_mem:
            gpu_status = max(gpu_status, NagiosStatus.CRITICAL)
            gpu_msgs.append(f"GPU {gpu.index} memory CRITICAL: {mem_pct:.1f}% ({gpu.memory_used}/{gpu.memory_total} MiB)")
        elif mem_pct >= warn_mem:
            gpu_status = max(gpu_status, NagiosStatus.WARNING)
            gpu_msgs.append(f"GPU {gpu.index} memory WARNING: {mem_pct:.1f}% ({gpu.memory_used}/{gpu.memory_total} MiB)")
        else:
            gpu_msgs.append(f"GPU {gpu.index} memory OK: {mem_pct:.1f}% ({gpu.memory_used}/{gpu.memory_total} MiB)")
        
        # Temperature
        if gpu.temperature is not None:
            if gpu.temperature >= crit_temp:
                gpu_status = max(gpu_status, NagiosStatus.CRITICAL)
                gpu_msgs.append(f"GPU {gpu.index} temp CRITICAL: {gpu.temperature}°C")
            elif gpu.temperature >= warn_temp:
                gpu_status = max(gpu_status, NagiosStatus.WARNING)
                gpu_msgs.append(f"GPU {gpu.index} temp WARNING: {gpu.temperature}°C")
            else:
                gpu_msgs.append(f"GPU {gpu.index} temp OK: {gpu.temperature}°C")
        
        # Power usage
        if gpu.power_usage_percent is not None:
            power_pct = gpu.power_usage_percent
            if power_pct >= crit_power:
                gpu_status = max(gpu_status, NagiosStatus.CRITICAL)
                gpu_msgs.append(f"GPU {gpu.index} power CRITICAL: {power_pct:.1f}% ({gpu.power_draw:.1f}/{gpu.power_limit:.1f} W)")
            elif power_pct >= warn_power:
                gpu_status = max(gpu_status, NagiosStatus.WARNING)
                gpu_msgs.append(f"GPU {gpu.index} power WARNING: {power_pct:.1f}% ({gpu.power_draw:.1f}/{gpu.power_limit:.1f} W)")
            else:
                gpu_msgs.append(f"GPU {gpu.index} power OK: {power_pct:.1f}% ({gpu.power_draw:.1f}/{gpu.power_limit:.1f} W)")
        
        # GPU utilization
        if gpu.utilization_gpu is not None:
            if gpu.utilization_gpu >= crit_util:
                gpu_status = max(gpu_status, NagiosStatus.CRITICAL)
                gpu_msgs.append(f"GPU {gpu.index} utilization CRITICAL: {gpu.utilization_gpu}%")
            elif gpu.utilization_gpu >= warn_util:
                gpu_status = max(gpu_status, NagiosStatus.WARNING)
                gpu_msgs.append(f"GPU {gpu.index} utilization WARNING: {gpu.utilization_gpu}%")
            else:
                gpu_msgs.append(f"GPU {gpu.index} utilization OK: {gpu.utilization_gpu}%")
        
        # Thermal headroom: alerts when the GPU has this many degrees or fewer left
        # before its own maximum operating temperature (lower is worse).
        if gpu.temp_headroom is not None:
            left = f"{gpu.temp_headroom:.0f}°C below its maximum temperature ({gpu.temperature}°C now)"
            if crit_headroom is not None and gpu.temp_headroom <= crit_headroom:
                gpu_status = max(gpu_status, NagiosStatus.CRITICAL)
                gpu_msgs.append(f"GPU {gpu.index} thermal headroom CRITICAL: {left}")
            elif warn_headroom is not None and gpu.temp_headroom <= warn_headroom:
                gpu_status = max(gpu_status, NagiosStatus.WARNING)
                gpu_msgs.append(f"GPU {gpu.index} thermal headroom WARNING: {left}")
            else:
                gpu_msgs.append(f"GPU {gpu.index} thermal headroom OK: {left}")

        worst_status = max(worst_status, gpu_status)
        messages.extend(gpu_msgs)
    
    return worst_status, messages


def describe_gpu(gpu: GPUInfo) -> str:
    """One readable line with the current readings of a GPU."""
    parts = []
    if gpu.temperature is not None:
        headroom = f" ({gpu.temp_headroom:.0f}°C headroom)" if gpu.temp_headroom is not None else ""
        parts.append(f"{gpu.temperature:.0f}°C{headroom}")
    if gpu.fan_speed is not None:
        parts.append(f"fan {gpu.fan_speed}%")
    if gpu.power_draw is not None:
        limit = f"/{gpu.power_limit:.0f}" if gpu.power_limit else ""
        parts.append(f"power {gpu.power_draw:.0f}{limit} W")
    if gpu.utilization_gpu is not None:
        parts.append(f"util {gpu.utilization_gpu}%")
    parts.append(f"memory {gpu.memory_used}/{gpu.memory_total} MiB ({gpu.memory_usage_percent:.1f}%)")
    parts.append(f"driver {gpu.driver_version}")
    return f"GPU {gpu.index} {gpu.name}: " + ", ".join(parts)


def build_perfdata(gpus: List[GPUInfo]) -> str:
    """Build Nagios perfdata string."""
    perfdata_parts = []
    for gpu in gpus:
        prefix = f"gpu{gpu.index}"
        perfdata_parts.append(f"{prefix}_mem_used={gpu.memory_used}MiB;;;0;{gpu.memory_total}")
        perfdata_parts.append(f"{prefix}_mem_pct={gpu.memory_usage_percent:.1f}%;;;0;100")
        if gpu.temperature is not None:
            perfdata_parts.append(f"{prefix}_temp={gpu.temperature}C;;;0;")
        if gpu.temp_headroom is not None:
            perfdata_parts.append(f"{prefix}_temp_headroom={gpu.temp_headroom}C;;;;")
        if gpu.power_draw is not None:
            perfdata_parts.append(f"{prefix}_power={gpu.power_draw:.1f}W;;;0;{gpu.power_limit or ''}")
        if gpu.power_usage_percent is not None:
            perfdata_parts.append(f"{prefix}_power_pct={gpu.power_usage_percent:.1f}%;;;0;100")
        if gpu.utilization_gpu is not None:
            perfdata_parts.append(f"{prefix}_util={gpu.utilization_gpu}%;;;0;100")
        if gpu.utilization_memory is not None:
            perfdata_parts.append(f"{prefix}_mem_util={gpu.utilization_memory}%;;;0;100")
        if gpu.fan_speed is not None:
            perfdata_parts.append(f"{prefix}_fan={gpu.fan_speed}%;;;0;100")
    return " ".join(perfdata_parts)


def main():
    parser = argparse.ArgumentParser(
        description="Nagios plugin to monitor NVIDIA GPU stats via nvidia-smi",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Local check with defaults (NCPA executes this on monitored host)
  %(prog)s
  
  # Custom thresholds
  %(prog)s --warn-mem 80 --crit-mem 95 --warn-temp 80 --crit-temp 90

  # Never alert on memory (e.g. vLLM preallocates VRAM); 0 disables a threshold
  %(prog)s --warn-mem 0 --crit-mem 0
  
  # Output JSON for programmatic use
  %(prog)s --json
  
NCPA Configuration (on GPU host):
  # In ncpa.cfg [plugins] section:
  check_gpu = /usr/local/nagios/libexec/check_gpu_nvidia.py --warn-mem 80 --crit-mem 95

Nagios Server (check_ncpa):
  check_ncpa -H <gpu-host> -t <token> -M check_gpu
        """
    )
    
    # Connection options (kept for backward compat but ignored for NCPA local execution)
    parser.add_argument("-H", "--hostname", help="(Deprecated) Remote hostname - use NCPA local execution instead")
    parser.add_argument("-u", "--ssh-user", help="(Deprecated) SSH username")
    parser.add_argument("-i", "--ssh-key", help="(Deprecated) SSH private key path")
    parser.add_argument("-t", "--timeout", type=int, default=30, help="Command timeout (default: 30s)")
    
    # Threshold options (percentages); 0 disables alerting on that metric
    # (it stays in the perfdata), e.g. memory on hosts that preallocate VRAM
    parser.add_argument("--warn-mem", type=int, default=80, help="Warning threshold for memory usage %% (default: 80)")
    parser.add_argument("--crit-mem", type=int, default=95, help="Critical threshold for memory usage %% (default: 95)")
    parser.add_argument("--warn-temp", type=int, default=80, help="Warning threshold for temperature °C (default: 80)")
    parser.add_argument("--crit-temp", type=int, default=90, help="Critical threshold for temperature °C (default: 90)")
    parser.add_argument("--warn-power", type=int, default=85, help="Warning threshold for power usage %% (default: 85)")
    parser.add_argument("--crit-power", type=int, default=95, help="Critical threshold for power usage %% (default: 95)")
    parser.add_argument("--warn-util", type=int, default=90, help="Warning threshold for GPU utilization %% (default: 90)")
    parser.add_argument("--crit-util", type=int, default=98, help="Critical threshold for GPU utilization %% (default: 98)")
    # Thermal headroom (°C left before the GPU's max operating temperature); off unless given.
    # Better than --warn-temp/--crit-temp on GPUs that regulate themselves close to their limit.
    parser.add_argument("--warn-headroom", type=float, help="Warning when thermal headroom is at or below this many °C (e.g. 0)")
    parser.add_argument("--crit-headroom", type=float, help="Critical when thermal headroom is at or below this many °C (e.g. -3)")
    
    # Output options
    parser.add_argument("--json", action="store_true", help="Output JSON instead of Nagios format")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    
    args = parser.parse_args()
    for name in ("warn_mem", "crit_mem", "warn_temp", "crit_temp",
                 "warn_power", "crit_power", "warn_util", "crit_util"):
        if getattr(args, name) == 0:
            setattr(args, name, float("inf"))

    try:
        pci_gpus = nvidia_gpus_on_pci_bus()
        if not pci_gpus:
            print("CRITICAL: NVIDIA GPU not detected on PCI bus")
            sys.exit(NagiosStatus.CRITICAL)

        # Run nvidia-smi locally (NCPA executes this on the monitored host)
        output = run_nvidia_smi(timeout=args.timeout)
        
        # NVIDIA replaces numeric telemetry with this marker when the GPU has
        # entered a fatal state. Classify it before parsing numeric CSV fields.
        if "gpu requires reset" in output.lower() or "reset required" in output.lower():
            if args.json:
                print(json.dumps({"host": "localhost", "status": "critical", "reason": "gpu_requires_reset"}))
            else:
                print("CRITICAL: NVIDIA GPU requires reset")
            sys.exit(NagiosStatus.CRITICAL)

        # Parse GPU info
        gpus = parse_nvidia_smi_output(output)
        
        if len(gpus) < pci_gpus:
            print(f"CRITICAL: nvidia-smi sees {len(gpus)} of the {pci_gpus} NVIDIA GPU(s) on the PCI bus")
            sys.exit(NagiosStatus.CRITICAL)
        
        if args.json:
            # JSON output for programmatic use
            result = {
                "host": "localhost",
                "driver_version": gpus[0].driver_version if gpus else "unknown",
                "gpu_count": len(gpus),
                "gpus": [
                    {
                        "index": g.index,
                        "name": g.name,
                        "driver_version": g.driver_version,
                        "memory_total_mib": g.memory_total,
                        "memory_used_mib": g.memory_used,
                        "memory_free_mib": g.memory_free,
                        "memory_usage_percent": round(g.memory_usage_percent, 1),
                        "temperature_c": g.temperature,
                        "power_draw_w": g.power_draw,
                        "power_limit_w": g.power_limit,
                        "power_usage_percent": round(g.power_usage_percent, 1) if g.power_usage_percent else None,
                        "utilization_gpu_percent": g.utilization_gpu,
                        "utilization_memory_percent": g.utilization_memory,
                        "fan_speed_percent": g.fan_speed,
                    }
                    for g in gpus
                ]
            }
            print(json.dumps(result, indent=2))
            sys.exit(NagiosStatus.OK)
        
        # Evaluate thresholds
        status, messages = evaluate_thresholds(
            gpus, args.warn_mem, args.crit_mem,
            args.warn_temp, args.crit_temp,
            args.warn_power, args.crit_power,
            args.warn_util, args.crit_util,
            args.warn_headroom, args.crit_headroom,
        )
        
        # Build output
        status_str = status.name
        details = "; ".join(describe_gpu(g) for g in gpus)
        summary = f"GPU {status_str} - {details} | {build_perfdata(gpus)}"
        
        print(summary)
        if args.verbose or status != NagiosStatus.OK:
            for msg in messages:
                print(f"  {msg}")
        
        sys.exit(status)
        
    except RuntimeError as e:
        # The GPU is on the PCI bus, so a driver that cannot report on it
        # (not loaded, GPU lost, nvidia-smi hanging) means the GPU is unusable.
        print(f"CRITICAL: {e}")
        sys.exit(NagiosStatus.CRITICAL)
    except Exception as e:
        print(f"UNKNOWN: Unexpected error: {e}")
        sys.exit(NagiosStatus.UNKNOWN)


if __name__ == "__main__":
    main()