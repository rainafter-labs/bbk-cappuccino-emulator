from __future__ import annotations

from .capture import (
    HostCameraSource,
    discover_avfoundation_device,
    discover_camera_device,
    discover_dshow_device,
    discover_v4l2_device,
)
from .controller import CameraController, install_camera_hooks
from .external import ExternalFrameSource
from .imaging import _crop_and_resize, encode_jpeg, generate_synthetic_image, image_to_rgb565, rgb565_to_image

__all__ = [
    "CameraController",
    "ExternalFrameSource",
    "HostCameraSource",
    "_crop_and_resize",
    "discover_avfoundation_device",
    "discover_camera_device",
    "discover_dshow_device",
    "discover_v4l2_device",
    "encode_jpeg",
    "generate_synthetic_image",
    "image_to_rgb565",
    "install_camera_hooks",
    "rgb565_to_image",
]
