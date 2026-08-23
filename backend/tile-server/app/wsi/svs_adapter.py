"""
SVSAdapter — WSIAdapter implementation for Aperio SVS (and generic TIFF) files.

Architecture:
  Fast path:  tifffile — direct IFD/tile seek, no full-file read.
              Extracts raw compressed bytes and routes to the existing
              imagecodecs/GDCM codec infrastructure.
  Fallback:   openslide-python — handles edge cases, old SVS variants,
              NDPI, and any TIFF that tifffile can't parse cleanly.

FrameOfReferenceUID:
  SVS has no native equivalent of DICOM's FrameOfReferenceUID.
  We generate a deterministic UUID5 from stable metadata fields:
    - MPP (microns per pixel)
    - AppMag (objective magnification)
    - Slide width and height at level 0
    - Filename stem (without path/extension)
  This ensures the same physical slide always gets the same UID,
  even if the file is copied or re-exported with the same metadata.
"""

from __future__ import annotations

import io
import logging
import math
import re
from pathlib import Path
from typing import Optional

from app.wsi.base import (
    WSIAdapter,
    WSIFormat,
    WSILevelInfo,
    WSIMetadata,
    generate_stable_uid,
    generate_frame_of_reference_uid,
    file_content_hash,
)

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ #
# Aperio SVS ImageDescription metadata parser
# ------------------------------------------------------------------ #

def parse_aperio_image_description(desc: str) -> dict:
    """
    Parse the Aperio-specific ImageDescription tag.

    Format example:
        Aperio Image Library v12.0.15
        46920x33014 [0,100 46000x32914] (256x256) JPEG/RGB Q=70
        |AppMag = 40|StripeWidth = 2040|ScanScope ID = SS1234|...
        |MPP = 0.2528|Left = 25.691|Top = 23.400|...

    Returns a dict of key-value pairs from the pipe-separated section.
    """
    result: dict = {}
    if not desc:
        return result

    # Extract key=value pairs from pipe-separated section
    # The first line is free-form text; key=value pairs start after the first |
    pipe_section = desc.split("|", 1)[-1] if "|" in desc else ""
    for part in pipe_section.split("|"):
        part = part.strip()
        if "=" in part:
            key, _, value = part.partition("=")
            result[key.strip()] = value.strip()

    # Also try to extract dimensions from the first line
    # Pattern: "WIDTHxHEIGHT [...]"
    dim_match = re.search(r"(\d+)x(\d+)", desc.split("\n")[0] if "\n" in desc else desc)
    if dim_match and "width" not in result:
        result["_width"] = int(dim_match.group(1))
        result["_height"] = int(dim_match.group(2))

    return result


# ------------------------------------------------------------------ #
# SVSAdapter
# ------------------------------------------------------------------ #

class SVSAdapter(WSIAdapter):
    """
    WSIAdapter for Aperio SVS and generic TIFF WSI files.

    Tile access strategy:
      1. Try tifffile (fast, seek-based, no full-file read)
      2. Fall back to openslide-python if tifffile fails

    Both paths produce the same output: decoded JPEG/PNG bytes
    ready to serve as HTTP responses.
    """

    def __init__(self, file_path: str | Path):
        super().__init__(file_path)
        self._tiff = None          # tifffile.TiffFile handle
        self._openslide = None     # openslide.OpenSlide handle
        self._use_openslide = False
        self._aperio_meta: dict = {}

    # ---------------------------------------------------------------- #
    # Lazy initialization
    # ---------------------------------------------------------------- #

    def _get_tiff(self):
        """Open tifffile handle (lazy)."""
        if self._tiff is None and not self._use_openslide:
            try:
                import tifffile
                self._tiff = tifffile.TiffFile(str(self._file_path))
            except Exception as e:
                logger.warning(f"tifffile failed to open {self._file_path.name}: {e}. Falling back to openslide.")
                self._use_openslide = True
                self._tiff = None
        return self._tiff

    def _get_openslide(self):
        """Open openslide handle (lazy, fallback)."""
        if self._openslide is None:
            try:
                import openslide
                self._openslide = openslide.OpenSlide(str(self._file_path))
            except Exception as e:
                raise RuntimeError(
                    f"Both tifffile and openslide failed to open {self._file_path.name}: {e}"
                )
        return self._openslide

    # ---------------------------------------------------------------- #
    # Metadata loading
    # ---------------------------------------------------------------- #

    def _load_metadata(self) -> WSIMetadata:
        """Parse SVS metadata and normalize into WSIMetadata."""
        try:
            return self._load_metadata_tifffile()
        except Exception as e:
            logger.warning(f"tifffile metadata failed: {e}. Trying openslide.")
            try:
                return self._load_metadata_openslide()
            except Exception as e2:
                raise RuntimeError(
                    f"Failed to load metadata from {self._file_path.name}: {e2}"
                )

    def _load_metadata_tifffile(self) -> WSIMetadata:
        """Load metadata using tifffile."""
        import tifffile

        tiff = self._get_tiff()
        if tiff is None:
            raise RuntimeError("tifffile handle not available")

        # Parse Aperio ImageDescription from the first IFD
        aperio_meta: dict = {}
        first_page = tiff.pages[0]
        if hasattr(first_page, "description") and first_page.description:
            aperio_meta = parse_aperio_image_description(first_page.description)
            self._aperio_meta = aperio_meta

        # Extract MPP (microns per pixel)
        mpp = float(aperio_meta.get("MPP", 0.0))
        if mpp == 0.0:
            # Try XResolution tag (pixels per cm → convert to μm/px)
            try:
                xres = first_page.tags.get("XResolution")
                if xres:
                    val = xres.value
                    if isinstance(val, tuple) and len(val) == 2 and val[0] > 0:
                        # ResolutionUnit: 2=inch, 3=cm
                        res_unit = first_page.tags.get("ResolutionUnit")
                        unit_val = res_unit.value if res_unit else 2
                        px_per_unit = val[0] / val[1] if val[1] != 0 else val[0]
                        if unit_val == 3:  # cm
                            mpp = 10000.0 / px_per_unit  # cm → μm
                        else:  # inch
                            mpp = 25400.0 / px_per_unit  # inch → μm
            except Exception:
                pass

        objective_power = None
        try:
            objective_power = float(aperio_meta.get("AppMag", 0)) or None
        except (ValueError, TypeError):
            pass

        # Build pyramid levels from TIFF series/pages
        levels = self._extract_levels_tifffile(tiff, mpp)

        if not levels:
            raise RuntimeError("No pyramid levels found in TIFF file")

        level0 = levels[0]
        total_cols = level0.total_pixel_matrix_cols
        total_rows = level0.total_pixel_matrix_rows

        # Generate stable IDs
        slide_id = self._generate_slide_id(aperio_meta, total_cols, total_rows, mpp)
        for_uid = self._generate_for_uid(aperio_meta, total_cols, total_rows, mpp)

        # Physical dimensions in mm
        imaged_width = (total_cols * mpp / 1000.0) if mpp > 0 else 0.0
        imaged_height = (total_rows * mpp / 1000.0) if mpp > 0 else 0.0

        series_desc = aperio_meta.get("ScanScope ID", "") or self._file_path.stem

        return WSIMetadata(
            slide_id=slide_id,
            frame_of_reference_uid=for_uid,
            source_format=WSIFormat.SVS,
            file_path=str(self._file_path),
            series_description=series_desc,
            modality="SM",
            pixel_spacing_x=mpp,
            pixel_spacing_y=mpp,
            imaged_volume_width=imaged_width,
            imaged_volume_height=imaged_height,
            objective_power=objective_power,
            total_pixel_matrix_cols=total_cols,
            total_pixel_matrix_rows=total_rows,
            num_levels=len(levels),
            levels=levels,
            extra={
                "aperio": aperio_meta,
                "mpp": mpp,
                "appMag": objective_power,
            },
        )

    def _extract_levels_tifffile(self, tiff, base_mpp: float) -> list[WSILevelInfo]:
        """Extract pyramid levels from tifffile pages/series."""
        import tifffile

        levels: list[WSILevelInfo] = []

        # Try series-based access first (tifffile >= 2021)
        if tiff.series:
            series = tiff.series[0]  # Main image series
            for i, level_series in enumerate(series.levels):
                page = level_series.pages[0]
                cols = level_series.shape[-1] if len(level_series.shape) >= 2 else page.imagewidth
                rows = level_series.shape[-2] if len(level_series.shape) >= 2 else page.imagelength

                tile_w = getattr(page, "tilewidth", None) or getattr(page, "tile_width", 256) or 256
                tile_h = getattr(page, "tilelength", None) or getattr(page, "tile_height", 256) or 256

                tiles_across = math.ceil(cols / tile_w)
                tiles_down = math.ceil(rows / tile_h)

                base_cols = levels[0].total_pixel_matrix_cols if levels else cols
                downsample = base_cols / cols if cols > 0 else (2 ** i)
                level_mpp = base_mpp * downsample

                compression = self._tiff_compression_name(page)

                levels.append(WSILevelInfo(
                    level_index=i,
                    total_pixel_matrix_cols=cols,
                    total_pixel_matrix_rows=rows,
                    tile_width=tile_w,
                    tile_height=tile_h,
                    tiles_across=tiles_across,
                    tiles_down=tiles_down,
                    downsample_factor=downsample,
                    pixel_spacing_x=level_mpp,
                    pixel_spacing_y=level_mpp,
                    compression=compression,
                    native_handle=str(i),  # level index as handle
                ))
            return levels

        # Fallback: iterate pages directly (older tifffile or non-series TIFF)
        prev_cols = None
        level_idx = 0
        for page in tiff.pages:
            cols = page.imagewidth
            rows = page.imagelength
            # Skip thumbnail/label pages (much smaller than main image)
            if prev_cols is not None and cols < prev_cols * 0.1:
                continue
            tile_w = getattr(page, "tilewidth", None) or 256
            tile_h = getattr(page, "tilelength", None) or 256
            tiles_across = math.ceil(cols / tile_w)
            tiles_down = math.ceil(rows / tile_h)
            base_cols = levels[0].total_pixel_matrix_cols if levels else cols
            downsample = base_cols / cols if cols > 0 else (2 ** level_idx)
            level_mpp = base_mpp * downsample
            compression = self._tiff_compression_name(page)

            levels.append(WSILevelInfo(
                level_index=level_idx,
                total_pixel_matrix_cols=cols,
                total_pixel_matrix_rows=rows,
                tile_width=tile_w,
                tile_height=tile_h,
                tiles_across=tiles_across,
                tiles_down=tiles_down,
                downsample_factor=downsample,
                pixel_spacing_x=level_mpp,
                pixel_spacing_y=level_mpp,
                compression=compression,
                native_handle=str(level_idx),
            ))
            prev_cols = cols
            level_idx += 1

        return levels

    def _tiff_compression_name(self, page) -> str:
        """Map tifffile compression code to a human-readable name."""
        try:
            comp = page.compression
            comp_val = comp.value if hasattr(comp, "value") else int(comp)
            mapping = {
                1: "raw",
                5: "lzw",
                6: "jpeg_old",
                7: "jpeg",
                8: "deflate",
                33003: "jpeg2000_ycbcr",
                33004: "jpeg2000_rgb",
                33005: "jpeg2000",
                34712: "jpeg2000",
                34892: "jpeg_lossless",
            }
            return mapping.get(comp_val, f"tiff_{comp_val}")
        except Exception:
            return "unknown"

    def _load_metadata_openslide(self) -> WSIMetadata:
        """Load metadata using openslide (fallback path)."""
        import openslide

        slide = self._get_openslide()
        props = slide.properties

        mpp_x = float(props.get(openslide.PROPERTY_NAME_MPP_X, 0.0))
        mpp_y = float(props.get(openslide.PROPERTY_NAME_MPP_Y, 0.0))
        mpp = mpp_x or mpp_y

        objective_power = None
        try:
            objective_power = float(props.get(openslide.PROPERTY_NAME_OBJECTIVE_POWER, 0)) or None
        except (ValueError, TypeError):
            pass

        total_cols, total_rows = slide.dimensions

        levels: list[WSILevelInfo] = []
        for i in range(slide.level_count):
            cols, rows = slide.level_dimensions[i]
            downsample = slide.level_downsamples[i]
            level_mpp = mpp * downsample

            # openslide doesn't expose tile size directly; use 256 as default
            tile_w, tile_h = 256, 256
            tiles_across = math.ceil(cols / tile_w)
            tiles_down = math.ceil(rows / tile_h)

            levels.append(WSILevelInfo(
                level_index=i,
                total_pixel_matrix_cols=cols,
                total_pixel_matrix_rows=rows,
                tile_width=tile_w,
                tile_height=tile_h,
                tiles_across=tiles_across,
                tiles_down=tiles_down,
                downsample_factor=downsample,
                pixel_spacing_x=level_mpp,
                pixel_spacing_y=level_mpp,
                compression="jpeg",  # openslide always returns RGB
                native_handle=f"openslide:{i}",
            ))

        aperio_meta = {k: v for k, v in props.items()}
        self._aperio_meta = aperio_meta

        slide_id = self._generate_slide_id(aperio_meta, total_cols, total_rows, mpp)
        for_uid = self._generate_for_uid(aperio_meta, total_cols, total_rows, mpp)

        imaged_width = (total_cols * mpp / 1000.0) if mpp > 0 else 0.0
        imaged_height = (total_rows * mpp / 1000.0) if mpp > 0 else 0.0

        return WSIMetadata(
            slide_id=slide_id,
            frame_of_reference_uid=for_uid,
            source_format=WSIFormat.SVS,
            file_path=str(self._file_path),
            series_description=self._file_path.stem,
            modality="SM",
            pixel_spacing_x=mpp,
            pixel_spacing_y=mpp,
            imaged_volume_width=imaged_width,
            imaged_volume_height=imaged_height,
            objective_power=objective_power,
            total_pixel_matrix_cols=total_cols,
            total_pixel_matrix_rows=total_rows,
            num_levels=len(levels),
            levels=levels,
            extra={"aperio": aperio_meta, "mpp": mpp, "appMag": objective_power},
        )

    # ---------------------------------------------------------------- #
    # Tile access
    # ---------------------------------------------------------------- #

    def get_tile(
        self,
        level: int,
        x: int,
        y: int,
        output_format: str = "JPEG",
    ) -> bytes:
        """Return decoded tile at pyramid level `level`, column `x`, row `y`."""
        meta = self.get_metadata()
        if level >= len(meta.levels):
            return self._placeholder_tile(output_format)

        level_info = meta.levels[level]

        # Validate tile coordinates
        if x < 0 or x >= level_info.tiles_across or y < 0 or y >= level_info.tiles_down:
            return self._placeholder_tile(output_format)

        # Try tifffile fast path first
        if not self._use_openslide:
            try:
                return self._get_tile_tifffile(level_info, x, y, output_format)
            except Exception as e:
                logger.warning(f"tifffile tile({level},{x},{y}) failed: {e}. Falling back to openslide.")
                self._use_openslide = True

        # Fallback: openslide
        try:
            return self._get_tile_openslide(level_info, x, y, output_format)
        except Exception as e:
            logger.warning(f"openslide tile({level},{x},{y}) failed: {e}")
            return self._placeholder_tile(output_format)

    def _get_tile_tifffile(
        self,
        level_info: WSILevelInfo,
        x: int,
        y: int,
        output_format: str,
    ) -> bytes:
        """Read tile using tifffile (seek-based, no full-file read)."""
        import tifffile
        import numpy as np
        from PIL import Image

        tiff = self._get_tiff()
        if tiff is None:
            raise RuntimeError("tifffile not available")

        level_idx = level_info.level_index

        # Get the correct page/series for this level
        if tiff.series:
            series = tiff.series[0]
            level_series = series.levels[level_idx]
            page = level_series.pages[0]
        else:
            page = tiff.pages[level_idx]

        tile_w = level_info.tile_width
        tile_h = level_info.tile_height

        # Check if this is a tiled TIFF (preferred) or stripped
        if hasattr(page, "tilewidth") and page.tilewidth:
            # Tiled TIFF: read specific tile by index
            tile_index = y * level_info.tiles_across + x
            try:
                # tifffile >= 2022: page.decode_tile(tile_index)
                raw_data = page.decode_tile(tile_index)
                if isinstance(raw_data, np.ndarray):
                    img = Image.fromarray(raw_data.astype(np.uint8))
                else:
                    img = Image.fromarray(np.array(raw_data, dtype=np.uint8))
            except AttributeError:
                # Older tifffile: read the whole page and crop
                arr = page.asarray()
                y0 = y * tile_h
                x0 = x * tile_w
                y1 = min(y0 + tile_h, arr.shape[0])
                x1 = min(x0 + tile_w, arr.shape[1])
                tile_arr = arr[y0:y1, x0:x1]
                img = Image.fromarray(tile_arr.astype(np.uint8))
        else:
            # Stripped TIFF: read the whole page and crop
            arr = page.asarray()
            y0 = y * tile_h
            x0 = x * tile_w
            y1 = min(y0 + tile_h, arr.shape[0])
            x1 = min(x0 + tile_w, arr.shape[1])
            tile_arr = arr[y0:y1, x0:x1]
            img = Image.fromarray(tile_arr.astype(np.uint8))

        # Ensure RGB
        if img.mode != "RGB":
            img = img.convert("RGB")

        # Pad to full tile size if at edge
        if img.size != (tile_w, tile_h):
            padded = Image.new("RGB", (tile_w, tile_h), (240, 240, 240))
            padded.paste(img, (0, 0))
            img = padded

        buf = io.BytesIO()
        if output_format.upper() == "PNG":
            img.save(buf, format="PNG")
        else:
            img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    def _get_tile_openslide(
        self,
        level_info: WSILevelInfo,
        x: int,
        y: int,
        output_format: str,
    ) -> bytes:
        """Read tile using openslide (fallback path)."""
        from PIL import Image

        slide = self._get_openslide()
        level_idx = level_info.level_index
        tile_w = level_info.tile_width
        tile_h = level_info.tile_height

        # openslide uses level-0 coordinates for location
        downsample = level_info.downsample_factor
        loc_x = int(x * tile_w * downsample)
        loc_y = int(y * tile_h * downsample)

        # Read region at this level
        region = slide.read_region(
            location=(loc_x, loc_y),
            level=level_idx,
            size=(tile_w, tile_h),
        )

        # openslide returns RGBA; convert to RGB
        img = region.convert("RGB")

        buf = io.BytesIO()
        if output_format.upper() == "PNG":
            img.save(buf, format="PNG")
        else:
            img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    # ---------------------------------------------------------------- #
    # Thumbnail
    # ---------------------------------------------------------------- #

    def get_thumbnail(self, max_size: int = 512) -> bytes:
        """Return a thumbnail from the lowest-resolution pyramid level."""
        try:
            meta = self.get_metadata()
            if not meta.levels:
                return self._placeholder_tile("PNG")

            # Use the lowest-resolution level
            lowest = meta.levels[-1]
            # Read the center tile
            cx = lowest.tiles_across // 2
            cy = lowest.tiles_down // 2
            tile_bytes = self.get_tile(lowest.level_index, cx, cy, "PNG")

            # Resize to thumbnail
            from PIL import Image
            img = Image.open(io.BytesIO(tile_bytes))
            img.thumbnail((max_size, max_size), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        except Exception as e:
            logger.warning(f"SVSAdapter.get_thumbnail() failed: {e}")
            return self._placeholder_tile("PNG")

    # ---------------------------------------------------------------- #
    # Close
    # ---------------------------------------------------------------- #

    def close(self) -> None:
        """Release file handles."""
        if self._tiff is not None:
            try:
                self._tiff.close()
            except Exception:
                pass
            self._tiff = None

        if self._openslide is not None:
            try:
                self._openslide.close()
            except Exception:
                pass
            self._openslide = None

    # ---------------------------------------------------------------- #
    # UID generation
    # ---------------------------------------------------------------- #

    def _generate_slide_id(
        self,
        aperio_meta: dict,
        total_cols: int,
        total_rows: int,
        mpp: float,
    ) -> str:
        """Generate a stable slide ID (series UID equivalent) for this SVS file."""
        components = [
            self._file_path.stem,
            str(total_cols),
            str(total_rows),
            f"{mpp:.6f}",
            aperio_meta.get("AppMag", ""),
            aperio_meta.get("ScanScope ID", ""),
        ]
        return generate_stable_uid(components)

    def _generate_for_uid(
        self,
        aperio_meta: dict,
        total_cols: int,
        total_rows: int,
        mpp: float,
    ) -> str:
        """
        Generate a stable FrameOfReferenceUID for this SVS file.

        Uses the same components as slide_id but with a different namespace,
        so the two UIDs are always distinct.
        """
        components = [
            self._file_path.stem,
            str(total_cols),
            str(total_rows),
            f"{mpp:.6f}",
            aperio_meta.get("AppMag", ""),
            aperio_meta.get("ScanScope ID", ""),
        ]
        return generate_frame_of_reference_uid(components)

    # ---------------------------------------------------------------- #
    # Placeholder tile
    # ---------------------------------------------------------------- #

    def _placeholder_tile(self, fmt: str = "JPEG") -> bytes:
        """Return a small gray placeholder tile."""
        try:
            from PIL import Image
            img = Image.new("RGB", (256, 256), color=(240, 240, 240))
            buf = io.BytesIO()
            img.save(buf, format=fmt if fmt.upper() != "JPEG" else "JPEG", quality=60)
            return buf.getvalue()
        except Exception:
            return b""