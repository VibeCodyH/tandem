"""Alternative hands-free & nonverbal input modalities (webcam Face Switches, head-dwell)."""
from __future__ import annotations

from .face_switch import (
    DEFAULT_BINDINGS,
    DwellEvent,
    FaceSwitchBinding,
    FaceSwitchDetector,
    FaceSwitchEvent,
    SemanticHeadDwell,
    WebcamFaceLoop,
)

__all__ = [
    "DEFAULT_BINDINGS",
    "DwellEvent",
    "FaceSwitchBinding",
    "FaceSwitchDetector",
    "FaceSwitchEvent",
    "SemanticHeadDwell",
    "WebcamFaceLoop",
]
