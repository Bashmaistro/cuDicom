/**
 * Core type definitions for cuDicom renderer.
 */

// ------------------------------------------------------------------ //
// Slide / DICOM metadata
// ------------------------------------------------------------------ //

export interface SlideLevel {
    levelIndex: number;
    sopInstanceUID: string;
    transferSyntaxUID: string;
    codec: string;
    columns: number;           // tile width
    rows: number;              // tile height
    totalPixelMatrixCols: number;
    totalPixelMatrixRows: number;
    numberOfFrames: number;
    tilesAcross: number;
    tilesDown: number;
    pixelSpacingX: number;    // micrometers/pixel
    pixelSpacingY: number;
}

export interface SlideMetadata {
    studyInstanceUID: string;
    seriesInstanceUID: string;
    frameOfReferenceUID: string;
    patientID: string;
    patientName: string;
    studyDate: string | null;
    studyDescription: string;
    seriesDescription: string;
    modality: string;
    pixelSpacingX: number;
    pixelSpacingY: number;
    imagedVolumeWidth: number;
    imagedVolumeHeight: number;
    totalPixelMatrixCols: number;
    totalPixelMatrixRows: number;
    numLevels: number;
    levels: SlideLevel[];
}

// ------------------------------------------------------------------ //
// Viewport state
// ------------------------------------------------------------------ //

/**
 * The viewport describes the current view into the slide.
 *
 * originX/Y: slide-space coordinates of the top-left corner of the viewport
 * zoom:      pixels-per-slide-pixel (1.0 = 1:1, 0.5 = zoomed out 2x)
 */
export interface Viewport {
    originX: number;    // slide-space X of viewport top-left
    originY: number;    // slide-space Y of viewport top-left
    zoom: number;       // screen pixels per slide pixel
    width: number;      // canvas width in screen pixels
    height: number;     // canvas height in screen pixels
}

// ------------------------------------------------------------------ //
// Coordinate transforms (the system's core)
// ------------------------------------------------------------------ //

export interface SlidePoint {
    x: number;
    y: number;
}

export interface ScreenPoint {
    x: number;
    y: number;
}

/**
 * Convert slide-space coordinates to screen (canvas) coordinates.
 * Used when rendering annotations onto the canvas.
 */
export function slideToScreen(slide: SlidePoint, vp: Viewport): ScreenPoint {
    return {
        x: (slide.x - vp.originX) * vp.zoom,
        y: (slide.y - vp.originY) * vp.zoom,
    };
}

/**
 * Convert screen (canvas) coordinates to slide-space coordinates.
 * Used when recording where the user clicked/drew.
 */
export function screenToSlide(screen: ScreenPoint, vp: Viewport): SlidePoint {
    return {
        x: screen.x / vp.zoom + vp.originX,
        y: screen.y / vp.zoom + vp.originY,
    };
}

/**
 * Convert slide-space micrometers to screen pixels.
 */
export function micronsToScreen(microns: number, pixelSpacingX: number, zoom: number): number {
    return (microns / pixelSpacingX) * zoom;
}

/**
 * Convert screen pixels to micrometers.
 */
export function screenToMicrons(screenPx: number, pixelSpacingX: number, zoom: number): number {
    return (screenPx / zoom) * pixelSpacingX;
}

// ------------------------------------------------------------------ //
// Annotations
// ------------------------------------------------------------------ //

export type AnnotationType = 'polygon' | 'rectangle' | 'point' | 'line' | 'freehand';
export type CoordinateUnit = 'micrometer' | 'pixel';
export type ToolType = 'pan' | AnnotationType;

export interface Annotation {
    id: string;
    frameOfReferenceUID: string;
    slideId?: string;
    annotationType: AnnotationType;
    coordinateUnit: CoordinateUnit;
    /** Points in slide-space coordinates */
    points: [number, number][];
    label?: string;
    color: string;
    opacity: number;
    author?: string;
    notes?: string;
    groupId?: string;
    groupName?: string;
    measurementValue?: number;
    measurementUnit?: string;
    createdAt: string;
    updatedAt: string;
    properties: Record<string, unknown>;
    /** UI state — not persisted */
    visible?: boolean;
    selected?: boolean;
}

export interface AnnotationGroup {
    id: string;
    name: string;
    color: string;
    visible: boolean;
    locked: boolean;
    sortOrder: number;
    createdAt: string;
    annotationCount: number;
}

// ------------------------------------------------------------------ //
// Drawing state (in-progress annotation being drawn)
// ------------------------------------------------------------------ //

export interface DrawingState {
    active: boolean;
    tool: AnnotationType;
    /** Points collected so far, in slide-space */
    points: [number, number][];
    /** Current mouse position in slide-space (for live preview) */
    currentPoint?: [number, number];
    color: string;
    label: string;
}

// ------------------------------------------------------------------ //
// Tile cache key
// ------------------------------------------------------------------ //

export interface TileKey {
    instanceUID: string;
    level: number;
    x: number;
    y: number;
}

export function tileKeyString(k: TileKey): string {
    return `${k.instanceUID}:${k.level}:${k.x}:${k.y}`;
}

// ------------------------------------------------------------------ //
// API response types
// ------------------------------------------------------------------ //

export interface ApiSlideList {
    slides: Array<{
        seriesInstanceUID: string;
        frameOfReferenceUID: string;
        patientID: string;
        patientName: string;
        studyDate: string | null;
        seriesDescription: string;
        numLevels: number;
        totalPixelMatrixCols: number;
        totalPixelMatrixRows: number;
        pixelSpacingX: number;
        pixelSpacingY: number;
    }>;
    count: number;
}

export interface ApiAnnotationList {
    annotations: Annotation[];
    count: number;
}

export interface ApiGroupList {
    groups: AnnotationGroup[];
    count: number;
}

export interface ApiImportResult {
    status: string;
    seriesInstanceUID: string;
    frameOfReferenceUID: string;
    numLevels: number;
    levels: Array<{
        levelIndex: number;
        sopInstanceUID: string;
        totalPixelMatrixCols: number;
        totalPixelMatrixRows: number;
        tilesAcross: number;
        tilesDown: number;
    }>;
}

// ------------------------------------------------------------------ //
// Undo/Redo history
// ------------------------------------------------------------------ //

export type HistoryAction =
    | { type: 'create'; annotation: Annotation }
    | { type: 'update'; before: Annotation; after: Annotation }
    | { type: 'delete'; annotation: Annotation };

export interface HistoryStack {
    past: HistoryAction[];
    future: HistoryAction[];
}