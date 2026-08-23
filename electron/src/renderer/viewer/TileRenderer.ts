/**
 * TileRenderer — Canvas-based deep-zoom tile renderer
 *
 * Responsibilities:
 * - Compute which tiles are visible in the current viewport
 * - Fetch tiles from the backend (with in-memory image cache)
 * - Draw tiles onto the tile canvas
 * - Handle zoom and pan state
 * - Emit viewport change events
 *
 * Architecture:
 *   TileRenderer owns the tile canvas (image layer).
 *   AnnotationRenderer owns the overlay canvas (vector layer).
 *   Both share the same Viewport state.
 */

import type { Viewport, SlideMetadata, SlideLevel, TileKey } from '../types';
import { tileKeyString } from '../types';
import { tileUrl } from '../api';

// ------------------------------------------------------------------ //
// Tile image cache (in-renderer, separate from backend Redis cache)
// ------------------------------------------------------------------ //

const TILE_CACHE_MAX = 512;  // max number of decoded Image objects in memory

class TileImageCache {
    private cache = new Map<string, HTMLImageElement>();
    private order: string[] = [];

    get(key: string): HTMLImageElement | undefined {
        return this.cache.get(key);
    }

    set(key: string, img: HTMLImageElement): void {
        if (this.cache.has(key)) return;
        if (this.order.length >= TILE_CACHE_MAX) {
            const oldest = this.order.shift()!;
            this.cache.delete(oldest);
        }
        this.cache.set(key, img);
        this.order.push(key);
    }

    has(key: string): boolean {
        return this.cache.has(key);
    }

    clear(): void {
        this.cache.clear();
        this.order = [];
    }
}

// ------------------------------------------------------------------ //
// TileRenderer
// ------------------------------------------------------------------ //

export type ViewportChangeCallback = (vp: Viewport) => void;

export class TileRenderer {
    private canvas: HTMLCanvasElement;
    private ctx: CanvasRenderingContext2D;
    private viewport: Viewport;
    private slide: SlideMetadata | null = null;
    private tileCache = new TileImageCache();
    private pendingFetches = new Set<string>();
    private animFrameId: number | null = null;
    private onViewportChange: ViewportChangeCallback;

    // Zoom constraints
    private readonly MIN_ZOOM = 0.01;
    private readonly MAX_ZOOM = 32.0;
    private readonly ZOOM_STEP = 1.2;

    constructor(canvas: HTMLCanvasElement, onViewportChange: ViewportChangeCallback) {
        this.canvas = canvas;
        const ctx = canvas.getContext('2d');
        if (!ctx) throw new Error('Could not get 2D canvas context');
        this.ctx = ctx;
        this.onViewportChange = onViewportChange;

        this.viewport = {
            originX: 0,
            originY: 0,
            zoom: 1.0,
            width: canvas.width,
            height: canvas.height,
        };

        this.setupResizeObserver();
    }

    // ---------------------------------------------------------------- //
    // Public API
    // ---------------------------------------------------------------- //

    loadSlide(slide: SlideMetadata): void {
        this.slide = slide;
        this.tileCache.clear();
        this.pendingFetches.clear();
        this.fitToWindow();
    }

    unloadSlide(): void {
        this.slide = null;
        this.tileCache.clear();
        this.pendingFetches.clear();
        this.clearCanvas();
    }

    getViewport(): Viewport {
        return { ...this.viewport };
    }

    setViewport(vp: Partial<Viewport>): void {
        this.viewport = { ...this.viewport, ...vp };
        this.clampViewport();
        this.scheduleRender();
        this.onViewportChange(this.getViewport());
    }

    fitToWindow(): void {
        if (!this.slide) return;
        const { totalPixelMatrixCols: w, totalPixelMatrixRows: h } = this.slide;
        const scaleX = this.canvas.width / w;
        const scaleY = this.canvas.height / h;
        const zoom = Math.min(scaleX, scaleY) * 0.95;
        const originX = -(this.canvas.width / zoom - w) / 2;
        const originY = -(this.canvas.height / zoom - h) / 2;
        this.viewport = { ...this.viewport, zoom, originX, originY };
        this.scheduleRender();
        this.onViewportChange(this.getViewport());
    }

    zoomIn(centerX?: number, centerY?: number): void {
        this.zoomBy(this.ZOOM_STEP, centerX, centerY);
    }

    zoomOut(centerX?: number, centerY?: number): void {
        this.zoomBy(1 / this.ZOOM_STEP, centerX, centerY);
    }

    zoomBy(factor: number, centerX?: number, centerY?: number): void {
        const cx = centerX ?? this.canvas.width / 2;
        const cy = centerY ?? this.canvas.height / 2;

        const newZoom = Math.max(this.MIN_ZOOM, Math.min(this.MAX_ZOOM, this.viewport.zoom * factor));
        if (newZoom === this.viewport.zoom) return;

        // Zoom around the center point: keep the slide point under cursor fixed
        const slideX = cx / this.viewport.zoom + this.viewport.originX;
        const slideY = cy / this.viewport.zoom + this.viewport.originY;
        const newOriginX = slideX - cx / newZoom;
        const newOriginY = slideY - cy / newZoom;

        this.viewport = { ...this.viewport, zoom: newZoom, originX: newOriginX, originY: newOriginY };
        this.clampViewport();
        this.scheduleRender();
        this.onViewportChange(this.getViewport());
    }

    pan(dx: number, dy: number): void {
        // dx/dy are in screen pixels; convert to slide-space delta
        this.viewport.originX -= dx / this.viewport.zoom;
        this.viewport.originY -= dy / this.viewport.zoom;
        this.clampViewport();
        this.scheduleRender();
        this.onViewportChange(this.getViewport());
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
        if (!this.slide) {
            this.clearCanvas();
            return;
        }

        const { ctx, viewport, slide } = this;
        ctx.clearRect(0, 0, viewport.width, viewport.height);

        // Fill background
        ctx.fillStyle = '#111111';
        ctx.fillRect(0, 0, viewport.width, viewport.height);

        // Determine which pyramid level to use
        const level = this.selectLevel();
        if (!level) return;

        // Scale factor between level-0 and this level
        const levelScale = slide.totalPixelMatrixCols / level.totalPixelMatrixCols;

        // Compute visible tile range
        const tileW = level.columns * levelScale;  // tile width in level-0 pixels
        const tileH = level.rows * levelScale;

        const viewLeft = viewport.originX;
        const viewTop = viewport.originY;
        const viewRight = viewport.originX + viewport.width / viewport.zoom;
        const viewBottom = viewport.originY + viewport.height / viewport.zoom;

        const tileXMin = Math.max(0, Math.floor(viewLeft / tileW));
        const tileYMin = Math.max(0, Math.floor(viewTop / tileH));
        const tileXMax = Math.min(level.tilesAcross - 1, Math.ceil(viewRight / tileW));
        const tileYMax = Math.min(level.tilesDown - 1, Math.ceil(viewBottom / tileH));

        // Draw each visible tile
        for (let ty = tileYMin; ty <= tileYMax; ty++) {
            for (let tx = tileXMin; tx <= tileXMax; tx++) {
                this.drawTile(level, tx, ty, tileW, tileH, levelScale);
            }
        }
    }

    private drawTile(
        level: SlideLevel,
        tx: number,
        ty: number,
        tileW: number,
        tileH: number,
        levelScale: number,
    ): void {
        const { ctx, viewport } = this;
        const key = tileKeyString({
            instanceUID: level.sopInstanceUID,
            level: level.levelIndex,
            x: tx,
            y: ty,
        });

        // Compute screen position and size
        const slideX = tx * tileW;
        const slideY = ty * tileH;
        const screenX = (slideX - viewport.originX) * viewport.zoom;
        const screenY = (slideY - viewport.originY) * viewport.zoom;
        const screenW = tileW * viewport.zoom;
        const screenH = tileH * viewport.zoom;

        // Skip tiles completely outside canvas
        if (
            screenX + screenW < 0 || screenX > viewport.width ||
            screenY + screenH < 0 || screenY > viewport.height
        ) return;

        const img = this.tileCache.get(key);
        if (img) {
            // Draw cached tile
            ctx.drawImage(img, screenX, screenY, screenW, screenH);
        } else {
            // Draw placeholder while loading
            ctx.fillStyle = '#1a1a1a';
            ctx.fillRect(screenX, screenY, screenW, screenH);
            ctx.strokeStyle = '#2a2a2a';
            ctx.lineWidth = 0.5;
            ctx.strokeRect(screenX, screenY, screenW, screenH);

            // Fetch tile asynchronously
            this.fetchTile(level, tx, ty, key);
        }
    }

    private fetchTile(level: SlideLevel, tx: number, ty: number, key: string): void {
        if (this.pendingFetches.has(key)) return;
        this.pendingFetches.add(key);

        const url = tileUrl(level.sopInstanceUID, level.levelIndex, tx, ty, 'JPEG');
        const img = new Image();

        img.onload = () => {
            this.tileCache.set(key, img);
            this.pendingFetches.delete(key);
            this.scheduleRender();
        };

        img.onerror = () => {
            this.pendingFetches.delete(key);
            // Don't retry immediately — will retry on next render
        };

        img.src = url;
    }

    // ---------------------------------------------------------------- //
    // Level selection
    // ---------------------------------------------------------------- //

    /**
     * Select the appropriate pyramid level for the current zoom.
     * We want the level where one tile pixel ≈ one screen pixel (or slightly higher res).
     */
    private selectLevel(): SlideLevel | null {
        if (!this.slide || this.slide.levels.length === 0) return null;

        const { zoom } = this.viewport;
        const { totalPixelMatrixCols } = this.slide;

        // Find the level where the downscale factor is closest to 1/zoom
        // Level 0 = full resolution, level N = lowest resolution
        let best = this.slide.levels[0];
        let bestDiff = Infinity;

        for (const level of this.slide.levels) {
            const levelScale = totalPixelMatrixCols / level.totalPixelMatrixCols;
            // At this level, one level pixel = levelScale slide pixels
            // We want levelScale ≈ 1/zoom (i.e., level pixels ≈ screen pixels)
            const effectiveZoom = zoom / levelScale;
            // Prefer levels where effectiveZoom >= 0.5 (don't go below half resolution)
            const diff = Math.abs(Math.log2(effectiveZoom));
            if (diff < bestDiff && effectiveZoom >= 0.4) {
                bestDiff = diff;
                best = level;
            }
        }

        return best;
    }

    // ---------------------------------------------------------------- //
    // Viewport clamping
    // ---------------------------------------------------------------- //

    private clampViewport(): void {
        if (!this.slide) return;
        const { totalPixelMatrixCols: w, totalPixelMatrixRows: h } = this.slide;
        const { zoom, width, height } = this.viewport;

        // Allow some padding (20% of slide size) outside the slide
        const padX = w * 0.2;
        const padY = h * 0.2;
        const viewW = width / zoom;
        const viewH = height / zoom;

        this.viewport.originX = Math.max(-padX, Math.min(w + padX - viewW, this.viewport.originX));
        this.viewport.originY = Math.max(-padY, Math.min(h + padY - viewH, this.viewport.originY));
    }

    // ---------------------------------------------------------------- //
    // Canvas resize
    // ---------------------------------------------------------------- //

    private setupResizeObserver(): void {
        const observer = new ResizeObserver(entries => {
            for (const entry of entries) {
                const { width, height } = entry.contentRect;
                if (width > 0 && height > 0) {
                    this.canvas.width = width;
                    this.canvas.height = height;
                    this.viewport.width = width;
                    this.viewport.height = height;
                    this.scheduleRender();
                }
            }
        });
        observer.observe(this.canvas.parentElement ?? this.canvas);
    }

    private clearCanvas(): void {
        this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
        this.ctx.fillStyle = '#111111';
        this.ctx.fillRect(0, 0, this.canvas.width, this.canvas.height);
    }

    destroy(): void {
        if (this.animFrameId !== null) {
            cancelAnimationFrame(this.animFrameId);
        }
    }
}