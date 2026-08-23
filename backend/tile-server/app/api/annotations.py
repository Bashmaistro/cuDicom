"""
Annotation CRUD API endpoints.

All annotations are stored in slide-space coordinates (micrometers or level-0 pixels)
and bound to FrameOfReferenceUID — never to a specific DICOM instance.

Endpoints:
  GET    /annotations/{frame_of_reference_uid}          → list annotations for a slide
  POST   /annotations                                    → create annotation
  PUT    /annotations/{annotation_id}                   → update annotation
  DELETE /annotations/{annotation_id}                   → soft-delete annotation
  GET    /annotations/{frame_of_reference_uid}/viewport → annotations in viewport bbox
  GET    /annotation-groups/{frame_of_reference_uid}    → list annotation groups
  POST   /annotation-groups                             → create group
  PUT    /annotation-groups/{group_id}                  → update group
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db

logger = logging.getLogger(__name__)
router = APIRouter()


# ------------------------------------------------------------------ #
# Pydantic schemas
# ------------------------------------------------------------------ #

class PointModel(BaseModel):
    x: float
    y: float


class AnnotationCreate(BaseModel):
    frame_of_reference_uid: str
    slide_id: Optional[str] = None
    annotation_type: str = Field(..., pattern="^(polygon|rectangle|point|line|freehand)$")
    coordinate_unit: str = Field(default="micrometer", pattern="^(micrometer|pixel)$")
    points: list[list[float]]  # [[x1,y1], [x2,y2], ...]
    label: Optional[str] = None
    color: str = "#FF6B35"
    opacity: float = 0.7
    author: Optional[str] = None
    notes: Optional[str] = None
    group_id: Optional[str] = None
    properties: dict = {}


class AnnotationUpdate(BaseModel):
    points: Optional[list[list[float]]] = None
    label: Optional[str] = None
    color: Optional[str] = None
    opacity: Optional[float] = None
    notes: Optional[str] = None
    group_id: Optional[str] = None
    properties: Optional[dict] = None


class AnnotationResponse(BaseModel):
    id: str
    frame_of_reference_uid: str
    slide_id: Optional[str]
    annotation_type: str
    coordinate_unit: str
    points: list[list[float]]
    label: Optional[str]
    color: str
    opacity: float
    author: Optional[str]
    notes: Optional[str]
    group_id: Optional[str]
    group_name: Optional[str]
    measurement_value: Optional[float]
    measurement_unit: Optional[str]
    created_at: str
    updated_at: str
    properties: dict


class AnnotationGroupCreate(BaseModel):
    frame_of_reference_uid: str
    slide_id: Optional[str] = None
    name: str
    color: str = "#FF6B35"
    visible: bool = True
    locked: bool = False
    sort_order: int = 0


class AnnotationGroupUpdate(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    visible: Optional[bool] = None
    locked: Optional[bool] = None
    sort_order: Optional[int] = None


# ------------------------------------------------------------------ #
# Helper: compute bounding box from points
# ------------------------------------------------------------------ #

def _compute_bbox(points: list[list[float]]) -> tuple[float, float, float, float]:
    if not points:
        return 0.0, 0.0, 0.0, 0.0
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _compute_measurement(
    annotation_type: str,
    points: list[list[float]],
    pixel_spacing_x: float = 1.0,
    coordinate_unit: str = "micrometer",
) -> Optional[float]:
    """Compute measurement value for line annotations (distance in micrometers)."""
    if annotation_type != "line" or len(points) < 2:
        return None
    dx = points[-1][0] - points[0][0]
    dy = points[-1][1] - points[0][1]
    dist = (dx**2 + dy**2) ** 0.5
    if coordinate_unit == "pixel":
        dist *= pixel_spacing_x  # convert to micrometers
    return round(dist, 3)


def _points_to_wkt(annotation_type: str, points: list[list[float]]) -> str:
    """Convert points to WKT geometry string for PostGIS."""
    if annotation_type == "point":
        if points:
            return f"POINT({points[0][0]} {points[0][1]})"
        return "POINT(0 0)"
    elif annotation_type == "line":
        coords = " ".join(f"{p[0]} {p[1]}" for p in points)
        return f"LINESTRING({coords})"
    else:
        # polygon, rectangle, freehand → POLYGON
        if len(points) < 3:
            # Degenerate — pad to triangle
            while len(points) < 3:
                points = points + [points[-1]]
        # Close the ring
        pts = points + [points[0]]
        coords = " ".join(f"{p[0]} {p[1]}" for p in pts)
        return f"POLYGON(({coords}))"


# ------------------------------------------------------------------ #
# Annotation endpoints
# ------------------------------------------------------------------ #

@router.get(
    "/annotations/{frame_of_reference_uid}",
    summary="List annotations for a slide",
)
async def list_annotations(
    frame_of_reference_uid: str,
    group_id: Optional[str] = Query(default=None),
    label: Optional[str] = Query(default=None),
    annotation_type: Optional[str] = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=10000),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """
    Return all active (non-deleted) annotations for a given FrameOfReferenceUID.
    Supports filtering by group, label, and type.
    """
    from sqlalchemy import text

    conditions = ["a.deleted_at IS NULL", "a.frame_of_reference_uid = :for_uid"]
    params: dict = {"for_uid": frame_of_reference_uid, "limit": limit, "offset": offset}

    if group_id:
        conditions.append("a.group_id = :group_id")
        params["group_id"] = group_id
    if label:
        conditions.append("a.label ILIKE :label")
        params["label"] = f"%{label}%"
    if annotation_type:
        conditions.append("a.annotation_type = :ann_type")
        params["ann_type"] = annotation_type

    where_clause = " AND ".join(conditions)
    sql = text(f"""
        SELECT
            a.id::text, a.frame_of_reference_uid, a.slide_id::text,
            a.annotation_type, a.coordinate_unit, a.points,
            a.label, a.color, a.opacity, a.author, a.notes,
            a.group_id::text, ag.name AS group_name,
            a.measurement_value, a.measurement_unit,
            a.created_at::text, a.updated_at::text, a.properties
        FROM annotations a
        LEFT JOIN annotation_groups ag ON a.group_id = ag.id
        WHERE {where_clause}
        ORDER BY a.created_at DESC
        LIMIT :limit OFFSET :offset
    """)

    result = await db.execute(sql, params)
    rows = result.fetchall()

    annotations = []
    for row in rows:
        annotations.append({
            "id": row[0],
            "frameOfReferenceUID": row[1],
            "slideId": row[2],
            "annotationType": row[3],
            "coordinateUnit": row[4],
            "points": row[5],
            "label": row[6],
            "color": row[7],
            "opacity": float(row[8]) if row[8] is not None else 0.7,
            "author": row[9],
            "notes": row[10],
            "groupId": row[11],
            "groupName": row[12],
            "measurementValue": float(row[13]) if row[13] is not None else None,
            "measurementUnit": row[14],
            "createdAt": row[15],
            "updatedAt": row[16],
            "properties": row[17] or {},
        })

    return {"annotations": annotations, "count": len(annotations)}


@router.get(
    "/annotations/{frame_of_reference_uid}/viewport",
    summary="Get annotations within a viewport bounding box",
)
async def get_annotations_in_viewport(
    frame_of_reference_uid: str,
    x_min: float = Query(..., description="Viewport left edge (slide-space)"),
    y_min: float = Query(..., description="Viewport top edge (slide-space)"),
    x_max: float = Query(..., description="Viewport right edge (slide-space)"),
    y_max: float = Query(..., description="Viewport bottom edge (slide-space)"),
    db: AsyncSession = Depends(get_db),
):
    """
    Return annotations that intersect the given viewport bounding box.
    Uses PostGIS spatial index for efficient querying.
    """
    from sqlalchemy import text

    # Use PostGIS ST_Intersects with a bounding box polygon
    sql = text("""
        SELECT
            a.id::text, a.frame_of_reference_uid, a.slide_id::text,
            a.annotation_type, a.coordinate_unit, a.points,
            a.label, a.color, a.opacity, a.author, a.notes,
            a.group_id::text, ag.name AS group_name,
            a.measurement_value, a.measurement_unit,
            a.created_at::text, a.updated_at::text, a.properties
        FROM annotations a
        LEFT JOIN annotation_groups ag ON a.group_id = ag.id
        WHERE
            a.deleted_at IS NULL
            AND a.frame_of_reference_uid = :for_uid
            AND ST_Intersects(
                a.geometry,
                ST_MakeEnvelope(:x_min, :y_min, :x_max, :y_max, 0)
            )
        ORDER BY a.created_at DESC
        LIMIT 5000
    """)

    result = await db.execute(sql, {
        "for_uid": frame_of_reference_uid,
        "x_min": x_min, "y_min": y_min,
        "x_max": x_max, "y_max": y_max,
    })
    rows = result.fetchall()

    annotations = []
    for row in rows:
        annotations.append({
            "id": row[0],
            "frameOfReferenceUID": row[1],
            "slideId": row[2],
            "annotationType": row[3],
            "coordinateUnit": row[4],
            "points": row[5],
            "label": row[6],
            "color": row[7],
            "opacity": float(row[8]) if row[8] is not None else 0.7,
            "author": row[9],
            "notes": row[10],
            "groupId": row[11],
            "groupName": row[12],
            "measurementValue": float(row[13]) if row[13] is not None else None,
            "measurementUnit": row[14],
            "createdAt": row[15],
            "updatedAt": row[16],
            "properties": row[17] or {},
        })

    return {"annotations": annotations, "count": len(annotations)}


@router.post(
    "/annotations",
    status_code=201,
    summary="Create a new annotation",
)
async def create_annotation(
    body: AnnotationCreate,
    db: AsyncSession = Depends(get_db),
):
    """
    Create a new annotation in slide-space coordinates.
    Coordinates are stored bound to FrameOfReferenceUID.
    """
    from sqlalchemy import text

    ann_id = str(uuid.uuid4())
    bbox = _compute_bbox(body.points)
    measurement = _compute_measurement(body.annotation_type, body.points)
    wkt = _points_to_wkt(body.annotation_type, body.points)

    sql = text("""
        INSERT INTO annotations (
            id, frame_of_reference_uid, slide_id,
            annotation_type, coordinate_unit, geometry, points,
            bbox_x_min, bbox_y_min, bbox_x_max, bbox_y_max,
            measurement_value, measurement_unit,
            label, color, opacity, author, notes, group_id, properties
        ) VALUES (
            :id::uuid, :for_uid, :slide_id::uuid,
            :ann_type, :coord_unit, ST_GeomFromText(:wkt, 0), :points::jsonb,
            :bbox_x_min, :bbox_y_min, :bbox_x_max, :bbox_y_max,
            :measurement_value, :measurement_unit,
            :label, :color, :opacity, :author, :notes, :group_id::uuid, :properties::jsonb
        )
        RETURNING id::text, created_at::text, updated_at::text
    """)

    import json
    result = await db.execute(sql, {
        "id": ann_id,
        "for_uid": body.frame_of_reference_uid,
        "slide_id": body.slide_id,
        "ann_type": body.annotation_type,
        "coord_unit": body.coordinate_unit,
        "wkt": wkt,
        "points": json.dumps(body.points),
        "bbox_x_min": bbox[0], "bbox_y_min": bbox[1],
        "bbox_x_max": bbox[2], "bbox_y_max": bbox[3],
        "measurement_value": measurement,
        "measurement_unit": "μm" if measurement is not None else None,
        "label": body.label,
        "color": body.color,
        "opacity": body.opacity,
        "author": body.author,
        "notes": body.notes,
        "group_id": body.group_id,
        "properties": json.dumps(body.properties),
    })
    await db.commit()

    row = result.fetchone()
    return {
        "id": row[0],
        "frameOfReferenceUID": body.frame_of_reference_uid,
        "annotationType": body.annotation_type,
        "points": body.points,
        "label": body.label,
        "color": body.color,
        "measurementValue": measurement,
        "measurementUnit": "μm" if measurement is not None else None,
        "createdAt": row[1],
        "updatedAt": row[2],
    }


@router.put(
    "/annotations/{annotation_id}",
    summary="Update an annotation",
)
async def update_annotation(
    annotation_id: str,
    body: AnnotationUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update annotation geometry, label, color, or other properties."""
    from sqlalchemy import text
    import json

    # Build dynamic SET clause
    set_parts = []
    params: dict = {"id": annotation_id}

    if body.points is not None:
        bbox = _compute_bbox(body.points)
        set_parts.extend([
            "points = :points::jsonb",
            "bbox_x_min = :bbox_x_min", "bbox_y_min = :bbox_y_min",
            "bbox_x_max = :bbox_x_max", "bbox_y_max = :bbox_y_max",
        ])
        params["points"] = json.dumps(body.points)
        params["bbox_x_min"] = bbox[0]
        params["bbox_y_min"] = bbox[1]
        params["bbox_x_max"] = bbox[2]
        params["bbox_y_max"] = bbox[3]

        # Update geometry too
        # We need the annotation_type — fetch it first
        type_result = await db.execute(
            text("SELECT annotation_type, coordinate_unit FROM annotations WHERE id = :id::uuid AND deleted_at IS NULL"),
            {"id": annotation_id}
        )
        type_row = type_result.fetchone()
        if type_row:
            wkt = _points_to_wkt(type_row[0], body.points)
            set_parts.append("geometry = ST_GeomFromText(:wkt, 0)")
            params["wkt"] = wkt
            measurement = _compute_measurement(type_row[0], body.points)
            if measurement is not None:
                set_parts.append("measurement_value = :measurement_value")
                params["measurement_value"] = measurement

    if body.label is not None:
        set_parts.append("label = :label")
        params["label"] = body.label
    if body.color is not None:
        set_parts.append("color = :color")
        params["color"] = body.color
    if body.opacity is not None:
        set_parts.append("opacity = :opacity")
        params["opacity"] = body.opacity
    if body.notes is not None:
        set_parts.append("notes = :notes")
        params["notes"] = body.notes
    if body.group_id is not None:
        set_parts.append("group_id = :group_id::uuid")
        params["group_id"] = body.group_id
    if body.properties is not None:
        set_parts.append("properties = :properties::jsonb")
        params["properties"] = json.dumps(body.properties)

    if not set_parts:
        raise HTTPException(status_code=400, detail="No fields to update")

    sql = text(f"""
        UPDATE annotations
        SET {', '.join(set_parts)}
        WHERE id = :id::uuid AND deleted_at IS NULL
        RETURNING id::text, updated_at::text
    """)

    result = await db.execute(sql, params)
    await db.commit()

    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Annotation {annotation_id} not found")

    return {"id": row[0], "updatedAt": row[1], "status": "updated"}


@router.delete(
    "/annotations/{annotation_id}",
    summary="Delete an annotation (soft delete)",
)
async def delete_annotation(
    annotation_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Soft-delete an annotation (sets deleted_at timestamp)."""
    from sqlalchemy import text

    result = await db.execute(
        text("""
            UPDATE annotations
            SET deleted_at = NOW()
            WHERE id = :id::uuid AND deleted_at IS NULL
            RETURNING id::text
        """),
        {"id": annotation_id}
    )
    await db.commit()

    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Annotation {annotation_id} not found")

    return {"id": row[0], "status": "deleted"}


# ------------------------------------------------------------------ #
# Annotation group endpoints
# ------------------------------------------------------------------ #

@router.get(
    "/annotation-groups/{frame_of_reference_uid}",
    summary="List annotation groups for a slide",
)
async def list_groups(
    frame_of_reference_uid: str,
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import text

    result = await db.execute(
        text("""
            SELECT
                ag.id::text, ag.name, ag.color, ag.visible, ag.locked,
                ag.sort_order, ag.created_at::text,
                COUNT(a.id) AS annotation_count
            FROM annotation_groups ag
            LEFT JOIN annotations a ON a.group_id = ag.id AND a.deleted_at IS NULL
            WHERE ag.frame_of_reference_uid = :for_uid
              AND ag.frame_of_reference_uid != '__template__'
            GROUP BY ag.id
            ORDER BY ag.sort_order, ag.created_at
        """),
        {"for_uid": frame_of_reference_uid}
    )
    rows = result.fetchall()

    groups = [
        {
            "id": row[0],
            "name": row[1],
            "color": row[2],
            "visible": row[3],
            "locked": row[4],
            "sortOrder": row[5],
            "createdAt": row[6],
            "annotationCount": row[7],
        }
        for row in rows
    ]
    return {"groups": groups, "count": len(groups)}


@router.post(
    "/annotation-groups",
    status_code=201,
    summary="Create an annotation group",
)
async def create_group(
    body: AnnotationGroupCreate,
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import text

    group_id = str(uuid.uuid4())
    result = await db.execute(
        text("""
            INSERT INTO annotation_groups
                (id, frame_of_reference_uid, slide_id, name, color, visible, locked, sort_order)
            VALUES
                (:id::uuid, :for_uid, :slide_id::uuid, :name, :color, :visible, :locked, :sort_order)
            RETURNING id::text, created_at::text
        """),
        {
            "id": group_id,
            "for_uid": body.frame_of_reference_uid,
            "slide_id": body.slide_id,
            "name": body.name,
            "color": body.color,
            "visible": body.visible,
            "locked": body.locked,
            "sort_order": body.sort_order,
        }
    )
    await db.commit()

    row = result.fetchone()
    return {
        "id": row[0],
        "name": body.name,
        "color": body.color,
        "visible": body.visible,
        "createdAt": row[1],
    }


@router.put(
    "/annotation-groups/{group_id}",
    summary="Update an annotation group",
)
async def update_group(
    group_id: str,
    body: AnnotationGroupUpdate,
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import text

    set_parts = []
    params: dict = {"id": group_id}

    if body.name is not None:
        set_parts.append("name = :name")
        params["name"] = body.name
    if body.color is not None:
        set_parts.append("color = :color")
        params["color"] = body.color
    if body.visible is not None:
        set_parts.append("visible = :visible")
        params["visible"] = body.visible
    if body.locked is not None:
        set_parts.append("locked = :locked")
        params["locked"] = body.locked
    if body.sort_order is not None:
        set_parts.append("sort_order = :sort_order")
        params["sort_order"] = body.sort_order

    if not set_parts:
        raise HTTPException(status_code=400, detail="No fields to update")

    result = await db.execute(
        text(f"""
            UPDATE annotation_groups
            SET {', '.join(set_parts)}
            WHERE id = :id::uuid
            RETURNING id::text
        """),
        params
    )
    await db.commit()

    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Group {group_id} not found")

    return {"id": row[0], "status": "updated"}


@router.delete(
    "/annotation-groups/{group_id}",
    summary="Delete an annotation group",
)
async def delete_group(
    group_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete a group. Annotations in the group are unlinked (group_id set to NULL)."""
    from sqlalchemy import text

    # Unlink annotations
    await db.execute(
        text("UPDATE annotations SET group_id = NULL WHERE group_id = :id::uuid"),
        {"id": group_id}
    )
    # Delete group
    result = await db.execute(
        text("DELETE FROM annotation_groups WHERE id = :id::uuid RETURNING id::text"),
        {"id": group_id}
    )
    await db.commit()

    row = result.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Group {group_id} not found")

    return {"id": row[0], "status": "deleted"}