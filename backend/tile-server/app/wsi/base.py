"""
WSIAdapter — Abstract base class for format-agnostic WSI access.

All WSI formats (DICOM, SVS, NDPI, MRXS, …) implement this interface.
The tile server, annotation layer, and rendering pipeline only ever
talk to a WSIAdapter — they have zero knowledge of the underlying format.

Design goals:
  - Format detection is done once at import time; adapters are cached.
  - Tile access is always seek-based (no full-file reads).
  - Metadata is normalized into WSIMetadata regardless of source format.
  - FrameOfReferenceUID is always present — generated deterministically
    for formats (SVS) that don't have a native equivalent.
"""

from __future__ import annotations

import hashlib
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional


# ------------------------------------------------------------------ #
# Enums
# ------------------------------------------------------------------ #

class WSIFormat(str, Enum):
    DICOM = "dicom"
    SVS   = "svs"
    TIFF  = "tiff"
    NDPI  = "ndpi"
    MRXS  = "mrxs"
    UNKNOWN = "unknown"


# ------------------------------------------------------------------ #
# Normalized metadata model
# ------------------------------------------------------------------ #

@dataclass
class WSILevelInfo:
    """Metadata for one pyramid level."""
    level_index: int
    total_pixel_matrix_cols: int   # full width of this level in pixels
    total_pixel_matrix_rows: int   # full height of this level in pixels
    tile_width: int                # tile/strip width in pixels
    tile_height: int               # tile/strip height in pixels
    tiles_across: int              # number of tiles horizontally
    tiles_down: int                # number of tiles vertically
    downsample_factor: float       # relative to level 0 (level 0 = 1.0)
    pixel_spacing_x: float         # μm/pixel at this level
    pixel_spacing_y: float
    compression: str               # "jpeg", "jpeg2000", "lzw", "raw", etc.
    # Format-specific opaque handle (e.g. IFD index for TIFF, SOP UID for DICOM)
    native_handle: str = ""


@dataclass
class WSIMetadata:
    """
    Normalized slide metadata — format-agnostic.

    All fields that the tile server, annotation API, and frontend need
    are present here regardless of whether the source is DICOM or SVS.
    """
    # Identity
    slide_id: str                  # stable UUID for this slide (used as series UID equivalent)
    frame_of_reference_uid: str    # stable UID for annotation binding
    source_format: WSIFormat
    file_path: str

    # Patient / study (may be empty for SVS)
    patient_id: str = ""
    patient_name: str = ""
    study_instance_uid: str = ""
    series_instance_uid: str = ""
    study_date: Optional[str] = None
    study_description: str = ""
    series_description: str = ""
    modality: str = "SM"           # Slide Microscopy

    # Physical calibration
    pixel_spacing_x: float = 0.0   # μm/pixel at level 0
    pixel_spacing_y: float = 0.0
    imaged_volume_width: float = 0.0   # physical width in mm
    imaged_volume_height: float = 0.0  # physical height in mm
    objective_power: Optional[float] = None  # e.g. 40.0 for 40×

    # Pixel dimensions at level 0
    total_pixel_matrix_cols: int = 0
    total_pixel_matrix_rows: int = 0

    # Pyramid
    num_levels: int = 0
    levels: list[WSILevelInfo] = field(default_factory=list)

    # Format-specific extras (raw key-value from source metadata)
    extra: dict = field(default_factory=dict)


# ------------------------------------------------------------------ #
# Abstract adapter
# ------------------------------------------------------------------ #

class WSIAdapter(ABC):
    """
    Abstract interface for reading WSI files.

    Concrete implementations:
      - DicomWSIAdapter  (backend/wsi/dicom_adapter.py)
      - SVSAdapter       (backend/wsi/svs_adapter.py)

    Usage:
        adapter = WSIAdapterFactory.open(path)
        meta    = adapter.get_metadata()
        tile    = adapter.get_tile(level=0, x=3, y=7)   # → raw JPEG/PNG bytes
        thumb   = adapter.get_thumbnail(max_size=512)    # → PNG bytes
        adapter.close()

    Or as a context manager:
        with WSIAdapterFactory.open(path) as adapter:
            ...
    """

    def __init__(self, file_path: str | Path):
        self._file_path = Path(file_path)
        self._metadata: Optional[WSIMetadata] = None

    # ---------------------------------------------------------------- #
    # Abstract methods — must be implemented by each format adapter
    # ---------------------------------------------------------------- #

    @abstractmethod
    def _load_metadata(self) -> WSIMetadata:
        """
        Parse the file and return normalized WSIMetadata.
        Called once; result is cached in self._metadata.
        """
        ...

    @abstractmethod
    def get_tile(
        self,
        level: int,
        x: int,
        y: int,
        output_format: str = "JPEG",
    ) -> bytes:
        """
        Return the decoded+re-encoded tile at pyramid level `level`,
        tile column `x`, tile row `y`.

        The returned bytes are a complete image file (JPEG or PNG),
        ready to be sent as an HTTP response.

        Implementations MUST:
          - Seek directly to the tile bytes (no full-file read)
          - Use the existing codec infrastructure (imagecodecs / GDCM)
          - Return a placeholder tile if the tile is out of bounds
        """
        ...

    @abstractmethod
    def get_thumbnail(self, max_size: int = 512) -> bytes:
        """
        Return a thumbnail of the slide as PNG bytes.
        Typically reads the lowest-resolution pyramid level.
        """
        ...

    @abstractmethod
    def close(self) -> None:
        """Release any open file handles."""
        ...

    # ---------------------------------------------------------------- #
    # Concrete methods (shared by all adapters)
    # ---------------------------------------------------------------- #

    def get_metadata(self) -> WSIMetadata:
        """Return cached metadata, loading it on first call."""
        if self._metadata is None:
            self._metadata = self._load_metadata()
        return self._metadata

    def get_frame_of_reference_uid(self) -> str:
        """Convenience accessor."""
        return self.get_metadata().frame_of_reference_uid

    def get_slide_id(self) -> str:
        """Convenience accessor."""
        return self.get_metadata().slide_id

    def __enter__(self) -> "WSIAdapter":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self._file_path.name!r})"


# ------------------------------------------------------------------ #
# UID generation helpers (used by SVS and other non-DICOM formats)
# ------------------------------------------------------------------ #

def generate_stable_uid(components: list[str]) -> str:
    """
    Generate a deterministic UUID from a list of stable string components.

    For SVS files, components should be derived from metadata fields that
    are stable across re-exports of the same physical slide:
      - MPP (microns per pixel)
      - AppMag (objective magnification)
      - Slide width and height in pixels
      - Filename (without path, without extension)

    The result is a UUID5 (SHA-1 based) in the standard UUID format,
    formatted as a DICOM UID string (2.25.{decimal}).

    This ensures:
      - Same physical slide → same UID (even if file is copied/renamed)
      - Different slides → different UIDs (collision probability negligible)
    """
    namespace = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")  # DNS namespace
    combined = "|".join(str(c) for c in components)
    uid = uuid.uuid5(namespace, combined)
    # Convert to DICOM UID format: 2.25.{integer}
    int_val = uid.int
    return f"2.25.{int_val}"


def generate_frame_of_reference_uid(components: list[str]) -> str:
    """
    Generate a stable FrameOfReferenceUID for non-DICOM slides.
    Uses the same algorithm as generate_stable_uid but with a different
    namespace to avoid collisions with slide_id UIDs.
    """
    namespace = uuid.UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8")  # custom namespace
    combined = "FOR|" + "|".join(str(c) for c in components)
    uid = uuid.uuid5(namespace, combined)
    return f"2.25.{uid.int}"


def file_content_hash(file_path: Path, sample_bytes: int = 65536) -> str:
    """
    Compute a fast hash of a file by reading the first and last N bytes.
    Used as a component in UID generation to distinguish files with
    identical metadata but different content.
    """
    h = hashlib.sha256()
    size = file_path.stat().st_size
    with open(file_path, "rb") as f:
        # First chunk
        h.update(f.read(min(sample_bytes, size)))
        # Last chunk (if file is large enough)
        if size > sample_bytes * 2:
            f.seek(-sample_bytes, 2)
            h.update(f.read(sample_bytes))
    return h.hexdigest()[:16]  # 16 hex chars = 64 bits, sufficient for UID component


# ------------------------------------------------------------------ #
# Format detection
# ------------------------------------------------------------------ #

def detect_format(file_path: str | Path) -> WSIFormat:
    """
    Detect WSI format from file extension and magic bytes.

    Extension-based detection is fast and sufficient for most cases.
    Magic byte detection is used as a fallback for files without extensions.
    """
    path = Path(file_path)
    ext = path.suffix.lower()

    # Extension-based detection
    ext_map = {
        ".dcm":  WSIFormat.DICOM,
        ".dicom": WSIFormat.DICOM,
        ".svs":  WSIFormat.SVS,
        ".tif":  WSIFormat.TIFF,
        ".tiff": WSIFormat.TIFF,
        ".ndpi": WSIFormat.NDPI,
        ".mrxs": WSIFormat.MRXS,
    }
    if ext in ext_map:
        return ext_map[ext]

    # Magic byte detection for extensionless files
    try:
        with open(path, "rb") as f:
            magic = f.read(8)
        # DICOM: "DICM" at offset 128
        if len(magic) >= 4:
            with open(path, "rb") as f:
                f.seek(128)
                if f.read(4) == b"DICM":
                    return WSIFormat.DICOM
        # TIFF: little-endian "II" or big-endian "MM"
        if magic[:2] in (b"II", b"MM"):
            return WSIFormat.TIFF  # SVS is a TIFF variant; further check needed
    except OSError:
        pass

    return WSIFormat.UNKNOWN


# ------------------------------------------------------------------ #
# Factory
# ------------------------------------------------------------------ #

class WSIAdapterFactory:
    """
    Factory for creating the correct WSIAdapter for a given file.

    Usage:
        adapter = WSIAdapterFactory.open("/data/slide.svs")
        adapter = WSIAdapterFactory.open("/data/slide.dcm")
    """

    @staticmethod
    def open(file_path: str | Path) -> WSIAdapter:
        """
        Detect format and return the appropriate adapter.
        Raises ValueError for unsupported formats.
        """
        # Import here to avoid circular imports
        from app.wsi.dicom_adapter import DicomWSIAdapter
        from app.wsi.svs_adapter import SVSAdapter

        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"WSI file not found: {path}")

        fmt = detect_format(path)

        if fmt == WSIFormat.DICOM:
            return DicomWSIAdapter(path)
        elif fmt in (WSIFormat.SVS, WSIFormat.TIFF):
            return SVSAdapter(path)
        elif fmt == WSIFormat.NDPI:
            # NDPI is OpenSlide-compatible; use SVSAdapter with openslide fallback
            return SVSAdapter(path)
        else:
            raise ValueError(
                f"Unsupported WSI format: {fmt.value} for file {path.name}. "
                f"Supported formats: DICOM (.dcm), SVS (.svs), TIFF (.tif/.tiff), NDPI (.ndpi)"
            )

    @staticmethod
    def is_supported(file_path: str | Path) -> bool:
        """Return True if the file format is supported."""
        fmt = detect_format(Path(file_path))
        return fmt not in (WSIFormat.UNKNOWN,)