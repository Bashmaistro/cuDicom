-- cuDicom Database Initialization
-- PostgreSQL + PostGIS schema for DICOM WSI annotation storage

-- Enable PostGIS extension
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS btree_gist;

-- ============================================================
-- SLIDES TABLE
-- Tracks imported DICOM WSI studies/series metadata
-- ============================================================
CREATE TABLE IF NOT EXISTS slides (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    study_instance_uid      TEXT NOT NULL,
    series_instance_uid     TEXT NOT NULL,
    frame_of_reference_uid  TEXT NOT NULL,
    patient_id              TEXT,
    patient_name            TEXT,
    study_date              DATE,
    study_description       TEXT,
    series_description      TEXT,
    modality                TEXT DEFAULT 'SM',  -- Slide Microscopy
    -- Calibration
    pixel_spacing_x         DOUBLE PRECISION,   -- micrometers per pixel (column)
    pixel_spacing_y         DOUBLE PRECISION,   -- micrometers per pixel (row)
    imaged_volume_width     DOUBLE PRECISION,   -- mm
    imaged_volume_height    DOUBLE PRECISION,   -- mm
    -- Pyramid info
    total_pixel_matrix_cols BIGINT,
    total_pixel_matrix_rows BIGINT,
    num_levels              INTEGER,
    -- File system
    file_path               TEXT NOT NULL,
    file_size_bytes         BIGINT,
    import_time             TIMESTAMPTZ DEFAULT NOW(),
    -- Metadata JSON for extra DICOM tags
    metadata                JSONB DEFAULT '{}',
    UNIQUE (series_instance_uid)
);

CREATE INDEX IF NOT EXISTS idx_slides_frame_of_reference ON slides (frame_of_reference_uid);
CREATE INDEX IF NOT EXISTS idx_slides_study ON slides (study_instance_uid);

-- ============================================================
-- DICOM INSTANCES TABLE
-- One row per DICOM file (each resolution level = one instance)
-- ============================================================
CREATE TABLE IF NOT EXISTS dicom_instances (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    slide_id                UUID NOT NULL REFERENCES slides(id) ON DELETE CASCADE,
    sop_instance_uid        TEXT NOT NULL UNIQUE,
    sop_class_uid           TEXT,
    transfer_syntax_uid     TEXT NOT NULL,
    -- Resolution level info
    level_index             INTEGER NOT NULL,  -- 0 = highest resolution
    columns                 INTEGER NOT NULL,
    rows                    INTEGER NOT NULL,
    total_pixel_matrix_cols BIGINT NOT NULL,
    total_pixel_matrix_rows BIGINT NOT NULL,
    number_of_frames        INTEGER NOT NULL,
    -- Tile dimensions
    tile_cols               INTEGER NOT NULL,
    tile_rows               INTEGER NOT NULL,
    -- Pixel spacing at this level
    pixel_spacing_x         DOUBLE PRECISION,
    pixel_spacing_y         DOUBLE PRECISION,
    -- File location
    file_path               TEXT NOT NULL,
    -- Offset table cache (stored as JSON array of byte offsets)
    offset_table            JSONB,
    offset_table_cached_at  TIMESTAMPTZ,
    -- Metadata
    metadata                JSONB DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_instances_slide ON dicom_instances (slide_id);
CREATE INDEX IF NOT EXISTS idx_instances_level ON dicom_instances (slide_id, level_index);

-- ============================================================
-- ANNOTATIONS TABLE
-- Stores all annotation geometry in slide-space coordinates
-- Bound to FrameOfReferenceUID, NOT to a specific DICOM instance
-- ============================================================
CREATE TABLE IF NOT EXISTS annotations (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    frame_of_reference_uid  TEXT NOT NULL,
    slide_id                UUID REFERENCES slides(id) ON DELETE SET NULL,
    -- Annotation type
    annotation_type         TEXT NOT NULL CHECK (annotation_type IN (
                                'polygon', 'rectangle', 'point', 'line', 'freehand'
                            )),
    -- Coordinate unit: 'micrometer' or 'pixel' (level-0 pixel)
    coordinate_unit         TEXT NOT NULL DEFAULT 'micrometer'
                                CHECK (coordinate_unit IN ('micrometer', 'pixel')),
    -- PostGIS geometry stored in slide-space (SRID=0, custom CRS)
    -- For polygon/rectangle: POLYGON
    -- For point: POINT
    -- For line/measurement: LINESTRING
    geometry                GEOMETRY NOT NULL,
    -- Raw points array for client-side use (redundant but fast)
    points                  JSONB NOT NULL DEFAULT '[]',
    -- Bounding box for quick spatial filtering
    bbox_x_min              DOUBLE PRECISION,
    bbox_y_min              DOUBLE PRECISION,
    bbox_x_max              DOUBLE PRECISION,
    bbox_y_max              DOUBLE PRECISION,
    -- Measurement (for line annotations)
    measurement_value       DOUBLE PRECISION,  -- in micrometers
    measurement_unit        TEXT DEFAULT 'μm',
    -- Metadata / properties
    label                   TEXT,
    color                   TEXT DEFAULT '#FF6B35',  -- hex color
    opacity                 DOUBLE PRECISION DEFAULT 0.7,
    author                  TEXT,
    notes                   TEXT,
    -- Timestamps
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    updated_at              TIMESTAMPTZ DEFAULT NOW(),
    -- Soft delete
    deleted_at              TIMESTAMPTZ,
    -- Extra properties as JSON
    properties              JSONB DEFAULT '{}'
);

-- Spatial index on geometry for fast viewport queries
CREATE INDEX IF NOT EXISTS idx_annotations_geometry
    ON annotations USING GIST (geometry);

-- Index for filtering by frame of reference
CREATE INDEX IF NOT EXISTS idx_annotations_for_uid
    ON annotations (frame_of_reference_uid)
    WHERE deleted_at IS NULL;

-- Index for slide-based queries
CREATE INDEX IF NOT EXISTS idx_annotations_slide
    ON annotations (slide_id)
    WHERE deleted_at IS NULL;

-- Bounding box index for viewport queries without PostGIS
CREATE INDEX IF NOT EXISTS idx_annotations_bbox
    ON annotations (frame_of_reference_uid, bbox_x_min, bbox_y_min, bbox_x_max, bbox_y_max)
    WHERE deleted_at IS NULL;

-- ============================================================
-- ANNOTATION GROUPS / LAYERS TABLE
-- Logical grouping of annotations (e.g., "Tumor", "Stroma")
-- ============================================================
CREATE TABLE IF NOT EXISTS annotation_groups (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    frame_of_reference_uid  TEXT NOT NULL,
    slide_id                UUID REFERENCES slides(id) ON DELETE CASCADE,
    name                    TEXT NOT NULL,
    color                   TEXT DEFAULT '#FF6B35',
    visible                 BOOLEAN DEFAULT TRUE,
    locked                  BOOLEAN DEFAULT FALSE,
    sort_order              INTEGER DEFAULT 0,
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    metadata                JSONB DEFAULT '{}'
);

-- Add group reference to annotations
ALTER TABLE annotations
    ADD COLUMN IF NOT EXISTS group_id UUID REFERENCES annotation_groups(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_annotations_group ON annotations (group_id);

-- ============================================================
-- ANNOTATION HISTORY TABLE
-- Undo/redo support — stores previous states
-- ============================================================
CREATE TABLE IF NOT EXISTS annotation_history (
    id                      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    annotation_id           UUID NOT NULL REFERENCES annotations(id) ON DELETE CASCADE,
    operation               TEXT NOT NULL CHECK (operation IN ('create', 'update', 'delete')),
    previous_state          JSONB,
    new_state               JSONB,
    changed_at              TIMESTAMPTZ DEFAULT NOW(),
    changed_by              TEXT
);

CREATE INDEX IF NOT EXISTS idx_history_annotation ON annotation_history (annotation_id, changed_at DESC);

-- ============================================================
-- TRIGGER: auto-update updated_at on annotations
-- ============================================================
CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER annotations_updated_at
    BEFORE UPDATE ON annotations
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at_column();

-- ============================================================
-- VIEWS
-- ============================================================

-- Active annotations (not soft-deleted)
CREATE OR REPLACE VIEW active_annotations AS
    SELECT a.*, ag.name AS group_name, ag.visible AS group_visible
    FROM annotations a
    LEFT JOIN annotation_groups ag ON a.group_id = ag.id
    WHERE a.deleted_at IS NULL;

-- Slide summary with annotation counts
CREATE OR REPLACE VIEW slide_summary AS
    SELECT
        s.*,
        COUNT(DISTINCT a.id) AS annotation_count,
        COUNT(DISTINCT ag.id) AS group_count
    FROM slides s
    LEFT JOIN annotations a ON a.slide_id = s.id AND a.deleted_at IS NULL
    LEFT JOIN annotation_groups ag ON ag.slide_id = s.id
    GROUP BY s.id;

-- ============================================================
-- INITIAL DATA
-- ============================================================
-- Default annotation group colors
INSERT INTO annotation_groups (frame_of_reference_uid, name, color, sort_order)
VALUES
    ('__template__', 'Tumor', '#E74C3C', 0),
    ('__template__', 'Stroma', '#3498DB', 1),
    ('__template__', 'Necrosis', '#9B59B6', 2),
    ('__template__', 'Normal', '#2ECC71', 3)
ON CONFLICT DO NOTHING;