/**
 * Electron Preload Script
 *
 * Exposes a safe, typed API to the renderer process via contextBridge.
 * The renderer has NO direct access to Node.js or Electron APIs —
 * everything goes through this bridge (contextIsolation: true).
 */

import { contextBridge, ipcRenderer } from 'electron';

// Type definitions for the exposed API
export interface ElectronAPI {
    // Backend URL
    getBackendUrl: () => Promise<string>;
    getVersion: () => Promise<string>;

    // File dialogs
    openFile: () => Promise<string[]>;
    openDirectory: () => Promise<string | null>;
    saveFile: (defaultName: string) => Promise<string | null>;
    writeFile: (filePath: string, content: string) => Promise<boolean>;

    // Shell
    openExternal: (url: string) => Promise<void>;

    // Event listeners (main → renderer)
    onFileOpen: (callback: (paths: string[]) => void) => void;
    onDirectoryOpen: (callback: (path: string) => void) => void;
    onMenuAction: (callback: (action: string, data?: unknown) => void) => void;

    // Remove listeners
    removeAllListeners: (channel: string) => void;
}

const api: ElectronAPI = {
    getBackendUrl: () => ipcRenderer.invoke('app:get-backend-url'),
    getVersion: () => ipcRenderer.invoke('app:get-version'),

    openFile: () => ipcRenderer.invoke('dialog:open-file'),
    openDirectory: () => ipcRenderer.invoke('dialog:open-directory'),
    saveFile: (defaultName) => ipcRenderer.invoke('dialog:save-file', defaultName),
    writeFile: (filePath, content) => ipcRenderer.invoke('fs:write-file', filePath, content),

    openExternal: (url) => ipcRenderer.invoke('shell:open-external', url),

    onFileOpen: (callback) => {
        ipcRenderer.on('file:open', (_event, paths) => callback(paths));
    },

    onDirectoryOpen: (callback) => {
        ipcRenderer.on('directory:open', (_event, dirPath) => callback(dirPath));
    },

    onMenuAction: (callback) => {
        const channels = [
            'menu:zoom-in', 'menu:zoom-out', 'menu:zoom-fit',
            'menu:tool', 'menu:undo', 'menu:redo',
            'menu:export-annotations', 'menu:backend-status',
        ];
        channels.forEach(channel => {
            ipcRenderer.on(channel, (_event, data) => {
                const action = channel.replace('menu:', '');
                callback(action, data);
            });
        });
    },

    removeAllListeners: (channel) => {
        ipcRenderer.removeAllListeners(channel);
    },
};

contextBridge.exposeInMainWorld('electronAPI', api);