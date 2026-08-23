"""
Tile Decode Strategy

Implements the codec routing logic:
  - JPEG Baseline  → imagecodecs (libjpeg-turbo under the hood)
  - JPEG 2000      → imagecodecs (openjpeg under the hood)
  - Uncompressed   → numpy direct byte mapping
  - All others     → GDCM fallback (via pydicom + python-gdcm)

The output of every decoder is a PIL Image (RGB, 8-bit) ready to be
re-encoded as JPEG/PNG for the tile HTTP response.

Phase 1 implementation: imagecodecs + GDCM fallback.
Phase 3 hook: replace inner decode calls with Rust pyo3 extension.
"""

from __future__ import annotations

import io
import logging
from typing import Optional

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

# Transfer Syntax UIDs
TS_JPEG_BASELINE = "1.2.840.10008.1.2.4.50"
TS_JPEG2000_LOSSLESS = "1.2.840.10008.1.2.4.90"
TS_JPEG2000_LOSSY = "1.2.840.10008.1.2.4.91"
TS_JPEG_LS_LOSSLESS = "1.2.840.10008.1.2.4.80"
TS_JPEG_LS_LOSSY = "1.2.840.10008.1.2.4.81"
TS_EXPLICIT_VR_LE = "1.2.840.10008.1.2.1"
TS_IMPLICIT_VR_LE = "1.2.840.10008.1.2"
TS_RLE_LOSSLESS = "1.2.840.10008.1.2.5"


def _try_import_imagecodecs():
    try:
        import imagecodecs
        return imagecodecs
    except ImportError:
        return None


def _try_import_gdcm():
    try:
        import gdcm
        return gdcm
    except ImportError:
        try:
            # Some distributions expose it as python-gdcm
            import gdcm as gdcm_mod
            return gdcm_mod
        except ImportError:
            return None


class TileDecoder:
    """
    Routes raw frame bytes to the appropriate codec and returns a PIL Image.

    Usage:
        decoder = TileDecoder()
        pil_image = decoder.decode(
            frame_bytes=raw_bytes,
            transfer_syntax_uid="1.2.840.10008.1.2.4.50",
            rows=256,
            cols=256,
            samples_per_pixel=3,
            bits_allocated=8,
        )
    """

    def __init__(self):
        self._imagecodecs = _try_import_imagecodecs()
        self._gdcm = _try_import_gdcm()

        if self._imagecodecs:
            logger.info("imagecodecs available — fast path enabled (libjpeg-turbo + openjpeg)")
        else:
            logger.warning("imagecodecs not available — falling back to Pillow for JPEG")

        if self._gdcm:
            logger.info("GDCM available — fallback decoder enabled")
        else:
            logger.warning("GDCM not available — some transfer syntaxes may fail")

    def decode(
        self,
        frame_bytes: bytes,
        transfer_syntax_uid: str,
        rows: int,
        cols: int,
        samples_per_pixel: int = 3,
        bits_allocated: int = 8,
        photometric_interpretation: str = "RGB",
    ) -> Image.Image:
        """
        Decode raw frame bytes to a PIL Image.

        Args:
            frame_bytes: Raw compressed (or uncompressed) frame data
            transfer_syntax_uid: DICOM Transfer Syntax UID
            rows: Tile height in pixels
            cols: Tile width in pixels
            samples_per_pixel: 1 (grayscale) or 3 (RGB/YBR)
            bits_allocated: 8 or 16
            photometric_interpretation: "RGB", "YBR_FULL_422", "MONOCHROME2", etc.

        Returns:
            PIL Image in RGB mode (or L for grayscale)
        """
        ts = transfer_syntax_uid

        try:
            if ts == TS_JPEG_BASELINE:
                return self._decode_jpeg_baseline(frame_bytes, photometric_interpretation)

            elif ts in (TS_JPEG2000_LOSSLESS, TS_JPEG2000_LOSSY):
                return self._decode_jpeg2000(
                    frame_bytes, rows, cols, samples_per_pixel,
                    bits_allocated, photometric_interpretation
                )

            elif ts in (TS_EXPLICIT_VR_LE, TS_IMPLICIT_VR_LE):
                return self._decode_uncompressed(
                    frame_bytes, rows, cols, samples_per_pixel,
                    bits_allocated, photometric_interpretation
                )

            elif ts in (TS_JPEG_LS_LOSSLESS, TS_JPEG_LS_LOSSY):
                return self._decode_jpeg_ls(
                    frame_bytes, rows, cols, samples_per_pixel,
                    bits_allocated, photometric_interpretation
                )

            else:
                # GDCM fallback for all other transfer syntaxes
                logger.debug(f"Using GDCM fallback for transfer syntax: {ts}")
                return self._decode_gdcm_fallback(
                    frame_bytes, ts, rows, cols, samples_per_pixel,
                    bits_allocated, photometric_interpretation
                )

        except Exception as e:
            logger.error(f"Decode failed for TS {ts}: {e}, trying GDCM fallback")
            try:
                return self._decode_gdcm_fallback(
                    frame_bytes, ts, rows, cols, samples_per_pixel,
                    bits_allocated, photometric_interpretation
                )
            except Exception as e2:
                logger.error(f"GDCM fallback also failed: {e2}")
                # Return a placeholder tile (magenta = decode error indicator)
                return self._error_tile(rows, cols)

    # ------------------------------------------------------------------ #
    # Fast path decoders
    # ------------------------------------------------------------------ #

    def _decode_jpeg_baseline(
        self, frame_bytes: bytes, photometric_interpretation: str
    ) -> Image.Image:
        """
        Decode JPEG Baseline (Process 1) using imagecodecs (libjpeg-turbo).
        Falls back to Pillow if imagecodecs is unavailable.
        """
        if self._imagecodecs:
            try:
                arr = self._imagecodecs.jpeg_decode(frame_bytes)
                img = Image.fromarray(arr)
            except Exception:
                # Pillow fallback
                img = Image.open(io.BytesIO(frame_bytes))
        else:
            img = Image.open(io.BytesIO(frame_bytes))

        img = img.convert("RGB")

        # Handle YBR_FULL_422 color space (common in DICOM JPEG)
        if "YBR" in photometric_interpretation:
            img = self._ybr_to_rgb(img)

        return img

    def _decode_jpeg2000(
        self,
        frame_bytes: bytes,
        rows: int,
        cols: int,
        samples_per_pixel: int,
        bits_allocated: int,
        photometric_interpretation: str,
    ) -> Image.Image:
        """
        Decode JPEG 2000 (lossless or lossy) using imagecodecs (OpenJPEG).
        """
        if self._imagecodecs:
            try:
                arr = self._imagecodecs.jpeg2k_decode(frame_bytes)
                if arr.dtype != np.uint8:
                    # Normalize 16-bit to 8-bit for display
                    arr = (arr / arr.max() * 255).astype(np.uint8) if arr.max() > 0 else arr.astype(np.uint8)
                img = Image.fromarray(arr)
            except Exception as e:
                logger.warning(f"imagecodecs JPEG2000 decode failed: {e}, trying Pillow")
                img = Image.open(io.BytesIO(frame_bytes))
        else:
            # Pillow supports JPEG2000 via openjpeg
            img = Image.open(io.BytesIO(frame_bytes))

        return img.convert("RGB")

    def _decode_uncompressed(
        self,
        frame_bytes: bytes,
        rows: int,
        cols: int,
        samples_per_pixel: int,
        bits_allocated: int,
        photometric_interpretation: str,
    ) -> Image.Image:
        """
        Decode uncompressed (raw) pixel data via direct numpy byte mapping.
        """
        bytes_per_sample = bits_allocated // 8
        dtype = np.uint8 if bytes_per_sample == 1 else np.uint16

        arr = np.frombuffer(frame_bytes, dtype=dtype)

        if samples_per_pixel == 1:
            arr = arr.reshape((rows, cols))
            if bits_allocated == 16:
                # Scale to 8-bit for display
                arr = (arr >> 8).astype(np.uint8)
            img = Image.fromarray(arr, mode="L").convert("RGB")
        else:
            arr = arr.reshape((rows, cols, samples_per_pixel))
            if bits_allocated == 16:
                arr = (arr >> 8).astype(np.uint8)
            img = Image.fromarray(arr.astype(np.uint8), mode="RGB")

        return img

    def _decode_jpeg_ls(
        self,
        frame_bytes: bytes,
        rows: int,
        cols: int,
        samples_per_pixel: int,
        bits_allocated: int,
        photometric_interpretation: str,
    ) -> Image.Image:
        """
        Decode JPEG-LS using imagecodecs.
        Falls back to GDCM if unavailable.
        """
        if self._imagecodecs and hasattr(self._imagecodecs, "jpegls_decode"):
            try:
                arr = self._imagecodecs.jpegls_decode(frame_bytes)
                return Image.fromarray(arr).convert("RGB")
            except Exception as e:
                logger.warning(f"imagecodecs JPEG-LS decode failed: {e}")

        # GDCM fallback
        return self._decode_gdcm_fallback(
            frame_bytes, TS_JPEG_LS_LOSSLESS, rows, cols,
            samples_per_pixel, bits_allocated, photometric_interpretation
        )

    # ------------------------------------------------------------------ #
    # GDCM fallback decoder
    # ------------------------------------------------------------------ #

    def _decode_gdcm_fallback(
        self,
        frame_bytes: bytes,
        transfer_syntax_uid: str,
        rows: int,
        cols: int,
        samples_per_pixel: int,
        bits_allocated: int,
        photometric_interpretation: str,
    ) -> Image.Image:
        """
        Decode using GDCM — handles virtually all DICOM transfer syntaxes.
        Slower than native codecs but universal.

        We construct a minimal in-memory DICOM dataset with just the pixel
        data and required attributes, then use GDCM to decode it.
        """
        if self._gdcm is None:
            raise RuntimeError("GDCM not available and no other decoder succeeded")

        gdcm = self._gdcm

        # Build a minimal DICOM file in memory for GDCM to decode
        # This is the most reliable approach for GDCM Python bindings
        try:
            import pydicom
            from pydicom.dataset import Dataset, FileDataset
            from pydicom.sequence import Sequence
            from pydicom.uid import UID

            # Create minimal dataset
            file_meta = pydicom.Dataset()
            file_meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.77.1.6"
            file_meta.MediaStorageSOPInstanceUID = "1.2.3.4.5"
            file_meta.TransferSyntaxUID = UID(transfer_syntax_uid)

            ds = FileDataset(None, {}, file_meta=file_meta, preamble=b"\x00" * 128)
            ds.Rows = rows
            ds.Columns = cols
            ds.SamplesPerPixel = samples_per_pixel
            ds.BitsAllocated = bits_allocated
            ds.BitsStored = bits_allocated
            ds.HighBit = bits_allocated - 1
            ds.PixelRepresentation = 0
            ds.PhotometricInterpretation = photometric_interpretation
            ds.NumberOfFrames = 1

            # Set pixel data
            if transfer_syntax_uid in (TS_EXPLICIT_VR_LE, TS_IMPLICIT_VR_LE):
                ds.PixelData = frame_bytes
            else:
                # Encapsulated: wrap in basic offset table + item
                from pydicom.encaps import encapsulate
                ds.PixelData = encapsulate([frame_bytes])

            # Use pydicom + GDCM handler to decode
            import pydicom.config
            pydicom.config.pixel_data_handlers = ["gdcm"]

            pixel_array = ds.pixel_array  # triggers GDCM decode

            if pixel_array.dtype != np.uint8:
                pixel_array = (pixel_array / pixel_array.max() * 255).astype(np.uint8)

            if samples_per_pixel == 1:
                img = Image.fromarray(pixel_array, mode="L").convert("RGB")
            else:
                img = Image.fromarray(pixel_array, mode="RGB")

            return img

        except Exception as e:
            logger.error(f"GDCM decode via pydicom failed: {e}")
            raise

    # ------------------------------------------------------------------ #
    # Color space conversion
    # ------------------------------------------------------------------ #

    def _ybr_to_rgb(self, img: Image.Image) -> Image.Image:
        """
        Convert YBR_FULL_422 to RGB.
        DICOM JPEG often stores in YCbCr; PIL's JPEG decoder handles this
        automatically, but explicit conversion is provided as a safety net.
        """
        # PIL already converts JPEG YCbCr to RGB on open, so this is usually a no-op
        return img.convert("RGB")

    # ------------------------------------------------------------------ #
    # Error tile
    # ------------------------------------------------------------------ #

    def _error_tile(self, rows: int, cols: int) -> Image.Image:
        """Return a magenta placeholder tile to indicate a decode error."""
        img = Image.new("RGB", (cols, rows), color=(255, 0, 255))
        return img


# Module-level singleton
_decoder: Optional[TileDecoder] = None


def get_decoder() -> TileDecoder:
    global _decoder
    if _decoder is None:
        _decoder = TileDecoder()
    return _decoder


def decode_frame(
    frame_bytes: bytes,
    transfer_syntax_uid: str,
    rows: int,
    cols: int,
    samples_per_pixel: int = 3,
    bits_allocated: int = 8,
    photometric_interpretation: str = "RGB",
) -> Image.Image:
    """Convenience function — decode a single frame using the global decoder."""
    return get_decoder().decode(
        frame_bytes=frame_bytes,
        transfer_syntax_uid=transfer_syntax_uid,
        rows=rows,
        cols=cols,
        samples_per_pixel=samples_per_pixel,
        bits_allocated=bits_allocated,
        photometric_interpretation=photometric_interpretation,
    )