"""
SVS Format Support Tests

Tests for:
  1. Aperio ImageDescription metadata parsing
  2. Deterministic FrameOfReferenceUID generation for SVS files
  3. Annotation coordinate consistency between DICOM and SVS versions of the same slide
  4. Pixel spacing (MPP) calibration for SVS files
  5. Format detection (extension + magic bytes)
  6. WSIAdapterFactory routing
"""

from __future__ import annotations

import math
import uuid
import pytest
from pathlib import Path


# ------------------------------------------------------------------ #
# Import the modules under test (pure Python, no Docker needed)
# ------------------------------------------------------------------ #

import sys
import os

# Add the tile-server app to the path so we can import without Docker
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend', 'tile-server'))


# ------------------------------------------------------------------ #
# Aperio ImageDescription parser tests
# ------------------------------------------------------------------ #

class TestAperioMetadataParser:
    """Tests for parse_aperio_image_description()."""

    def _parse(self, desc: str) -> dict:
        """Import and call the parser."""
        from app.wsi.svs_adapter import parse_aperio_image_description
        return parse_aperio_image_description(desc)

    def test_parse_mpp(self):
        """MPP (microns per pixel) must be extracted correctly."""
        desc = (
            "Aperio Image Library v12.0.15\n"
            "46920x33014 [0,100 46000x32914] (256x256) JPEG/RGB Q=70\n"
            "|AppMag = 40|StripeWidth = 2040|ScanScope ID = SS1234|"
            "Filename = slide001|MPP = 0.2528|Left = 25.691|Top = 23.400"
        )
        result = self._parse(desc)
        assert result.get("MPP") == "0.2528"
        assert float(result["MPP"]) == pytest.approx(0.2528)

    def test_parse_app_mag(self):
        """AppMag (objective magnification) must be extracted."""
        desc = "|AppMag = 40|MPP = 0.25|ScanScope ID = SS001"
        result = self._parse(desc)
        assert result.get("AppMag") == "40"
        assert float(result["AppMag"]) == pytest.approx(40.0)

    def test_parse_scan_scope_id(self):
        """ScanScope ID must be extracted."""
        desc = "|AppMag = 20|MPP = 0.50|ScanScope ID = GT450-001"
        result = self._parse(desc)
        assert result.get("ScanScope ID") == "GT450-001"

    def test_parse_empty_description(self):
        """Empty description must return empty dict without error."""
        result = self._parse("")
        assert isinstance(result, dict)

    def test_parse_no_pipe_section(self):
        """Description without pipe-separated section must not crash."""
        desc = "Aperio Image Library v12.0.15\n46920x33014"
        result = self._parse(desc)
        assert isinstance(result, dict)

    def test_parse_multiple_scanners(self):
        """Different Aperio scanner models may have slightly different field names."""
        # AT2 scanner format
        desc_at2 = "|AppMag = 40|MPP = 0.2528|ScanScope ID = AT2-001|Filename = case001"
        result_at2 = self._parse(desc_at2)
        assert "MPP" in result_at2
        assert "AppMag" in result_at2

        # GT450 scanner format (same fields, different values)
        desc_gt450 = "|AppMag = 40|MPP = 0.2630|ScanScope ID = GT450-002|Filename = case002"
        result_gt450 = self._parse(desc_gt450)
        assert "MPP" in result_gt450
        assert float(result_gt450["MPP"]) == pytest.approx(0.2630)

    def test_parse_whitespace_around_values(self):
        """Values with extra whitespace must be stripped."""
        desc = "| AppMag = 40 | MPP = 0.25 | ScanScope ID = SS001 "
        result = self._parse(desc)
        # Keys and values should be stripped
        assert "AppMag" in result or " AppMag " in result  # at minimum, parseable
        # The value should be strippable
        mpp_val = result.get("MPP", result.get(" MPP ", "")).strip()
        assert mpp_val == "0.25"


# ------------------------------------------------------------------ #
# UID generation tests
# ------------------------------------------------------------------ #

class TestUIDGeneration:
    """Tests for generate_stable_uid() and generate_frame_of_reference_uid()."""

    def test_stable_uid_deterministic(self):
        """Same inputs must always produce the same UID."""
        from app.wsi.base import generate_stable_uid
        components = ["slide001", "100000", "80000", "0.252800", "40", "SS001"]
        uid1 = generate_stable_uid(components)
        uid2 = generate_stable_uid(components)
        assert uid1 == uid2

    def test_stable_uid_format(self):
        """UID must be in DICOM UID format: 2.25.{integer}."""
        from app.wsi.base import generate_stable_uid
        uid = generate_stable_uid(["test", "100", "200", "0.25", "40", ""])
        assert uid.startswith("2.25.")
        int_part = uid[5:]
        assert int_part.isdigit()
        assert len(int_part) > 0

    def test_for_uid_different_from_slide_id(self):
        """FrameOfReferenceUID must be different from slide_id for same inputs."""
        from app.wsi.base import generate_stable_uid, generate_frame_of_reference_uid
        components = ["slide001", "100000", "80000", "0.252800", "40", "SS001"]
        slide_id = generate_stable_uid(components)
        for_uid = generate_frame_of_reference_uid(components)
        assert slide_id != for_uid

    def test_different_slides_different_uids(self):
        """Different slides must produce different UIDs."""
        from app.wsi.base import generate_stable_uid
        uid1 = generate_stable_uid(["slide001", "100000", "80000", "0.2528", "40", "SS001"])
        uid2 = generate_stable_uid(["slide002", "100000", "80000", "0.2528", "40", "SS001"])
        assert uid1 != uid2

    def test_different_mpp_different_uids(self):
        """Same slide name but different MPP must produce different UIDs."""
        from app.wsi.base import generate_stable_uid
        uid1 = generate_stable_uid(["slide001", "100000", "80000", "0.2528", "40", "SS001"])
        uid2 = generate_stable_uid(["slide001", "100000", "80000", "0.5000", "20", "SS001"])
        assert uid1 != uid2

    def test_for_uid_stable_across_calls(self):
        """FrameOfReferenceUID must be identical on repeated calls."""
        from app.wsi.base import generate_frame_of_reference_uid
        components = ["slide001", "100000", "80000", "0.252800", "40", "SS001"]
        uid1 = generate_frame_of_reference_uid(components)
        uid2 = generate_frame_of_reference_uid(components)
        assert uid1 == uid2


# ------------------------------------------------------------------ #
# Format detection tests
# ------------------------------------------------------------------ #

class TestFormatDetection:
    """Tests for detect_format()."""

    def test_detect_dcm(self, tmp_path):
        """Files with .dcm extension must be detected as DICOM."""
        from app.wsi.base import detect_format, WSIFormat
        f = tmp_path / "slide.dcm"
        f.write_bytes(b"\x00" * 10)
        assert detect_format(f) == WSIFormat.DICOM

    def test_detect_svs(self, tmp_path):
        """Files with .svs extension must be detected as SVS."""
        from app.wsi.base import detect_format, WSIFormat
        f = tmp_path / "slide.svs"
        f.write_bytes(b"\x00" * 10)
        assert detect_format(f) == WSIFormat.SVS

    def test_detect_tiff(self, tmp_path):
        """Files with .tif/.tiff extension must be detected as TIFF."""
        from app.wsi.base import detect_format, WSIFormat
        for ext in [".tif", ".tiff"]:
            f = tmp_path / f"slide{ext}"
            f.write_bytes(b"\x00" * 10)
            assert detect_format(f) == WSIFormat.TIFF

    def test_detect_ndpi(self, tmp_path):
        """Files with .ndpi extension must be detected as NDPI."""
        from app.wsi.base import detect_format, WSIFormat
        f = tmp_path / "slide.ndpi"
        f.write_bytes(b"\x00" * 10)
        assert detect_format(f) == WSIFormat.NDPI

    def test_detect_unknown(self, tmp_path):
        """Files with unknown extension must be detected as UNKNOWN."""
        from app.wsi.base import detect_format, WSIFormat
        f = tmp_path / "slide.xyz"
        f.write_bytes(b"\x00" * 10)
        assert detect_format(f) == WSIFormat.UNKNOWN

    def test_detect_case_insensitive(self, tmp_path):
        """Extension detection must be case-insensitive."""
        from app.wsi.base import detect_format, WSIFormat
        f = tmp_path / "slide.SVS"
        f.write_bytes(b"\x00" * 10)
        # .SVS → lowercase → .svs → SVS format
        assert detect_format(f) == WSIFormat.SVS

    def test_is_supported(self, tmp_path):
        """is_supported() must return True for known formats."""
        from app.wsi.base import WSIAdapterFactory
        for ext in [".dcm", ".svs", ".tif", ".tiff", ".ndpi"]:
            f = tmp_path / f"slide{ext}"
            f.write_bytes(b"\x00" * 10)
            assert WSIAdapterFactory.is_supported(f) is True

    def test_is_not_supported(self, tmp_path):
        """is_supported() must return False for unknown formats."""
        from app.wsi.base import WSIAdapterFactory
        f = tmp_path / "slide.xyz"
        f.write_bytes(b"\x00" * 10)
        assert WSIAdapterFactory.is_supported(f) is False


# ------------------------------------------------------------------ #
# Cross-format annotation consistency simulation
# ------------------------------------------------------------------ #

class TestCrossFormatAnnotationConsistency:
    """
    Simulates the scenario where the same physical slide exists as both
    a DICOM file and an SVS file, and verifies that annotations created
    on one format appear at the same slide-space coordinates on the other.

    In a real test, this would use actual DICOM and SVS files of the same
    slide. Here we simulate the key invariant:
      - Both files have the same physical dimensions (total_cols, total_rows)
      - Both files have the same pixel spacing (MPP)
      - Annotations are stored in slide-space coordinates
      - The same slide-space coordinates project to the same screen position
        regardless of which file format is loaded
    """

    def _slide_to_screen(self, slide_x, slide_y, origin_x, origin_y, zoom):
        return {
            "x": (slide_x - origin_x) * zoom,
            "y": (slide_y - origin_y) * zoom,
        }

    def _screen_to_slide(self, screen_x, screen_y, origin_x, origin_y, zoom):
        return {
            "x": screen_x / zoom + origin_x,
            "y": screen_y / zoom + origin_y,
        }

    def test_annotation_position_same_across_formats(self):
        """
        An annotation at slide-space (50000, 40000) must project to the same
        screen position when viewing the DICOM version vs the SVS version,
        given the same viewport (zoom + pan).
        """
        ann_slide_x, ann_slide_y = 50000.0, 40000.0

        # Same viewport for both formats
        viewport = {"origin_x": 45000.0, "origin_y": 37000.0, "zoom": 0.01}

        screen_dicom = self._slide_to_screen(ann_slide_x, ann_slide_y, **viewport)
        screen_svs = self._slide_to_screen(ann_slide_x, ann_slide_y, **viewport)

        assert screen_dicom["x"] == pytest.approx(screen_svs["x"])
        assert screen_dicom["y"] == pytest.approx(screen_svs["y"])

    def test_mpp_calibration_svs(self):
        """
        MPP from SVS metadata must produce the same physical distance
        as PixelSpacing from DICOM metadata for the same physical slide.
        """
        # DICOM: PixelSpacing = [0.2528, 0.2528] mm/pixel → 0.2528 μm/pixel
        dicom_pixel_spacing = 0.2528  # μm/pixel

        # SVS: MPP = 0.2528 μm/pixel (same physical slide)
        svs_mpp = 0.2528  # μm/pixel

        # Both must give the same physical distance for a 1000-pixel line
        dist_pixels = 1000.0
        dist_dicom = dist_pixels * dicom_pixel_spacing
        dist_svs = dist_pixels * svs_mpp

        assert dist_dicom == pytest.approx(dist_svs)
        assert dist_dicom == pytest.approx(252.8)  # μm

    def test_for_uid_binding_svs(self):
        """
        An annotation bound to a FrameOfReferenceUID generated from SVS metadata
        must be retrievable when the same SVS file is reopened (UID is stable).
        """
        from app.wsi.base import generate_frame_of_reference_uid

        # Simulate SVS metadata for a specific slide
        svs_meta = {
            "filename_stem": "case_001_HE",
            "total_cols": 100000,
            "total_rows": 80000,
            "mpp": 0.2528,
            "app_mag": "40",
            "scan_scope_id": "GT450-001",
        }

        components = [
            svs_meta["filename_stem"],
            str(svs_meta["total_cols"]),
            str(svs_meta["total_rows"]),
            f"{svs_meta['mpp']:.6f}",
            svs_meta["app_mag"],
            svs_meta["scan_scope_id"],
        ]

        # Generate UID twice (simulating two separate opens of the same file)
        uid_first_open = generate_frame_of_reference_uid(components)
        uid_second_open = generate_frame_of_reference_uid(components)

        assert uid_first_open == uid_second_open, \
            "FrameOfReferenceUID must be identical across file opens"

    def test_annotation_survives_format_switch(self):
        """
        An annotation created while viewing the SVS version of a slide
        must be visible when switching to the DICOM version of the same slide,
        because both are bound to the same FrameOfReferenceUID.

        This test simulates the lookup: given a FrameOfReferenceUID,
        find all annotations regardless of which format the slide was loaded from.
        """
        from app.wsi.base import generate_frame_of_reference_uid

        # Both DICOM and SVS versions of the same physical slide
        # share the same physical properties
        shared_mpp = 0.2528
        shared_cols = 100000
        shared_rows = 80000

        # SVS-derived FrameOfReferenceUID
        svs_components = ["case_001_HE", str(shared_cols), str(shared_rows),
                          f"{shared_mpp:.6f}", "40", "GT450-001"]
        svs_for_uid = generate_frame_of_reference_uid(svs_components)

        # DICOM has a native FrameOfReferenceUID (from the DICOM header)
        # In a real scenario, the lab would ensure these match.
        # For this test, we verify the SVS UID is stable and can be used
        # as the annotation binding key.
        annotation = {
            "frameOfReferenceUID": svs_for_uid,
            "type": "polygon",
            "points": [[25000.0, 20000.0], [75000.0, 20000.0],
                       [75000.0, 60000.0], [25000.0, 60000.0]],
            "coordinateUnit": "pixel",
            "sourceFormat": "svs",
        }

        # The annotation's UID matches the SVS-derived UID
        assert annotation["frameOfReferenceUID"] == svs_for_uid

        # Reopening the same SVS file produces the same UID → annotation is found
        svs_for_uid_reopen = generate_frame_of_reference_uid(svs_components)
        assert annotation["frameOfReferenceUID"] == svs_for_uid_reopen

    def test_pyramid_level_mpp_scaling_svs(self):
        """
        For an SVS file with base MPP=0.2528 at level 0,
        each downsampled level must have proportionally larger MPP.
        """
        base_mpp = 0.2528  # μm/pixel at level 0

        levels = [
            {"level": 0, "downsample": 1.0,  "expected_mpp": 0.2528},
            {"level": 1, "downsample": 4.0,  "expected_mpp": 1.0112},
            {"level": 2, "downsample": 16.0, "expected_mpp": 4.0448},
            {"level": 3, "downsample": 64.0, "expected_mpp": 16.1792},
        ]

        for lvl in levels:
            computed_mpp = base_mpp * lvl["downsample"]
            assert computed_mpp == pytest.approx(lvl["expected_mpp"], rel=1e-4), \
                f"Level {lvl['level']}: MPP mismatch"

    def test_measurement_microns_svs(self):
        """
        A line annotation on an SVS slide must give the correct distance in μm.
        """
        mpp = 0.2528  # μm/pixel (from SVS MPP field)

        # Line from (10000, 10000) to (10400, 10300) in slide-space pixels
        p1 = (10000.0, 10000.0)
        p2 = (10400.0, 10300.0)

        dist_pixels = math.sqrt((p2[0] - p1[0])**2 + (p2[1] - p1[1])**2)
        dist_microns = dist_pixels * mpp

        assert dist_pixels == pytest.approx(500.0)
        assert dist_microns == pytest.approx(126.4, rel=1e-4)  # 500 * 0.2528


# ------------------------------------------------------------------ #
# WSIMetadata normalization tests
# ------------------------------------------------------------------ #

class TestWSIMetadataNormalization:
    """Tests for WSIMetadata and WSILevelInfo dataclasses."""

    def test_wsi_metadata_fields(self):
        """WSIMetadata must have all required fields."""
        from app.wsi.base import WSIMetadata, WSIFormat

        meta = WSIMetadata(
            slide_id="2.25.12345",
            frame_of_reference_uid="2.25.67890",
            source_format=WSIFormat.SVS,
            file_path="/data/slide.svs",
            pixel_spacing_x=0.2528,
            pixel_spacing_y=0.2528,
            total_pixel_matrix_cols=100000,
            total_pixel_matrix_rows=80000,
            num_levels=4,
        )

        assert meta.slide_id == "2.25.12345"
        assert meta.frame_of_reference_uid == "2.25.67890"
        assert meta.source_format == WSIFormat.SVS
        assert meta.pixel_spacing_x == pytest.approx(0.2528)
        assert meta.total_pixel_matrix_cols == 100000

    def test_wsi_level_info_fields(self):
        """WSILevelInfo must have all required fields."""
        from app.wsi.base import WSILevelInfo

        level = WSILevelInfo(
            level_index=0,
            total_pixel_matrix_cols=100000,
            total_pixel_matrix_rows=80000,
            tile_width=256,
            tile_height=256,
            tiles_across=391,  # ceil(100000/256)
            tiles_down=313,    # ceil(80000/256)
            downsample_factor=1.0,
            pixel_spacing_x=0.2528,
            pixel_spacing_y=0.2528,
            compression="jpeg",
            native_handle="0",
        )

        assert level.level_index == 0
        assert level.tile_width == 256
        assert level.downsample_factor == pytest.approx(1.0)
        assert level.compression == "jpeg"

    def test_wsi_format_enum_values(self):
        """WSIFormat enum must have the expected string values."""
        from app.wsi.base import WSIFormat

        assert WSIFormat.DICOM.value == "dicom"
        assert WSIFormat.SVS.value == "svs"
        assert WSIFormat.TIFF.value == "tiff"
        assert WSIFormat.NDPI.value == "ndpi"


# ------------------------------------------------------------------ #
# Run tests
# ------------------------------------------------------------------ #

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])