/**
 * AnnotationRenderer — Draws annotations on the overlay canvas.
 *
 * Key principle: annotations are stored in slide-space coordinates.
 * Every render frame, they are projected to screen-space using the
 * current viewport (slideToScreen). This means annotations are
 * completely independent of tile compression, zoom level, or which
 * DICOM instance is being displayed.
 *
 * Drawing tools (polygon, rectangle, point, line) are also handled here
 * for the in-progress (not-yet-saved) annotation preview.
 */

import type {
    Viewport,
    Annotation,
    DrawingState,
    AnnotationType,
} from '../types';
import { slideToScreen } from '../types';

export class AnnotationRenderer {
    private canvas: HTMLCanvasElement;
    private ctx: CanvasRenderingContext2D;
    private animFrameId: number | null = null;

    // State
    private annotations: Annotation[] = [];
    private drawing: DrawingState | null = null;
    private viewport: Viewport;
    private selectedId: string | null = null;
    private hiddenGroups = new Set<string>();

    constructor(canvas: HTMLCanvasElement) {
        this.canvas = canvas;
        const ctx = canvas.getContext('2d');
        if (!ctx) throw new Error('Could not get 2D canvas context for annotation layer');
        this.ctx = ctx;
        this.viewport = { originX: 0, originY: 0, zoom: 1, width: canvas.width, height: canvas.height };

        this.setupResizeObserver();
    }

    // ---------------------------------------------------------------- //
    // Public API
    // ---------------------------------------------------------------- //

    setViewport(vp: Viewport): void {
        this.viewport = vp;
        this.canvas.width = vp.width;
        this.canvas.height = vp.height;
        this.scheduleRender();
    }

    setAnnotations(annotations: Annotation[]): void {
        this.annotations = annotations;
        this.scheduleRender();
    }

    setSelectedId(id: string | null): void {
        this.selectedId = id;
        this.scheduleRender();
    }

    setGroupVisibility(groupId: string, visible: boolean): void {
        if (visible) {
            this.hiddenGroups.delete(groupId);
        } else {
            this.hiddenGroups.add(groupId);
        }
        this.scheduleRender();
    }

    // ---------------------------------------------------------------- //
    // Drawing tool state
    // ---------------------------------------------------------------- //

    startDrawing(tool: AnnotationType, color: string, label: string): void {
        this.drawing = {
            active: true,
            tool,
            points: [],
            color,
            label,
        };
    }

    addPoint(slideX: number, slideY: number): void {
        if (!this.drawing) return;
        this.drawing.points.push([slideX, slideY]);
        this.scheduleRender();
    }

    updateCurrentPoint(slideX: number, slideY: number): void {
        if (!this.drawing) return;
        this.drawing.currentPoint = [slideX, slideY];
        this.scheduleRender();
    }

    finishDrawing(): DrawingState | null {
        const state = this.drawing;
        this.drawing = null;
        this.scheduleRender();
        return state;
    }

    cancelDrawing(): void {
        this.drawing = null;
        this.scheduleRender();
    }

    getDrawingState(): DrawingState | null {
        return this.drawing;
    }

    isDrawing(): boolean {
        return this.drawing !== null && this.drawing.active;
    }

    // ---------------------------------------------------------------- //
    // Rendering
    // ---------------------------------------------------------------- //

    scheduleRender(): void {
        if (this.animFrameId !== null) return;
        this.animFrameId = requestAnimationFrame(() => {
            this.animFrameId = null;
            this.render();
        });
    }

    private render(): void {
        const { ctx, viewport } = this;
        ctx.clearRect(0, 0, viewport.width, viewport.height);

        // Draw saved annotations
        for (const ann of this.annotations) {
            if (ann.visible === false) continue;
            if (ann.groupId && this.hiddenGroups.has(ann.groupId)) continue;
            this.drawAnnotation(ann, ann.id === this.selectedId);
        }

        // Draw in-progress annotation
        if (this.drawing && this.drawing.active) {
            this.drawInProgress(this.drawing);
        }
    }

    private drawAnnotation(ann: Annotation, selected: boolean): void {
        if (ann.points.length === 0) return;

        const { ctx, viewport } = this;
        const color = ann.color || '#FF6B35';
        const opacity = ann.opacity ?? 0.7;
        const screenPts = ann.points.map(([x, y]) => slideToScreen({ x, y }, viewport));

        ctx.save();
        ctx.globalAlpha = opacity;

        switch (ann.annotationType) {
            case 'polygon':
            case 'freehand':
                this.drawPolygon(ctx, screenPts, color, selected);
                break;
            case 'rectangle':
                this.drawRectangle(ctx, screenPts, color, selected);
                break;
            case 'point':
                this.drawPoint(ctx, screenPts[0], color, selected);
                break;
            case 'line':
                this.drawLine(ctx, screenPts, color, selected, ann.measurementValue, ann.measurementUnit);
                break;
        }

        // Draw label
        if (ann.label && screenPts.length > 0) {
            this.drawLabel(ctx, screenPts[0].x, screenPts[0].y - 8, ann.label, color);
        }

        // Draw selection handles
        if (selected) {
            this.drawSelectionHandles(ctx, screenPts, color);
        }

        ctx.restore();
    }

    private drawPolygon(
        ctx: CanvasRenderingContext2D,
        pts: { x: number; y: number }[],
        color: string,
        selected: boolean,
    ): void {
        if (pts.length < 2) return;

        ctx.beginPath();
        ctx.moveTo(pts[0].x, pts[0].y);
        for (let i = 1; i < pts.length; i++) {
            ctx.lineTo(pts[i].x, pts[i].y);
        }
        ctx.closePath();

        // Fill
        ctx.fillStyle = color;
        ctx.globalAlpha = 0.15;
        ctx.fill();

        // Stroke
        ctx.globalAlpha = selected ? 1.0 : 0.85;
        ctx.strokeStyle = color;
        ctx.lineWidth = selected ? 2.5 : 1.5;
        ctx.setLineDash(selected ? [6, 3] : []);
        ctx.stroke();
        ctx.setLineDash([]);
    }

    private drawRectangle(
        ctx: CanvasRenderingContext2D,
        pts: { x: number; y: number }[],
        color: string,
        selected: boolean,
    ): void {
        if (pts.length < 2) return;
        const x = Math.min(pts[0].x, pts[1].x);
        const y = Math.min(pts[0].y, pts[1].y);
        const w = Math.abs(pts[1].x - pts[0].x);
        const h = Math.abs(pts[1].y - pts[0].y);

        ctx.fillStyle = color;
        ctx.globalAlpha = 0.12;
        ctx.fillRect(x, y, w, h);

        ctx.globalAlpha = selected ? 1.0 : 0.85;
        ctx.strokeStyle = color;
        ctx.lineWidth = selected ? 2.5 : 1.5;
        ctx.setLineDash(selected ? [6, 3] : []);
        ctx.strokeRect(x, y, w, h);
        ctx.setLineDash([]);
    }

    private drawPoint(
        ctx: CanvasRenderingContext2D,
        pt: { x: number; y: number },
        color: string,
        selected: boolean,
    ): void {
        const r = selected ? 7 : 5;

        // Outer ring
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, r + 2, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(0,0,0,0.5)';
        ctx.lineWidth = 1;
        ctx.stroke();

        // Filled dot
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, r, 0, Math.PI * 2);
        ctx.fillStyle = color;
        ctx.globalAlpha = 0.9;
        ctx.fill();

        if (selected) {
            ctx.strokeStyle = '#fff';
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
    }

    private drawLine(
        ctx: CanvasRenderingContext2D,
        pts: { x: number; y: number }[],
        color: string,
        selected: boolean,
        measurementValue?: number,
        measurementUnit?: string,
    ): void {
        if (pts.length < 2) return;

        ctx.beginPath();
        ctx.moveTo(pts[0].x, pts[0].y);
        for (let i = 1; i < pts.length; i++) {
            ctx.lineTo(pts[i].x, pts[i].y);
        }
        ctx.strokeStyle = color;
        ctx.lineWidth = selected ? 2.5 : 1.5;
        ctx.setLineDash(selected ? [6, 3] : []);
        ctx.stroke();
        ctx.setLineDash([]);

        // Endpoint markers
        for (const pt of [pts[0], pts[pts.length - 1]]) {
            ctx.beginPath();
            ctx.arc(pt.x, pt.y, 4, 0, Math.PI * 2);
            ctx.fillStyle = color;
            ctx.fill();
        }

        // Measurement label at midpoint
        if (measurementValue !== undefined && pts.length >= 2) {
            const mid = pts[Math.floor(pts.length / 2)];
            const label = `${measurementValue.toFixed(1)} ${measurementUnit ?? 'μm'}`;
            this.drawLabel(ctx, mid.x, mid.y - 10, label, color);
        }
    }

    private drawLabel(
        ctx: CanvasRenderingContext2D,
        x: number,
        y: number,
        text: string,
        color: string,
    ): void {
        ctx.save();
        ctx.globalAlpha = 1.0;
        ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
        const metrics = ctx.measureText(text);
        const pad = 3;
        const bw = metrics.width + pad * 2;
        const bh = 16;

        // Background
        ctx.fillStyle = 'rgba(0,0,0,0.65)';
        ctx.fillRect(x - pad, y - bh + 2, bw, bh);

        // Text
        ctx.fillStyle = color;
        ctx.fillText(text, x, y);
        ctx.restore();
    }

    private drawSelectionHandles(
        ctx: CanvasRenderingContext2D,
        pts: { x: number; y: number }[],
        color: string,
    ): void {
        ctx.save();
        ctx.globalAlpha = 1.0;
        for (const pt of pts) {
            ctx.beginPath();
            ctx.rect(pt.x - 4, pt.y - 4, 8, 8);
            ctx.fillStyle = '#fff';
            ctx.fill();
            ctx.strokeStyle = color;
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
        ctx.restore();
    }

    // ---------------------------------------------------------------- //
    // In-progress drawing preview
    // ---------------------------------------------------------------- //

    private drawInProgress(state: DrawingState): void {
        const { ctx, viewport } = this;
        const { tool, points, currentPoint, color } = state;

        if (points.length === 0 && !currentPoint) return;

        const screenPts = points.map(([x, y]) => slideToScreen({ x, y }, viewport));
        const curScreen = currentPoint
            ? slideToScreen({ x: currentPoint[0], y: currentPoint[1] }, viewport)
            : null;

        ctx.save();
        ctx.globalAlpha = 0.8;
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;
        ctx.setLineDash([5, 3]);

        switch (tool) {
            case 'polygon':
            case 'freehand': {
                if (screenPts.length > 0) {
                    ctx.beginPath();
                    ctx.moveTo(screenPts[0].x, screenPts[0].y);
                    for (let i = 1; i < screenPts.length; i++) {
                        ctx.lineTo(screenPts[i].x, screenPts[i].y);
                    }
                    if (curScreen) ctx.lineTo(curScreen.x, curScreen.y);
                    ctx.stroke();
                }
                // Draw vertex dots
                for (const pt of screenPts) {
                    ctx.beginPath();
                    ctx.arc(pt.x, pt.y, 3, 0, Math.PI * 2);
                    ctx.fillStyle = color;
                    ctx.globalAlpha = 1.0;
                    ctx.fill();
                    ctx.globalAlpha = 0.8;
                }
                // Close hint: line back to first point
                if (screenPts.length >= 3 && curScreen) {
                    ctx.globalAlpha = 0.3;
                    ctx.beginPath();
                    ctx.moveTo(curScreen.x, curScreen.y);
                    ctx.lineTo(screenPts[0].x, screenPts[0].y);
                    ctx.stroke();
                    ctx.globalAlpha = 0.8;
                }
                break;
            }

            case 'rectangle': {
                if (screenPts.length >= 1 && curScreen) {
                    const x = Math.min(screenPts[0].x, curScreen.x);
                    const y = Math.min(screenPts[0].y, curScreen.y);
                    const w = Math.abs(curScreen.x - screenPts[0].x);
                    const h = Math.abs(curScreen.y - screenPts[0].y);
                    ctx.globalAlpha = 0.1;
                    ctx.fillStyle = color;
                    ctx.fillRect(x, y, w, h);
                    ctx.globalAlpha = 0.8;
                    ctx.strokeRect(x, y, w, h);
                }
                break;
            }

            case 'point': {
                if (curScreen) {
                    ctx.setLineDash([]);
                    ctx.globalAlpha = 0.9;
                    ctx.beginPath();
                    ctx.arc(curScreen.x, curScreen.y, 6, 0, Math.PI * 2);
                    ctx.fillStyle = color;
                    ctx.fill();
                    // Crosshair
                    ctx.strokeStyle = '#fff';
                    ctx.lineWidth = 1;
                    ctx.beginPath();
                    ctx.moveTo(curScreen.x - 10, curScreen.y);
                    ctx.lineTo(curScreen.x + 10, curScreen.y);
                    ctx.moveTo(curScreen.x, curScreen.y - 10);
                    ctx.lineTo(curScreen.x, curScreen.y + 10);
                    ctx.stroke();
                }
                break;
            }

            case 'line': {
                if (screenPts.length >= 1 && curScreen) {
                    ctx.beginPath();
                    ctx.moveTo(screenPts[0].x, screenPts[0].y);
                    ctx.lineTo(curScreen.x, curScreen.y);
                    ctx.stroke();

                    // Endpoint dots
                    ctx.setLineDash([]);
                    ctx.globalAlpha = 1.0;
                    for (const pt of [screenPts[0], curScreen]) {
                        ctx.beginPath();
                        ctx.arc(pt.x, pt.y, 4, 0, Math.PI * 2);
                        ctx.fillStyle = color;
                        ctx.fill();
                    }
                }
                break;
            }
        }

        ctx.restore();
    }

    // ---------------------------------------------------------------- //
    // Hit testing (find annotation at screen point)
    // ---------------------------------------------------------------- //

    hitTest(screenX: number, screenY: number): Annotation | null {
        const { viewport } = this;
        const slideX = screenX / viewport.zoom + viewport.originX;
        const slideY = screenY / viewport.zoom + viewport.originY;

        // Test in reverse order (top-most first)
        for (let i = this.annotations.length - 1; i >= 0; i--) {
            const ann = this.annotations[i];
            if (ann.visible === false) continue;
            if (ann.groupId && this.hiddenGroups.has(ann.groupId)) continue;

            if (this.hitTestAnnotation(ann, slideX, slideY, viewport)) {
                return ann;
            }
        }
        return null;
    }

    private hitTestAnnotation(
        ann: Annotation,
        slideX: number,
        slideY: number,
        viewport: Viewport,
    ): boolean {
        const tolerance = 8 / viewport.zoom;  // 8 screen pixels in slide-space

        switch (ann.annotationType) {
            case 'point': {
                if (ann.points.length === 0) return false;
                const [px, py] = ann.points[0];
                return Math.hypot(slideX - px, slideY - py) <= tolerance * 2;
            }

            case 'line': {
                return ann.points.some((pt, i) => {
                    if (i === 0) return false;
                    const [x1, y1] = ann.points[i - 1];
                    const [x2, y2] = pt;
                    return pointToSegmentDist(slideX, slideY, x1, y1, x2, y2) <= tolerance;
                });
            }

            case 'rectangle': {
                if (ann.points.length < 2) return false;
                const [x1, y1] = ann.points[0];
                const [x2, y2] = ann.points[1];
                const minX = Math.min(x1, x2) - tolerance;
                const maxX = Math.max(x1, x2) + tolerance;
                const minY = Math.min(y1, y2) - tolerance;
                const maxY = Math.max(y1, y2) + tolerance;
                return slideX >= minX && slideX <= maxX && slideY >= minY && slideY <= maxY;
            }

            case 'polygon':
            case 'freehand': {
                return pointInPolygon(slideX, slideY, ann.points) ||
                    ann.points.some((pt, i) => {
                        if (i === 0) return false;
                        const [x1, y1] = ann.points[i - 1];
                        const [x2, y2] = pt;
                        return pointToSegmentDist(slideX, slideY, x1, y1, x2, y2) <= tolerance;
                    });
            }
        }
        return false;
    }

    // ---------------------------------------------------------------- //
    // Resize
    // ---------------------------------------------------------------- //

    private setupResizeObserver(): void {
        const observer = new ResizeObserver(entries => {
            for (const entry of entries) {
                const { width, height } = entry.contentRect;
                if (width > 0 && height > 0) {
                    this.canvas.width = width;
                    this.canvas.height = height;
                    this.scheduleRender();
                }
            }
        });
        observer.observe(this.canvas.parentElement ?? this.canvas);
    }

    destroy(): void {
        if (this.animFrameId !== null) {
            cancelAnimationFrame(this.animFrameId);
        }
    }
}

// ------------------------------------------------------------------ //
// Geometry helpers
// ------------------------------------------------------------------ //

function pointToSegmentDist(
    px: number, py: number,
    x1: number, y1: number,
    x2: number, y2: number,
): number {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const lenSq = dx * dx + dy * dy;
    if (lenSq === 0) return Math.hypot(px - x1, py - y1);
    const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / lenSq));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
}

function pointInPolygon(x: number, y: number, points: [number, number][]): boolean {
    let inside = false;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
        const [xi, yi] = points[i];
        const [xj, yj] = points[j];
        if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) {
            inside = !inside;
        }
    }
    return inside;
}