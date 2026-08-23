/**
 * Electron Main Process
 *
 * Responsibilities:
 * - Create and manage the BrowserWindow
 * - Handle IPC messages from renderer
 * - Manage application lifecycle
 * - Check Docker backend health on startup
 */

import {
    app,
    BrowserWindow,
    ipcMain,
    dialog,
    Menu,
    MenuItemConstructorOptions,
    shell,
} from 'electron';
import * as path from 'path';
import * as fs from 'fs';

// Backend base URL (Docker services on localhost)
const TILE_SERVER_URL = 'http://localhost:8000';
const isDev = process.argv.includes('--dev');

let mainWindow: BrowserWindow | null = null;

// ------------------------------------------------------------------ //
// Window creation
// ------------------------------------------------------------------ //

function createWindow(): void {
    mainWindow = new BrowserWindow({
        width: 1600,
        height: 1000,
        minWidth: 1024,
        minHeight: 700,
        backgroundColor: '#1a1a1a',  // Dark background before renderer loads
        titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
        webPreferences: {
            preload: path.join(__dirname, 'preload.js'),
            contextIsolation: true,
            nodeIntegration: false,
            sandbox: false,
            webSecurity: true,
        },
        icon: path.join(__dirname, '../../assets/icon.png'),
        show: false,  // Show after ready-to-show to avoid flash
    });

    // Load renderer
    if (isDev) {
        // In dev mode, load from webpack dev server or built file
        const rendererPath = path.join(__dirname, '../../dist/renderer/index.html');
        mainWindow.loadFile(rendererPath);
        mainWindow.webContents.openDevTools({ mode: 'detach' });
    } else {
        mainWindow.loadFile(path.join(__dirname, '../renderer/index.html'));
    }

    // Show window when ready (avoids white flash)
    mainWindow.once('ready-to-show', () => {
        mainWindow?.show();
        mainWindow?.focus();
    });

    mainWindow.on('closed', () => {
        mainWindow = null;
    });

    // Build application menu
    buildMenu();
}

// ------------------------------------------------------------------ //
// Application menu
// ------------------------------------------------------------------ //

function buildMenu(): void {
    const template: MenuItemConstructorOptions[] = [
        {
            label: 'File',
            submenu: [
                {
                    label: 'Open DICOM File...',
                    accelerator: 'CmdOrCtrl+O',
                    click: () => handleOpenFile(),
                },
                {
                    label: 'Open DICOM Directory...',
                    accelerator: 'CmdOrCtrl+Shift+O',
                    click: () => handleOpenDirectory(),
                },
                { type: 'separator' },
                {
                    label: 'Export Annotations...',
                    accelerator: 'CmdOrCtrl+E',
                    click: () => mainWindow?.webContents.send('menu:export-annotations'),
                },
                { type: 'separator' },
                { role: 'quit' },
            ],
        },
        {
            label: 'View',
            submenu: [
                {
                    label: 'Zoom In',
                    accelerator: 'CmdOrCtrl+=',
                    click: () => mainWindow?.webContents.send('menu:zoom-in'),
                },
                {
                    label: 'Zoom Out',
                    accelerator: 'CmdOrCtrl+-',
                    click: () => mainWindow?.webContents.send('menu:zoom-out'),
                },
                {
                    label: 'Fit to Window',
                    accelerator: 'CmdOrCtrl+0',
                    click: () => mainWindow?.webContents.send('menu:zoom-fit'),
                },
                { type: 'separator' },
                { role: 'togglefullscreen' },
                ...(isDev ? [{ role: 'toggleDevTools' as const }] : []),
            ],
        },
        {
            label: 'Annotations',
            submenu: [
                {
                    label: 'Polygon Tool',
                    accelerator: 'P',
                    click: () => mainWindow?.webContents.send('menu:tool', 'polygon'),
                },
                {
                    label: 'Rectangle Tool',
                    accelerator: 'R',
                    click: () => mainWindow?.webContents.send('menu:tool', 'rectangle'),
                },
                {
                    label: 'Point Tool',
                    accelerator: 'D',
                    click: () => mainWindow?.webContents.send('menu:tool', 'point'),
                },
                {
                    label: 'Line / Measurement Tool',
                    accelerator: 'L',
                    click: () => mainWindow?.webContents.send('menu:tool', 'line'),
                },
                {
                    label: 'Pan Tool',
                    accelerator: 'Space',
                    click: () => mainWindow?.webContents.send('menu:tool', 'pan'),
                },
                { type: 'separator' },
                {
                    label: 'Undo',
                    accelerator: 'CmdOrCtrl+Z',
                    click: () => mainWindow?.webContents.send('menu:undo'),
                },
                {
                    label: 'Redo',
                    accelerator: 'CmdOrCtrl+Shift+Z',
                    click: () => mainWindow?.webContents.send('menu:redo'),
                },
            ],
        },
        {
            label: 'Help',
            submenu: [
                {
                    label: 'Backend Status',
                    click: () => mainWindow?.webContents.send('menu:backend-status'),
                },
                {
                    label: 'About cuDicom',
                    click: () => showAboutDialog(),
                },
            ],
        },
    ];

    const menu = Menu.buildFromTemplate(template);
    Menu.setApplicationMenu(menu);
}

// ------------------------------------------------------------------ //
// File open handlers
// ------------------------------------------------------------------ //

async function handleOpenFile(): Promise<void> {
    const result = await dialog.showOpenDialog(mainWindow!, {
        title: 'Open WSI File (DICOM or SVS)',
        filters: [
            { name: 'Whole Slide Images', extensions: ['dcm', 'dicom', 'DCM', 'svs', 'SVS', 'tif', 'tiff', 'ndpi', 'NDPI'] },
            { name: 'DICOM Files', extensions: ['dcm', 'dicom', 'DCM'] },
            { name: 'Aperio SVS', extensions: ['svs', 'SVS'] },
            { name: 'TIFF Files', extensions: ['tif', 'tiff'] },
            { name: 'NDPI Files', extensions: ['ndpi', 'NDPI'] },
            { name: 'All Files', extensions: ['*'] },
        ],
        properties: ['openFile', 'multiSelections'],
    });

    if (!result.canceled && result.filePaths.length > 0) {
        mainWindow?.webContents.send('file:open', result.filePaths);
    }
}

async function handleOpenDirectory(): Promise<void> {
    const result = await dialog.showOpenDialog(mainWindow!, {
        title: 'Open DICOM Directory',
        properties: ['openDirectory'],
    });

    if (!result.canceled && result.filePaths.length > 0) {
        mainWindow?.webContents.send('directory:open', result.filePaths[0]);
    }
}

// ------------------------------------------------------------------ //
// IPC handlers (renderer → main)
// ------------------------------------------------------------------ //

ipcMain.handle('app:get-backend-url', () => TILE_SERVER_URL);

ipcMain.handle('app:get-version', () => app.getVersion());

ipcMain.handle('dialog:open-file', async () => {
    const result = await dialog.showOpenDialog(mainWindow!, {
        title: 'Open DICOM WSI File',
        filters: [
            { name: 'DICOM Files', extensions: ['dcm', 'dicom', 'DCM'] },
            { name: 'All Files', extensions: ['*'] },
        ],
        properties: ['openFile', 'multiSelections'],
    });
    return result.canceled ? [] : result.filePaths;
});

ipcMain.handle('dialog:open-directory', async () => {
    const result = await dialog.showOpenDialog(mainWindow!, {
        title: 'Open DICOM Directory',
        properties: ['openDirectory'],
    });
    return result.canceled ? null : result.filePaths[0];
});

ipcMain.handle('dialog:save-file', async (_event, defaultName: string) => {
    const result = await dialog.showSaveDialog(mainWindow!, {
        title: 'Export Annotations',
        defaultPath: defaultName,
        filters: [
            { name: 'JSON', extensions: ['json'] },
            { name: 'GeoJSON', extensions: ['geojson'] },
        ],
    });
    return result.canceled ? null : result.filePath;
});

ipcMain.handle('fs:write-file', async (_event, filePath: string, content: string) => {
    fs.writeFileSync(filePath, content, 'utf-8');
    return true;
});

ipcMain.handle('shell:open-external', async (_event, url: string) => {
    await shell.openExternal(url);
});

// ------------------------------------------------------------------ //
// About dialog
// ------------------------------------------------------------------ //

function showAboutDialog(): void {
    dialog.showMessageBox(mainWindow!, {
        type: 'info',
        title: 'About cuDicom',
        message: 'cuDicom',
        detail: [
            `Version: ${app.getVersion()}`,
            'DICOM WSI Viewer + Annotation System',
            'For pathology imaging workflows',
            '',
            'Backend: FastAPI + PostgreSQL + Redis',
            'Frontend: Electron + TypeScript + Canvas',
        ].join('\n'),
        buttons: ['OK'],
    });
}

// ------------------------------------------------------------------ //
// App lifecycle
// ------------------------------------------------------------------ //

app.whenReady().then(() => {
    createWindow();

    app.on('activate', () => {
        if (BrowserWindow.getAllWindows().length === 0) {
            createWindow();
        }
    });
});

app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') {
        app.quit();
    }
});

// Security: prevent navigation to external URLs
app.on('web-contents-created', (_event, contents) => {
    contents.on('will-navigate', (event, url) => {
        if (!url.startsWith('file://') && !url.startsWith('http://localhost')) {
            event.preventDefault();
        }
    });
});