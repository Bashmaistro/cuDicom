# cuDicom — DICOM WSI Viewer + Annotation System

A professional-grade, offline-capable desktop application for viewing and annotating **Whole Slide Images (WSI)** in DICOM format. Built for pathology laboratories.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────┐
│  Electron Desktop Application (Windows / Linux)             │
│  ┌─────────────────────────────────────────────────────┐   │
│  │  Renderer Process (TypeScript + Canvas API)          │   │
│  │  ┌──────────────┐  ┌──────────────────────────────┐ │   │
│  │  │ TileRenderer │  │ AnnotationRenderer (overlay) │ │   │
│  │  │ (image layer)│  │ slide-space coords, zoom-ind.│ │   │
│  │  └──────────────┘  └──────────────────────────────┘ │   │
│  │  ┌──────────────────────────────────────────────────┐│   │
│  │  │ InputHandler (mouse/keyboard, tool switching)    ││   │
│  │  └──────────────────────────────────────────────────┘│   │
│  └─────────────────────────────────────────────────────┘   │
│                    │ REST / localhost                        │
└────────────────────┼────────────────────────────────────────┘
                     │
┌────────────────────▼────────────────────────────────────────┐
│  Docker Compose (backend services)                          │
│  ┌─────────────────┐  ┌──────────────┐  ┌───────────────┐  │
│  │ FastAPI          │  │ PostgreSQL   │  │ Redis         │  │
│  │ Tile Server      │  │ + PostGIS    │  │ Tile Cache    │  │
│  │ :8000            │  │ :5432        │  │ :6379         │  │
│  │                  │  │              │  │               │  │
│  │ pydicom (meta)   │  │ Annotations  │  │ LRU decoded   │  │
│  │ GDCM (decode)    │  │ Spatial idx  │  │ tile cache    │  │
│  │ libjpeg-turbo    │  │              │  │               │  │
│  └─────────────────┘  └──────────────┘  └───────────────┘  │
└─────────────────────────────────────────────────────────────┘
```

### Critical Design Principle: Annotation Independence

Annotations are **never** bound to a specific DICOM instance or tile. They are stored in **slide-space coordinates** (level-0 pixels or micrometers) and bound to `FrameOfReferenceUID`. This means:

- An annotation drawn at 40× zoom appears at the exact same physical location at 10× zoom
- Loading a JPEG2000 version of the same slide shows annotations in the correct position
- Coordinate transforms (`slideToScreen` / `screenToSlide`) are applied at render time

```typescript
// The two core functions — everything else derives from these
function slideToScreen(slideX, slideY, viewport) {
  return { x: (slideX - viewport.originX) * viewport.zoom,
           y: (slideY - viewport.originY) * viewport.zoom };
}
function screenToSlide(screenX, screenY, viewport) {
  return { x: screenX / viewport.zoom + viewport.originX,
           y: screenY / viewport.zoom + viewport.originY };
}
```

---

## Project Structure

```
cuDicom/
├── backend/
│   ├── docker-compose.yml          # All backend services
│   ├── db/
│   │   └── init.sql                # PostgreSQL + PostGIS schema
│   └── tile-server/
│       ├── Dockerfile
│       ├── requirements.txt
│       └── app/
│           ├── main.py             # FastAPI application
│           ├── config.py           # Settings (env vars)
│           ├── db.py               # Async SQLAlchemy session
│           ├── api/
│           │   ├── tiles.py        # Tile serving + slide import
│           │   └── annotations.py  # Annotation CRUD + groups
│           ├── dicom/
│           │   └── parser.py       # DICOM metadata + offset table
│           ├── codec/
│           │   └── decoder.py      # Multi-codec frame decoder
│           └── cache/
│               └── tile_cache.py   # Redis + in-memory LRU cache
├── electron/
│   ├── package.json
│   ├── tsconfig.json
│   ├── webpack.renderer.config.js
│   └── src/
│       ├── main/
│       │   ├── main.ts             # Electron main process
│       │   └── preload.ts          # Context bridge (IPC)
│       └── renderer/
│           ├── index.html          # App shell
│           ├── index.ts            # Main renderer entry point
│           ├── types.ts            # TypeScript types + coord transforms
│           ├── api.ts              # Backend API client
│           ├── styles/
│           │   └── main.css        # Dark theme stylesheet
│           └── viewer/
│               ├── TileRenderer.ts      # Canvas tile renderer + zoom/pan
│               ├── AnnotationRenderer.ts # Overlay canvas + drawing tools
│               └── InputHandler.ts      # Mouse/keyboard input
└── tests/
    ├── test_annotation_consistency.py   # Coordinate + consistency tests
    └── requirements-test.txt
```

---

## Quick Start

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or Docker Engine + Compose)
- [Node.js](https://nodejs.org/) 20+ (for Electron development)
- [Python](https://www.python.org/) 3.11+ (for running tests locally)

### 1. Start Backend Services

```bash
cd backend
docker-compose up -d
```

This starts:
- **Tile server** at `http://localhost:8000` (FastAPI + DICOM decoder)
- **PostgreSQL + PostGIS** at `localhost:5432`
- **Redis** at `localhost:6379`

Check health: `curl http://localhost:8000/health`

API docs: `http://localhost:8000/docs`

### 2. Install and Run Electron App

```bash
cd electron
npm install
npm run build
npm run electron
```

For development with hot reload:
```bash
npm run dev        # builds renderer + main in watch mode
npm run electron:dev
```

### 3. Open a DICOM WSI File

- Click **Open DICOM File** in the app, or
- Drag and drop a `.dcm` file onto the viewer, or
- Use **File → Open DICOM File** from the menu

---

## Supported DICOM Transfer Syntaxes

| Transfer Syntax UID | Format | Decoder |
|---|---|---|
| `1.2.840.10008.1.2.4.50` | JPEG Baseline | libjpeg-turbo (via imagecodecs) |
| `1.2.840.10008.1.2.4.90` | JPEG 2000 Lossless | OpenJPEG (via imagecodecs) |
| `1.2.840.10008.1.2.4.91` | JPEG 2000 Lossy | OpenJPEG (via imagecodecs) |
| `1.2.840.10008.1.2.1` | Explicit VR Little Endian | Raw byte mapping |
| All others | — | GDCM fallback |

---

## Annotation Tools

| Tool | Shortcut | Description |
|---|---|---|
| Pan | `Space` | Navigate the slide |
| Polygon | `P` | Click to add vertices, right-click or double-click to finish |
| Rectangle | `R` | Click and drag |
| Point | `D` | Single click to place |
| Line / Measure | `L` | Click start, drag to end — shows distance in μm |

**Other shortcuts:**
- `+` / `-` — Zoom in/out
- `0` — Fit slide to window
- `Ctrl+Z` / `Ctrl+Shift+Z` — Undo / Redo
- `Escape` — Cancel current drawing
- `Enter` — Finish current polygon/line

---

## API Reference

### Tile Server (`http://localhost:8000`)

```
GET  /health                                    → health check
GET  /api/v1/slides                             → list imported slides
POST /api/v1/slides/import                      → import DICOM file(s)
POST /api/v1/slides/import-directory            → import DICOM directory
GET  /api/v1/slides/{seriesUID}/metadata        → slide metadata + pyramid levels
GET  /api/v1/slides/{seriesUID}/thumbnail       → slide thumbnail image
GET  /api/v1/tile/{instanceUID}/{level}/{x}/{y} → decoded tile image (JPEG/PNG)

GET  /api/v1/annotations/{frameOfReferenceUID}           → list annotations
GET  /api/v1/annotations/{frameOfReferenceUID}/viewport  → annotations in bbox
POST /api/v1/annotations                                 → create annotation
PUT  /api/v1/annotations/{id}                            → update annotation
DEL  /api/v1/annotations/{id}                            → delete annotation

GET  /api/v1/annotation-groups/{frameOfReferenceUID}     → list groups
POST /api/v1/annotation-groups                           → create group
PUT  /api/v1/annotation-groups/{id}                      → update group
DEL  /api/v1/annotation-groups/{id}                      → delete group
```

---

## Running Tests

```bash
cd tests
pip install -r requirements-test.txt
pytest test_annotation_consistency.py -v
```

The test suite verifies:
- `slideToScreen` / `screenToSlide` roundtrip accuracy at all zoom levels
- Annotation coordinates are zoom-independent
- `FrameOfReferenceUID` binding (not instance UID)
- Measurement calculations in micrometers
- Cross-compression coordinate consistency
- PostGIS WKT geometry generation

---

## Building Installers

### Windows (NSIS installer)
```bash
cd electron
npm run dist:win
# Output: release/cuDicom Setup x.x.x.exe
```

### Linux (AppImage + .deb)
```bash
cd electron
npm run dist:linux
# Output: release/cuDicom-x.x.x.AppImage, release/cuDicom_x.x.x_amd64.deb
```

### Both platforms
```bash
npm run dist
```

---

## Configuration

Backend settings are configured via environment variables (see `backend/docker-compose.yml`):

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://...` | PostgreSQL connection string |
| `REDIS_URL` | `redis://redis:6379/0` | Redis connection string |
| `DICOM_STORAGE_PATH` | `/data/dicom` | Where DICOM files are stored |
| `TILE_CACHE_MAX_MB` | `512` | In-memory tile cache size |
| `TILE_CACHE_REDIS_TTL` | `3600` | Redis cache TTL (seconds) |
| `LOG_LEVEL` | `INFO` | Logging level |

---

## Performance Notes

- **Tile cache**: Decoded tiles are cached in Redis (shared across requests) and in-memory LRU (per-process). Cache key includes instance UID, level, x, y.
- **Offset table**: DICOM Basic/Extended Offset Tables are read once per file and cached in Redis. Subsequent tile requests seek directly to the frame bytes.
- **Codec path**: `imagecodecs` provides native bindings to libjpeg-turbo and OpenJPEG. GDCM is used as fallback for rare transfer syntaxes.
- **Viewport culling**: Only tiles visible in the current viewport are fetched. Tiles outside the viewport are skipped.
- **Level selection**: The pyramid level closest to 1:1 screen-pixel ratio is selected automatically.

---

## Roadmap

- [ ] **Phase 2**: Telemetry-driven codec optimization (identify most common transfer syntaxes in production data)
- [ ] **Phase 3**: Rust decode layer (`dicom-rs` + `zune-jpeg`) via `pyo3` for maximum throughput
- [ ] **Phase 4**: GPU decode (`nvJPEG`, `nvJPEG2000`) for very high concurrency
- [ ] **Multi-user**: Real-time collaborative annotation via WebSocket
- [ ] **AI integration**: Model inference overlay (segmentation masks as annotation layer)
- [ ] **DICOM SR**: Export annotations as DICOM Structured Reports