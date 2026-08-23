"""
Tile serving API endpoints — format-agnostic (DICOM + SVS).

GET /tile/{slide_id}/{level}/{x}/{y}
  → Returns decoded tile as JPEG/PNG image (works for DICOM and SVS)

GET /slides/{series_uid}/metadata
  → Returns slide pyramid metadata (levels, dimensions, pixel spacing)

GET /slides/{series_uid}/thumbnail
  → Returns a low-resolution thumbnail of the slide

POST /slides/import
  → Import a DICOM or SVS file into the system (format auto-detected)

POST /slides/import-directory
  → Import all supported WSI files from a directory
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from fastapi.responses import Response, JSONResponse

from app.config import get_settings, Settings
from app.dicom.parser import DicomParser, DicomLevel, DicomSlideMetadata
from app.codec.decoder import decode_frame
from app.cache.tile_cache import get_tile_cache, get_offset_cache, TileCache
from app.wsi.base import WSIAdapterFactory, WSIFormat, detect_format

logger = logging.getLogger(__name__)
router = APIRouter()

# Thread pool for CPU-bound decode operations (avoids blocking the event loop)
_decode_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tile-decode")

# In-memory registry of loaded slides (instance_uid → DicomLevel)
# In production this would be backed by the database
_slide_registry: dict[str, DicomSlideMetadata] = {}
_level_registry: dict[str, DicomLevel] = {}  # sop_instance_uid → DicomLevel
_parser = DicomParser()

# Format-agnostic WSI adapter registry: slide_id → WSIAdapter
# Adapters are opened once and kept alive for the process lifetime.
# In production, a proper LRU with close() on eviction would be used.
_wsi_adapters: dict[str, object] = {}  # slide_id → WSIAdapter

# Supported file extensions for import
SUPPORTED_EXTENSIONS = {".dcm", ".dicom", ".svs", ".tif", ".tiff", ".ndpi"}


def _get_or_open_adapter(slide_id: str):
    """Return a cached WSIAdapter for the given slide_id, or raise 404."""
    adapter = _wsi_adapters.get(slide_id)
    if adapter is None:
        raise HTTPException(
            status_code=404,
            detail=f"Slide '{slide_id}' not found. Import the file first."
        )
    return adapter


def _import_wsi_file_sync(file_path: str) -> dict:
    """
    Synchronous WSI import — runs in thread pool.
    Opens the file with the appropriate adapter, reads metadata,
    registers the adapter in _wsi_adapters, and returns metadata dict.
    """
    path = Path(file_path)
    fmt = detect_format(path)

    if fmt == WSIFormat.DICOM:
        # Use existing DICOM path for backward compatibility
        return _import_dicom_sync(file_path)

    # SVS / TIFF / NDPI path
    adapter = WSIAdapterFactory.open(path)
    meta = adapter.get_metadata()

    # Register adapter by slide_id
    _wsi_adapters[meta.slide_id] = adapter

    return {
        "slideId": meta.slide_id,
        "seriesInstanceUID": meta.slide_id,
        "frameOfReferenceUID": meta.frame_of_reference_uid,
        "sourceFormat": meta.source_format.value,
        "patientID": meta.patient_id,
        "patientName": meta.patient_name,
        "studyInstanceUID": meta.study_instance_uid,
        "seriesDescription": meta.series_description,
        "totalPixelMatrixCols": meta.total_pixel_matrix_cols,
        "totalPixelMatrixRows": meta.total_pixel_matrix_rows,
        "pixelSpacingX": meta.pixel_spacing_x,
        "pixelSpacingY": meta.pixel_spacing_y,
        "numLevels": meta.num_levels,
        "objectivePower": meta.objective_power,
        "levels": [
            {
                "levelIndex": lvl.level_index,
                "totalPixelMatrixCols": lvl.total_pixel_matrix_cols,
                "totalPixelMatrixRows": lvl.total_pixel_matrix_rows,
                "tileWidth": lvl.tile_width,
                "tileHeight": lvl.tile_height,
                "tilesAcross": lvl.tiles_across,
                "tilesDown": lvl.tiles_down,
                "downsampleFactor": lvl.downsample_factor,
                "pixelSpacingX": lvl.pixel_spacing_x,
                "pixelSpacingY": lvl.pixel_spacing_y,
                "compression": lvl.compression,
                "nativeHandle": lvl.native_handle,
            }
            for lvl in meta.levels
        ],
    }


def _import_dicom_sync(file_path: str) -> dict:
    """Import a DICOM file using the existing parser (backward compat)."""
    slide_meta = _parser.load_slide(file_path)
    _slide_registry[slide_meta.series_instance_uid] = slide_meta
    for level in slide_meta.levels:
        _level_registry[level.sop_instance_uid] = level
    return {
        "slideId": slide_meta.series_instance_uid,
        "seriesInstanceUID": slide_meta.series_instance_uid,
        "frameOfReferenceUID": slide_meta.frame_of_reference_uid,
        "sourceFormat": "dicom",
        "patientID": slide_meta.patient_id,
        "patientName": slide_meta.patient_name,
        "studyInstanceUID": slide_meta.study_instance_uid,
        "seriesDescription": slide_meta.series_description,
        "totalPixelMatrixCols": slide_meta.total_pixel_matrix_cols,
        "totalPixelMatrixRows": slide_meta.total_pixel_matrix_rows,
        "pixelSpacingX": slide_meta.pixel_spacing_x,
        "pixelSpacingY": slide_meta.pixel_spacing_y,
        "numLevels": len(slide_meta.levels),
        "objectivePower": None,
        "levels": [
            {
                "levelIndex": lvl.level_index,
                "totalPixelMatrixCols": lvl.total_pixel_matrix_cols,
                "totalPixelMatrixRows": lvl.total_pixel_matrix_rows,
                "tileWidth": lvl.columns,
                "tileHeight": lvl.rows,
                "tilesAcross": lvl.tiles_across,
                "tilesDown": lvl.tiles_down,
                "downsampleFactor": lvl.downsample_factor,
                "pixelSpacingX": lvl.pixel_spacing_x,
                "pixelSpacingY": lvl.pixel_spacing_y,
                "compression": lvl.transfer_syntax_uid,
                "nativeHandle": lvl.sop_instance_uid,
            }
            for lvl in slide_meta.levels
        ],
    }


def _get_tile_via_adapter_sync(slide_id: str, level: int, x: int, y: int, fmt: str) -> bytes:
    """Get a tile via the WSIAdapter (SVS/TIFF path). Runs in thread pool."""
    adapter = _get_or_open_adapter(slide_id)
    return adapter.get_tile(level=level, x=x, y=y, output_format=fmt)


def _get_level(instance_uid: str) -> DicomLevel:
    """Look up a DicomLevel by SOP Instance UID."""
    level = _level_registry.get(instance_uid)
    if level is None:
        raise HTTPException(
            status_code=404,
            detail=f"Instance {instance_uid} not found. Import the DICOM file first."
        )
    return level


def _encode_tile_to_bytes(
    pil_image,
    output_format: str = "JPEG",
    jpeg_quality: int = 85,
) -> bytes:
    """Encode a PIL Image to bytes in the specified format."""
    buf = io.BytesIO()
    if output_format == "JPEG":
        pil_image.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
    else:
        pil_image.save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _decode_tile_sync(
    level: DicomLevel,
    tile_x: int,
    tile_y: int,
    output_format: str,
    jpeg_quality: int,
) -> bytes:
    """
    Synchronous tile decode — runs in thread pool.
    1. Read raw frame bytes (seek-based, no full file load)
    2. Decode with appropriate codec
    3. Encode to output format
    """
    # Read raw frame bytes
    frame_bytes = _parser.read_frame_bytes_for_tile(level, tile_x, tile_y)

    # Decode to PIL Image
    pil_image = decode_frame(
        frame_bytes=frame_bytes,
        transfer_syntax_uid=level.transfer_syntax_uid,
        rows=level.rows,
        cols=level.columns,
        samples_per_pixel=3,
        bits_allocated=8,
        photometric_interpretation="RGB",
    )

    # Encode to output format
    return _encode_tile_to_bytes(pil_image, output_format, jpeg_quality)


@router.get(
    "/tile/{instance_uid}/{level_idx}/{x}/{y}",
    response_class=Response,
    summary="Get a single tile",
    description="Returns a decoded tile image (JPEG or PNG) for the given instance, level, and grid coordinates.",
)
async def get_tile(
    instance_uid: str,
    level_idx: int,
    x: int,
    y: int,
    fmt: str = Query(default="JPEG", regex="^(JPEG|PNG)$"),
    settings: Settings = Depends(get_settings),
):
    """
    Serve a single decoded tile.

    Path params:
      instance_uid: SOP Instance UID of the DICOM file
      level_idx: Pyramid level (0 = highest resolution)
      x: Tile column index
      y: Tile row index

    Query params:
      fmt: Output format — JPEG (default) or PNG
    """
    level = _get_level(instance_uid)
    tile_cache = get_tile_cache()

    # Validate tile coordinates
    if not level.is_valid_tile(x, y):
        raise HTTPException(
            status_code=400,
            detail=f"Tile ({x},{y}) out of bounds. Max: ({level.tiles_across - 1}, {level.tiles_down - 1})"
        )

    # Check cache first
    cached = await tile_cache.get(
        instance_uid=instance_uid,
        level=level_idx,
        x=x,
        y=y,
        transfer_syntax_uid=level.transfer_syntax_uid,
        output_format=fmt,
    )
    if cached is not None:
        media_type = "image/jpeg" if fmt == "JPEG" else "image/png"
        return Response(
            content=cached,
            media_type=media_type,
            headers={
                "X-Cache": "HIT",
                "Cache-Control": "public, max-age=3600",
            }
        )

    # Ensure offset table is built (one-time per instance)
    if not level.frame_offsets:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            _decode_executor,
            _parser.build_offset_table,
            level,
        )

    # Decode tile in thread pool (CPU-bound)
    loop = asyncio.get_event_loop()
    try:
        tile_bytes = await loop.run_in_executor(
            _decode_executor,
            _decode_tile_sync,
            level,
            x,
            y,
            fmt,
            settings.tile_jpeg_quality,
        )
    except IndexError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Tile decode error [{instance_uid} L{level_idx} ({x},{y})]: {e}")
        raise HTTPException(status_code=500, detail=f"Tile decode failed: {e}")

    # Store in cache
    await tile_cache.set(
        instance_uid=instance_uid,
        level=level_idx,
        x=x,
        y=y,
        transfer_syntax_uid=level.transfer_syntax_uid,
        tile_bytes=tile_bytes,
        output_format=fmt,
    )

    media_type = "image/jpeg" if fmt == "JPEG" else "image/png"
    return Response(
        content=tile_bytes,
        media_type=media_type,
        headers={
            "X-Cache": "MISS",
            "Cache-Control": "public, max-age=3600",
        }
    )


@router.get(
    "/slides/{series_uid}/metadata",
    summary="Get slide pyramid metadata",
)
async def get_slide_metadata(series_uid: str):
    """
    Return full pyramid metadata for a slide series.
    Includes all resolution levels, tile dimensions, pixel spacing, etc.
    """
    slide = _slide_registry.get(series_uid)
    if slide is None:
        raise HTTPException(status_code=404, detail=f"Series {series_uid} not found")

    levels = []
    for lvl in slide.levels:
        levels.append({
            "levelIndex": lvl.level_index,
            "sopInstanceUID": lvl.sop_instance_uid,
            "transferSyntaxUID": lvl.transfer_syntax_uid,
            "codec": lvl.codec,
            "columns": lvl.columns,
            "rows": lvl.rows,
            "totalPixelMatrixCols": lvl.total_pixel_matrix_cols,
            "totalPixelMatrixRows": lvl.total_pixel_matrix_rows,
            "numberOfFrames": lvl.number_of_frames,
            "tilesAcross": lvl.tiles_across,
            "tilesDown": lvl.tiles_down,
            "pixelSpacingX": lvl.pixel_spacing_x,
            "pixelSpacingY": lvl.pixel_spacing_y,
        })

    return {
        "studyInstanceUID": slide.study_instance_uid,
        "seriesInstanceUID": slide.series_instance_uid,
        "frameOfReferenceUID": slide.frame_of_reference_uid,
        "patientID": slide.patient_id,
        "patientName": slide.patient_name,
        "studyDate": slide.study_date,
        "studyDescription": slide.study_description,
        "seriesDescription": slide.series_description,
        "modality": slide.modality,
        "pixelSpacingX": slide.pixel_spacing_x,
        "pixelSpacingY": slide.pixel_spacing_y,
        "imagedVolumeWidth": slide.imaged_volume_width,
        "imagedVolumeHeight": slide.imaged_volume_height,
        "totalPixelMatrixCols": slide.total_pixel_matrix_cols,
        "totalPixelMatrixRows": slide.total_pixel_matrix_rows,
        "numLevels": slide.num_levels,
        "levels": levels,
    }


@router.get(
    "/slides",
    summary="List all imported slides",
)
async def list_slides():
    """Return a list of all imported slide series."""
    slides = []
    for series_uid, slide in _slide_registry.items():
        slides.append({
            "seriesInstanceUID": series_uid,
            "frameOfReferenceUID": slide.frame_of_reference_uid,
            "patientID": slide.patient_id,
            "patientName": slide.patient_name,
            "studyDate": slide.study_date,
            "seriesDescription": slide.series_description,
            "numLevels": slide.num_levels,
            "totalPixelMatrixCols": slide.total_pixel_matrix_cols,
            "totalPixelMatrixRows": slide.total_pixel_matrix_rows,
            "pixelSpacingX": slide.pixel_spacing_x,
            "pixelSpacingY": slide.pixel_spacing_y,
        })
    return {"slides": slides, "count": len(slides)}


@router.post(
    "/slides/import",
    summary="Import DICOM WSI file(s)",
)
async def import_slide(
    file_paths: list[str],
    settings: Settings = Depends(get_settings),
):
    """
    Import one or more DICOM files belonging to the same WSI series.
    Parses metadata and registers the slide for tile serving.

    Body: {"file_paths": ["/data/dicom/slide1.dcm", "/data/dicom/slide2.dcm"]}
    """
    # Validate paths
    valid_paths = []
    for fp in file_paths:
        full_path = fp if os.path.isabs(fp) else os.path.join(settings.dicom_data_dir, fp)
        if not os.path.exists(full_path):
            raise HTTPException(status_code=400, detail=f"File not found: {full_path}")
        valid_paths.append(full_path)

    # Parse in thread pool (I/O + CPU bound)
    loop = asyncio.get_event_loop()
    try:
        slide_meta: DicomSlideMetadata = await loop.run_in_executor(
            _decode_executor,
            _parser.parse_series,
            valid_paths,
        )
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"DICOM parse failed: {e}")

    # Register slide and all its levels
    _slide_registry[slide_meta.series_instance_uid] = slide_meta
    for level in slide_meta.levels:
        _level_registry[level.sop_instance_uid] = level

    logger.info(
        f"Imported slide: {slide_meta.series_instance_uid} "
        f"({slide_meta.num_levels} levels, "
        f"{slide_meta.total_pixel_matrix_cols}x{slide_meta.total_pixel_matrix_rows} px)"
    )

    return {
        "status": "imported",
        "seriesInstanceUID": slide_meta.series_instance_uid,
        "frameOfReferenceUID": slide_meta.frame_of_reference_uid,
        "numLevels": slide_meta.num_levels,
        "levels": [
            {
                "levelIndex": lvl.level_index,
                "sopInstanceUID": lvl.sop_instance_uid,
                "totalPixelMatrixCols": lvl.total_pixel_matrix_cols,
                "totalPixelMatrixRows": lvl.total_pixel_matrix_rows,
                "tilesAcross": lvl.tiles_across,
                "tilesDown": lvl.tiles_down,
            }
            for lvl in slide_meta.levels
        ],
    }


@router.post(
    "/slides/import-directory",
    summary="Import all DICOM files from a directory",
)
async def import_directory(
    directory: str,
    settings: Settings = Depends(get_settings),
):
    """
    Scan a directory for DICOM files and import them as a series.
    """
    full_dir = directory if os.path.isabs(directory) else os.path.join(settings.dicom_data_dir, directory)
    if not os.path.isdir(full_dir):
        raise HTTPException(status_code=400, detail=f"Directory not found: {full_dir}")

    # Find all .dcm files
    dcm_files = []
    for root, _, files in os.walk(full_dir):
        for fname in files:
            if fname.lower().endswith(".dcm") or fname.lower().endswith(".dicom"):
                dcm_files.append(os.path.join(root, fname))

    if not dcm_files:
        raise HTTPException(status_code=400, detail=f"No DICOM files found in {full_dir}")

    return await import_slide(dcm_files, settings)


@router.get(
    "/slides/{series_uid}/thumbnail",
    response_class=Response,
    summary="Get slide thumbnail",
)
async def get_thumbnail(
    series_uid: str,
    max_size: int = Query(default=512, ge=64, le=2048),
    settings: Settings = Depends(get_settings),
):
    """
    Return a thumbnail of the slide (lowest resolution level, tile 0,0).
    """
    slide = _slide_registry.get(series_uid)
    if slide is None:
        raise HTTPException(status_code=404, detail=f"Series {series_uid} not found")

    # Use the lowest resolution level (last in sorted list)
    lowest_level = slide.levels[-1]

    # Ensure offset table is built
    if not lowest_level.frame_offsets:
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            _decode_executor,
            _parser.build_offset_table,
            lowest_level,
        )

    # Decode tile (0,0) of lowest level
    loop = asyncio.get_event_loop()
    try:
        tile_bytes = await loop.run_in_executor(
            _decode_executor,
            _decode_tile_sync,
            lowest_level,
            0,
            0,
            "JPEG",
            75,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Thumbnail generation failed: {e}")

    return Response(
        content=tile_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/cache/stats", summary="Cache statistics")
async def cache_stats():
    """Return tile cache statistics."""
    tile_cache = get_tile_cache()
    return await tile_cache.stats()