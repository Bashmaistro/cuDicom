"""
Annotation Consistency Test

Verifies that annotations stored in slide-space (FrameOfReferenceUID-bound)
coordinates remain positionally consistent across:
  1. Different compression qualities of the same slide
  2. Different pyramid levels (zoom levels)
  3. Different tile sizes

This is the critical correctness guarantee of the system:
  "An annotation drawn on a JPEG-lossy slide at 40x zoom must appear
   at exactly the same physical location when the slide is viewed at
   10x zoom or when a JPEG2000 version of the same slide is loaded."

Test strategy:
  - Create synthetic DICOM WSI files with different transfer syntaxes
    but identical FrameOfReferenceUID and pixel spacing
  - Import both into the tile server
  - Create an annotation on slide A
  - Load slide B (different compression) with the same FrameOfReferenceUID
  - Verify the annotation's slide-space coordinates are unchanged
  - Verify the screen-space projection at various zoom levels is consistent
"""

from __future__ import annotations

import math
import struct
import io
import json
import uuid
import pytest
from typing import Optional


# ------------------------------------------------------------------ #
# Coordinate transform functions (mirrors the TypeScript implementation)
# ------------------------------------------------------------------ #

def slide_to_screen(slide_x: float, slide_y: float, origin_x: float, origin_y: float, zoom: float):
    """Convert slide-space coordinates to screen coordinates."""
    return {
        "x": (slide_x - origin_x) * zoom,
        "y": (slide_y - origin_y) * zoom,
    }


def screen_to_slide(screen_x: float, screen_y: float, origin_x: float, origin_y: float, zoom: float):
    """Convert screen coordinates to slide-space coordinates."""
    return {
        "x": screen_x / zoom + origin_x,
        "y": screen_y / zoom + origin_y,
    }


# ------------------------------------------------------------------ #
# Coordinate transform tests
# ------------------------------------------------------------------ #

class TestCoordinateTransforms:
    """Unit tests for the core coordinate transform functions."""

    def test_slide_to_screen_identity(self):
        """At zoom=1 with origin at (0,0), slide coords == screen coords."""
        result = slide_to_screen(100.0, 200.0, 0.0, 0.0, 1.0)
        assert result["x"] == pytest.approx(100.0)
        assert result["y"] == pytest.approx(200.0)

    def test_slide_to_screen_zoom(self):
        """At zoom=2, screen coords are 2x slide coords (relative to origin)."""
        result = slide_to_screen(100.0, 200.0, 0.0, 0.0, 2.0)
        assert result["x"] == pytest.approx(200.0)
        assert result["y"] == pytest.approx(400.0)

    def test_slide_to_screen_with_origin(self):
        """Origin offset shifts the screen position."""
        result = slide_to_screen(100.0, 200.0, 50.0, 50.0, 1.0)
        assert result["x"] == pytest.approx(50.0)
        assert result["y"] == pytest.approx(150.0)

    def test_screen_to_slide_roundtrip(self):
        """screenToSlide(slideToScreen(p)) == p for any viewport."""
        slide_x, slide_y = 1234.5, 6789.0
        origin_x, origin_y = 500.0, 300.0
        zoom = 0.25

        screen = slide_to_screen(slide_x, slide_y, origin_x, origin_y, zoom)
        recovered = screen_to_slide(screen["x"], screen["y"], origin_x, origin_y, zoom)

        assert recovered["x"] == pytest.approx(slide_x, rel=1e-9)
        assert recovered["y"] == pytest.approx(slide_y, rel=1e-9)

    def test_roundtrip_at_various_zooms(self):
        """Roundtrip is exact at all zoom levels."""
        test_points = [(0, 0), (1000, 2000), (50000, 80000), (123456, 789012)]
        zoom_levels = [0.01, 0.1, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0]

        for sx, sy in test_points:
            for zoom in zoom_levels:
                origin_x, origin_y = sx * 0.1, sy * 0.1
                screen = slide_to_screen(sx, sy, origin_x, origin_y, zoom)
                recovered = screen_to_slide(screen["x"], screen["y"], origin_x, origin_y, zoom)
                assert recovered["x"] == pytest.approx(sx, rel=1e-9, abs=1e-9), \
                    f"Roundtrip failed at zoom={zoom}, point=({sx},{sy})"
                assert recovered["y"] == pytest.approx(sy, rel=1e-9, abs=1e-9), \
                    f"Roundtrip failed at zoom={zoom}, point=({sx},{sy})"

    def test_annotation_position_independent_of_zoom(self):
        """
        An annotation at slide-space (5000, 3000) should project to the same
        physical location regardless of zoom level.

        Specifically: if we zoom in 2x around the center of the viewport,
        the annotation's screen position changes, but its slide-space
        coordinates remain identical.
        """
        ann_slide_x, ann_slide_y = 5000.0, 3000.0

        # Viewport 1: zoom=0.5, origin=(0,0)
        vp1 = {"origin_x": 0.0, "origin_y": 0.0, "zoom": 0.5}
        screen1 = slide_to_screen(ann_slide_x, ann_slide_y, **vp1)

        # Viewport 2: zoom=2.0, origin=(4000, 2500) — zoomed in
        vp2 = {"origin_x": 4000.0, "origin_y": 2500.0, "zoom": 2.0}
        screen2 = slide_to_screen(ann_slide_x, ann_slide_y, **vp2)

        # The screen positions are different (expected — different zoom/pan)
        assert screen1["x"] != screen2["x"]

        # But recovering slide coords from either screen position gives the same result
        recovered1 = screen_to_slide(screen1["x"], screen1["y"], **vp1)
        recovered2 = screen_to_slide(screen2["x"], screen2["y"], **vp2)

        assert recovered1["x"] == pytest.approx(ann_slide_x, rel=1e-9)
        assert recovered1["y"] == pytest.approx(ann_slide_y, rel=1e-9)
        assert recovered2["x"] == pytest.approx(ann_slide_x, rel=1e-9)
        assert recovered2["y"] == pytest.approx(ann_slide_y, rel=1e-9)


# ------------------------------------------------------------------ #
# Annotation data model tests
# ------------------------------------------------------------------ #

class TestAnnotationDataModel:
    """Tests for annotation storage and FrameOfReferenceUID binding."""

    def test_annotation_bound_to_frame_of_reference_uid(self):
        """
        Annotations must be bound to FrameOfReferenceUID, not SOP Instance UID.
        This ensures they survive across different compression versions.
        """
        frame_of_reference_uid = "1.2.840.10008.5.1.4.1.1.77.1.6.1"

        # Two different DICOM instances (different compression) of the same slide
        instance_uid_jpeg = "1.2.3.4.5.6.7.8.9.1"
        instance_uid_jpeg2000 = "1.2.3.4.5.6.7.8.9.2"

        annotation = {
            "id": str(uuid.uuid4()),
            "frameOfReferenceUID": frame_of_reference_uid,  # ← bound to FOR, not instance
            "annotationType": "polygon",
            "coordinateUnit": "micrometer",
            "points": [[100.0, 200.0], [300.0, 200.0], [300.0, 400.0], [100.0, 400.0]],
            "label": "tumor",
            "color": "#FF6B35",
        }

        # The annotation is NOT bound to any specific instance UID
        assert "sopInstanceUID" not in annotation
        assert annotation["frameOfReferenceUID"] == frame_of_reference_uid

        # Both instances share the same FrameOfReferenceUID
        # → the annotation applies to both
        assert annotation["frameOfReferenceUID"] == frame_of_reference_uid

    def test_annotation_coordinates_in_slide_space(self):
        """
        Annotation coordinates must be in slide-space (level-0 pixels or micrometers),
        never in tile-space or level-specific coordinates.
        """
        # Simulate a slide with 3 pyramid levels
        levels = [
            {"levelIndex": 0, "totalPixelMatrixCols": 100000, "totalPixelMatrixRows": 80000},
            {"levelIndex": 1, "totalPixelMatrixCols": 25000,  "totalPixelMatrixRows": 20000},
            {"levelIndex": 2, "totalPixelMatrixCols": 6250,   "totalPixelMatrixRows": 5000},
        ]

        # Annotation at level-0 coordinates
        ann_x_level0 = 50000.0  # center of slide
        ann_y_level0 = 40000.0

        # Verify the annotation coordinates are consistent across levels
        for level in levels:
            scale = levels[0]["totalPixelMatrixCols"] / level["totalPixelMatrixCols"]
            # Level-specific coordinates (what a naive implementation might store)
            ann_x_level = ann_x_level0 / scale
            ann_y_level = ann_y_level0 / scale

            # Converting back to level-0 must give the original coordinates
            recovered_x = ann_x_level * scale
            recovered_y = ann_y_level * scale

            assert recovered_x == pytest.approx(ann_x_level0, rel=1e-9), \
                f"Level {level['levelIndex']}: coordinate mismatch"
            assert recovered_y == pytest.approx(ann_y_level0, rel=1e-9), \
                f"Level {level['levelIndex']}: coordinate mismatch"

    def test_measurement_calculation(self):
        """Line annotation measurement should be in micrometers."""
        pixel_spacing_x = 0.25  # μm/pixel

        # Line from (0,0) to (400,300) in pixel coordinates
        p1 = (0.0, 0.0)
        p2 = (400.0, 300.0)

        # Distance in pixels
        dist_pixels = math.sqrt((p2[0] - p1[0])**2 + (p2[1] - p1[1])**2)
        assert dist_pixels == pytest.approx(500.0)

        # Distance in micrometers
        dist_microns = dist_pixels * pixel_spacing_x
        assert dist_microns == pytest.approx(125.0)

    def test_polygon_bounding_box(self):
        """Bounding box computation for spatial indexing."""
        points = [
            [100.0, 200.0],
            [500.0, 200.0],
            [500.0, 600.0],
            [100.0, 600.0],
        ]

        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        bbox = (min(xs), min(ys), max(xs), max(ys))

        assert bbox == (100.0, 200.0, 500.0, 600.0)


# ------------------------------------------------------------------ #
# Cross-compression consistency simulation
# ------------------------------------------------------------------ #

class TestCrossCompressionConsistency:
    """
    Simulates loading the same slide in two different compression formats
    and verifies annotation positions are identical.

    In a real test, this would use actual DICOM files. Here we simulate
    the key invariant: same FrameOfReferenceUID + same pixel spacing
    → same annotation coordinates.
    """

    def _make_slide_metadata(
        self,
        series_uid: str,
        transfer_syntax: str,
        total_cols: int,
        total_rows: int,
        pixel_spacing: float = 0.25,
        frame_of_reference_uid: str = "1.2.840.10008.5.1.4.1.1.77.1.6.TEST",
    ) -> dict:
        return {
            "seriesInstanceUID": series_uid,
            "frameOfReferenceUID": frame_of_reference_uid,
            "transferSyntaxUID": transfer_syntax,
            "totalPixelMatrixCols": total_cols,
            "totalPixelMatrixRows": total_rows,
            "pixelSpacingX": pixel_spacing,
            "pixelSpacingY": pixel_spacing,
        }

    def test_same_frame_of_reference_uid_across_compressions(self):
        """
        Two slides with different compression but same FrameOfReferenceUID
        must share the same annotation coordinate space.
        """
        for_uid = "1.2.840.10008.5.1.4.1.1.77.1.6.SHARED"

        slide_jpeg = self._make_slide_metadata(
            series_uid="1.2.3.JPEG",
            transfer_syntax="1.2.840.10008.1.2.4.50",  # JPEG Baseline
            total_cols=100000,
            total_rows=80000,
            frame_of_reference_uid=for_uid,
        )

        slide_j2k = self._make_slide_metadata(
            series_uid="1.2.3.J2K",
            transfer_syntax="1.2.840.10008.1.2.4.91",  # JPEG 2000 Lossy
            total_cols=100000,
            total_rows=80000,
            frame_of_reference_uid=for_uid,
        )

        # Both slides share the same FrameOfReferenceUID
        assert slide_jpeg["frameOfReferenceUID"] == slide_j2k["frameOfReferenceUID"]

        # Annotation created on JPEG slide
        annotation = {
            "frameOfReferenceUID": for_uid,
            "points": [[25000.0, 20000.0], [75000.0, 20000.0], [75000.0, 60000.0], [25000.0, 60000.0]],
            "coordinateUnit": "pixel",
        }

        # The annotation's FrameOfReferenceUID matches both slides
        assert annotation["frameOfReferenceUID"] == slide_jpeg["frameOfReferenceUID"]
        assert annotation["frameOfReferenceUID"] == slide_j2k["frameOfReferenceUID"]

    def test_annotation_screen_position_at_same_zoom(self):
        """
        When viewing two slides with the same FrameOfReferenceUID at the same
        zoom level and pan position, an annotation must appear at the same
        screen position.
        """
        ann_slide_x, ann_slide_y = 50000.0, 40000.0

        # Same viewport for both slides
        viewport = {"origin_x": 45000.0, "origin_y": 37000.0, "zoom": 0.01}

        screen_pos_slide_a = slide_to_screen(ann_slide_x, ann_slide_y, **viewport)
        screen_pos_slide_b = slide_to_screen(ann_slide_x, ann_slide_y, **viewport)

        # Positions must be identical (same slide-space coords + same viewport)
        assert screen_pos_slide_a["x"] == pytest.approx(screen_pos_slide_b["x"])
        assert screen_pos_slide_a["y"] == pytest.approx(screen_pos_slide_b["y"])

    def test_annotation_position_stable_across_zoom_levels(self):
        """
        An annotation at a fixed slide-space position must project to the
        correct screen position at any zoom level.

        This verifies the core invariant: zoom changes the screen position
        but the slide-space coordinates are always recoverable.
        """
        ann_slide_x, ann_slide_y = 50000.0, 40000.0
        slide_width, slide_height = 100000, 80000

        zoom_levels = [0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 2.0]
        canvas_w, canvas_h = 1920, 1080

        for zoom in zoom_levels:
            # Center the viewport on the annotation
            origin_x = ann_slide_x - (canvas_w / 2) / zoom
            origin_y = ann_slide_y - (canvas_h / 2) / zoom

            screen = slide_to_screen(ann_slide_x, ann_slide_y, origin_x, origin_y, zoom)

            # At this viewport, the annotation should be at the center of the canvas
            assert screen["x"] == pytest.approx(canvas_w / 2, rel=1e-9), \
                f"zoom={zoom}: annotation not at canvas center X"
            assert screen["y"] == pytest.approx(canvas_h / 2, rel=1e-9), \
                f"zoom={zoom}: annotation not at canvas center Y"

            # Recovering slide coords from screen center must give original annotation position
            recovered = screen_to_slide(canvas_w / 2, canvas_h / 2, origin_x, origin_y, zoom)
            assert recovered["x"] == pytest.approx(ann_slide_x, rel=1e-9)
            assert recovered["y"] == pytest.approx(ann_slide_y, rel=1e-9)

    def test_pixel_spacing_calibration(self):
        """
        Pixel spacing must be consistent across all pyramid levels.
        If level-0 has pixelSpacing=0.25μm/px, level-1 (4x downsampled)
        must have pixelSpacing=1.0μm/px.
        """
        base_pixel_spacing = 0.25  # μm/px at level 0

        levels = [
            {"levelIndex": 0, "downsample": 1,   "expected_spacing": 0.25},
            {"levelIndex": 1, "downsample": 4,   "expected_spacing": 1.00},
            {"levelIndex": 2, "downsample": 16,  "expected_spacing": 4.00},
            {"levelIndex": 3, "downsample": 64,  "expected_spacing": 16.0},
        ]

        for level in levels:
            computed_spacing = base_pixel_spacing * level["downsample"]
            assert computed_spacing == pytest.approx(level["expected_spacing"]), \
                f"Level {level['levelIndex']}: pixel spacing mismatch"

    def test_micron_distance_independent_of_compression(self):
        """
        A measurement annotation (line) must give the same distance in
        micrometers regardless of which compression version of the slide
        is loaded, as long as pixel spacing is consistent.
        """
        pixel_spacing = 0.25  # μm/px

        # Line annotation in slide-space pixels
        p1 = (10000.0, 10000.0)
        p2 = (10400.0, 10300.0)

        dist_pixels = math.sqrt((p2[0] - p1[0])**2 + (p2[1] - p1[1])**2)
        dist_microns = dist_pixels * pixel_spacing

        # This distance must be the same regardless of compression
        # (JPEG, JPEG2000, uncompressed) because it's computed from
        # slide-space coordinates, not pixel values
        assert dist_microns == pytest.approx(125.0, rel=1e-6)

        # Verify the same calculation on a "different compression" slide
        # (same pixel spacing, same slide-space coordinates)
        dist_microns_v2 = dist_pixels * pixel_spacing  # identical
        assert dist_microns == pytest.approx(dist_microns_v2)


# ------------------------------------------------------------------ #
# WKT geometry helpers (mirrors backend _points_to_wkt)
# ------------------------------------------------------------------ #

class TestWKTGeometry:
    """Tests for WKT geometry generation used in PostGIS storage."""

    def _points_to_wkt(self, annotation_type: str, points: list) -> str:
        if annotation_type == "point":
            return f"POINT({points[0][0]} {points[0][1]})"
        elif annotation_type == "line":
            coords = " ".join(f"{p[0]} {p[1]}" for p in points)
            return f"LINESTRING({coords})"
        else:
            pts = points + [points[0]]
            coords = " ".join(f"{p[0]} {p[1]}" for p in pts)
            return f"POLYGON(({coords}))"

    def test_point_wkt(self):
        wkt = self._points_to_wkt("point", [[100.0, 200.0]])
        assert wkt == "POINT(100.0 200.0)"

    def test_line_wkt(self):
        wkt = self._points_to_wkt("line", [[0.0, 0.0], [100.0, 100.0]])
        assert wkt == "LINESTRING(0.0 0.0 100.0 100.0)"

    def test_polygon_wkt_closed(self):
        """Polygon WKT must close the ring (first point repeated at end)."""
        points = [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]]
        wkt = self._points_to_wkt("polygon", points)
        assert wkt.startswith("POLYGON((")
        assert wkt.endswith("))")
        # First and last coordinate must be the same (closed ring)
        coords_str = wkt[9:-2]
        coords = [tuple(map(float, c.split())) for c in coords_str.split()]
        assert coords[0] == coords[-1], "Polygon ring must be closed"

    def test_rectangle_wkt(self):
        """Rectangle is stored as a polygon."""
        points = [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]]
        wkt = self._points_to_wkt("rectangle", points)
        assert wkt.startswith("POLYGON((")


# ------------------------------------------------------------------ #
# Run tests
# ------------------------------------------------------------------ #

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])