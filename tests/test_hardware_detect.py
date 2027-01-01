"""Self-contained unit tests for ``core.hardware_detect`` (stdlib + pytest only)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.hardware_detect import HardwareProfile, classify_device, detect_hardware  # noqa: E402

VALID_DEVICE_CLASSES = {
    "jetson",
    "raspberry_pi",
    "arm_edge",
    "x86_server",
    "apple_silicon",
    "generic",
}

VALID_BACKENDS = {
    "tensorrt",
    "cuda",
    "openvino",
    "onnxruntime",
    "mps",
    "cpu",
}

EXPECTED_ACCELERATOR_KEYS = {
    "cuda",
    "mps",
    "openvino",
    "onnxruntime",
    "tensorrt",
}


def _fake_finder(*present_modules: str):
    present = set(present_modules)

    def _find(name: str):
        return object() if name in present else None

    return _find


def test_real_detect_hardware_execution():
    profile = detect_hardware()

    assert isinstance(profile, HardwareProfile)
    assert isinstance(profile.os_name, str) and profile.os_name
    assert isinstance(profile.arch, str) and profile.arch
    assert isinstance(profile.cpu_count, int) and profile.cpu_count >= 1
    assert isinstance(profile.total_ram_mb, int) and profile.total_ram_mb >= 0
    assert profile.device_class in VALID_DEVICE_CLASSES
    assert set(profile.accelerators.keys()) == EXPECTED_ACCELERATOR_KEYS
    assert all(isinstance(v, bool) for v in profile.accelerators.values())
    assert profile.recommended_backend in VALID_BACKENDS
    assert isinstance(profile.recommended_workers, int) and profile.recommended_workers >= 1
    assert isinstance(profile.recommended_imgsz, int) and profile.recommended_imgsz % 32 == 0


@pytest.mark.parametrize(
    ("system", "machine", "model_text", "expected"),
    [
        ("Linux", "aarch64", "NVIDIA Jetson Orin Nano Developer Kit", "jetson"),
        ("Linux", "aarch64", "# R35 (release), REVISION: 4.1, BOARD: t186ref tegra", "jetson"),
        ("Linux", "aarch64", "Raspberry Pi 5 Model B Rev 1.0", "raspberry_pi"),
        ("Linux", "armv7l", "Raspberry Pi 4 Model B Rev 1.4", "raspberry_pi"),
        ("Darwin", "arm64", "", "apple_silicon"),
        ("Linux", "aarch64", "Orange Pi 5 Plus", "arm_edge"),
        ("Linux", "x86_64", "", "x86_server"),
        ("Windows", "AMD64", "", "x86_server"),
        ("Linux", "riscv64", "", "generic"),
        ("", "", "", "generic"),
    ],
)
def test_classify_device(system, machine, model_text, expected):
    assert classify_device(system, machine, model_text) == expected


def test_injected_raspberry_pi_profile():
    profile = detect_hardware(
        system="Linux",
        machine="aarch64",
        cpu_count=4,
        total_ram_mb=4096,
        device_model_text="Raspberry Pi 4 Model B Rev 1.4",
        env={},
        module_finder=_fake_finder(),
    )

    assert profile.device_class == "raspberry_pi"
    assert profile.recommended_backend == "cpu"
    assert profile.recommended_workers == 1
    assert profile.recommended_imgsz == 416
    assert all(not available for available in profile.accelerators.values())


def test_injected_raspberry_pi_with_onnxruntime():
    profile = detect_hardware(
        system="Linux",
        machine="aarch64",
        cpu_count=4,
        total_ram_mb=4096,
        device_model_text="Raspberry Pi 5 Model B Rev 1.0",
        env={},
        module_finder=_fake_finder("onnxruntime"),
    )

    assert profile.device_class == "raspberry_pi"
    assert profile.accelerators["onnxruntime"] is True
    assert profile.recommended_backend == "onnxruntime"
    assert profile.recommended_workers == 1
    assert profile.recommended_imgsz == 416


def test_injected_jetson_tensorrt_profile():
    profile = detect_hardware(
        system="Linux",
        machine="aarch64",
        cpu_count=6,
        total_ram_mb=8192,
        device_model_text="NVIDIA Jetson Orin Nano Developer Kit",
        env={},
        module_finder=_fake_finder("tensorrt", "onnxruntime"),
    )

    assert profile.device_class == "jetson"
    assert profile.accelerators["tensorrt"] is True
    assert profile.accelerators["cuda"] is True
    assert profile.recommended_backend == "tensorrt"
    assert profile.recommended_workers == 2
    assert profile.recommended_imgsz == 640


def test_injected_apple_silicon_mps_profile():
    profile = detect_hardware(
        system="Darwin",
        machine="arm64",
        cpu_count=8,
        total_ram_mb=16384,
        device_model_text="",
        env={},
        module_finder=_fake_finder("torch"),
    )

    assert profile.device_class == "apple_silicon"
    assert profile.accelerators["mps"] is True
    assert profile.accelerators["cuda"] is False
    assert profile.recommended_backend == "mps"
    assert profile.recommended_workers == 4
    assert profile.recommended_imgsz == 640


def test_injected_x86_openvino_profile():
    profile = detect_hardware(
        system="Linux",
        machine="x86_64",
        cpu_count=8,
        total_ram_mb=16384,
        device_model_text="",
        env={},
        module_finder=_fake_finder("openvino", "onnxruntime"),
    )

    assert profile.device_class == "x86_server"
    assert profile.accelerators["openvino"] is True
    assert profile.accelerators["cuda"] is False
    assert profile.recommended_backend == "openvino"
    assert profile.recommended_workers == 4
    assert profile.recommended_imgsz == 640


@pytest.mark.parametrize(
    ("system", "machine", "model_text", "modules"),
    [
        ("Linux", "x86_64", "", ("openvino",)),
        ("Linux", "aarch64", "NVIDIA Jetson Nano Developer Kit", ("tensorrt",)),
        ("Linux", "armv7l", "Raspberry Pi 3 Model B", ()),
    ],
)
def test_low_ram_conservative_sizing(system, machine, model_text, modules):
    profile = detect_hardware(
        system=system,
        machine=machine,
        cpu_count=8,
        total_ram_mb=1024,
        device_model_text=model_text,
        env={},
        module_finder=_fake_finder(*modules),
    )

    assert profile.total_ram_mb == 1024
    assert profile.recommended_workers == 1
    assert profile.recommended_imgsz == 320


def test_cuda_visible_devices_masking_disables_cuda_and_tensorrt():
    profile = detect_hardware(
        system="Linux",
        machine="x86_64",
        cpu_count=8,
        total_ram_mb=16384,
        device_model_text="",
        env={"CUDA_VISIBLE_DEVICES": ""},
        module_finder=_fake_finder("tensorrt", "onnxruntime"),
    )

    assert profile.accelerators["cuda"] is False
    assert profile.accelerators["tensorrt"] is False
    assert profile.accelerators["onnxruntime"] is True
    assert profile.recommended_backend == "onnxruntime"


def test_module_finder_errors_are_handled_gracefully():
    def _broken_finder(_name: str):
        raise ValueError("broken spec")

    profile = detect_hardware(
        system="Linux",
        machine="x86_64",
        cpu_count=4,
        total_ram_mb=8192,
        device_model_text="",
        env={},
        module_finder=_broken_finder,
    )

    assert profile.recommended_backend == "cpu"
    assert all(not available for available in profile.accelerators.values())


def test_profile_is_frozen_and_json_serializable():
    profile = detect_hardware(
        system="Linux",
        machine="x86_64",
        cpu_count=4,
        total_ram_mb=8192,
        device_model_text="",
        env={"CUDA_VISIBLE_DEVICES": "0"},
        module_finder=_fake_finder("onnxruntime"),
    )

    with pytest.raises(FrozenInstanceError):
        profile.recommended_workers = 99  # type: ignore[misc]

    as_dict = profile.to_dict()
    encoded = json.dumps(as_dict)
    decoded = json.loads(encoded)
    assert decoded == as_dict
    assert decoded == json.loads(profile.to_json())
    assert decoded["os_name"] == "Linux"
    assert decoded["arch"] == "x86_64"
    assert decoded["device_class"] == "x86_server"
    assert decoded["accelerators"]["cuda"] is True
    assert decoded["recommended_backend"] == "cuda"

    # Mutating the returned dictionary must not leak back into the profile.
    as_dict["accelerators"]["cuda"] = False
    assert profile.accelerators["cuda"] is True
