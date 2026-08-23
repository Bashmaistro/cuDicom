/**
 * cuDicom Renderer Entry Point
 *
 * Wires together:
 * - TileRenderer (canvas image layer)
 * - AnnotationRenderer (canvas overlay layer)
 * - InputHandler (mouse/keyboard)
 * - API client (backend communication)
 * - UI (toolbar, panels, status bar)
 */

import './styles/main.css';

import { TileRenderer } from './viewer/TileRenderer';
import { AnnotationRenderer } from './viewer/AnnotationRenderer';
import { InputHandler } from './viewer/InputHandler';
import * as api from './api';
import type {
    SlideMetadata,
    Annotation,
    AnnotationGroup,
    ToolType,
    HistoryStack,
    HistoryAction,
} from './types';

// ------------------------------------------------------------------ //
// State
// ------------------------------------------------------------------ //

let currentSlide: SlideMetadata | null = null;
let annotations: Annotation[] = [];
let groups: AnnotationGroup[] = [];
let selectedAnnotationId: string | null = null;
let currentTool: ToolType = 'pan';
let drawColor = '#FF6B35';
let drawLabel = '';
let history: HistoryStack = { past: [], future: [] };

// ------------------------------------------------------------------ //
// DOM references
// ------------------------------------------------------------------ //

const tileCanvas = document.getElementById('tile-canvas') as HTMLCanvasElement;
const annotationCanvas = document.getElementById('annotation-canvas') as HTMLCanvasElement;
const dropZone = document.getElementById('drop-zone')!;
const loadingOverlay = document.getElementById('loading-overlay')!;

// Status bar
const statusZoom = document.getElementById('status-zoom')!;
const statusCoords = document.getElementById('status-coords')!;
const statusMicrons = document.getElementById('status-microns')!;
const statusSlideSize = document.getElementById('status-slide-size')!;
const statusTool = document.getElementById('status-tool')!;
const statusMessage = document.getElementById('status-message')!;

// Toolbar
const zoomDisplay = document.getElementById('zoom-display')!;
const backendStatus = document.getElementById('backend-status')!;

// Panels
const slideList = document.getElementById('slide-list')!;
const annotationList = document.getElementById('annotation-list')!;
const groupList = document.getElementById('group-list')!;
const annotationProperties = document.getElementById('annotation-properties')!;

// Property inputs
const propLabel = document.getElementById('prop-label') as HTMLInputElement;
const propColor = document.getElementById('prop-color') as HTMLInputElement;
const propOpacity = document.getElementById('prop-opacity') as HTMLInputElement;
const propNotes = document.getElementById('prop-notes') as HTMLTextAreaElement;
const propMeasurementRow = document.getElementById('measurement-row')!;
const propMeasurementValue = document.getElementById('prop-measurement-value')!;

// ------------------------------------------------------------------ //
// Initialize renderers
// ------------------------------------------------------------------ //

// Size canvases to container
function resizeCanvases(): void {
    const container = document.getElementById('viewer-container')!;
    const w = container.clientWidth;
    const h = container.clientHeight;
    tileCanvas.width = w;
    tileCanvas.height = h;
    annotationCanvas.width = w;
    annotationCanvas.height = h;
}
resizeCanvases();
window.addEventListener('resize', resizeCanvases);

const tileRenderer = new TileRenderer(tileCanvas, (vp) => {
    annotationRenderer.setViewport(vp);
    updateZoomDisplay(vp.zoom);
});

const annotationRenderer = new AnnotationRenderer(annotationCanvas);

const inputHandler = new InputHandler(tileCanvas, tileRenderer, annotationRenderer, {
    onAnnotationClick: (ann) => {
        selectAnnotation(ann?.id ?? null);
    },
    onAnnotationFinish: async (points, tool) => {
        await saveNewAnnotation(points as [number, number][], tool);
    },
    onToolChange: (tool) => {
        setActiveTool(tool);
    },
    onUndo: () => undo(),
    onRedo: () => redo(),
    onZoomChange: (zoom) => updateZoomDisplay(zoom),
    onCursorMove: (slideX, slideY) => {
        statusCoords.textContent = `X: ${Math.round(slideX)} Y: ${Math.round(slideY)}`;
        if (currentSlide) {
            const micronX = (slideX * currentSlide.pixelSpacingX).toFixed(1);
            const micronY = (slideY * currentSlide.pixelSpacingY).toFixed(1);
            statusCoords.textContent = `X: ${micronX}μm Y: ${micronY}μm`;
        }
    },
});

// ------------------------------------------------------------------ //
// Backend health check
// ------------------------------------------------------------------ //

async function checkBackendHealth(): Promise<void> {
    const ok = await api.checkHealth();
    backendStatus.className = `status-indicator ${ok ? 'status-ok' : 'status-error'}`;
    backendStatus.title = ok ? 'Backend: Connected' : 'Backend: Disconnected — start Docker services';
}

setInterval(checkBackendHealth, 10000);
checkBackendHealth();

// ------------------------------------------------------------------ //
// Slide loading
// ------------------------------------------------------------------ //

async function openFiles(filePaths: string[]): Promise<void> {
    showLoading(true);
    setStatus('Importing DICOM files...');
    try {
        const result = await api.importSlide(filePaths);
        setStatus(`Imported: ${result.seriesInstanceUID}`);
        await loadSlide(result.seriesInstanceUID);
        await refreshSlideList();
    } catch (err) {
        setStatus(`Import failed: ${err}`, true);
    } finally {
        showLoading(false);
    }
}

async function openDirectory(dirPath: string): Promise<void> {
    showLoading(true);
    setStatus('Importing DICOM directory...');
    try {
        const result = await api.importDirectory(dirPath);
        setStatus(`Imported: ${result.seriesInstanceUID}`);
        await loadSlide(result.seriesInstanceUID);
        await refreshSlideList();
    } catch (err) {
        setStatus(`Import failed: ${err}`, true);
    } finally {
        showLoading(false);
    }
}

async function loadSlide(seriesUID: string): Promise<void> {
    showLoading(true);
    try {
        const meta = await api.getSlideMetadata(seriesUID);
        currentSlide = meta;

        // Update status bar
        statusSlideSize.textContent =
            `${meta.totalPixelMatrixCols} × ${meta.totalPixelMatrixRows} px | ${meta.numLevels} levels`;
        statusMicrons.textContent =
            `${meta.pixelSpacingX.toFixed(4)} μm/px`;

        // Load into renderer
        tileRenderer.loadSlide(meta);
        dropZone.classList.add('hidden');

        // Load annotations
        await loadAnnotations(meta.frameOfReferenceUID);
        await loadGroups(meta.frameOfReferenceUID);

        setStatus(`Loaded: ${meta.seriesDescription || meta.seriesInstanceUID}`);
    } catch (err) {
        setStatus(`Load failed: ${err}`, true);
    } finally {
        showLoading(false);
    }
}

async function refreshSlideList(): Promise<void> {
    try {
        const result = await api.listSlides();
        renderSlideList(result.slides);
    } catch {
        // Ignore
    }
}

/** Return a CSS class and label for the format badge. */
function formatBadge(sourceFormat: string | undefined): { cls: string; label: string } {
    const fmt = (sourceFormat ?? 'dicom').toLowerCase();
    switch (fmt) {
        case 'svs': return { cls: 'badge-svs', label: 'SVS' };
        case 'tiff': return { cls: 'badge-tiff', label: 'TIFF' };
        case 'ndpi': return { cls: 'badge-ndpi', label: 'NDPI' };
        case 'dicom':
        default: return { cls: 'badge-dicom', label: 'DICOM' };
    }
}

function renderSlideList(slides: api.ApiSlideList['slides']): void {
    if (slides.length === 0) {
        slideList.innerHTML = `
      <div class="empty-state">
        <p>No slides loaded</p>
        <button class="btn-primary" id="btn-open-file-2">Open WSI File…</button>
      </div>`;
        document.getElementById('btn-open-file-2')?.addEventListener('click', handleOpenFile);
        return;
    }

    slideList.innerHTML = '';
    for (const slide of slides) {
        const item = document.createElement('div');
        item.className = 'slide-item';
        if (currentSlide?.seriesInstanceUID === slide.seriesInstanceUID) {
            item.classList.add('active');
        }

        const badge = formatBadge((slide as any).sourceFormat);
        const mppText = (slide as any).pixelSpacingX
            ? `${Number((slide as any).pixelSpacingX).toFixed(4)} μm/px`
            : '';
        const magText = (slide as any).objectivePower
            ? `${(slide as any).objectivePower}×`
            : '';
        const metaParts = [
            `${slide.totalPixelMatrixCols}×${slide.totalPixelMatrixRows}`,
            `${slide.numLevels}L`,
            mppText,
            magText,
        ].filter(Boolean).join(' | ');

        item.innerHTML = `
      <img class="slide-thumb" src="${api.thumbnailUrl(slide.seriesInstanceUID)}"
           onerror="this.style.display='none'" />
      <div class="slide-info">
        <div class="slide-name-row">
          <span class="slide-name">${slide.seriesDescription || slide.patientID || 'Unknown'}</span>
          <span class="format-badge ${badge.cls}">${badge.label}</span>
        </div>
        <div class="slide-meta">${metaParts}</div>
      </div>`;
        item.addEventListener('click', () => loadSlide(slide.seriesInstanceUID));
        slideList.appendChild(item);
    }
}

// ------------------------------------------------------------------ //
// Annotations
// ------------------------------------------------------------------ //

async function loadAnnotations(frameOfReferenceUID: string): Promise<void> {
    try {
        const result = await api.listAnnotations(frameOfReferenceUID);
        annotations = result.annotations.map(a => ({ ...a, visible: true }));
        annotationRenderer.setAnnotations(annotations);
        renderAnnotationList();
    } catch (err) {
        setStatus(`Failed to load annotations: ${err}`, true);
    }
}

async function loadGroups(frameOfReferenceUID: string): Promise<void> {
    try {
        const result = await api.listGroups(frameOfReferenceUID);
        groups = result.groups;
        renderGroupList();
    } catch {
        // Ignore
    }
}

async function saveNewAnnotation(points: [number, number][], tool: string): Promise<void> {
    if (!currentSlide) return;

    try {
        const created = await api.createAnnotation({
            frame_of_reference_uid: currentSlide.frameOfReferenceUID,
            annotation_type: tool,
            coordinate_unit: 'pixel',
            points,
            color: drawColor,
            label: drawLabel || undefined,
            opacity: 0.7,
        });

        const ann: Annotation = { ...created, visible: true };
        annotations.push(ann);
        annotationRenderer.setAnnotations(annotations);
        renderAnnotationList();

        // Push to undo history
        pushHistory({ type: 'create', annotation: ann });
        selectAnnotation(ann.id);
        setStatus(`Annotation saved`);
    } catch (err) {
        setStatus(`Save failed: ${err}`, true);
    }
}

function selectAnnotation(id: string | null): void {
    selectedAnnotationId = id;
    annotationRenderer.setSelectedId(id);

    if (id) {
        const ann = annotations.find(a => a.id === id);
        if (ann) {
            showAnnotationProperties(ann);
            // Highlight in list
            document.querySelectorAll('.annotation-item').forEach(el => {
                el.classList.toggle('selected', el.getAttribute('data-id') === id);
            });
        }
    } else {
        annotationProperties.classList.add('hidden');
        document.querySelectorAll('.annotation-item').forEach(el => el.classList.remove('selected'));
    }
}

function showAnnotationProperties(ann: Annotation): void {
    annotationProperties.classList.remove('hidden');
    propLabel.value = ann.label ?? '';
    propColor.value = ann.color;
    propOpacity.value = String(ann.opacity ?? 0.7);
    propNotes.value = ann.notes ?? '';

    if (ann.measurementValue !== undefined) {
        propMeasurementRow.classList.remove('hidden');
        propMeasurementValue.textContent =
            `${ann.measurementValue.toFixed(2)} ${ann.measurementUnit ?? 'μm'}`;
    } else {
        propMeasurementRow.classList.add('hidden');
    }
}

async function saveAnnotationProperties(): Promise<void> {
    if (!selectedAnnotationId) return;
    const ann = annotations.find(a => a.id === selectedAnnotationId);
    if (!ann) return;

    const before = { ...ann };
    ann.label = propLabel.value || undefined;
    ann.color = propColor.value;
    ann.opacity = parseFloat(propOpacity.value);
    ann.notes = propNotes.value || undefined;

    try {
        await api.updateAnnotation(selectedAnnotationId, {
            label: ann.label,
            color: ann.color,
            opacity: ann.opacity,
            notes: ann.notes,
        });
        annotationRenderer.setAnnotations(annotations);
        renderAnnotationList();
        pushHistory({ type: 'update', before, after: { ...ann } });
        setStatus('Annotation updated');
    } catch (err) {
        setStatus(`Update failed: ${err}`, true);
    }
}

async function deleteSelectedAnnotation(): Promise<void> {
    if (!selectedAnnotationId) return;
    const ann = annotations.find(a => a.id === selectedAnnotationId);
    if (!ann) return;

    try {
        await api.deleteAnnotation(selectedAnnotationId);
        pushHistory({ type: 'delete', annotation: { ...ann } });
        annotations = annotations.filter(a => a.id !== selectedAnnotationId);
        annotationRenderer.setAnnotations(annotations);
        selectAnnotation(null);
        renderAnnotationList();
        setStatus('Annotation deleted');
    } catch (err) {
        setStatus(`Delete failed: ${err}`, true);
    }
}

// ------------------------------------------------------------------ //
// Annotation list rendering
// ------------------------------------------------------------------ //

function renderAnnotationList(): void {
    if (annotations.length === 0) {
        annotationList.innerHTML = '<div class="empty-state"><p>No annotations</p></div>';
        return;
    }

    annotationList.innerHTML = '';
    for (const ann of annotations) {
        const item = document.createElement('div');
        item.className = 'annotation-item';
        item.setAttribute('data-id', ann.id);
        if (ann.id === selectedAnnotationId) item.classList.add('selected');

        const typeIcon: Record<string, string> = {
            polygon: '⬡', rectangle: '▭', point: '●', line: '╱', freehand: '〜',
        };

        item.innerHTML = `
      <span class="ann-color-dot" style="background:${ann.color}"></span>
      <div class="ann-info">
        <div class="ann-label">${typeIcon[ann.annotationType] ?? '?'} ${ann.label || ann.annotationType}</div>
        <div class="ann-meta">${ann.createdAt?.slice(0, 10) ?? ''}</div>
      </div>
      <button class="ann-visibility-btn" data-id="${ann.id}" title="Toggle visibility">
        ${ann.visible !== false ? '👁' : '🚫'}
      </button>`;

        item.addEventListener('click', (e) => {
            if ((e.target as HTMLElement).classList.contains('ann-visibility-btn')) return;
            selectAnnotation(ann.id);
        });

        item.querySelector('.ann-visibility-btn')?.addEventListener('click', () => {
            ann.visible = ann.visible === false ? true : false;
            annotationRenderer.setAnnotations(annotations);
            renderAnnotationList();
        });

        annotationList.appendChild(item);
    }
}

function renderGroupList(): void {
    groupList.innerHTML = '';
    for (const group of groups) {
        const item = document.createElement('div');
        item.className = 'group-item';
        item.innerHTML = `
      <span class="group-color" style="background:${group.color}"></span>
      <span class="group-name">${group.name}</span>
      <span class="group-count">${group.annotationCount}</span>
      <button class="group-visibility" title="Toggle group visibility">
        ${group.visible ? '👁' : '🚫'}
      </button>`;

        item.querySelector('.group-visibility')?.addEventListener('click', () => {
            group.visible = !group.visible;
            annotationRenderer.setGroupVisibility(group.id, group.visible);
            renderGroupList();
        });

        groupList.appendChild(item);
    }
}

// ------------------------------------------------------------------ //
// Undo / Redo
// ------------------------------------------------------------------ //

function pushHistory(action: HistoryAction): void {
    history.past.push(action);
    history.future = [];
    if (history.past.length > 50) history.past.shift();
}

async function undo(): Promise<void> {
    const action = history.past.pop();
    if (!action) return;
    history.future.push(action);

    if (action.type === 'create') {
        await api.deleteAnnotation(action.annotation.id);
        annotations = annotations.filter(a => a.id !== action.annotation.id);
    } else if (action.type === 'delete') {
        // Re-create — simplified (no full re-create API call for now)
        annotations.push({ ...action.annotation });
    } else if (action.type === 'update') {
        await api.updateAnnotation(action.before.id, {
            label: action.before.label,
            color: action.before.color,
            opacity: action.before.opacity,
            notes: action.before.notes,
        });
        const idx = annotations.findIndex(a => a.id === action.before.id);
        if (idx >= 0) annotations[idx] = { ...action.before };
    }

    annotationRenderer.setAnnotations(annotations);
    renderAnnotationList();
    setStatus('Undo');
}

async function redo(): Promise<void> {
    const action = history.future.pop();
    if (!action) return;
    history.past.push(action);

    if (action.type === 'create') {
        annotations.push({ ...action.annotation });
    } else if (action.type === 'delete') {
        await api.deleteAnnotation(action.annotation.id);
        annotations = annotations.filter(a => a.id !== action.annotation.id);
    } else if (action.type === 'update') {
        await api.updateAnnotation(action.after.id, {
            label: action.after.label,
            color: action.after.color,
            opacity: action.after.opacity,
            notes: action.after.notes,
        });
        const idx = annotations.findIndex(a => a.id === action.after.id);
        if (idx >= 0) annotations[idx] = { ...action.after };
    }

    annotationRenderer.setAnnotations(annotations);
    renderAnnotationList();
    setStatus('Redo');
}

// ------------------------------------------------------------------ //
// Tool management
// ------------------------------------------------------------------ //

function setActiveTool(tool: ToolType): void {
    currentTool = tool;
    inputHandler.setTool(tool);

    // Update toolbar buttons
    document.querySelectorAll('.tool-btn').forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-tool') === tool);
    });

    const toolNames: Record<ToolType, string> = {
        pan: 'Pan', polygon: 'Polygon', rectangle: 'Rectangle',
        point: 'Point', line: 'Line/Measure', freehand: 'Freehand',
    };
    statusTool.textContent = `Tool: ${toolNames[tool] ?? tool}`;
}

// ------------------------------------------------------------------ //
// UI helpers
// ------------------------------------------------------------------ //

function updateZoomDisplay(zoom: number): void {
    const pct = `${Math.round(zoom * 100)}%`;
    zoomDisplay.textContent = pct;
    statusZoom.textContent = `Zoom: ${pct}`;
}

function showLoading(show: boolean): void {
    loadingOverlay.classList.toggle('hidden', !show);
}

function setStatus(msg: string, isError = false): void {
    statusMessage.textContent = msg;
    statusMessage.style.color = isError ? 'var(--error)' : 'var(--accent)';
    setTimeout(() => { statusMessage.textContent = ''; }, 4000);
}

// ------------------------------------------------------------------ //
// File open handlers
// ------------------------------------------------------------------ //

async function handleOpenFile(): Promise<void> {
    const electronAPI = (window as any).electronAPI;
    if (electronAPI) {
        const paths = await electronAPI.openFile();
        if (paths.length > 0) await openFiles(paths);
    }
}

async function handleOpenDirectory(): Promise<void> {
    const electronAPI = (window as any).electronAPI;
    if (electronAPI) {
        const dir = await electronAPI.openDirectory();
        if (dir) await openDirectory(dir);
    }
}

// ------------------------------------------------------------------ //
// Export annotations
// ------------------------------------------------------------------ //

async function exportAnnotations(): Promise<void> {
    if (!currentSlide || annotations.length === 0) {
        setStatus('No annotations to export');
        return;
    }

    const electronAPI = (window as any).electronAPI;
    if (!electronAPI) return;

    const filePath = await electronAPI.saveFile(`annotations_${currentSlide.seriesInstanceUID}.json`);
    if (!filePath) return;

    const exportData = {
        frameOfReferenceUID: currentSlide.frameOfReferenceUID,
        seriesInstanceUID: currentSlide.seriesInstanceUID,
        exportedAt: new Date().toISOString(),
        annotations: annotations.map(a => ({
            id: a.id,
            type: a.annotationType,
            coordinateUnit: a.coordinateUnit,
            points: a.points,
            label: a.label,
            color: a.color,
            measurementValue: a.measurementValue,
            measurementUnit: a.measurementUnit,
            createdAt: a.createdAt,
        })),
    };

    await electronAPI.writeFile(filePath, JSON.stringify(exportData, null, 2));
    setStatus(`Exported ${annotations.length} annotations`);
}

// ------------------------------------------------------------------ //
// Event listeners
// ------------------------------------------------------------------ //

// Toolbar tool buttons
document.querySelectorAll('.tool-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        const tool = btn.getAttribute('data-tool') as ToolType;
        if (tool) setActiveTool(tool);
    });
});

// Zoom buttons
document.getElementById('btn-zoom-in')?.addEventListener('click', () => {
    tileRenderer.zoomIn();
    annotationRenderer.setViewport(tileRenderer.getViewport());
    updateZoomDisplay(tileRenderer.getViewport().zoom);
});

document.getElementById('btn-zoom-out')?.addEventListener('click', () => {
    tileRenderer.zoomOut();
    annotationRenderer.setViewport(tileRenderer.getViewport());
    updateZoomDisplay(tileRenderer.getViewport().zoom);
});

document.getElementById('btn-zoom-fit')?.addEventListener('click', () => {
    tileRenderer.fitToWindow();
    annotationRenderer.setViewport(tileRenderer.getViewport());
    updateZoomDisplay(tileRenderer.getViewport().zoom);
});

// Undo/Redo
document.getElementById('btn-undo')?.addEventListener('click', undo);
document.getElementById('btn-redo')?.addEventListener('click', redo);

// Save / Export
document.getElementById('btn-save')?.addEventListener('click', saveAnnotationProperties);
document.getElementById('btn-export')?.addEventListener('click', exportAnnotations);

// Open file buttons
document.getElementById('btn-open-file')?.addEventListener('click', handleOpenFile);
document.getElementById('btn-open-file-3')?.addEventListener('click', handleOpenFile);

// Annotation properties
document.getElementById('btn-save-annotation')?.addEventListener('click', saveAnnotationProperties);
document.getElementById('btn-delete-annotation')?.addEventListener('click', deleteSelectedAnnotation);

// Add group
document.getElementById('btn-add-group')?.addEventListener('click', async () => {
    if (!currentSlide) return;
    const name = prompt('Group name:');
    if (!name) return;
    try {
        const group = await api.createGroup({
            frame_of_reference_uid: currentSlide.frameOfReferenceUID,
            name,
            color: drawColor,
        });
        groups.push(group);
        renderGroupList();
    } catch (err) {
        setStatus(`Failed to create group: ${err}`, true);
    }
});

// Drag and drop
const viewerContainer = document.getElementById('viewer-container')!;
viewerContainer.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropZone.classList.add('drag-over');
});
viewerContainer.addEventListener('dragleave', () => {
    dropZone.classList.remove('drag-over');
});
viewerContainer.addEventListener('drop', async (e) => {
    e.preventDefault();
    dropZone.classList.remove('drag-over');
    const files = Array.from(e.dataTransfer?.files ?? []);
    const dcmFiles = files.filter(f =>
        f.name.toLowerCase().endsWith('.dcm') || f.name.toLowerCase().endsWith('.dicom')
    );
    if (dcmFiles.length > 0) {
        const paths = dcmFiles.map(f => (f as File & { path: string }).path);
        await openFiles(paths);
    }
});

// Electron IPC events
const electronAPI = (window as any).electronAPI;
if (electronAPI) {
    electronAPI.onFileOpen((paths: string[]) => openFiles(paths));
    electronAPI.onDirectoryOpen((dir: string) => openDirectory(dir));
    electronAPI.onMenuAction((action: string, data: unknown) => {
        switch (action) {
            case 'zoom-in':
                tileRenderer.zoomIn();
                annotationRenderer.setViewport(tileRenderer.getViewport());
                updateZoomDisplay(tileRenderer.getViewport().zoom);
                break;
            case 'zoom-out':
                tileRenderer.zoomOut();
                annotationRenderer.setViewport(tileRenderer.getViewport());
                updateZoomDisplay(tileRenderer.getViewport().zoom);
                break;
            case 'zoom-fit':
                tileRenderer.fitToWindow();
                annotationRenderer.setViewport(tileRenderer.getViewport());
                updateZoomDisplay(tileRenderer.getViewport().zoom);
                break;
            case 'tool':
                setActiveTool(data as ToolType);
                break;
            case 'undo':
                undo();
                break;
            case 'redo':
                redo();
                break;
            case 'export-annotations':
                exportAnnotations();
                break;
            case 'backend-status':
                checkBackendHealth();
                break;
        }
    });

    // Get backend URL from main process
    electronAPI.getBackendUrl().then((url: string) => {
        api.setBaseUrl(url);
        checkBackendHealth();
        refreshSlideList();
    });
} else {
    // Running in browser (dev mode without Electron)
    api.setBaseUrl('http://localhost:8000');
    checkBackendHealth();
    refreshSlideList();
}

// Initial tool state
setActiveTool('pan');
updateZoomDisplay(1.0);