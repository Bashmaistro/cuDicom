"""
DicomWSIAdapter — WSIAdapter implementation for DICOM WSI files.

Wraps the existing DICOM parser and codec infrastructure behind the
format-agnostic WSIAdapter interface. The tile server, annotation API,
and rendering pipeline interact only with WSIAdapter — they have no
knowledge of DICOM-specific details.
"""

from __future__ import annotations

import io
import logging
import math
from pathlib import Path
from typing import Optional

from app.wsi.base import (
    WSIAdapter,
    WSIFormat,
    WSILevelInfo,
    WSIMetadata,
)

logger = logging.getLogger(__name__)


class DicomWSIAdapter(WSIAdapter):
    """
    WSIAdapter for DICOM Whole Slide Images.

    Delegates to:
      - app.dicom.parser.DicomWSIParser  — metadata + offset table
      - app.codec.decoder.FrameDecoder   — frame decode (JPEG/J2K/raw/GDCM)
    """

    def __init__(self, file_path: str | Path):
        super().__init__(file_path)
        self._parser = None   # lazy-loaded DicomWSIParser
        self._decoder = None  # lazy-loaded FrameDecoder

    # ---------------------------------------------------------------- #
    # Lazy initialization
    # ---------------------------------------------------------------- #

    def _get_parser(self):
        if self._parser is None:
            from app.dicom.parser import DicomWSIParser
            self._parser = DicomWSIParser(str(self._file_path))
        return self._parser

    def _get_decoder(self):
        if self._decoder is None:
            from app.codec.decoder import FrameDecoder
            self._decoder = FrameDecoder()
        return self._decoder

    # ---------------------------------------------------------------- #
    # WSIAdapter abstract method implementations
    # ---------------------------------------------------------------- #

    def _load_metadata(self) -> WSIMetadata:
        """Parse DICOM metadata and normalize into WSIMetadata."""
        parser = self._get_parser()
        dicom_meta = parser.get_metadata()

        levels: list[WSILevelInfo] = []
        for lvl in dicom_meta.get("levels", []):
            cols = lvl["totalPixelMatrixCols"]
            rows = lvl["totalPixelMatrixRows"]
            tile_w = lvl["columns"]
            tile_h = lvl["rows"]
            tiles_across = math.ceil(cols / tile_w)
            tiles_down = math.ceil(rows / tile_h)
            base_cols = dicom_meta["totalPixelMatrixCols"]
            downsample = base_cols / cols if cols > 0 else 1.0
            px_x = dicom_meta.get("pixelSpacingX", 0.0) * downsample
            px_y = dicom_meta.get("pixelSpacingY", 0.0) * downsample

            levels.append(WSILevelInfo(
                level_index=lvl["levelIndex"],
                total_pixel_matrix_cols=cols,
                total_pixel_matrix_rows=rows,
                tile_width=tile_w,
                tile_height=tile_h,
                tiles_across=tiles_across,
                tiles_down=tiles_down,
                downsample_factor=downsample,
                pixel_spacing_x=px_x,
                pixel_spacing_y=px_y,
                compression=lvl.get("codec", "unknown"),
                native_handle=lvl.get("sopInstanceUID", ""),
            ))

        slide_id = dicom_meta.get("seriesInstanceUID", "")
        for_uid = dicom_meta.get("frameOfReferenceUID", slide_id)

        return WSIMetadata(
            slide_id=slide_id,
            frame_of_reference_uid=for_uid,
            source_format=WSIFormat.DICOM,
            file_path=str(self._file_path),
            patient_id=dicom_meta.get("patientID", ""),
            patient_name=dicom_meta.get("patientName", ""),
            study_instance_uid=dicom_meta.get("studyInstanceUID", ""),
            series_instance_uid=slide_id,
            study_date=dicom_meta.get("studyDate"),
            study_description=dicom_meta.get("studyDescription", ""),
            series_description=dicom_meta.get("seriesDescription", ""),
            modality=dicom_meta.get("modality", "SM"),
            pixel_spacing_x=dicom_meta.get("pixelSpacingX", 0.0),
            pixel_spacing_y=dicom_meta.get("pixelSpacingY", 0.0),
            imaged_volume_width=dicom_meta.get("imagedVolumeWidth", 0.0),
            imaged_volume_height=dicom_meta.get("imagedVolumeHeight", 0.0),
            total_pixel_matrix_cols=dicom_meta.get("totalPixelMatrixCols", 0),
            total_pixel_matrix_rows=dicom_meta.get("totalPixelMatrixRows", 0),
            num_levels=len(levels),
            levels=levels,
            extra={
                "transferSyntaxUID": dicom_meta.get("transferSyntaxUID", ""),
            },
        )

    def get_tile(
        self,
        level: int,
        x: int,
        y: int,
        output_format: str = "JPEG",
    ) -> bytes:
        """
        Return decoded tile at pyramid level `level`, column `x`, row `y`.
        Delegates to the existing DicomWSIParser + FrameDecoder pipeline.
        """
        parser = self._get_parser()
        decoder = self._get_decoder()

        try:
            # Get the SOP Instance UID for this level
            meta = self.get_metadata()
            if level >= len(meta.levels):
                return self._placeholder_tile(output_format)

            level_info = meta.levels[level]
            instance_uid = level_info.native_handle

            # Read raw compressed frame bytes from DICOM file
            raw_bytes = parser.read_frame(instance_uid, x, y)
            if raw_bytes is None:
                return self._placeholder_tile(output_format)

            # Decode using the codec infrastructure
            transfer_syntax = meta.extra.get("transferSyntaxUID", "")
            pixel_array = decoder.decode_frame(
                raw_bytes,
                transfer_syntax_uid=transfer_syntax,
                rows=level_info.tile_height,
                cols=level_info.tile_width,
                samples_per_pixel=3,
                bits_allocated=8,
            )

            # Re-encode to output format
            return decoder.encode_image(
                pixel_array,
                output_format=output_format,
                quality=85,
            )

        except Exception as e:
            logger.warning(f"DicomWSIAdapter.get_tile({level},{x},{y}) failed: {e}")
            return self._placeholder_tile(output_format)

    def get_thumbnail(self, max_size: int = 512) -> bytes:
        """Return a thumbnail from the lowest-resolution pyramid level."""
        parser = self._get_parser()
        decoder = self._get_decoder()

        try:
            meta = self.get_metadata()
            if not meta.levels:
                return self._placeholder_tile("PNG")

            # Use the lowest-resolution level (last in list)
            lowest = meta.levels[-1]
            instance_uid = lowest.native_handle

            # Read the center tile of the lowest level
            cx = lowest.tiles_across // 2
            cy = lowest.tiles_down // 2
            raw_bytes = parser.read_frame(instance_uid, cx, cy)
            if raw_bytes is None:
                return self._placeholder_tile("PNG")

            transfer_syntax = meta.extra.get("transferSyntaxUID", "")
            pixel_array = decoder.decode_frame(
                raw_bytes,
                transfer_syntax_uid=transfer_syntax,
                rows=lowest.tile_height,
                cols=lowest.tile_width,
                samples_per_pixel=3,
                bits_allocated=8,
            )

            # Resize to thumbnail
            return decoder.encode_thumbnail(pixel_array, max_size=max_size)

        except Exception as e:
            logger.warning(f"DicomWSIAdapter.get_thumbnail() failed: {e}")
            return self._placeholder_tile("PNG")

    def close(self) -> None:
        """Release file handles held by the parser."""
        if self._parser is not None:
            try:
                self._parser.close()
            except Exception:
                pass
            self._parser = None

    # ---------------------------------------------------------------- #
    # Helpers
    # ---------------------------------------------------------------- #

    def _placeholder_tile(self, fmt: str = "JPEG") -> bytes:
        """Return a small gray placeholder tile for missing/error tiles."""
        try:
            from PIL import Image
            img = Image.new("RGB", (256, 256), color=(30, 30, 30))
            buf = io.BytesIO()
            img.save(buf, format=fmt if fmt != "JPEG" else "JPEG", quality=60)
            return buf.getvalue()
        except Exception:
            # Absolute fallback: minimal valid JPEG
            return (
                b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
                b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t"
                b"\x08\n\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a"
                b"\x1f\x1e\x1d\x1a\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\x1e"
                b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
                b"\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00"
                b"\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b"
                b"\xff\xc4\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04"
                b"\x04\x00\x00\x01}\x01\x02\x03\x00\x04\x11\x05\x12!1A\x06\x13Qa"
                b"\x07\"q\x142\x81\x91\xa1\x08#B\xb1\xc1\x15R\xd1\xf0$3br"
                b"\x82\t\n\x16\x17\x18\x19\x1a%&'()*456789:CDEFGHIJ"
                b"STUVWXYZ\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xfb\xd4P\x00\x00\x00\xff\xd9"
            )