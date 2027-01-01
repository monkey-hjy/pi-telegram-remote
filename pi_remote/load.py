"""Read only aggregate host counters. No process inspection or external commands."""

import math
import os
import shutil
import sys


def _cpu_times():
    with open("/proc/stat", encoding="ascii") as f:
        fields = f.readline().split()
    if len(fields) < 5 or fields[0] != "cpu":
        return None
    # guest and guest_nice are already included in user and nice.
    ticks = [int(n) for n in fields[1:9]]
    if min(ticks) < 0:
        return None
    idle = ticks[3] + (ticks[4] if len(ticks) > 4 else 0)
    return sum(ticks), idle


def _meminfo():
    values = {}
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            key, _, raw = line.partition(":")
            if key not in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                continue
            parts = raw.split()
            if len(parts) == 2 and parts[1] == "kB" and parts[0].isdigit():
                values[key] = int(parts[0]) * 1024
    return values


def _size(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if n < 1024 or unit == "PiB":
            return f"{n:.1f} {unit}" if n else "0 B"
        n /= 1024


def _space(total, available):
    if not total or total < 0:
        return "不可用"
    if available is None or not 0 <= available <= total:
        return f"余量不可用 / 共 {_size(total)}"
    return f"可用 {_size(available)} / 共 {_size(total)}"


class HostLoad:
    """One CPU delta per pair of successive samples, never a blocking sleep."""

    def __init__(self):
        self._previous = None

    def _cpu(self):
        previous = self._previous
        self._previous = None
        if sys.platform.startswith("linux"):
            try:
                self._previous = _cpu_times()
            except (OSError, ValueError):
                pass
        if previous and self._previous:
            total = self._previous[0] - previous[0]
            idle = self._previous[1] - previous[1]
            if total > 0 and 0 <= idle <= total:
                return f"{100 * (total - idle) / total:.1f}%"
        return "不可用"

    def sample(self):
        cpu = self._cpu()
        load = disk = "不可用"
        try:
            avg = os.getloadavg()
            if len(avg) == 3 and all(math.isfinite(n) and n >= 0 for n in avg):
                load = " / ".join(f"{n:.2f}" for n in avg)
        except (AttributeError, OSError):
            pass

        mem = {}
        try:
            if sys.platform.startswith("linux"):
                mem = _meminfo()
            else:
                # macOS may expose the total but not an equivalent to MemAvailable.
                pages = os.sysconf("SC_PHYS_PAGES")
                size = os.sysconf("SC_PAGE_SIZE")
                if pages > 0 and size > 0:
                    mem["MemTotal"] = pages * size
        except (AttributeError, OSError, ValueError):
            pass
        ram = _space(mem.get("MemTotal"), mem.get("MemAvailable"))
        swap = _space(mem.get("SwapTotal"), mem.get("SwapFree"))
        if mem.get("SwapTotal") == 0:
            swap = "未启用"

        try:
            usage = shutil.disk_usage(os.sep)
            disk = _space(usage.total, usage.free)
        except (AttributeError, OSError):
            pass
        return (
            f"CPU 使用率 {cpu}\n"
            f"平均负载 Load 1/5/15 分钟：{load}\n"
            f"物理内存 {ram}\nSwap {swap}\n磁盘 {disk}"
        )
