// ==UserScript==
// @name         Stardew-TUI Nexus Otomatik İndirme Köprüsü
// @namespace    http://127.0.0.1:19230/
// @version      1.1.0
// @description  Stardew-TUI yerel mod yöneticisi için Nexus Mods CDN bağlantılarını arka planda çözer.
// @author       Stardew-TUI
// @match        https://www.nexusmods.com/*
// @match        https://next.nexusmods.com/*
// @grant        GM_getValue
// @grant        GM_setValue
// ==/UserScript==

(function () {
    'use strict';

    const BRIDGE_BASE = 'http://127.0.0.1:19230';
    const STARDEW_GAME_ID = 1303;
    const POLL_INTERVAL_MS = 2500;
    const TOKEN_STORAGE_KEY = 'stardew_tui_bridge_token';
    let isBusy = false;

    function getBridgeToken() {
        if (typeof GM_getValue === 'function') {
            return String(GM_getValue(TOKEN_STORAGE_KEY, '') || '').trim();
        }
        return String(window.localStorage.getItem(TOKEN_STORAGE_KEY) || '').trim();
    }

    function setBridgeToken(token) {
        const cleaned = String(token || '').trim();
        if (typeof GM_setValue === 'function') {
            GM_setValue(TOKEN_STORAGE_KEY, cleaned);
        } else {
            window.localStorage.setItem(TOKEN_STORAGE_KEY, cleaned);
        }
        return cleaned;
    }

    function promptForToken() {
        const current = getBridgeToken();
        const entered = window.prompt(
            'Stardew-TUI Köprü Oturum Tokeni (Ayarlar sekmesindeki X-Bridge-Token değeri):',
            current
        );
        if (entered !== null) {
            setBridgeToken(entered);
            setBadge('Stardew-TUI Köprüsü: Token güncellendi', '#89b4fa');
        }
    }

    function bridgeHeaders(extra) {
        const headers = Object.assign({}, extra || {});
        const token = getBridgeToken();
        if (token) {
            headers['X-Bridge-Token'] = token;
        }
        return headers;
    }

    // Sağ alt köşede durum göstergesi oluştur (tıklayınca token girilebilir)
    const badge = document.createElement('div');
    badge.style.cssText = [
        'position:fixed',
        'bottom:16px',
        'right:16px',
        'z-index:999999',
        'background:#1e1e2e',
        'color:#cdd6f4',
        'border:2px solid #89b4fa',
        'border-radius:8px',
        'padding:8px 14px',
        'font-family:monospace',
        'font-size:12px',
        'cursor:pointer',
        'box-shadow:0 4px 12px rgba(0,0,0,0.5)'
    ].join(';');
    badge.title = 'Köprü oturum tokenini (X-Bridge-Token) ayarlamak için tıklayın';
    badge.textContent = 'Stardew-TUI Köprüsü: Bekleniyor...';
    badge.addEventListener('click', promptForToken);
    document.body.appendChild(badge);

    function setBadge(text, borderColor) {
        badge.textContent = text;
        badge.style.borderColor = borderColor || '#89b4fa';
    }

    /**
     * Eğer görevde yalnızca nexus_id varsa, modun "?tab=files" sayfasını arka planda çekip
     * en üstteki ana dosyanın (Main Files) file_id değerini DOM üzerinden ayıklar.
     */
    async function resolveLatestMainFileId(nexusId) {
        const filesUrl = `https://www.nexusmods.com/stardewvalley/mods/${nexusId}?tab=files`;
        const resp = await fetch(filesUrl, { credentials: 'include' });
        if (!resp.ok) {
            throw new Error(`Dosya sayfası okunamadı (HTTP ${resp.status})`);
        }
        const html = await resp.text();
        const doc = new DOMParser().parseFromString(html, 'text/html');

        // 1. Yöntem: #file-container-main-files içindeki ilk data-id'li dt/dl öğesi
        const mainContainer = doc.querySelector('#file-container-main-files');
        if (mainContainer) {
            const firstHeader = mainContainer.querySelector('dt[data-id]');
            if (firstHeader && firstHeader.getAttribute('data-id')) {
                return parseInt(firstHeader.getAttribute('data-id'), 10);
            }
        }

        // 2. Yöntem: Sayfadaki file_id= içeren ilk indirme linki
        const fileLink = doc.querySelector('a[href*="file_id="]');
        if (fileLink) {
            const match = fileLink.getAttribute('href').match(/file_id=(\d+)/);
            if (match) {
                return parseInt(match[1], 10);
            }
        }

        // 3. Yöntem: Herhangi bir dt[data-id]
        const anyHeader = doc.querySelector('dt[data-id]');
        if (anyHeader && anyHeader.getAttribute('data-id')) {
            return parseInt(anyHeader.getAttribute('data-id'), 10);
        }

        throw new Error(`Mod #${nexusId} sayfasında geçerli bir file_id bulunamadı.`);
    }

    /**
     * Nexus'un dahili GenerateDownloadUrl uç noktasına tarayıcı oturumuyla POST atarak
     * doğrudan CDN indirme adresini alır.
     */
    async function generateCdnDownloadUrl(fileId) {
        const endpoint = 'https://www.nexusmods.com/Core/Libs/Common/Managers/Downloads?GenerateDownloadUrl';
        const body = new URLSearchParams({
            fid: String(fileId),
            game_id: String(STARDEW_GAME_ID)
        });

        const resp = await fetch(endpoint, {
            method: 'POST',
            credentials: 'include',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'X-Requested-With': 'XMLHttpRequest'
            },
            body: body.toString()
        });

        if (!resp.ok) {
            throw new Error(`GenerateDownloadUrl başarısız oldu (HTTP ${resp.status})`);
        }

        const data = await resp.json();
        if (!data || !data.url) {
            throw new Error('Nexus yanıtında CDN URL bulunamadı (Oturum açık mı kontrol edin).');
        }
        return data.url;
    }

    async function processNextTask() {
        if (isBusy) return;
        isBusy = true;

        try {
            const res = await fetch(`${BRIDGE_BASE}/api/next-task`, {
                headers: bridgeHeaders()
            });
            if (res.status === 401) {
                setBadge('Stardew-TUI: Token Gerekli (Tıklayın)', '#f9e2af');
                isBusy = false;
                return;
            }
            if (!res.ok) {
                setBadge('Stardew-TUI: Uygulama Kapalı', '#6c7086');
                isBusy = false;
                return;
            }

            const payload = await res.json();
            if (!payload.has_task) {
                setBadge('Stardew-TUI Köprüsü: Bağlı (Kuyruk Boş)', '#a6e3a1');
                isBusy = false;
                return;
            }

            const task = payload.task;
            setBadge(`Çözülüyor: ${task.name || 'Mod #' + task.nexus_id}...`, '#f9e2af');

            try {
                let fileId = task.file_id;
                if (!fileId) {
                    fileId = await resolveLatestMainFileId(task.nexus_id);
                }

                const cdnUrl = await generateCdnDownloadUrl(fileId);

                await fetch(`${BRIDGE_BASE}/api/resolve-task`, {
                    method: 'POST',
                    headers: bridgeHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({
                        task_id: task.task_id,
                        success: true,
                        file_id: fileId,
                        download_url: cdnUrl
                    })
                });

                setBadge(`İndirmeye Gönderildi: ${task.name}`, '#a6e3a1');
            } catch (taskErr) {
                console.error('[Stardew-TUI] Görev hatası:', taskErr);
                await fetch(`${BRIDGE_BASE}/api/resolve-task`, {
                    method: 'POST',
                    headers: bridgeHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({
                        task_id: task.task_id,
                        success: false,
                        error: String(taskErr.message || taskErr)
                    })
                });
                setBadge(`Hata: ${task.name}`, '#f38ba8');
            }
        } catch (err) {
            setBadge('Stardew-TUI: Köprü Bekleniyor...', '#6c7086');
        } finally {
            isBusy = false;
        }
    }

    setInterval(processNextTask, POLL_INTERVAL_MS);
    processNextTask();
})();
