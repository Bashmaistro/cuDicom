/**
 * InputHandler — Mouse and keyboard event handling for the viewer canvas.
 *
 * Handles:
 * - Pan: left-click drag (pan tool) or middle-click drag (any tool)
 * - Zoom: scroll wheel (zoom around cursor)
 * - Annotation drawing: left-click (add point), right-click (finish polygon)
 * - Annotation selection: left-click on existing annotation (pan tool)
 * - Keyboard shortcuts
 */

import type { ToolType, SlidePoint } from '../types';
import { screenToSlide } from '../types';
import type { TileRenderer } from './TileRenderer';
import type { AnnotationRenderer } from './AnnotationRenderer';
import type { Annotation } from '../types';

export interface InputCallbacks {
    onAnnotationClick: (ann: Annotation | null) => void;
    onAnnotationFinish: (points: [number, number][], tool: string) => void;
    onToolChange: (tool: ToolType) => void;
    onUndo: () => void;
    onRedo: () => void;
    onZoomChange: (zoom: number) => void;
    onCursorMove: (slideX: number, slideY: number) => void;
}

export class InputHandler {
    private canvas: HTMLCanvasElement;
    private tileRenderer: TileRenderer;
    private annotationRenderer: AnnotationRenderer;
    private callbacks: InputCallbacks;

    private currentTool: ToolType = 'pan';
    private isPanning = false;
    private lastMouseX = 0;
    private lastMouseY = 0;
    private isMiddleDown = false;

    // Annotation drawing color/label (set from UI)
    private drawColor = '#FF6B35';
    private drawLabel = '';

    constructor(
        canvas: HTMLCanvasElement,
        tileRenderer: TileRenderer,
        annotationRenderer: AnnotationRenderer,
        callbacks: InputCallbacks,
    ) {
        this.canvas = canvas;
        this.tileRenderer = tileRenderer;
        this.annotationRenderer = annotationRenderer;
        this.callbacks = callbacks;

        this.bindEvents();
    }

    setTool(tool: ToolType): void {
        this.currentTool = tool;
        this.canvas.dataset.tool = tool;
        if (tool === 'pan') {
            this.annotationRenderer.cancelDrawing();
        }
    }

    setDrawColor(color: string): void {
        this.drawColor = color;
    }

    setDrawLabel(label: string): void {
        this.drawLabel = label;
    }

    getTool(): ToolType {
        return this.currentTool;
    }

    // ---------------------------------------------------------------- //
    // Event binding
    // ---------------------------------------------------------------- //

    private bindEvents(): void {
        const c = this.canvas;

        c.addEventListener('mousedown', this.onMouseDown.bind(this));
        c.addEventListener('mousemove', this.onMouseMove.bind(this));
        c.addEventListener('mouseup', this.onMouseUp.bind(this));
        c.addEventListener('mouseleave', this.onMouseLeave.bind(this));
        c.addEventListener('wheel', this.onWheel.bind(this), { passive: false });
        c.addEventListener('contextmenu', this.onContextMenu.bind(this));
        c.addEventListener('dblclick', this.onDblClick.bind(this));

        // Keyboard shortcuts (on window, not canvas)
        window.addEventListener('keydown', this.onKeyDown.bind(this));
    }

    // ---------------------------------------------------------------- //
    // Mouse events
    // ---------------------------------------------------------------- //

    private onMouseDown(e: MouseEvent): void {
        e.preventDefault();
        const { x, y } = this.canvasPos(e);
        this.lastMouseX = x;
        this.lastMouseY = y;

        if (e.button === 1) {
            // Middle button: always pan
            this.isMiddleDown = true;
            this.canvas.style.cursor = 'grabbing';
            return;
        }

        if (e.button === 2) {
            // Right click: finish polygon
            if (this.annotationRenderer.isDrawing()) {
                this.finishAnnotation();
            }
            return;
        }

        // Left button
        if (this.currentTool === 'pan') {
            this.isPanning = true;
            this.canvas.classList.add('panning');
            this.canvas.style.cursor = 'grabbing';

            // Check if clicking on an annotation
            const hit = this.annotationRenderer.hitTest(x, y);
            this.callbacks.onAnnotationClick(hit);
            return;
        }

        // Annotation tools
        const vp = this.tileRenderer.getViewport();
        const slide = screenToSlide({ x, y }, vp);

        if (this.currentTool === 'point') {
            // Point: single click = done
            this.annotationRenderer.startDrawing('point', this.drawColor, this.drawLabel);
            this.annotationRenderer.addPoint(slide.x, slide.y);
            this.finishAnnotation();
            return;
        }

        if (this.currentTool === 'rectangle') {
            if (!this.annotationRenderer.isDrawing()) {
                this.annotationRenderer.startDrawing('rectangle', this.drawColor, this.drawLabel);
                this.annotationRenderer.addPoint(slide.x, slide.y);
            }
            return;
        }

        if (this.currentTool === 'line') {
            if (!this.annotationRenderer.isDrawing()) {
                this.annotationRenderer.startDrawing('line', this.drawColor, this.drawLabel);
                this.annotationRenderer.addPoint(slide.x, slide.y);
            }
            return;
        }

        if (this.currentTool === 'polygon' || this.currentTool === 'freehand') {
            if (!this.annotationRenderer.isDrawing()) {
                this.annotationRenderer.startDrawing(this.currentTool, this.drawColor, this.drawLabel);
            }
            this.annotationRenderer.addPoint(slide.x, slide.y);
            return;
        }
    }

    private onMouseMove(e: MouseEvent): void {
        const { x, y } = this.canvasPos(e);
        const dx = x - this.lastMouseX;
        const dy = y - this.lastMouseY;
        this.lastMouseX = x;
        this.lastMouseY = y;

        // Update cursor slide-space coordinates
        const vp = this.tileRenderer.getViewport();
        const slide = screenToSlide({ x, y }, vp);
        this.callbacks.onCursorMove(slide.x, slide.y);

        // Pan
        if (this.isPanning || this.isMiddleDown) {
            this.tileRenderer.pan(dx, dy);
            this.annotationRenderer.setViewport(this.tileRenderer.getViewport());
            return;
        }

        // Rectangle: update second point while dragging
        if (this.currentTool === 'rectangle' && this.annotationRenderer.isDrawing() && e.buttons === 1) {
            const state = this.annotationRenderer.getDrawingState();
            if (state && state.points.length >= 1) {
                this.annotationRenderer.updateCurrentPoint(slide.x, slide.y);
            }
            return;
        }

        // Line: update endpoint while dragging
        if (this.currentTool === 'line' && this.annotationRenderer.isDrawing() && e.buttons === 1) {
            this.annotationRenderer.updateCurrentPoint(slide.x, slide.y);
            return;
        }

        // Update live preview for polygon/freehand
        if (this.annotationRenderer.isDrawing()) {
            this.annotationRenderer.updateCurrentPoint(slide.x, slide.y);
        }
    }

    private onMouseUp(e: MouseEvent): void {
        if (e.button === 1) {
            this.isMiddleDown = false;
            this.canvas.style.cursor = '';
            return;
        }

        if (e.button === 0) {
            if (this.isPanning) {
                this.isPanning = false;
                this.canvas.classList.remove('panning');
                this.canvas.style.cursor = '';
                return;
            }

            // Finish rectangle and line on mouse up
            if (
                (this.currentTool === 'rectangle' || this.currentTool === 'line') &&
                this.annotationRenderer.isDrawing()
            ) {
                const { x, y } = this.canvasPos(e);
                const vp = this.tileRenderer.getViewport();
                const slide = screenToSlide({ x, y }, vp);
                this.annotationRenderer.addPoint(slide.x, slide.y);
                this.finishAnnotation();
            }
        }
    }

    private onMouseLeave(_e: MouseEvent): void {
        this.isPanning = false;
        this.isMiddleDown = false;
        this.canvas.classList.remove('panning');
        this.canvas.style.cursor = '';
    }

    private onWheel(e: WheelEvent): void {
        e.preventDefault();
        const { x, y } = this.canvasPos(e);
        const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
        this.tileRenderer.zoomBy(factor, x, y);
        const vp = this.tileRenderer.getViewport();
        this.annotationRenderer.setViewport(vp);
        this.callbacks.onZoomChange(vp.zoom);
    }

    private onContextMenu(e: MouseEvent): void {
        e.preventDefault();
        // Right-click finishes polygon (handled in mousedown)
    }

    private onDblClick(e: MouseEvent): void {
        // Double-click finishes polygon
        if (
            (this.currentTool === 'polygon' || this.currentTool === 'freehand') &&
            this.annotationRenderer.isDrawing()
        ) {
            this.finishAnnotation();
        }
    }

    // ---------------------------------------------------------------- //
    // Keyboard shortcuts
    // ---------------------------------------------------------------- //

    private onKeyDown(e: KeyboardEvent): void {
        // Don't intercept when typing in inputs
        if (
            e.target instanceof HTMLInputElement ||
            e.target instanceof HTMLTextAreaElement
        ) return;

        const ctrl = e.ctrlKey || e.metaKey;

        switch (e.key) {
            case 'Escape':
                this.annotationRenderer.cancelDrawing();
                break;
            case 'Enter':
                if (this.annotationRenderer.isDrawing()) {
                    this.finishAnnotation();
                }
                break;
            case 'z':
            case 'Z':
                if (ctrl) {
                    e.preventDefault();
                    if (e.shiftKey) {
                        this.callbacks.onRedo();
                    } else {
                        this.callbacks.onUndo();
                    }
                }
                break;
            case 'p':
            case 'P':
                if (!ctrl) { this.setTool('polygon'); this.callbacks.onToolChange('polygon'); }
                break;
            case 'r':
            case 'R':
                if (!ctrl) { this.setTool('rectangle'); this.callbacks.onToolChange('rectangle'); }
                break;
            case 'd':
            case 'D':
                if (!ctrl) { this.setTool('point'); this.callbacks.onToolChange('point'); }
                break;
            case 'l':
            case 'L':
                if (!ctrl) { this.setTool('line'); this.callbacks.onToolChange('line'); }
                break;
            case ' ':
                e.preventDefault();
                this.setTool('pan');
                this.callbacks.onToolChange('pan');
                break;
            case '=':
            case '+':
                if (!ctrl) {
                    this.tileRenderer.zoomIn();
                    const vp = this.tileRenderer.getViewport();
                    this.annotationRenderer.setViewport(vp);
                    this.callbacks.onZoomChange(vp.zoom);
                }
                break;
            case '-':
                if (!ctrl) {
                    this.tileRenderer.zoomOut();
                    const vp = this.tileRenderer.getViewport();
                    this.annotationRenderer.setViewport(vp);
                    this.callbacks.onZoomChange(vp.zoom);
                }
                break;
            case '0':
                if (!ctrl) {
                    this.tileRenderer.fitToWindow();
                    const vp = this.tileRenderer.getViewport();
                    this.annotationRenderer.setViewport(vp);
                    this.callbacks.onZoomChange(vp.zoom);
                }
                break;
            case 'Delete':
            case 'Backspace':
                // Delete selected annotation — handled by app controller
                break;
        }
    }

    // ---------------------------------------------------------------- //
    // Finish annotation
    // ---------------------------------------------------------------- //

    private finishAnnotation(): void {
        const state = this.annotationRenderer.finishDrawing();
        if (!state || state.points.length === 0) return;

        // Minimum point requirements
        const minPoints: Record<string, number> = {
            polygon: 3,
            freehand: 3,
            rectangle: 2,
            line: 2,
            point: 1,
        };

        if (state.points.length < (minPoints[state.tool] ?? 1)) {
            return;  // Not enough points
        }

        this.callbacks.onAnnotationFinish(state.points, state.tool);
    }

    // ---------------------------------------------------------------- //
    // Helpers
    // ---------------------------------------------------------------- //

    private canvasPos(e: MouseEvent): { x: number; y: number } {
        const rect = this.canvas.getBoundingClientRect();
        return {
            x: e.clientX - rect.left,
            y: e.clientY - rect.top,
        };
    }

    destroy(): void {
        window.removeEventListener('keydown', this.onKeyDown.bind(this));
    }
}