"""为桌宠的紧凑监控视图采样。"""

import shutil
import subprocess
from threading import Thread

import psutil


def speed(value, decimals=0):
    for unit in ("B", "KB", "MB", "GB"):
        if value < 999.5 or unit == "GB":
            return f"{value:.{decimals}f}{unit}"
        value /= 1024


class Monitor:
    def __init__(self, now):
        self.last = now
        self.network = psutil.net_io_counters()
        self.gpu_program = shutil.which("nvidia-smi")
        self.gpu_label = "GPU --"
        self.gpu_worker = None
        self.logical_cpus = psutil.cpu_count()
        psutil.cpu_percent()
        self.labels = ("GPU --", "↓-- ↑--", "CPU --", "RAM --")
        self.details = self.labels

    def read_gpu(self):
        try:
            result = subprocess.run(
                [self.gpu_program, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, check=True, timeout=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            loads = [int(line) for line in result.stdout.splitlines() if line.strip().isdigit()]
            self.gpu_label = f"GPU {max(loads)}%" if loads else "GPU --"
        except (OSError, subprocess.SubprocessError):
            self.gpu_label = "GPU --"

    def read(self, now):
        elapsed = now - self.last
        if elapsed < 1:
            return self.labels
        if self.gpu_program and (self.gpu_worker is None or not self.gpu_worker.is_alive()):
            self.gpu_worker = Thread(target=self.read_gpu, daemon=True)
            self.gpu_worker.start()
        current = psutil.net_io_counters()
        down, up = "--", "--"
        network_detail = "↓--  ↑--"
        if self.network is not None and current is not None:
            received = max(0, current.bytes_recv - self.network.bytes_recv) / elapsed
            sent = max(0, current.bytes_sent - self.network.bytes_sent) / elapsed
            down, up = speed(received), speed(sent)
            network_detail = f"↓{speed(received, 1)}/s  ↑{speed(sent, 1)}/s"
        cpu = psutil.cpu_percent()
        ram = psutil.virtual_memory()
        gib = 1024 ** 3
        self.labels = (self.gpu_label, f"↓{down} ↑{up}", f"CPU {cpu:.0f}%", f"RAM {ram.percent:.0f}%")
        self.details = (self.gpu_label.replace("GPU", "GPU · NVIDIA") if self.gpu_program else "GPU · --", network_detail, f"CPU {cpu:.1f}%  ·  {self.logical_cpus} threads",
                        f"RAM {(ram.total - ram.available) / gib:.1f} / {ram.total / gib:.1f} GiB")
        self.last, self.network = now, current
        return self.labels
