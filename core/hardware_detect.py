"""Stdlib-only hardware and inference accelerator auto-detection utility.

Inspects host OS, CPU architecture, CPU count, memory, device-tree metadata,
and installed runtime packages (without importing heavy GPU drivers) to produce
a deterministic :class:`HardwareProfile` with recommended inference settings.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import platform
from typing import Any, Literal

DeviceClass = Literal[
    "jetson",
    "raspberry_pi",
    "arm_edge",
    "x86_server",
    "apple_silicon",
    "generic",
]

BackendName = Literal[
    "tensorrt",
    "cuda",
    "openvino",
    "onnxruntime",
    "mps",
    "cpu",
]

_DEVICE_MODEL_PATHS: tuple[Path, ...] = (
    Path("/proc/device-tree/model"),
    Path("/sys/firmware/devicetree/base/model"),
    Path("/etc/nv_tegra_release"),
)

_CUDA_DEVICE_PATHS: tuple[Path, ...] = (
    Path("/dev/nvidia0"),
    Path("/dev/nvhost-gpu"),
)

_LOW_RAM_THRESHOLD_MB = 2048
_MEDIUM_RAM_THRESHOLD_MB = 4096

_MASKED_DEVICE_VALUES = frozenset({"", "-1", "none", "void"})


@dataclass(frozen=True)
class HardwareProfile:
    """Immutable snapshot of host hardware and recommended inference defaults."""

    os_name: str
    arch: str
    cpu_count: int
    total_ram_mb: int
    device_class: DeviceClass
    accelerators: dict[str, bool]
    recommended_backend: BackendName
    recommended_workers: int
    recommended_imgsz: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary copy of this profile."""
        return {
            "os_name": self.os_name,
            "arch": self.arch,
            "cpu_count": self.cpu_count,
            "total_ram_mb": self.total_ram_mb,
            "device_class": self.device_class,
            "accelerators": dict(self.accelerators),
            "recommended_backend": self.recommended_backend,
            "recommended_workers": self.recommended_workers,
            "recommended_imgsz": self.recommended_imgsz,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize this profile to a JSON string."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)


def classify_device(
    system: str,
    machine: str,
    device_model_text: str = "",
) -> DeviceClass:
    """Classify a host into a coarse deployment device class.

    Args:
        system: Operating system name (e.g. ``"Linux"``, ``"Darwin"``, ``"Windows"``).
        machine: CPU architecture string (e.g. ``"x86_64"``, ``"aarch64"``, ``"arm64"``).
        device_model_text: Optional device-tree model or platform description text.

    Returns:
        One of ``"jetson"``, ``"raspberry_pi"``, ``"apple_silicon"``,
        ``"arm_edge"``, ``"x86_server"``, or ``"generic"``.
    """
    sys_norm = (system or "").strip().lower()
    arch_norm = (machine or "").strip().lower()
    model_norm = (device_model_text or "").strip().lower()

    if any(
        token in model_norm
        for token in (
            "jetson",
            "tegra",
            "nvidia orin",
            "nvidia xavier",
            "nvidia nano",
        )
    ):
        return "jetson"

    if any(
        token in model_norm
        for token in ("raspberry pi", "rpi", "bcm27", "bcm28")
    ):
        return "raspberry_pi"

    if sys_norm == "darwin" and arch_norm in {"arm64", "aarch64"}:
        return "apple_silicon"

    if arch_norm.startswith(("arm", "aarch64")):
        return "arm_edge"

    if arch_norm in {"x86_64", "amd64", "x64", "i386", "i686", "x86"}:
        return "x86_server"

    return "generic"


def _read_device_model_text() -> str:
    """Best-effort read of Linux device-tree model metadata."""
    for path in _DEVICE_MODEL_PATHS:
        try:
            if path.is_file():
                raw = path.read_bytes().replace(b"\x00", b"").decode(
                    "utf-8", errors="ignore"
                )
                text = raw.strip()
                if text:
                    return text
        except OSError:
            continue
    return ""


def _detect_total_ram_mb() -> int:
    """Best-effort detection of total physical memory in MiB."""
    meminfo = Path("/proc/meminfo")
    try:
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return max(0, int(parts[1]) // 1024)
    except (OSError, ValueError):
        pass

    try:
        if hasattr(os, "sysconf"):
            page_size = os.sysconf("SC_PAGE_SIZE")
            phys_pages = os.sysconf("SC_PHYS_PAGES")
            if isinstance(page_size, int) and isinstance(phys_pages, int):
                if page_size > 0 and phys_pages > 0:
                    return (page_size * phys_pages) // (1024 * 1024)
    except (OSError, ValueError, AttributeError):
        pass

    return 0


def _has_module(module_finder: Callable[[str], Any], module_name: str) -> bool:
    """Safely probe whether *module_name* is importable via *module_finder*."""
    try:
        return module_finder(module_name) is not None
    except (ImportError, ValueError):
        return False


def _detect_accelerators(
    *,
    device_class: DeviceClass,
    env: Mapping[str, str],
    allow_live_device_probe: bool,
    module_finder: Callable[[str], Any],
) -> dict[str, bool]:
    """Probe available inference accelerators without loading GPU drivers."""
    cuda_visible = env.get("CUDA_VISIBLE_DEVICES")
    cuda_masked = (
        cuda_visible is not None
        and cuda_visible.strip().lower() in _MASKED_DEVICE_VALUES
    )

    has_tensorrt = (not cuda_masked) and _has_module(module_finder, "tensorrt")

    cuda_env_enabled = (
        cuda_visible is not None
        and cuda_visible.strip().lower() not in _MASKED_DEVICE_VALUES
    )
    nvidia_visible = env.get("NVIDIA_VISIBLE_DEVICES")
    nvidia_env_enabled = (
        nvidia_visible is not None
        and nvidia_visible.strip().lower() not in _MASKED_DEVICE_VALUES
    )
    cuda_module_present = (
        has_tensorrt
        or _has_module(module_finder, "cupy")
        or _has_module(module_finder, "pycuda")
        or _has_module(module_finder, "nvidia.cuda_runtime")
    )
    live_cuda_device = False
    if allow_live_device_probe and not cuda_masked:
        for dev_path in _CUDA_DEVICE_PATHS:
            try:
                if dev_path.exists():
                    live_cuda_device = True
                    break
            except OSError:
                continue

    has_cuda = (not cuda_masked) and (
        cuda_env_enabled
        or nvidia_env_enabled
        or cuda_module_present
        or live_cuda_device
    )

    has_mps = (
        device_class == "apple_silicon"
        and _has_module(module_finder, "torch")
    )
    has_openvino = _has_module(module_finder, "openvino")
    has_onnxruntime = _has_module(module_finder, "onnxruntime")

    return {
        "cuda": bool(has_cuda),
        "mps": bool(has_mps),
        "openvino": bool(has_openvino),
        "onnxruntime": bool(has_onnxruntime),
        "tensorrt": bool(has_tensorrt),
    }


def _recommend_backend(accelerators: Mapping[str, bool]) -> BackendName:
    """Select the highest-priority available inference backend."""
    if accelerators.get("tensorrt"):
        return "tensorrt"
    if accelerators.get("cuda"):
        return "cuda"
    if accelerators.get("mps"):
        return "mps"
    if accelerators.get("openvino"):
        return "openvino"
    if accelerators.get("onnxruntime"):
        return "onnxruntime"
    return "cpu"


def _recommend_workers(
    *,
    device_class: DeviceClass,
    cpu_count: int,
    total_ram_mb: int,
) -> int:
    """Recommend a safe worker count based on RAM, CPU cores, and device class."""
    if 0 < total_ram_mb < _LOW_RAM_THRESHOLD_MB:
        return 1

    if device_class in {"raspberry_pi", "arm_edge"}:
        if (0 < total_ram_mb < _MEDIUM_RAM_THRESHOLD_MB) or cpu_count <= 4:
            return 1
        return min(2, max(1, cpu_count // 2))

    if device_class == "jetson":
        if 0 < total_ram_mb < _MEDIUM_RAM_THRESHOLD_MB:
            return 1
        return min(2, max(1, cpu_count // 2))

    return min(4, max(1, cpu_count // 2))


def _recommend_imgsz(
    *,
    device_class: DeviceClass,
    backend: BackendName,
    cpu_count: int,
    total_ram_mb: int,
) -> int:
    """Recommend YOLO input resolution (multiple of 32) for the detected host."""
    if 0 < total_ram_mb < _LOW_RAM_THRESHOLD_MB:
        return 320

    if device_class in {"raspberry_pi", "arm_edge"}:
        if 0 < total_ram_mb < _MEDIUM_RAM_THRESHOLD_MB:
            return 320
        return 416

    if device_class == "jetson":
        if backend in {"tensorrt", "cuda"} and (
            total_ram_mb == 0 or total_ram_mb >= _MEDIUM_RAM_THRESHOLD_MB
        ):
            return 640
        return 480

    if device_class == "apple_silicon":
        return 640 if backend == "mps" else 480

    if backend in {"tensorrt", "cuda", "openvino"}:
        return 640

    if cpu_count >= 4 and (
        total_ram_mb == 0 or total_ram_mb >= _MEDIUM_RAM_THRESHOLD_MB
    ):
        return 640

    return 480


def detect_hardware(
    *,
    env: Mapping[str, str] | None = None,
    device_model_text: str | None = None,
    total_ram_mb: int | None = None,
    module_finder: Callable[[str], Any] = importlib.util.find_spec,
    system: str | None = None,
    machine: str | None = None,
    cpu_count: int | None = None,
) -> HardwareProfile:
    """Detect host hardware and return a :class:`HardwareProfile`.

    All system probes can be injected via keyword arguments for deterministic
    unit testing without touching ``/proc`` or GPU drivers.

    Args:
        env: Environment mapping. Defaults to ``os.environ``; passing an explicit
            mapping also disables live ``/dev/nvidia*`` filesystem probing.
        device_model_text: Optional device-tree model text override.
        total_ram_mb: Optional total physical memory in MiB override.
        module_finder: Callable matching ``importlib.util.find_spec``.
        system: Optional OS name override (defaults to ``platform.system()``).
        machine: Optional CPU architecture override (defaults to ``platform.machine()``).
        cpu_count: Optional CPU count override (defaults to ``os.cpu_count()``).
    """
    resolved_os = platform.system() if system is None else str(system)
    resolved_arch = platform.machine() if machine is None else str(machine)

    raw_cpus = os.cpu_count() if cpu_count is None else cpu_count
    resolved_cpus = max(1, int(raw_cpus or 1))

    resolved_ram = (
        _detect_total_ram_mb()
        if total_ram_mb is None
        else max(0, int(total_ram_mb))
    )

    resolved_model = (
        _read_device_model_text()
        if device_model_text is None
        else str(device_model_text)
    )

    allow_live_device_probe = env is None
    resolved_env: Mapping[str, str] = os.environ if env is None else env

    device_class = classify_device(resolved_os, resolved_arch, resolved_model)
    accelerators = _detect_accelerators(
        device_class=device_class,
        env=resolved_env,
        allow_live_device_probe=allow_live_device_probe,
        module_finder=module_finder,
    )
    recommended_backend = _recommend_backend(accelerators)
    recommended_workers = _recommend_workers(
        device_class=device_class,
        cpu_count=resolved_cpus,
        total_ram_mb=resolved_ram,
    )
    recommended_imgsz = _recommend_imgsz(
        device_class=device_class,
        backend=recommended_backend,
        cpu_count=resolved_cpus,
        total_ram_mb=resolved_ram,
    )

    return HardwareProfile(
        os_name=resolved_os,
        arch=resolved_arch,
        cpu_count=resolved_cpus,
        total_ram_mb=resolved_ram,
        device_class=device_class,
        accelerators=accelerators,
        recommended_backend=recommended_backend,
        recommended_workers=recommended_workers,
        recommended_imgsz=recommended_imgsz,
    )
