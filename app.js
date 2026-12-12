'use strict';

const $ = (s) => document.querySelector(s);

const LOTTIE_URL = 'https://cdnjs.cloudflare.com/ajax/libs/bodymovin/5.12.2/lottie.min.js';
const PAKO_URL = 'https://cdnjs.cloudflare.com/ajax/libs/pako/2.1.0/pako.min.js';
const JSZIP_URL = 'https://cdnjs.cloudflare.com/ajax/libs/jszip/3.10.1/jszip.min.js';
const OPENTYPE_URL = 'https://cdnjs.cloudflare.com/ajax/libs/opentype.js/1.3.4/opentype.min.js';

const FONT_URLS = [
    { name: 'Roboto Bold', url: 'https://cdn.jsdelivr.net/npm/roboto-fontface-woff@0.8.0/fonts/roboto/Roboto-Bold.woff' },
    { name: 'Jost', url: 'https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/jost/Jost%5Bwght%5D.ttf' },
];

const PALETTE = [
    '#000000', '#FFFFFF', '#5538F8', '#FF2D55', '#FF9F0A', '#FFD60A',
    '#32D74B', '#64D2FF', '#0A84FF', '#BF5AF2', '#8E8E93', '#A2845E'
];
const GRADIENT_PRESETS = [
    ['#FFFFFF', '#636870'], ['#FF2D55', '#5538F8'], ['#FF9F0A', '#FF2D55'], ['#64D2FF', '#0A84FF'],
    ['#FFD60A', '#FF9F0A', '#FF2D55'], ['#BF5AF2', '#FF2D55', '#FFD60A'], ['#32D74B', '#64D2FF'],
    ['#0A84FF', '#32D74B', '#FFD60A', '#FF2D55'],
];
const ANGLES = [[0, '↑'], [45, '↗'], [90, '→'], [135, '↘'], [180, '↓'], [225, '↙'], [270, '←'], [315, '↖']];
const QUICK_EMOJIS = ['✨', '🔥', '❤️', '😎', '🚀', '🎨'];

const tg = window.Telegram?.WebApp || null;

const S = {
    catalog: [],
    dataCache: new Map(),
    tileAnims: new Map(),
    tileObserver: null,
    syncPollTimer: null,
    syncPollTries: 0,
    activeItem: null,
    packType: 'emoji',
    playing: true,
    activeTab: 'text',
    colorMap: {},
    overrideAll: false,
    fill: '#FFFFFF',
    outline: '#000000',
    gradient: {
        on: false, type: 'linear', angle: 180,
        stops: [{ pos: 0, color: '#FFFFFF' }, { pos: 100, color: '#636870' }]
    },
    gradStop: 0,
    text: '',
    textTarget: 'auto',
    textScale: 1,
    textColorOn: false,
    textFill: '#FFFFFF',
    textStroke: '#000000',
    textStrokeWidth: 0,
    font: null,
    fontName: '',
    offsetX: 0, offsetY: 0, scale: 1, rotation: 0,
    currentAnim: null,
    editedData: null,
    lastTgsSize: null,
    sendMode: 'sticker',
};

const scriptCache = new Map();
function loadScript(src) {
    if (!scriptCache.has(src)) {
        scriptCache.set(src, new Promise((resolve, reject) => {
            const s = document.createElement('script');
            s.src = src; s.async = true; s.crossOrigin = 'anonymous';
            s.onload = resolve;
            s.onerror = () => { scriptCache.delete(src); reject(new Error('Не удалось загрузить модуль ' + src)); };
            document.head.append(s);
        }));
    }
    return scriptCache.get(src);
}

let toastTimer = null;
function toast(msg, isError = false) {
    const el = $('#toast');
    el.textContent = msg;
    el.classList.toggle('error', isError);
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3400);
}

function haptic(kind = 'light') {
    try {
        if (!tg?.HapticFeedback) return;
        if (kind === 'success' || kind === 'error' || kind === 'warning') {
            tg.HapticFeedback.notificationOccurred(kind);
        } else {
            tg.HapticFeedback.impactOccurred(kind);
        }
    } catch { /* ignore */ }
}

function initDataHeader() {
    return tg?.initData ? { 'X-Telegram-Init-Data': tg.initData } : {};
}

/* ---------------- КАТАЛОГ ИЗ КАНАЛА ---------------- */
async function loadCatalog() {
    clearTimeout(S.syncPollTimer);
    if (!tg?.initData) {
        renderCatalog([]);
        $('#catalogEmptyText').textContent = 'Откройте приложение внутри Telegram для доступа к каталогу или загрузите свой файл';
        return;
    }
    try {
        const res = await fetch('/api/catalog', { headers: initDataHeader() });
        const payload = await res.json();
        if (!res.ok || !payload.ok) throw new Error(payload.error || 'Не удалось загрузить каталог');

        const localItems = S.catalog.filter((it) => Boolean(it.localData));
        const serverItems = payload.items || [];
        S.catalog = [...localItems, ...serverItems];

        renderCatalog(S.catalog, Boolean(payload.syncing));

        if (payload.syncing && S.syncPollTries < 15) {
            S.syncPollTries += 1;
            S.syncPollTimer = setTimeout(loadCatalog, 2500);
        } else {
            S.syncPollTries = 0;
        }
    } catch (err) {
        toast(err.message, true);
        renderCatalog(S.catalog, false);
    }
}

async function fetchTemplateData(item) {
    if (S.dataCache.has(item.id)) return S.dataCache.get(item.id);
    const res = await fetch(`/api/catalog/${encodeURIComponent(item.id)}`, {
        headers: initDataHeader(),
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.error || 'Не удалось загрузить шаблон');
    }
    const json = await res.json();
    S.dataCache.set(item.id, json);
    return json;
}

function destroyTileAnims() {
    if (S.tileObserver) {
        S.tileObserver.disconnect();
        S.tileObserver = null;
    }
    for (const anim of S.tileAnims.values()) {
        try { anim.destroy(); } catch { /* ignore */ }
    }
    S.tileAnims.clear();
}

async function renderCatalog(items, syncing = false) {
    destroyTileAnims();
    const grid = $('#catalogGrid');
    grid.replaceChildren();

    $('#catalogEmpty').hidden = items.length > 0;
    grid.hidden = items.length === 0;

    if (!items.length) {
        if (tg?.initData) {
            $('#catalogEmptyText').textContent = syncing
                ? 'Загружаем стикеры из канала…'
                : 'В каталоге пока нет шаблонов';
        }
        return;
    }

    await loadScript(LOTTIE_URL);

    S.tileObserver = new IntersectionObserver((entries) => {
        for (const entry of entries) {
            const tile = entry.target;
            const id = tile.dataset.id;
            const item = items.find((x) => x.id === id);
            if (!item) continue;

            if (entry.isIntersecting) {
                if (!S.tileAnims.has(id) && !tile.dataset.loading) {
                    tile.dataset.loading = '1';
                    const art = tile.querySelector('.tile-preview');
                    const loadFn = item.localData
                        ? Promise.resolve(item.localData)
                        : fetchTemplateData(item);

                    loadFn.then((lottieJson) => {
                        if (!tile.isConnected) return;
                        const anim = window.lottie.loadAnimation({
                            container: art,
                            renderer: 'svg',
                            loop: true,
                            autoplay: true,
                            animationData: JSON.parse(JSON.stringify(lottieJson)),
                        });
                        S.tileAnims.set(id, anim);
                    }).catch(() => { /* skip broken tile */ });
                } else {
                    S.tileAnims.get(id)?.play();
                }
            } else {
                S.tileAnims.get(id)?.pause();
            }
        }
    }, { rootMargin: '160px' });

    for (const item of items) {
        const cleanName = (item.name || 'Стикер').replace(/\.(json|tgs|lottie)$/i, '');
        const tile = document.createElement('button');
        tile.type = 'button';
        tile.className = 'catalog-tile';
        tile.dataset.id = item.id;
        tile.setAttribute('aria-label', cleanName);

        const art = document.createElement('div');
        art.className = 'tile-preview';

        tile.append(art);
        tile.addEventListener('click', () => openCatalogItem(item));
        grid.append(tile);
        S.tileObserver.observe(tile);
    }
}

async function openCatalogItem(item) {
    try {
        haptic('light');
        const data = item.localData || await fetchTemplateData(item);
        openEditor({ id: item.id, name: item.name, data });
    } catch (err) {
        toast(err.message, true);
    }
}

function showCatalogView() {
    S.currentAnim?.destroy();
    S.currentAnim = null;
    $('#editorView').hidden = true;
    $('#catalogView').hidden = false;
    tg?.BackButton?.hide();
    for (const anim of S.tileAnims.values()) {
        try { anim.play(); } catch { /* ignore */ }
    }
}

function openEditor(item) {
    for (const anim of S.tileAnims.values()) {
        try { anim.pause(); } catch { /* ignore */ }
    }
    S.activeItem = item;
    S.colorMap = {};
    S.textTarget = 'auto';
    resetEditsToDefault(false);

    $('#catalogView').hidden = true;
    $('#editorView').hidden = false;
    $('#editorFileTitle').textContent = item.name.replace(/\.(json|tgs|lottie)$/i, '');
    $('#chatTime').textContent = new Date().toTimeString().slice(0, 5);
    tg?.BackButton?.show();

    ensureFont();
    populateTargetSelect(item.data);
    renderDetectedColors();
    applyAndRender();
}

/* ---------------- ОТПРАВКА .TGS И СОЗДАНИЕ ПАКА ---------------- */
async function buildTgsBlob() {
    if (!S.editedData) throw new Error('Шаблон не выбран');
    const bytes = await gzipText(JSON.stringify(S.editedData));
    return {
        bytes,
        blob: new Blob([bytes], { type: 'application/x-tgsticker' }),
    };
}

async function sendTgsToTelegram() {
    if (!S.editedData) return;
    if (!tg?.initData) {
        toast('Откройте приложение через бота в Telegram', true);
        return;
    }
    try {
        const { bytes, blob } = await buildTgsBlob();
        if (bytes.length > 65536) {
            toast('Файл больше 64 КБ — сократите текст или число цветов', true);
            haptic('error');
            return;
        }
        const btn = $('#sendToTgBtn');
        btn.disabled = true;
        btn.textContent = 'Отправка…';

        const form = new FormData();
        form.append('file', blob, 'sticker.tgs');
        form.append('mode', S.sendMode);
        form.append('emoji', ($('#tgEmojiInput').value || '✨').trim());

        const res = await fetch('/api/send-tgs', {
            method: 'POST',
            headers: initDataHeader(),
            body: form,
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || 'Не удалось отправить файл');

        haptic('success');
        closeExportSheet();
        toast(S.sendMode === 'document' ? 'Файл .tgs отправлен в чат' : 'Стикер отправлен в чат');
    } catch (err) {
        haptic('error');
        toast(err.message, true);
    } finally {
        $('#sendToTgBtn').disabled = false;
        $('#sendToTgBtn').textContent = 'Отправить в чат';
    }
}

async function addStickerToTelegramPack() {
    if (!S.editedData) return;
    if (!tg?.initData) {
        toast('Откройте приложение через бота в Telegram', true);
        return;
    }
    const shortName = $('#packNameInput').value.trim();
    const title = $('#packTitleInput').value.trim() || 'Мои стикеры';
    if (!/^[a-zA-Z][a-zA-Z0-9_]{2,40}$/.test(shortName)) {
        toast('Имя набора: от 3 символов латиницы, цифр или _', true);
        return;
    }

    try {
        const { bytes, blob } = await buildTgsBlob();
        if (bytes.length > 65536) {
            toast('Файл больше 64 КБ — сократите текст или число цветов', true);
            return;
        }
        const btn = $('#addToPackBtn');
        btn.disabled = true;
        btn.textContent = 'Сохранение…';

        const form = new FormData();
        form.append('file', blob, 'sticker.tgs');
        form.append('name', shortName);
        form.append('title', title);
        form.append('packType', S.packType);
        form.append('emoji', ($('#tgEmojiInput').value || '✨').trim());

        const res = await fetch('/api/sticker-set', {
            method: 'POST',
            headers: initDataHeader(),
            body: form,
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить набор');

        const box = $('#packLinkResult');
        box.replaceChildren();
        const label = document.createTextNode('Ссылка на набор: ');
        const link = document.createElement('a');
        link.href = data.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = data.url;
        box.append(label, link);
        box.hidden = false;

        haptic('success');
        toast(data.created ? 'Стикерпак создан' : 'Стикер добавлен в пак');
    } catch (err) {
        haptic('error');
        toast(err.message, true);
    } finally {
        $('#addToPackBtn').disabled = false;
        $('#addToPackBtn').textContent = 'Сохранить в стикерпак';
    }
}

/* ---------------- ШРИФТ И OPENTYPE.JS ---------------- */
let fontPromise = null;
async function ensureFont() {
    if (S.font) return S.font;
    if (!fontPromise) {
        fontPromise = (async () => {
            await loadScript(OPENTYPE_URL);
            for (const entry of FONT_URLS) {
                try {
                    const res = await fetch(entry.url);
                    if (!res.ok) continue;
                    const buf = await res.arrayBuffer();
                    S.font = window.opentype.parse(buf);
                    S.fontName = entry.name;
                    $('#fontStatus').textContent = entry.name;
                    return S.font;
                } catch { /* fallback */ }
            }
            $('#fontStatus').textContent = 'загрузите .ttf';
            return null;
        })();
    }
    return fontPromise;
}

const r2 = (n) => Math.round(n * 100) / 100;

function textToLottieContours(font, text, box) {
    const [minX, minY, maxX, maxY] = box;
    const boxW = Math.max(20, maxX - minX);
    const boxH = Math.max(16, maxY - minY);
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;

    const rawPath = font.getPath(text, 0, 0, 100);
    const bb = rawPath.getBoundingBox();
    const tw = Math.max(1, bb.x2 - bb.x1);
    const th = Math.max(1, bb.y2 - bb.y1);
    const tcx = (bb.x1 + bb.x2) / 2;
    const tcy = (bb.y1 + bb.y2) / 2;

    const fitScale = Math.min(boxH / th, boxW / tw) * S.textScale;
    const mapX = (x) => r2(cx + (x - tcx) * fitScale);
    const mapY = (y) => r2(cy + (y - tcy) * fitScale);

    const contours = [];
    let pts = null;
    let curX = 0, curY = 0;

    const flush = (closed) => {
        if (!pts || pts.length < 2) { pts = null; return; }
        const first = pts[0], last = pts[pts.length - 1];
        if (closed && Math.abs(first.v[0] - last.v[0]) < 0.05 && Math.abs(first.v[1] - last.v[1]) < 0.05) {
            first.i = last.i;
            pts.pop();
        }
        if (pts.length >= 2) {
            contours.push({
                c: closed,
                v: pts.map((p) => p.v),
                i: pts.map((p) => p.i),
                o: pts.map((p) => p.o),
            });
        }
        pts = null;
    };

    for (const cmd of rawPath.commands) {
        if (cmd.type === 'M') {
            flush(false);
            curX = cmd.x; curY = cmd.y;
            pts = [{ v: [mapX(cmd.x), mapY(cmd.y)], i: [0, 0], o: [0, 0] }];
        } else if (cmd.type === 'L' && pts) {
            curX = cmd.x; curY = cmd.y;
            pts.push({ v: [mapX(cmd.x), mapY(cmd.y)], i: [0, 0], o: [0, 0] });
        } else if (cmd.type === 'C' && pts) {
            const prev = pts[pts.length - 1];
            prev.o = [r2((cmd.x1 - curX) * fitScale), r2((cmd.y1 - curY) * fitScale)];
            pts.push({
                v: [mapX(cmd.x), mapY(cmd.y)],
                i: [r2((cmd.x2 - cmd.x) * fitScale), r2((cmd.y2 - cmd.y) * fitScale)],
                o: [0, 0]
            });
            curX = cmd.x; curY = cmd.y;
        } else if (cmd.type === 'Q' && pts) {
            const prev = pts[pts.length - 1];
            const o = [r2((2 / 3) * (cmd.x1 - curX) * fitScale), r2((2 / 3) * (cmd.y1 - curY) * fitScale)];
            const i = [r2((2 / 3) * (cmd.x1 - cmd.x) * fitScale), r2((2 / 3) * (cmd.y1 - cmd.y) * fitScale)];
            prev.o = o;
            pts.push({ v: [mapX(cmd.x), mapY(cmd.y)], i, o: [0, 0] });
            curX = cmd.x; curY = cmd.y;
        } else if (cmd.type === 'Z') {
            flush(true);
        }
    }
    flush(false);
    return contours;
}

/* ---------------- GZIP / UNZIP ---------------- */
async function gunzipText(uint8) {
    if (typeof DecompressionStream === 'function') {
        const stream = new Blob([uint8]).stream().pipeThrough(new DecompressionStream('gzip'));
        return new Response(stream).text();
    }
    await loadScript(PAKO_URL);
    return window.pako.inflate(uint8, { to: 'string' });
}

async function gzipText(str) {
    const bytes = new TextEncoder().encode(str);
    if (typeof CompressionStream === 'function') {
        const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream('gzip'));
        return new Uint8Array(await new Response(stream).arrayBuffer());
    }
    await loadScript(PAKO_URL);
    return window.pako.gzip(bytes);
}

async function parseEmojiFile(file) {
    const buf = await file.arrayBuffer();
    const u8 = new Uint8Array(buf);
    if (u8[0] === 0x1f && u8[1] === 0x8b) return JSON.parse(await gunzipText(u8));
    if (u8[0] === 0x50 && u8[1] === 0x4b) {
        await loadScript(JSZIP_URL);
        const zip = await window.JSZip.loadAsync(buf);
        let targetPath = null;
        if (zip.file('manifest.json')) {
            try {
                const manifest = JSON.parse(await zip.file('manifest.json').async('string'));
                const animId = manifest.animations?.[0]?.id;
                if (animId && zip.file(`animations/${animId}.json`)) targetPath = `animations/${animId}.json`;
                else if (animId && zip.file(`a/${animId}.json`)) targetPath = `a/${animId}.json`;
            } catch { /* fallback */ }
        }
        if (!targetPath) {
            targetPath = Object.keys(zip.files).find((n) => n.endsWith('.json') && !n.endsWith('manifest.json'));
        }
        if (!targetPath) throw new Error('В архиве .lottie не найден JSON');
        return JSON.parse(await zip.file(targetPath).async('string'));
    }
    try { return JSON.parse(new TextDecoder().decode(u8)); }
    catch { throw new Error(`Файл ${file.name} не распознан как Lottie, .tgs или .lottie`); }
}

/* ---------------- ПОИСК СЛОЁВ И ГЕОМЕТРИИ ---------------- */
function getReferencedAssetIds(data) {
    const used = new Set();
    const queue = [...(data.layers || [])];
    const assetMap = new Map((data.assets || []).map((a) => [a.id, a]));
    while (queue.length) {
        const l = queue.shift();
        if (l?.ty === 0 && l.refId && !used.has(l.refId)) {
            used.add(l.refId);
            const asset = assetMap.get(l.refId);
            if (Array.isArray(asset?.layers)) queue.push(...asset.layers);
        }
    }
    return used;
}

function collectScopes(data) {
    const usedIds = getReferencedAssetIds(data);
    const scopes = [{
        label: 'Главная композиция',
        layers: data.layers || [],
        w: data.w || 512,
        h: data.h || 512,
        id: 'root',
        used: true,
    }];
    if (Array.isArray(data.assets)) {
        data.assets.forEach((a, idx) => {
            if (Array.isArray(a.layers) && a.layers.length) {
                const id = a.id || `asset_${idx}`;
                scopes.push({
                    label: a.nm && a.nm !== 'Composition' ? a.nm : `Прекомпозиция ${idx + 1}`,
                    layers: a.layers,
                    w: a.w || data.w || 512,
                    h: a.h || data.h || 512,
                    id,
                    used: usedIds.has(id),
                });
            }
        });
    }
    return scopes;
}

function listCandidateTargets(data) {
    const list = [];
    for (const scope of collectScopes(data)) {
        scope.layers.forEach((layer, idx) => {
            const scopeBonus = scope.used ? 20 : 0;
            const nm = String(layer.nm || '');
            const txt = layer.ty === 5 ? String(layer.t?.d?.k?.[0]?.s?.t || '') : '';
            const isEmcText = txt.toLowerCase().includes('emc');
            const isEmcName = /textgroup|\bemc\b|emc|text|txt|word|label/i.test(nm);

            if (layer.ty === 5 || (layer.ty === 4 && Array.isArray(layer.shapes) && layer.shapes.length)) {
                const score = (isEmcText ? 200 : 0) + (isEmcName ? 110 : 0) + (layer.ty === 5 ? 80 : 5) + scopeBonus;
                list.push({
                    kind: 'layer',
                    key: `L:${scope.id}:${idx}`,
                    scopeId: scope.id,
                    layerIndex: idx,
                    path: [],
                    name: nm || `Слой ${layer.ind ?? idx + 1}`,
                    scopeLabel: scope.label,
                    ty: layer.ty,
                    txt,
                    score,
                });
            }

            const scanGroups = (items, path) => {
                if (!Array.isArray(items)) return;
                items.forEach((sh, sIdx) => {
                    if (sh?.ty !== 'gr') return;
                    const curPath = [...path, sIdx];
                    const gNm = String(sh.nm || '');
                    const hasGeom = Array.isArray(sh.it) && sh.it.some((x) => x?.ty === 'sh' || x?.ty === 'rc' || x?.ty === 'el');
                    const isTextGroup = /textgroup|\bemc\b|emc/i.test(gNm);
                    const isTextLike = /text|txt|word|label/i.test(gNm);

                    if (hasGeom || isTextGroup || isTextLike) {
                        const score = (isTextGroup ? 160 : isTextLike ? 100 : 12) + scopeBonus;
                        list.push({
                            kind: 'group',
                            key: `G:${scope.id}:${idx}:${curPath.join('.')}`,
                            scopeId: scope.id,
                            layerIndex: idx,
                            path: curPath,
                            name: `Группа «${gNm || 'без имени'}»`,
                            scopeLabel: scope.label,
                            ty: 'gr',
                            txt: '',
                            score,
                        });
                    }
                    scanGroups(sh.it, curPath);
                });
            };
            if (layer.ty === 4) scanGroups(layer.shapes, []);
        });
    }
    return list;
}

function findSplitEmcGroup(data) {
    for (const scope of collectScopes(data)) {
        const byLetter = { e: null, m: null, c: null };
        scope.layers.forEach((layer, idx) => {
            const nm = String(layer.nm || '').trim().toLowerCase();
            const txt = layer.ty === 5 ? String(layer.t?.d?.k?.[0]?.s?.t || '').trim().toLowerCase() : '';
            for (const ch of ['e', 'm', 'c']) {
                if ((nm === ch || txt === ch) && byLetter[ch] == null) byLetter[ch] = idx;
            }
        });
        if (byLetter.e != null && byLetter.m != null && byLetter.c != null) {
            return { scopeId: scope.id, indices: [byLetter.e, byLetter.m, byLetter.c] };
        }
    }
    return null;
}

function resolveTarget(data) {
    const candidates = listCandidateTargets(data);
    if (S.textTarget !== 'auto') {
        const manual = candidates.find((c) => c.key === S.textTarget);
        if (manual) return { mode: 'single', target: manual };
    }
    const sorted = [...candidates].sort((a, b) => b.score - a.score);
    if (sorted[0] && sorted[0].score >= 80) return { mode: 'single', target: sorted[0] };
    const split = findSplitEmcGroup(data);
    if (split) return { mode: 'split', split };
    if (sorted[0]) return { mode: 'single', target: sorted[0] };
    return null;
}

function getGroupByPath(layer, path) {
    let cur = layer?.shapes;
    let node = null;
    for (const idx of path) {
        node = Array.isArray(cur) ? cur[idx] : null;
        if (!node) return null;
        cur = node.it;
    }
    return node;
}

const clamp01 = (v) => Math.max(0, Math.min(1, v));
function rgbaToHex(arr) {
    if (!Array.isArray(arr) || arr.length < 3) return null;
    return '#' + [0, 1, 2].map((i) => Math.round(clamp01(arr[i]) * 255).toString(16).padStart(2, '0')).join('').toUpperCase();
}
function hexToRgb01(hex) {
    const clean = hex.replace('#', '');
    return [parseInt(clean.slice(0, 2), 16) / 255, parseInt(clean.slice(2, 4), 16) / 255, parseInt(clean.slice(4, 6), 16) / 255];
}

function walkShapes(items, fn) {
    if (!Array.isArray(items)) return;
    for (let i = 0; i < items.length; i++) {
        const sh = items[i];
        if (!sh) continue;
        fn(sh, items, i);
        if (sh.ty === 'gr' && Array.isArray(sh.it)) walkShapes(sh.it, fn);
    }
}

function walkAllLayers(data, fn) {
    const visit = (layers) => { if (Array.isArray(layers)) layers.forEach(fn); };
    visit(data.layers);
    if (Array.isArray(data.assets)) data.assets.forEach((a) => visit(a.layers));
}

function applyShapeTr(pt, tr) {
    if (!tr) return pt;
    const a = Array.isArray(tr.a?.k) && typeof tr.a.k[0] === 'number' ? tr.a.k : [0, 0];
    const p = Array.isArray(tr.p?.k) && typeof tr.p.k[0] === 'number' ? tr.p.k : [0, 0];
    const s = Array.isArray(tr.s?.k) && typeof tr.s.k[0] === 'number' ? tr.s.k : [100, 100];
    const r = typeof tr.r?.k === 'number' ? tr.r.k : 0;
    let x = (pt[0] - a[0]) * (s[0] / 100);
    let y = (pt[1] - a[1]) * (s[1] / 100);
    if (r) {
        const rad = (r * Math.PI) / 180;
        [x, y] = [x * Math.cos(rad) - y * Math.sin(rad), x * Math.sin(rad) + y * Math.cos(rad)];
    }
    return [x + p[0], y + p[1]];
}

function shapesBoundingBox(items, trStack = [], ignoreTopTr = false) {
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    const addPt = (rawPt) => {
        if (!Array.isArray(rawPt) || typeof rawPt[0] !== 'number') return;
        let pt = [rawPt[0], rawPt[1]];
        for (let i = trStack.length - 1; i >= 0; i--) pt = applyShapeTr(pt, trStack[i]);
        minX = Math.min(minX, pt[0]); maxX = Math.max(maxX, pt[0]);
        minY = Math.min(minY, pt[1]); maxY = Math.max(maxY, pt[1]);
    };
    if (!Array.isArray(items)) return null;
    const localTr = ignoreTopTr ? null : items.find((s) => s?.ty === 'tr');
    const nextStack = localTr ? [...trStack, localTr] : trStack;

    for (const s of items) {
        if (!s) continue;
        if (s.ty === 'gr') {
            const b = shapesBoundingBox(s.it, nextStack, false);
            if (b) {
                minX = Math.min(minX, b[0]); minY = Math.min(minY, b[1]);
                maxX = Math.max(maxX, b[2]); maxY = Math.max(maxY, b[3]);
            }
        } else if (s.ty === 'sh' && s.ks?.k) {
            const pts = Array.isArray(s.ks.k.v) ? s.ks.k.v : s.ks.k?.[0]?.s?.[0]?.v;
            if (Array.isArray(pts)) pts.forEach(addPt);
        } else if (s.ty === 'rc' || s.ty === 'el') {
            const p = Array.isArray(s.p?.k) ? s.p.k : [0, 0];
            const sz = Array.isArray(s.s?.k) ? s.s.k : [100, 100];
            addPt([p[0] - sz[0] / 2, p[1] - sz[1] / 2]);
            addPt([p[0] + sz[0] / 2, p[1] + sz[1] / 2]);
        }
    }
    return Number.isFinite(minX) ? [minX, minY, maxX, maxY] : null;
}

function findFirstPaint(items) {
    let fill = null, stroke = null;
    walkShapes(items, (s) => {
        if (!fill && (s.ty === 'fl' || s.ty === 'gf')) fill = JSON.parse(JSON.stringify(s));
        if (!stroke && (s.ty === 'st' || s.ty === 'gs')) stroke = JSON.parse(JSON.stringify(s));
    });
    return { fill, stroke };
}

function extractColors(data) {
    const found = new Set();
    const inspect = (c) => {
        if (!c || c.k == null) return;
        if (typeof c.k[0] === 'number') { const h = rgbaToHex(c.k); if (h) found.add(h); }
        else if (Array.isArray(c.k)) {
            c.k.forEach((kf) => {
                if (Array.isArray(kf?.s)) { const h = rgbaToHex(kf.s); if (h) found.add(h); }
                if (Array.isArray(kf?.e)) { const h = rgbaToHex(kf.e); if (h) found.add(h); }
            });
        }
    };
    walkAllLayers(data, (layer) => {
        walkShapes(layer.shapes, (s) => { if (s.ty === 'fl' || s.ty === 'st') inspect(s.c); });
        if (layer.ty === 5) {
            const doc = layer.t?.d?.k?.[0]?.s;
            if (doc?.fc) { const h = rgbaToHex(doc.fc); if (h) found.add(h); }
            if (doc?.sc) { const h = rgbaToHex(doc.sc); if (h) found.add(h); }
        }
    });
    return [...found];
}

function replaceColorProp(c, resolver) {
    if (!c || c.k == null) return;
    const applyVec = (vec) => {
        const newHex = resolver(rgbaToHex(vec));
        if (!newHex) return vec;
        const [r, g, b] = hexToRgb01(newHex);
        return vec.length >= 4 ? [r, g, b, vec[3]] : [r, g, b, 1];
    };
    if (typeof c.k[0] === 'number') c.k = applyVec(c.k);
    else if (Array.isArray(c.k)) {
        c.k.forEach((kf) => {
            if (Array.isArray(kf?.s)) kf.s = applyVec(kf.s);
            if (Array.isArray(kf?.e)) kf.e = applyVec(kf.e);
        });
    }
}

function makeLottieGradient(grad, bounds) {
    const [minX, minY, maxX, maxY] = bounds;
    const cx = (minX + maxX) / 2, cy = (minY + maxY) / 2;
    const rx = Math.max(20, (maxX - minX) / 2), ry = Math.max(20, (maxY - minY) / 2);
    const rad = ((grad.angle - 90) * Math.PI) / 180;
    const dx = Math.cos(rad) * rx, dy = Math.sin(rad) * ry;
    const sorted = [...grad.stops].sort((a, b) => a.pos - b.pos);
    const flatStops = [];
    for (const st of sorted) {
        const [r, g, b] = hexToRgb01(st.color);
        flatStops.push(r2(st.pos / 100), r2(r), r2(g), r2(b));
    }
    return {
        ty: 'gf', nm: 'Gradient Fill', o: { a: 0, k: 100 }, r: 1,
        g: { p: sorted.length, k: { a: 0, k: flatStops } },
        s: { a: 0, k: grad.type === 'radial' ? [r2(cx), r2(cy)] : [r2(cx - dx), r2(cy - dy)] },
        e: { a: 0, k: grad.type === 'radial' ? [r2(cx + rx), r2(cy)] : [r2(cx + dx), r2(cy + dy)] },
        t: grad.type === 'radial' ? 2 : 1,
    };
}

function buildEditedLottie(rawData) {
    const data = JSON.parse(JSON.stringify(rawData));
    const w = data.w || 512, h = data.h || 512;
    const protectedTextNodes = new WeakSet();

    const resolved = resolveTarget(data);
    const scopes = collectScopes(data);

    const buildTextItems = (box, origFill, origStroke, origTr) => {
        const contours = textToLottieContours(S.font, S.text, box);
        let fillNode = origFill || { ty: 'fl', nm: 'Fill', o: { a: 0, k: 100 }, c: { a: 0, k: [1, 1, 1, 1] }, r: 1 };
        let strokeNode = origStroke || null;

        if (S.textColorOn) {
            const [fr, fg, fb] = hexToRgb01(S.textFill);
            fillNode = { ty: 'fl', nm: 'Text Fill', o: { a: 0, k: 100 }, c: { a: 0, k: [r2(fr), r2(fg), r2(fb), 1] }, r: 1 };
            if (S.textStrokeWidth > 0) {
                const [sr, sg, sb] = hexToRgb01(S.textStroke);
                strokeNode = {
                    ty: 'st', nm: 'Text Stroke', lc: 2, lj: 2, ml: 4,
                    o: { a: 0, k: 100 }, w: { a: 0, k: S.textStrokeWidth },
                    c: { a: 0, k: [r2(sr), r2(sg), r2(sb), 1] }
                };
            } else {
                strokeNode = null;
            }
        }

        const trNode = origTr || {
            ty: 'tr',
            p: { a: 0, k: [0, 0] }, a: { a: 0, k: [0, 0] },
            s: { a: 0, k: [100, 100] }, r: { a: 0, k: 0 },
            o: { a: 0, k: 100 }, sk: { a: 0, k: 0 }, sa: { a: 0, k: 0 }
        };

        return [
            ...contours.map((c, idx) => ({ ty: 'sh', nm: `Glyph ${idx + 1}`, d: 1, ks: { a: 0, k: c } })),
            fillNode,
            ...(strokeNode ? [strokeNode] : []),
            trNode,
        ];
    };

    if (resolved?.mode === 'single') {
        const scope = scopes.find((s) => s.id === resolved.target.scopeId);
        const layer = scope?.layers?.[resolved.target.layerIndex];
        if (layer) {
            if (resolved.target.kind === 'group') {
                const grp = getGroupByPath(layer, resolved.target.path);
                if (grp) {
                    protectedTextNodes.add(grp);
                    if (S.text.trim() && S.font) {
                        const box = shapesBoundingBox(grp.it, [], true) || [-88, -22, 88, 22];
                        const { fill, stroke } = findFirstPaint(grp.it);
                        const origTr = grp.it.find((s) => s?.ty === 'tr');
                        grp.it = buildTextItems(box, fill, stroke, origTr);
                    }
                }
            } else if (layer.ty === 5) {
                protectedTextNodes.add(layer);
                if (S.text.trim() && S.font) {
                    const doc = layer.t?.d?.k?.[0]?.s || {};
                    const fs = doc.s || Math.round(scope.h * 0.16);
                    const estW = Math.max(fs * 2.5, scope.w * 0.65);
                    const box = [-estW / 2, -fs * 0.75, estW / 2, fs * 0.15];
                    const origFill = doc.fc ? { ty: 'fl', o: { a: 0, k: 100 }, c: { a: 0, k: [...doc.fc.slice(0, 3), 1] }, r: 1 } : null;
                    const origStroke = (doc.sc && doc.sw) ? { ty: 'st', lc: 2, lj: 2, ml: 4, o: { a: 0, k: 100 }, w: { a: 0, k: doc.sw }, c: { a: 0, k: [...doc.sc.slice(0, 3), 1] } } : null;
                    layer.ty = 4;
                    delete layer.t;
                    layer.shapes = [{ ty: 'gr', nm: 'Replaced Text', it: buildTextItems(box, origFill, origStroke, null) }];
                } else if (S.text.trim()) {
                    layer.t?.d?.k?.forEach((kf) => { if (kf?.s) kf.s.t = S.text; });
                }
            } else if (layer.ty === 4) {
                protectedTextNodes.add(layer);
                if (S.text.trim() && S.font) {
                    const box = shapesBoundingBox(layer.shapes) || [-scope.w * 0.35, -scope.h * 0.15, scope.w * 0.35, scope.h * 0.15];
                    const { fill, stroke } = findFirstPaint(layer.shapes);
                    layer.shapes = [{ ty: 'gr', nm: 'Replaced Text', it: buildTextItems(box, fill, stroke, null) }];
                }
            }
        }
    } else if (resolved?.mode === 'split' && S.text.trim() && S.font) {
        const scope = scopes.find((s) => s.id === resolved.split.scopeId);
        const [iE, iM, iC] = resolved.split.indices;
        const lM = scope?.layers?.[iM];
        if (scope && lM) {
            protectedTextNodes.add(lM);
            const posOf = (l) => (Array.isArray(l?.ks?.p?.k) && typeof l.ks.p.k[0] === 'number' ? l.ks.p.k : [scope.w / 2, scope.h / 2]);
            const pE = posOf(scope.layers[iE]), pM = posOf(lM), pC = posOf(scope.layers[iC]);
            const spanW = Math.max(80, Math.abs(pC[0] - pE[0]) * 1.45);
            const localB = shapesBoundingBox(lM.shapes) || [-40, -40, 40, 40];
            const box = [-spanW / 2, localB[1], spanW / 2, localB[3]];
            const { fill, stroke } = findFirstPaint(lM.shapes);
            scope.layers[iE].hd = true;
            scope.layers[iC].hd = true;
            lM.ty = 4;
            delete lM.t;
            if (Array.isArray(lM.ks?.p?.k)) lM.ks.p.k = [(pE[0] + pC[0]) / 2, pM[1], 0];
            lM.shapes = [{ ty: 'gr', nm: 'Replaced Text', it: buildTextItems(box, fill, stroke, null) }];
        }
    }

    const applyToLayerShapes = (shapes) => {
        if (!Array.isArray(shapes)) return;
        const bounds = S.gradient.on ? (shapesBoundingBox(shapes) || [0, 0, w, h]) : null;
        for (let i = 0; i < shapes.length; i++) {
            const sh = shapes[i];
            if (!sh) continue;
            if (sh.ty === 'gr') {
                if (protectedTextNodes.has(sh) && (S.overrideAll || S.gradient.on || S.textColorOn)) continue;
                applyToLayerShapes(sh.it);
                continue;
            }
            if (sh.ty === 'fl') {
                if (S.gradient.on) {
                    const gf = makeLottieGradient(S.gradient, bounds);
                    if (sh.o) gf.o = sh.o;
                    shapes[i] = gf;
                } else if (S.overrideAll) {
                    replaceColorProp(sh.c, () => S.fill);
                } else {
                    replaceColorProp(sh.c, (oldHex) => S.colorMap[oldHex]);
                }
            } else if (sh.ty === 'st') {
                if (S.overrideAll) replaceColorProp(sh.c, () => S.outline);
                else replaceColorProp(sh.c, (oldHex) => S.colorMap[oldHex]);
            } else if (sh.ty === 'gf' && S.gradient.on) {
                const gf = makeLottieGradient(S.gradient, bounds);
                gf.o = sh.o || gf.o;
                shapes[i] = gf;
            }
        }
    };
    walkAllLayers(data, (layer) => {
        if (protectedTextNodes.has(layer) && (S.overrideAll || S.gradient.on || S.textColorOn)) return;
        applyToLayerShapes(layer.shapes);
    });

    if (S.offsetX || S.offsetY || S.scale !== 1 || S.rotation) {
        data.layers = data.layers || [];
        let maxInd = 0;
        for (const l of data.layers) maxInd = Math.max(maxInd, Number(l.ind) || 0);
        const nullInd = maxInd + 1;
        for (const l of data.layers) if (l.parent == null) l.parent = nullInd;
        data.layers.push({
            ddd: 0, ind: nullInd, ty: 3, nm: '_editor_transform', sr: 1,
            ip: data.ip ?? 0, op: data.op ?? 180, st: 0, bm: 0,
            ks: {
                o: { a: 0, k: 100 }, r: { a: 0, k: S.rotation },
                p: { a: 0, k: [w / 2 + S.offsetX, h / 2 + S.offsetY, 0] },
                a: { a: 0, k: [w / 2, h / 2, 0] },
                s: { a: 0, k: [S.scale * 100, S.scale * 100, 100] }
            }
        });
    }

    return data;
}

/* ---------------- РЕНДЕР РЕДАКТОРА ---------------- */
let updateTimer = null;
function scheduleApply(delay = 80) {
    clearTimeout(updateTimer);
    updateTimer = setTimeout(applyAndRender, delay);
}

async function applyAndRender() {
    if (!S.activeItem) return;
    if (S.text.trim() && !S.font) await ensureFont();
    await loadScript(LOTTIE_URL);

    S.editedData = buildEditedLottie(S.activeItem.data);
    const box = $('#previewBox');
    box.classList.toggle('small', S.packType === 'emoji');
    S.currentAnim?.destroy();
    box.replaceChildren();

    S.currentAnim = window.lottie.loadAnimation({
        container: box, renderer: 'svg', loop: true, autoplay: S.playing,
        animationData: JSON.parse(JSON.stringify(S.editedData)),
    });
    $('#playPauseBtn').textContent = S.playing ? 'Пауза' : 'Играть';

    try {
        const bytes = await gzipText(JSON.stringify(S.editedData));
        S.lastTgsSize = bytes.length;
        renderMeta(S.editedData, bytes.length);
    } catch {
        S.lastTgsSize = null;
        renderMeta(S.editedData, null);
    }
}

function renderMeta(data, tgsSize) {
    const bar = $('#metaInfo');
    bar.replaceChildren();
    const w = data.w || 512, h = data.h || 512, fr = data.fr || 60;
    const dur = ((data.op || 0) - (data.ip || 0)) / fr;
    const kb = tgsSize != null ? (tgsSize / 1024).toFixed(1) : '—';
    const sizeOk = tgsSize != null && tgsSize <= 65536;
    const dimOk = w === 512 && h === 512;

    const addPill = (text, cls = '') => {
        const span = document.createElement('span');
        span.className = 'meta-item' + (cls ? ' ' + cls : '');
        span.textContent = text;
        bar.append(span);
    };

    addPill(`${w}×${h} px`, dimOk ? 'ok' : '');
    addPill(`${fr} fps`);
    addPill(`${dur.toFixed(1)} с`);
    addPill(
        sizeOk || tgsSize == null ? `.tgs ${kb} / 64 КБ` : `! .tgs ${kb} / 64 КБ`,
        tgsSize == null ? '' : (sizeOk ? 'ok' : 'err')
    );
}

function populateTargetSelect(data) {
    const sel = $('#textTargetSelect');
    const candidates = listCandidateTargets(data).sort((a, b) => b.score - a.score);
    const resolved = resolveTarget(data);

    sel.replaceChildren();
    const autoOpt = document.createElement('option');
    autoOpt.value = 'auto';
    if (resolved?.mode === 'single') {
        autoOpt.textContent = `Авто (${resolved.target.name}${resolved.target.txt ? `: «${resolved.target.txt}»` : ''})`;
    } else if (resolved?.mode === 'split') {
        autoOpt.textContent = 'Авто (слои e + m + c)';
    } else {
        autoOpt.textContent = 'Авто (не найдено)';
    }
    sel.append(autoOpt);

    for (const c of candidates) {
        const opt = document.createElement('option');
        opt.value = c.key;
        opt.textContent = `${c.name}${c.txt ? ` [${c.txt}]` : ''} (${c.scopeLabel})`;
        sel.append(opt);
    }
    sel.value = S.textTarget;

    $('#textHint').textContent = resolved
        ? 'Текст заменит выбранный слой с сохранением анимации.'
        : 'В шаблоне не найдено текстовых слоёв или групп.';
}

function renderDetectedColors() {
    const wrap = $('#detectedColors');
    wrap.replaceChildren();
    if (!S.activeItem) return;
    const colors = extractColors(S.activeItem.data);
    if (!colors.length) {
        const msg = document.createElement('span');
        msg.className = 'hint-text';
        msg.textContent = 'Заливки и обводки не обнаружены';
        wrap.append(msg);
        return;
    }
    for (const orig of colors) {
        const cur = S.colorMap[orig] || orig;
        const chip = document.createElement('label');
        chip.className = 'color-chip';

        const dot = document.createElement('span');
        dot.className = 'color-chip-dot';
        dot.style.backgroundColor = cur;

        const hexSpan = document.createElement('span');
        hexSpan.textContent = cur;

        const picker = document.createElement('input');
        picker.type = 'color';
        picker.value = cur;
        picker.addEventListener('input', (e) => {
            const val = e.target.value.toUpperCase();
            S.colorMap[orig] = val;
            dot.style.backgroundColor = val;
            hexSpan.textContent = val;
            scheduleApply(40);
        });

        chip.append(dot, hexSpan, picker);
        wrap.append(chip);
    }
}

async function handleLocalFiles(fileList) {
    let added = null;
    for (const file of fileList) {
        try {
            const data = await parseEmojiFile(file);
            const id = 'local_' + Math.random().toString(36).slice(2, 10);
            const entry = { id, name: file.name, localData: data };
            S.catalog.unshift(entry);
            added = { id, name: file.name, data };
        } catch (err) { toast(err.message, true); }
    }
    if (added) {
        renderCatalog(S.catalog, false);
        openEditor(added);
    }
}

/* ---------------- ВКЛАДКИ И ЛИСТ ЭКСПОРТА ---------------- */
function switchTab(tab) {
    S.activeTab = tab;
    document.querySelectorAll('.bench-tab').forEach((b) => {
        const active = b.dataset.tab === tab;
        b.classList.toggle('active', active);
        b.setAttribute('aria-selected', String(active));
    });
    document.querySelectorAll('.bench-panel').forEach((p) => {
        p.hidden = p.id !== `panel-${tab}`;
    });
}

function openExportSheet(mode) {
    const isPack = mode === 'pack';
    $('#sheetTitle').textContent = isPack ? 'Стикерпак в Telegram' : 'Отправить .tgs';
    $('#sendModeBlock').hidden = isPack;
    $('#packFieldsBlock').hidden = !isPack;
    $('#packLinkResult').hidden = true;
    $('#exportSheetBackdrop').hidden = false;
}

function closeExportSheet() {
    $('#exportSheetBackdrop').hidden = true;
}

/* ---------------- ГРАДИЕНТ ---------------- */
function renderGradientUI() {
    const g = S.gradient;
    S.gradStop = Math.min(S.gradStop, g.stops.length - 1);
    const stop = g.stops[S.gradStop];
    $('#gradOn').checked = g.on;
    $('#gradControls').classList.toggle('off', !g.on);

    const bar = $('#gradBar');
    const barStops = [...g.stops].sort((a, b) => a.pos - b.pos).map((s) => `${s.color} ${s.pos}%`).join(', ');
    bar.style.background = `linear-gradient(90deg, ${barStops})`;
    bar.replaceChildren(...g.stops.map((s, idx) => {
        const h = document.createElement('button');
        h.type = 'button';
        h.className = 'grad-handle' + (idx === S.gradStop ? ' active' : '');
        h.style.left = `${s.pos}%`;
        h.style.background = s.color;
        h.dataset.idx = idx;
        return h;
    }));

    $('#gradAdd').disabled = g.stops.length >= 6;
    $('#gradRemove').disabled = g.stops.length <= 2;
    $('#gradStopHex').value = stop.color;
    $('#gradStopPos').value = stop.pos;
    $('#gradStopPosOut').textContent = `${stop.pos}%`;
    $('#gradPalette').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.c === stop.color));
    $('#gradType').querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.value === g.type));
    $('#gradAngleBlock').hidden = g.type === 'radial';
    $('#gradAngle').value = g.angle;
    $('#gradAngleOut').textContent = `${g.angle}°`;
    $('#angleQuick').querySelectorAll('button').forEach((b) => b.classList.toggle('active', Number(b.dataset.angle) === g.angle));
}

function setupGradient() {
    GRADIENT_PRESETS.forEach((colors) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.style.background = `linear-gradient(90deg, ${colors.join(', ')})`;
        btn.onclick = () => {
            S.gradient.on = true;
            S.gradient.stops = colors.map((c, i) => ({ color: c, pos: Math.round((i / (colors.length - 1)) * 100) }));
            S.gradStop = 0;
            renderGradientUI();
            scheduleApply();
        };
        $('#gradPresets').append(btn);
    });
    PALETTE.forEach((c) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.c = c;
        btn.style.background = c;
        btn.onclick = () => { S.gradient.stops[S.gradStop].color = c; renderGradientUI(); scheduleApply(); };
        $('#gradPalette').append(btn);
    });
    ANGLES.forEach(([deg, arrow]) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.angle = deg;
        btn.textContent = arrow;
        btn.onclick = () => { S.gradient.angle = deg; renderGradientUI(); scheduleApply(); };
        $('#angleQuick').append(btn);
    });
    $('#gradOn').addEventListener('change', (e) => { S.gradient.on = e.target.checked; renderGradientUI(); scheduleApply(); });

    let dragging = false;
    const barPos = (e) => {
        const rect = $('#gradBar').getBoundingClientRect();
        return Math.round(Math.max(0, Math.min(100, ((e.clientX - rect.left) / rect.width) * 100)));
    };
    $('#gradBar').addEventListener('pointerdown', (e) => {
        const h = e.target.closest('.grad-handle');
        if (h) { S.gradStop = Number(h.dataset.idx); dragging = true; h.setPointerCapture(e.pointerId); renderGradientUI(); }
        else if (S.gradient.stops.length < 6) {
            S.gradient.stops.push({ pos: barPos(e), color: '#FFFFFF' });
            S.gradStop = S.gradient.stops.length - 1;
            renderGradientUI(); scheduleApply();
        }
    });
    $('#gradBar').addEventListener('pointermove', (e) => { if (dragging) { S.gradient.stops[S.gradStop].pos = barPos(e); renderGradientUI(); } });
    const endDrag = () => { if (dragging) { dragging = false; scheduleApply(); } };
    $('#gradBar').addEventListener('pointerup', endDrag);
    $('#gradBar').addEventListener('pointercancel', endDrag);

    $('#gradAdd').addEventListener('click', () => {
        if (S.gradient.stops.length >= 6) return;
        S.gradient.stops.push({ pos: 50, color: '#8E8E93' });
        S.gradStop = S.gradient.stops.length - 1;
        renderGradientUI(); scheduleApply();
    });
    $('#gradRemove').addEventListener('click', () => {
        if (S.gradient.stops.length <= 2) return;
        S.gradient.stops.splice(S.gradStop, 1); S.gradStop = 0;
        renderGradientUI(); scheduleApply();
    });
    $('#gradStopHex').addEventListener('input', (e) => {
        let v = e.target.value.trim().toUpperCase();
        if (!v.startsWith('#')) v = '#' + v;
        if (/^#[0-9A-F]{6}$/.test(v)) { S.gradient.stops[S.gradStop].color = v; renderGradientUI(); scheduleApply(); }
    });
    $('#gradStopPos').addEventListener('input', (e) => { S.gradient.stops[S.gradStop].pos = Number(e.target.value); renderGradientUI(); scheduleApply(); });
    $('#gradType').addEventListener('click', (e) => {
        const b = e.target.closest('button[data-value]');
        if (b) { S.gradient.type = b.dataset.value; renderGradientUI(); scheduleApply(); }
    });
    $('#gradAngle').addEventListener('input', (e) => { S.gradient.angle = Number(e.target.value); renderGradientUI(); scheduleApply(); });
    renderGradientUI();
}

function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function resetEditsToDefault(rerender = true) {
    S.colorMap = {}; S.overrideAll = false; S.gradient.on = false;
    S.text = ''; S.textScale = 1; S.textColorOn = false; S.textTarget = 'auto';
    Object.assign(S, { offsetX: 0, offsetY: 0, scale: 1, rotation: 0 });
    $('#overrideColorsToggle').checked = false; $('#globalColorRows').hidden = true;
    $('#textInput').value = ''; $('#textScale').value = 1; $('#textScaleOut').textContent = '100%';
    $('#textColorOn').checked = false; $('#textColorRows').hidden = true;
    $('#posX').value = 0; $('#posXOut').textContent = '0';
    $('#posY').value = 0; $('#posYOut').textContent = '0';
    $('#posScale').value = 1; $('#posScaleOut').textContent = '1.00';
    $('#posRot').value = 0; $('#posRotOut').textContent = '0°';
    renderGradientUI();
    if (rerender && S.activeItem) {
        populateTargetSelect(S.activeItem.data);
        renderDetectedColors();
        applyAndRender();
    }
}

function init() {
    if (tg) {
        tg.ready();
        tg.expand();
        tg.disableVerticalSwipes?.();
        tg.setHeaderColor?.('#000000');
        tg.setBackgroundColor?.('#000000');
        tg.BackButton?.onClick(() => showCatalogView());
    }

    $('#catalogUploadBtn').addEventListener('click', () => $('#fileInput').click());
    $('#catalogEmptyUploadBtn').addEventListener('click', () => $('#fileInput').click());
    $('#fileInput').addEventListener('change', (e) => {
        if (e.target.files?.length) handleLocalFiles(e.target.files);
        e.target.value = '';
    });
    $('#backToCatalogBtn').addEventListener('click', showCatalogView);
    $('#resetAllBtn').addEventListener('click', () => resetEditsToDefault(true));

    $('#chatThemeBtn').addEventListener('click', () => {
        const bd = $('#chatBackdrop');
        const next = bd.dataset.chat === 'light' ? 'dark' : 'light';
        bd.dataset.chat = next;
        $('#chatThemeBtn').textContent = next === 'light' ? 'Тёмный фон' : 'Светлый фон';
    });

    $('#packType').addEventListener('click', (e) => {
        const b = e.target.closest('button[data-value]');
        if (!b) return;
        S.packType = b.dataset.value;
        $('#packType').querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
        $('#previewBox').classList.toggle('small', S.packType === 'emoji');
    });

    $('#playPauseBtn').addEventListener('click', () => {
        S.playing = !S.playing;
        if (S.currentAnim) S.playing ? S.currentAnim.play() : S.currentAnim.pause();
        $('#playPauseBtn').textContent = S.playing ? 'Пауза' : 'Играть';
    });

    document.querySelectorAll('.bench-tab').forEach((tabBtn) => {
        tabBtn.addEventListener('click', () => switchTab(tabBtn.dataset.tab));
    });

    $('#textInput').addEventListener('input', (e) => { S.text = e.target.value; scheduleApply(120); });
    $('#textTargetSelect').addEventListener('change', (e) => { S.textTarget = e.target.value; scheduleApply(0); });
    $('#textScale').addEventListener('input', (e) => {
        S.textScale = Number(e.target.value);
        $('#textScaleOut').textContent = `${Math.round(S.textScale * 100)}%`;
        scheduleApply(60);
    });

    $('#uploadFontBtn').addEventListener('click', () => $('#fontFileInput').click());
    $('#fontFileInput').addEventListener('change', async (e) => {
        const file = e.target.files?.[0];
        e.target.value = '';
        if (!file) return;
        try {
            await loadScript(OPENTYPE_URL);
            const buf = await file.arrayBuffer();
            S.font = window.opentype.parse(buf);
            S.fontName = file.name;
            $('#fontStatus').textContent = file.name;
            toast('Шрифт загружен');
            scheduleApply(0);
        } catch (err) {
            toast('Не удалось прочитать шрифт: ' + err.message, true);
        }
    });

    $('#textColorOn').addEventListener('change', (e) => {
        S.textColorOn = e.target.checked;
        $('#textColorRows').hidden = !S.textColorOn;
        scheduleApply();
    });

    const syncColor = (pickerSel, hexSel, key) => {
        $(pickerSel).addEventListener('input', (e) => {
            S[key] = e.target.value.toUpperCase();
            $(hexSel).value = S[key];
            scheduleApply(40);
        });
        $(hexSel).addEventListener('input', (e) => {
            let v = e.target.value.trim().toUpperCase();
            if (!v.startsWith('#')) v = '#' + v;
            if (/^#[0-9A-F]{6}$/.test(v)) { S[key] = v; $(pickerSel).value = v; scheduleApply(40); }
        });
    };
    syncColor('#textFillPicker', '#textFillHex', 'textFill');
    syncColor('#textStrokePicker', '#textStrokeHex', 'textStroke');
    syncColor('#fillPicker', '#fillHex', 'fill');
    syncColor('#outlinePicker', '#outlineHex', 'outline');
    $('#textStrokeWidth').addEventListener('input', (e) => { S.textStrokeWidth = Math.max(0, Number(e.target.value) || 0); scheduleApply(60); });

    $('#overrideColorsToggle').addEventListener('change', (e) => {
        S.overrideAll = e.target.checked;
        $('#globalColorRows').hidden = !S.overrideAll;
        scheduleApply();
    });

    const bindRange = (id, outId, key, fmt) => {
        $(id).addEventListener('input', (e) => {
            S[key] = Number(e.target.value);
            $(outId).textContent = fmt(S[key]);
            scheduleApply(60);
        });
    };
    bindRange('#posX', '#posXOut', 'offsetX', (v) => v);
    bindRange('#posY', '#posYOut', 'offsetY', (v) => v);
    bindRange('#posScale', '#posScaleOut', 'scale', (v) => v.toFixed(2));
    bindRange('#posRot', '#posRotOut', 'rotation', (v) => `${v}°`);

    $('#posReset').addEventListener('click', () => {
        Object.assign(S, { offsetX: 0, offsetY: 0, scale: 1, rotation: 0 });
        $('#posX').value = 0; $('#posXOut').textContent = '0';
        $('#posY').value = 0; $('#posYOut').textContent = '0';
        $('#posScale').value = 1; $('#posScaleOut').textContent = '1.00';
        $('#posRot').value = 0; $('#posRotOut').textContent = '0°';
        scheduleApply(0);
    });

    QUICK_EMOJIS.forEach((em) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = em;
        btn.onclick = () => { $('#tgEmojiInput').value = em; };
        $('#emojiQuick').append(btn);
    });

    $('#openSendSheetBtn').addEventListener('click', () => openExportSheet('send'));
    $('#openPackSheetBtn').addEventListener('click', () => openExportSheet('pack'));
    $('#sheetCloseBtn').addEventListener('click', closeExportSheet);
    $('#exportSheetBackdrop').addEventListener('click', (e) => {
        if (e.target === $('#exportSheetBackdrop')) closeExportSheet();
    });

    $('#tgSendMode').addEventListener('click', (e) => {
        const b = e.target.closest('button[data-value]');
        if (!b) return;
        S.sendMode = b.dataset.value;
        $('#tgSendMode').querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
    });

    $('#sendToTgBtn').addEventListener('click', sendTgsToTelegram);
    $('#addToPackBtn').addEventListener('click', addStickerToTelegramPack);

    $('#downloadTgsBtn').addEventListener('click', async () => {
        if (!S.editedData) return;
        const base = (S.activeItem?.name || 'emoji').replace(/\.(json|tgs|lottie)$/i, '');
        const bytes = await gzipText(JSON.stringify(S.editedData));
        downloadBlob(new Blob([bytes], { type: 'application/gzip' }), `${base}-edited.tgs`);
        toast('Файл .tgs сохранён');
    });

    $('#downloadJsonBtn').addEventListener('click', () => {
        if (!S.editedData) return;
        const base = (S.activeItem?.name || 'emoji').replace(/\.(json|tgs|lottie)$/i, '');
        downloadBlob(new Blob([JSON.stringify(S.editedData, null, 2)], { type: 'application/json' }), `${base}-edited.json`);
        toast('Файл .json сохранён');
    });

    setupGradient();
    loadCatalog();
}

init();