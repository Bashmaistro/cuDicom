"""
DICOM WSI Parser

Handles:
- Reading DICOM metadata (pydicom, metadata only — no pixel decode here)
- Building pyramid level map from multi-instance series
- Reading and caching Basic/Extended Offset Tables
- Seeking to specific frame byte offsets for fast tile access

Key design: pydicom is used ONLY for metadata/offset table parsing.
Pixel decode is delegated to the codec layer.
"""

from __future__ import annotations

import io
import os
import struct
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pydicom
from pydicom.uid import UID

logger = logging.getLogger(__name__)

# Transfer Syntax UIDs
TS_JPEG_BASELINE = "1.2.840.10008.1.2.4.50"
TS_JPEG2000_LOSSLESS = "1.2.840.10008.1.2.4.90"
TS_JPEG2000_LOSSY = "1.2.840.10008.1.2.4.91"
TS_JPEG_LS_LOSSLESS = "1.2.840.10008.1.2.4.80"
TS_JPEG_LS_LOSSY = "1.2.840.10008.1.2.4.81"
TS_EXPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2.1"
TS_IMPLICIT_VR_LITTLE_ENDIAN = "1.2.840.10008.1.2"
TS_RLE_LOSSLESS = "1.2.840.10008.1.2.5"

FAST_PATH_CODECS = {
    TS_JPEG_BASELINE: "libjpeg-turbo",
    TS_JPEG2000_LOSSLESS: "openjpeg",
    TS_JPEG2000_LOSSY: "openjpeg",
    TS_EXPLICIT_VR_LITTLE_ENDIAN: "raw",
    TS_IMPLICIT_VR_LITTLE_ENDIAN: "raw",
}


@dataclass
class DicomLevel:
    """Represents one resolution level in the WSI pyramid."""
    level_index: int                    # 0 = highest resolution
    sop_instance_uid: str
    file_path: str
    transfer_syntax_uid: str
    columns: int                        # tile width in pixels
    rows: int                           # tile height in pixels
    total_pixel_matrix_cols: int        # full slide width at this level
    total_pixel_matrix_rows: int        # full slide height at this level
    number_of_frames: int
    pixel_spacing_x: float             # micrometers per pixel (col direction)
    pixel_spacing_y: float             # micrometers per pixel (row direction)
    # Computed
    tiles_across: int = 0              # number of tiles horizontally
    tiles_down: int = 0                # number of tiles vertically
    # Offset table (populated lazily)
    frame_offsets: list[int] = field(default_factory=list)
    frame_lengths: list[int] = field(default_factory=list)
    pixel_data_offset: int = 0         # byte offset to start of PixelData in file

    def __post_init__(self):
        import math
        self.tiles_across = math.ceil(self.total_pixel_matrix_cols / self.columns)
        self.tiles_down = math.ceil(self.total_pixel_matrix_rows / self.rows)

    @property
    def codec(self) -> str:
        return FAST_PATH_CODECS.get(self.transfer_syntax_uid, "gdcm")

    def tile_index(self, x: int, y: int) -> int:
        """Convert tile grid coordinates to frame index (0-based)."""
        return y * self.tiles_across + x

    def is_valid_tile(self, x: int, y: int) -> bool:
        return 0 <= x < self.tiles_across and 0 <= y < self.tiles_down


@dataclass
class DicomSlideMetadata:
    """Complete metadata for a WSI slide (all pyramid levels)."""
    study_instance_uid: str
    series_instance_uid: str
    frame_of_reference_uid: str
    patient_id: str
    patient_name: str
    study_date: Optional[str]
    study_description: str
    series_description: str
    modality: str
    # Calibration (from level-0)
    pixel_spacing_x: float             # micrometers/pixel at level 0
    pixel_spacing_y: float
    imaged_volume_width: float         # mm
    imaged_volume_height: float        # mm
    # Pyramid
    levels: list[DicomLevel] = field(default_factory=list)

    @property
    def num_levels(self) -> int:
        return len(self.levels)

    @property
    def level0(self) -> Optional[DicomLevel]:
        if self.levels:
            return self.levels[0]
        return None

    @property
    def total_pixel_matrix_cols(self) -> int:
        return self.level0.total_pixel_matrix_cols if self.level0 else 0

    @property
    def total_pixel_matrix_rows(self) -> int:
        return self.level0.total_pixel_matrix_rows if self.level0 else 0


class DicomParser:
    """
    Parses DICOM WSI files to extract metadata and frame byte offsets.

    Usage:
        parser = DicomParser()
        metadata = parser.parse_series(["/path/to/file1.dcm", "/path/to/file2.dcm"])
        level = metadata.levels[0]
        frame_bytes = parser.read_frame_bytes(level, frame_index=42)
    """

    def parse_series(self, file_paths: list[str]) -> DicomSlideMetadata:
        """
        Parse a list of DICOM files belonging to the same WSI series.
        Returns a DicomSlideMetadata with all pyramid levels sorted by resolution.
        """
        instances: list[DicomLevel] = []
        slide_meta: Optional[DicomSlideMetadata] = None

        for fp in file_paths:
            try:
                level, meta = self._parse_instance(fp)
                instances.append(level)
                if slide_meta is None:
                    slide_meta = meta
            except Exception as e:
                logger.warning(f"Failed to parse DICOM instance {fp}: {e}")
                continue

        if not instances or slide_meta is None:
            raise ValueError(f"No valid DICOM WSI instances found in: {file_paths}")

        # Sort levels by total pixel matrix size (largest = level 0)
        instances.sort(
            key=lambda l: l.total_pixel_matrix_cols * l.total_pixel_matrix_rows,
            reverse=True
        )
        for i, lvl in enumerate(instances):
            lvl.level_index = i

        slide_meta.levels = instances
        return slide_meta

    def parse_single_file(self, file_path: str) -> tuple[DicomLevel, DicomSlideMetadata]:
        """Parse a single DICOM file."""
        return self._parse_instance(file_path)

    def _parse_instance(self, file_path: str) -> tuple[DicomLevel, DicomSlideMetadata]:
        """
        Parse one DICOM instance file.
        Uses pydicom with stop_before_pixels=True for fast metadata-only read.
        """
        ds = pydicom.dcmread(file_path, stop_before_pixels=True)

        # --- Core identifiers ---
        study_uid = str(getattr(ds, "StudyInstanceUID", ""))
        series_uid = str(getattr(ds, "SeriesInstanceUID", ""))
        sop_uid = str(getattr(ds, "SOPInstanceUID", ""))
        frame_of_ref = str(getattr(ds, "FrameOfReferenceUID", ""))
        transfer_syntax = str(ds.file_meta.TransferSyntaxUID) if hasattr(ds, "file_meta") else TS_EXPLICIT_VR_LITTLE_ENDIAN

        # --- Patient / study info ---
        patient_id = str(getattr(ds, "PatientID", ""))
        patient_name = str(getattr(ds, "PatientName", ""))
        study_date = str(getattr(ds, "StudyDate", "")) or None
        study_desc = str(getattr(ds, "StudyDescription", ""))
        series_desc = str(getattr(ds, "SeriesDescription", ""))
        modality = str(getattr(ds, "Modality", "SM"))

        # --- Tile dimensions ---
        tile_cols = int(getattr(ds, "Columns", 256))
        tile_rows = int(getattr(ds, "Rows", 256))
        num_frames = int(getattr(ds, "NumberOfFrames", 1))

        # --- Total pixel matrix (full slide size at this level) ---
        total_cols = int(getattr(ds, "TotalPixelMatrixColumns", tile_cols))
        total_rows = int(getattr(ds, "TotalPixelMatrixRows", tile_rows))

        # --- Pixel spacing / calibration ---
        pixel_spacing_x, pixel_spacing_y = self._extract_pixel_spacing(ds)
        imaged_vol_width = float(getattr(ds, "ImagedVolumeWidth", 0.0))
        imaged_vol_height = float(getattr(ds, "ImagedVolumeHeight", 0.0))

        level = DicomLevel(
            level_index=0,  # will be reassigned after sorting
            sop_instance_uid=sop_uid,
            file_path=file_path,
            transfer_syntax_uid=transfer_syntax,
            columns=tile_cols,
            rows=tile_rows,
            total_pixel_matrix_cols=total_cols,
            total_pixel_matrix_rows=total_rows,
            number_of_frames=num_frames,
            pixel_spacing_x=pixel_spacing_x,
            pixel_spacing_y=pixel_spacing_y,
        )

        meta = DicomSlideMetadata(
            study_instance_uid=study_uid,
            series_instance_uid=series_uid,
            frame_of_reference_uid=frame_of_ref,
            patient_id=patient_id,
            patient_name=patient_name,
            study_date=study_date,
            study_description=study_desc,
            series_description=series_desc,
            modality=modality,
            pixel_spacing_x=pixel_spacing_x,
            pixel_spacing_y=pixel_spacing_y,
            imaged_volume_width=imaged_vol_width,
            imaged_volume_height=imaged_vol_height,
        )

        return level, meta

    def _extract_pixel_spacing(self, ds: pydicom.Dataset) -> tuple[float, float]:
        """
        Extract pixel spacing (micrometers/pixel) from DICOM dataset.
        Checks multiple locations per DICOM SM standard.
        """
        # Try SharedFunctionalGroupsSequence first (SM standard)
        try:
            sfgs = ds.SharedFunctionalGroupsSequence[0]
            pms = sfgs.PixelMeasuresSequence[0]
            spacing = pms.PixelSpacing
            # DICOM PixelSpacing is in mm, convert to micrometers
            return float(spacing[1]) * 1000.0, float(spacing[0]) * 1000.0
        except (AttributeError, IndexError, KeyError):
            pass

        # Try top-level PixelSpacing
        try:
            spacing = ds.PixelSpacing
            return float(spacing[1]) * 1000.0, float(spacing[0]) * 1000.0
        except AttributeError:
            pass

        # Try ImagedVolumeWidth/Height + TotalPixelMatrix
        try:
            vol_w = float(ds.ImagedVolumeWidth)   # mm
            vol_h = float(ds.ImagedVolumeHeight)  # mm
            total_cols = int(ds.TotalPixelMatrixColumns)
            total_rows = int(ds.TotalPixelMatrixRows)
            if total_cols > 0 and total_rows > 0:
                px_x = (vol_w * 1000.0) / total_cols  # micrometers
                px_y = (vol_h * 1000.0) / total_rows
                return px_x, px_y
        except AttributeError:
            pass

        logger.warning("Could not extract pixel spacing, defaulting to 0.25 μm/px")
        return 0.25, 0.25  # typical 40x slide default

    def build_offset_table(self, level: DicomLevel) -> None:
        """
        Read the Basic Offset Table (BOT) or Extended Offset Table (EOT)
        from the DICOM file and populate level.frame_offsets and level.frame_lengths.

        This is called ONCE per instance and the result is cached.
        After this, read_frame_bytes() can seek directly to any frame.
        """
        if level.frame_offsets:
            return  # already built

        file_path = level.file_path
        transfer_syntax = level.transfer_syntax_uid

        # For uncompressed data, frames are fixed-size — compute offsets directly
        if transfer_syntax in (TS_EXPLICIT_VR_LITTLE_ENDIAN, TS_IMPLICIT_VR_LITTLE_ENDIAN):
            self._build_uncompressed_offsets(level)
            return

        # For encapsulated (compressed) data, parse the BOT/EOT
        self._build_encapsulated_offsets(level)

    def _build_uncompressed_offsets(self, level: DicomLevel) -> None:
        """Build frame offsets for uncompressed (raw) pixel data."""
        ds = pydicom.dcmread(level.file_path, stop_before_pixels=True)

        # Find PixelData tag offset in file
        pixel_data_offset = self._find_pixel_data_offset(level.file_path)
        level.pixel_data_offset = pixel_data_offset

        # Each frame is exactly rows * cols * samples_per_pixel * bytes_per_sample
        samples = int(getattr(ds, "SamplesPerPixel", 3))
        bits = int(getattr(ds, "BitsAllocated", 8))
        bytes_per_sample = bits // 8
        frame_size = level.rows * level.columns * samples * bytes_per_sample

        level.frame_offsets = [
            pixel_data_offset + i * frame_size
            for i in range(level.number_of_frames)
        ]
        level.frame_lengths = [frame_size] * level.number_of_frames
        logger.debug(f"Built uncompressed offsets: {level.number_of_frames} frames, {frame_size} bytes each")

    def _build_encapsulated_offsets(self, level: DicomLevel) -> None:
        """
        Parse Basic Offset Table (BOT) or Extended Offset Table (EOT)
        for encapsulated (compressed) pixel data.

        DICOM encapsulated pixel data structure:
          (7FE0,0010) PixelData OB
            Item (FFFE,E000) [Basic Offset Table]
            Item (FFFE,E000) [Frame 0 data]
            Item (FFFE,E000) [Frame 1 data]
            ...
            Sequence Delimiter (FFFE,E0DD)
        """
        with open(level.file_path, "rb") as f:
            # Find PixelData tag
            pixel_data_pos = self._find_pixel_data_offset_in_file(f)
            if pixel_data_pos < 0:
                raise ValueError(f"PixelData tag not found in {level.file_path}")

            level.pixel_data_offset = pixel_data_pos

            # Skip PixelData tag (4 bytes) + VR/length (4 or 12 bytes)
            f.seek(pixel_data_pos)
            tag_bytes = f.read(4)  # (7FE0,0010)

            # Check if Explicit VR
            vr_or_length = f.read(4)
            if vr_or_length[:2] in (b"OB", b"OW", b"OF", b"SQ", b"UC", b"UN", b"UR", b"UT"):
                # Explicit VR with 4-byte length field
                f.read(2)  # reserved
                f.read(4)  # length (FFFFFFFF for undefined)
            else:
                # Implicit VR or short explicit — length already read
                pass

            # Now at start of encapsulated sequence
            # Read Basic Offset Table item
            bot_item_tag = f.read(4)
            if bot_item_tag != b"\xFE\xFF\x00\xE0":
                # Not a standard BOT item tag — try to recover
                logger.warning(f"Unexpected BOT item tag in {level.file_path}, scanning frames")
                f.seek(f.tell() - 4)
                self._scan_frame_offsets(f, level)
                return

            bot_length_bytes = f.read(4)
            bot_length = struct.unpack("<I", bot_length_bytes)[0]

            if bot_length > 0:
                # BOT is present — read frame offsets
                bot_data = f.read(bot_length)
                num_offsets = bot_length // 4
                raw_offsets = struct.unpack(f"<{num_offsets}I", bot_data)

                # BOT offsets are relative to the first byte AFTER the BOT item
                first_frame_pos = f.tell()
                level.frame_offsets = [first_frame_pos + off for off in raw_offsets]

                # Read frame lengths by scanning item headers
                self._read_frame_lengths_from_items(f, level, first_frame_pos)
            else:
                # Empty BOT — must scan all frames (slow, done once)
                logger.info(f"Empty BOT in {level.file_path}, scanning frame offsets (one-time)")
                self._scan_frame_offsets(f, level)

    def _scan_frame_offsets(self, f: io.RawIOBase, level: DicomLevel) -> None:
        """
        Scan through encapsulated pixel data items to build offset table.
        Used when BOT is empty or missing. O(n) in file size, done once.
        """
        offsets = []
        lengths = []

        while True:
            item_tag = f.read(4)
            if len(item_tag) < 4:
                break

            if item_tag == b"\xFE\xFF\xDD\xE0":
                # Sequence delimiter
                break

            if item_tag != b"\xFE\xFF\x00\xE0":
                logger.warning(f"Unexpected tag during frame scan: {item_tag.hex()}")
                break

            length_bytes = f.read(4)
            if len(length_bytes) < 4:
                break
            length = struct.unpack("<I", length_bytes)[0]

            frame_data_pos = f.tell()
            offsets.append(frame_data_pos)
            lengths.append(length)

            f.seek(length, 1)  # skip frame data

        level.frame_offsets = offsets
        level.frame_lengths = lengths
        logger.debug(f"Scanned {len(offsets)} frame offsets from {level.file_path}")

    def _read_frame_lengths_from_items(
        self, f: io.RawIOBase, level: DicomLevel, first_frame_pos: int
    ) -> None:
        """Read frame lengths by visiting each item header."""
        lengths = []
        f.seek(first_frame_pos)

        for _ in range(level.number_of_frames):
            item_tag = f.read(4)
            if item_tag != b"\xFE\xFF\x00\xE0":
                break
            length = struct.unpack("<I", f.read(4))[0]
            lengths.append(length)
            f.seek(length, 1)

        level.frame_lengths = lengths

    def _find_pixel_data_offset(self, file_path: str) -> int:
        """Find byte offset of PixelData (7FE0,0010) tag in file."""
        with open(file_path, "rb") as f:
            return self._find_pixel_data_offset_in_file(f)

    def _find_pixel_data_offset_in_file(self, f) -> int:
        """Scan file for PixelData tag (7FE0,0010) in little-endian."""
        # PixelData tag bytes: E0 7F 10 00 (little-endian)
        target = b"\xE0\x7F\x10\x00"
        chunk_size = 65536
        overlap = 4
        pos = 0
        prev_tail = b""

        f.seek(0)
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            search_data = prev_tail + chunk
            idx = search_data.find(target)
            if idx >= 0:
                return pos - len(prev_tail) + idx
            prev_tail = search_data[-overlap:]
            pos += len(chunk)

        return -1

    def read_frame_bytes(self, level: DicomLevel, frame_index: int) -> bytes:
        """
        Read raw (compressed) bytes for a specific frame using seek.
        Offset table must be built first via build_offset_table().
        """
        if not level.frame_offsets:
            self.build_offset_table(level)

        if frame_index >= len(level.frame_offsets):
            raise IndexError(
                f"Frame {frame_index} out of range (max {len(level.frame_offsets) - 1})"
            )

        offset = level.frame_offsets[frame_index]
        length = level.frame_lengths[frame_index] if level.frame_lengths else None

        with open(level.file_path, "rb") as f:
            f.seek(offset)
            if length is not None:
                return f.read(length)
            else:
                # For uncompressed, length is fixed
                samples = 3  # assume RGB
                frame_size = level.rows * level.columns * samples
                return f.read(frame_size)

    def read_frame_bytes_for_tile(
        self, level: DicomLevel, tile_x: int, tile_y: int
    ) -> bytes:
        """
        Read raw frame bytes for a tile at grid position (tile_x, tile_y).
        """
        if not level.is_valid_tile(tile_x, tile_y):
            raise ValueError(
                f"Tile ({tile_x}, {tile_y}) out of bounds "
                f"(max {level.tiles_across - 1}, {level.tiles_down - 1})"
            )
        frame_index = level.tile_index(tile_x, tile_y)
        return self.read_frame_bytes(level, frame_index)