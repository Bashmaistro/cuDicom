/**
 * API client for communicating with the Docker backend services.
 * All requests go to http://localhost:8000 (tile server).
 */

import type {
    SlideMetadata,
    ApiSlideList,
    ApiAnnotationList,
    ApiGroupList,
    ApiImportResult,
    Annotation,
    AnnotationGroup,
} from './types';

// Re-export types so consumers can import from 'api' directly
export type { ApiSlideList, ApiAnnotationList, ApiGroupList, ApiImportResult };

let BASE_URL = 'http://localhost:8000';

export function setBaseUrl(url: string): void {
    BASE_URL = url.replace(/\/$/, '');
}

export function getBaseUrl(): string {
    return BASE_URL;
}

// ------------------------------------------------------------------ //
// Generic fetch helpers
// ------------------------------------------------------------------ //

async function get<T>(path: string, params?: Record<string, string | number>): Promise<T> {
    let url = `${BASE_URL}${path}`;
    if (params) {
        const qs = new URLSearchParams(
            Object.entries(params).map(([k, v]) => [k, String(v)])
        ).toString();
        url += `?${qs}`;
    }
    const res = await fetch(url);
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(`GET ${path} failed (${res.status}): ${err.detail ?? res.statusText}`);
    }
    return res.json();
}

async function post<T>(path: string, body: unknown): Promise<T> {
    const res = await fetch(`${BASE_URL}${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(`POST ${path} failed (${res.status}): ${err.detail ?? res.statusText}`);
    }
    return res.json();
}

async function put<T>(path: string, body: unknown): Promise<T> {
    const res = await fetch(`${BASE_URL}${path}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(`PUT ${path} failed (${res.status}): ${err.detail ?? res.statusText}`);
    }
    return res.json();
}

async function del<T>(path: string): Promise<T> {
    const res = await fetch(`${BASE_URL}${path}`, { method: 'DELETE' });
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(`DELETE ${path} failed (${res.status}): ${err.detail ?? res.statusText}`);
    }
    return res.json();
}

// ------------------------------------------------------------------ //
// Health
// ------------------------------------------------------------------ //

export async function checkHealth(): Promise<boolean> {
    try {
        const res = await fetch(`${BASE_URL}/health`, { signal: AbortSignal.timeout(3000) });
        return res.ok;
    } catch {
        return false;
    }
}

// ------------------------------------------------------------------ //
// Slides
// ------------------------------------------------------------------ //

export async function listSlides(): Promise<ApiSlideList> {
    return get<ApiSlideList>('/api/v1/slides');
}

export async function getSlideMetadata(seriesUID: string): Promise<SlideMetadata> {
    return get<SlideMetadata>(`/api/v1/slides/${encodeURIComponent(seriesUID)}/metadata`);
}

export async function importSlide(filePaths: string[]): Promise<ApiImportResult> {
    return post<ApiImportResult>('/api/v1/slides/import', filePaths);
}

export async function importDirectory(directory: string): Promise<ApiImportResult> {
    return post<ApiImportResult>('/api/v1/slides/import-directory', { directory });
}

/**
 * Build the URL for a tile image (used as <img> src or fetch URL).
 * Returns a URL string — the browser fetches it directly.
 */
export function tileUrl(
    instanceUID: string,
    levelIdx: number,
    x: number,
    y: number,
    fmt: 'JPEG' | 'PNG' = 'JPEG',
): string {
    return `${BASE_URL}/api/v1/tile/${encodeURIComponent(instanceUID)}/${levelIdx}/${x}/${y}?fmt=${fmt}`;
}

export function thumbnailUrl(seriesUID: string): string {
    return `${BASE_URL}/api/v1/slides/${encodeURIComponent(seriesUID)}/thumbnail`;
}

// ------------------------------------------------------------------ //
// Annotations
// ------------------------------------------------------------------ //

export async function listAnnotations(
    frameOfReferenceUID: string,
    options?: {
        groupId?: string;
        label?: string;
        annotationType?: string;
        limit?: number;
        offset?: number;
    }
): Promise<ApiAnnotationList> {
    const params: Record<string, string | number> = {};
    if (options?.groupId) params.group_id = options.groupId;
    if (options?.label) params.label = options.label;
    if (options?.annotationType) params.annotation_type = options.annotationType;
    if (options?.limit !== undefined) params.limit = options.limit;
    if (options?.offset !== undefined) params.offset = options.offset;
    return get<ApiAnnotationList>(
        `/api/v1/annotations/${encodeURIComponent(frameOfReferenceUID)}`,
        params
    );
}

export async function getAnnotationsInViewport(
    frameOfReferenceUID: string,
    xMin: number,
    yMin: number,
    xMax: number,
    yMax: number,
): Promise<ApiAnnotationList> {
    return get<ApiAnnotationList>(
        `/api/v1/annotations/${encodeURIComponent(frameOfReferenceUID)}/viewport`,
        { x_min: xMin, y_min: yMin, x_max: xMax, y_max: yMax }
    );
}

export async function createAnnotation(data: {
    frame_of_reference_uid: string;
    slide_id?: string;
    annotation_type: string;
    coordinate_unit: string;
    points: [number, number][];
    label?: string;
    color?: string;
    opacity?: number;
    author?: string;
    notes?: string;
    group_id?: string;
    properties?: Record<string, unknown>;
}): Promise<Annotation> {
    return post<Annotation>('/api/v1/annotations', data);
}

export async function updateAnnotation(
    id: string,
    data: Partial<{
        points: [number, number][];
        label: string;
        color: string;
        opacity: number;
        notes: string;
        group_id: string;
        properties: Record<string, unknown>;
    }>
): Promise<{ id: string; updatedAt: string; status: string }> {
    return put(`/api/v1/annotations/${encodeURIComponent(id)}`, data);
}

export async function deleteAnnotation(id: string): Promise<{ id: string; status: string }> {
    return del(`/api/v1/annotations/${encodeURIComponent(id)}`);
}

// ------------------------------------------------------------------ //
// Annotation groups
// ------------------------------------------------------------------ //

export async function listGroups(frameOfReferenceUID: string): Promise<ApiGroupList> {
    return get<ApiGroupList>(
        `/api/v1/annotation-groups/${encodeURIComponent(frameOfReferenceUID)}`
    );
}

export async function createGroup(data: {
    frame_of_reference_uid: string;
    slide_id?: string;
    name: string;
    color?: string;
    visible?: boolean;
    locked?: boolean;
    sort_order?: number;
}): Promise<AnnotationGroup> {
    return post<AnnotationGroup>('/api/v1/annotation-groups', data);
}

export async function updateGroup(
    id: string,
    data: Partial<{
        name: string;
        color: string;
        visible: boolean;
        locked: boolean;
        sort_order: number;
    }>
): Promise<{ id: string; status: string }> {
    return put(`/api/v1/annotation-groups/${encodeURIComponent(id)}`, data);
}

export async function deleteGroup(id: string): Promise<{ id: string; status: string }> {
    return del(`/api/v1/annotation-groups/${encodeURIComponent(id)}`);
}