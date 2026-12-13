'use strict';

const $ = (s) => document.querySelector(s);

const LOTTIE_URL = 'https://cdnjs.cloudflare.com/ajax/libs/bodymovin/5.12.2/lottie.min.js';
const PAKO_URL = 'https://cdnjs.cloudflare.com/ajax/libs/pako/2.1.0/pako.min.js';
const OPENTYPE_URL = 'https://cdnjs.cloudflare.com/ajax/libs/opentype.js/1.3.4/opentype.min.js';

const FONT_URLS = [
    { name: 'Roboto Bold', url: 'https://cdn.jsdelivr.net/npm/roboto-fontface-woff@0.8.0/fonts/roboto/Roboto-Bold.woff' },
    { name: 'Jost', url: 'https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/jost/Jost%5Bwght%5D.ttf' },
];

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
    text: '',
    textScale: 1,
    textColorOn: false,
    textFill: '#FFFFFF',
    textStroke: '#000000',
    textStrokeWidth: 0,
    font: null,
    offsetX: 0,
    offsetY: 0,
    scale: 1,
    rotation: 0,
    currentAnim: null,
    editedData: null,
    lastTgsSize: null,
};

const scriptCache = new Map();
function loadScript(src) {
    if (!scriptCache.has(src)) {
        scriptCache.set(src, new Promise((resolve, reject) => {
            const s = document.createElement('script');
            s.src = src;
            s.async = true;
            s.crossOrigin = 'anonymous';
            s.onload = resolve;
            s.onerror = () => {
                scriptCache.delete(src);
                reject(new Error('Не удалось загрузить модуль ' + src));
            };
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

/* ---------------- ЦВЕТА И КОНТРАСТ ---------------- */
const clamp01 = (v) => Math.max(0, Math.min(1, v));

function rgbaToHex(arr) {
    if (!Array.isArray(arr) || arr.length < 3) return null;
    return '#' + [0, 1, 2]
        .map((i) => Math.round(clamp01(arr[i]) * 255).toString(16).padStart(2, '0'))
        .join('')
        .toUpperCase();
}

function hexToRgb01(hex) {
    const clean = hex.replace('#', '');
    return [
        parseInt(clean.slice(0, 2), 16) / 255,
        parseInt(clean.slice(2, 4), 16) / 255,
        parseInt(clean.slice(4, 6), 16) / 255,
    ];
}

function hexLuminance(hex) {
    const [r, g, b] = hexToRgb01(hex);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function styleColorPill(el, hex) {
    const cleanHex = hex.startsWith('#') ? hex : '#' + hex;
    const lum = hexLuminance(cleanHex);
    el.style.backgroundColor = cleanHex;
    el.style.color = lum > 0.45 ? '#000000' : '#FFFFFF';
    el.style.outline = lum < 0.06 ? '1px solid #FFFFFF' : 'none';
    el.style.outlineOffset = '-1px';
}

/* ---------------- КАСТОМНЫЕ СЛАЙДЕРЫ ---------------- */
const SLIDER_FORMAT = {
    textScale: (v) => String(Math.round(v * 100)),
    posX: (v) => String(Math.round(v)),
    posY: (v) => String(Math.round(v)),
    posScale: (v) => String(Math.round(v * 100) / 100),
    posRot: (v) => String(Math.round(v)),
};

function updateSliderVisual(input) {
    const wrap = input.closest('.pill-slider');
    if (!wrap) return;
    const fill = wrap.querySelector('.pill-slider-fill');
    const handle = wrap.querySelector('.pill-slider-handle');
    const min = Number(input.min);
    const max = Number(input.max);
    const val = Number(input.value);
    const pct = max > min ? (val - min) / (max - min) : 0;

    const fmt = SLIDER_FORMAT[input.id] || ((x) => String(x));
    handle.textContent = fmt(val);

    const trackW = wrap.clientWidth;
    const handleW = handle.offsetWidth;
    if (trackW > 0 && handleW > 0) {
        const x = pct * Math.max(0, trackW - handleW);
        handle.style.left = `${x}px`;
        fill.style.width = `${x + handleW / 2}px`;
    } else {
        handle.style.left = `calc(${pct * 100}% - ${pct * 34}px)`;
        fill.style.width = `${pct * 100}%`;
    }
}

function refreshAllSliders() {
    document.querySelectorAll('.pill-slider input[type="range"]').forEach(updateSliderVisual);
}

/* ---------------- КАТАЛОГ ИЗ КАНАЛА ---------------- */
async function loadCatalog() {
    clearTimeout(S.syncPollTimer);
    if (!tg?.initData) {
        renderCatalog([]);
        $('#catalogEmptyText').textContent = 'Откройте приложение внутри Telegram';
        return;
    }
    try {
        const res = await fetch('/api/catalog', { headers: initDataHeader() });
        const payload = await res.json();
        if (!res.ok || !payload.ok) throw new Error(payload.error || 'Не удалось загрузить каталог');

        S.catalog = payload.items || [];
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
                    fetchTemplateData(item).then((lottieJson) => {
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
        const data = await fetchTemplateData(item);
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
    resetEditsToDefault(false);

    $('#catalogView').hidden = true;
    $('#editorView').hidden = false;
    tg?.BackButton?.show();

    ensureFont();
    renderDetectedColors();
    requestAnimationFrame(refreshAllSliders);
    applyAndRender();
}

/* ---------------- СОЗДАНИЕ ПАКА И GZIP ---------------- */
async function gzipText(str) {
    const bytes = new TextEncoder().encode(str);
    if (typeof CompressionStream === 'function') {
        const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream('gzip'));
        return new Uint8Array(await new Response(stream).arrayBuffer());
    }
    await loadScript(PAKO_URL);
    return window.pako.gzip(bytes);
}

async function buildTgsBlob() {
    if (!S.editedData) throw new Error('Шаблон не выбран');
    const bytes = await gzipText(JSON.stringify(S.editedData));
    return {
        bytes,
        blob: new Blob([bytes], { type: 'application/x-tgsticker' }),
    };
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
            haptic('error');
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
        form.append('emoji', '✨');

        const res = await fetch('/api/sticker-set', {
            method: 'POST',
            headers: initDataHeader(),
            body: form,
        });
        const data = await res.json();
        if (!res.ok || !data.ok) throw new Error(data.error || 'Не удалось сохранить набор');

        const box = $('#packLinkResult');
        box.replaceChildren();
        const label = document.createTextNode('Готово: ');
        const link = document.createElement('a');
        link.href = data.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = data.url;
        box.append(label, link);
        box.hidden = false;

        haptic('success');
        toast(data.created ? 'Пак создан' : 'Стикер добавлен в пак');
    } catch (err) {
        haptic('error');
        toast(err.message, true);
    } finally {
        $('#addToPackBtn').disabled = false;
        $('#addToPackBtn').textContent = 'Сохранить в пак';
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
                    return S.font;
                } catch { /* fallback */ }
            }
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

function analyzeShapeTree(items, ignoreTopTr = false) {
    let shCount = 0;
    let staticShCount = 0;
    let animShCount = 0;
    let hasThickStroke = false;
    let hasGradient = false;
    let maxScale = 100;
    let firstFill = '';

    walkShapes(items, (s) => {
        if (s.ty === 'sh') {
            shCount += 1;
            if (s.ks?.a === 1) animShCount += 1;
            else staticShCount += 1;
        } else if (s.ty === 'st' || s.ty === 'gs') {
            const sw = typeof s.w?.k === 'number' ? s.w.k : 0;
            if (sw >= 6 || s.w?.a === 1) hasThickStroke = true;
        } else if (s.ty === 'gf') {
            hasGradient = true;
        } else if (s.ty === 'fl' && !firstFill && Array.isArray(s.c?.k) && typeof s.c.k[0] === 'number') {
            firstFill = rgbaToHex(s.c.k) || '';
        } else if (s.ty === 'tr' && Array.isArray(s.s?.k) && typeof s.s.k[0] === 'number') {
            maxScale = Math.max(maxScale, Math.abs(s.s.k[0]), Math.abs(s.s.k[1] ?? 100));
        }
    });

    const box = shapesBoundingBox(items, [], ignoreTopTr);
    const boxW = box ? Math.max(1, box[2] - box[0]) : 0;
    const boxH = box ? Math.max(1, box[3] - box[1]) : 0;
    const aspect = boxH > 0 ? boxW / boxH : 1;

    let shapeScore = 0;
    if (staticShCount >= 3 && animShCount === 0) shapeScore += 45;
    if (staticShCount >= 4 && animShCount === 0) shapeScore += 20;
    if (aspect >= 1.6 && boxW >= 40) shapeScore += 40;
    if (aspect >= 2.3 && boxW >= 60) shapeScore += 20;
    if (maxScale >= 220 && staticShCount >= 2) shapeScore += 35;
    if (hasThickStroke) shapeScore -= 30;
    if (hasGradient) shapeScore -= 25;
    if (animShCount > 0) shapeScore -= 45;

    const fingerprint = `sh:${shCount}|st:${hasThickStroke ? 1 : 0}|gf:${hasGradient ? 1 : 0}|c:${firstFill}`;
    return { shapeScore, fingerprint };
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

            if (layer.ty === 5) {
                const score = (isEmcText ? 200 : 0) + (isEmcName ? 110 : 0) + 80 + scopeBonus;
                list.push({
                    kind: 'layer',
                    key: `L:${scope.id}:${idx}`,
                    scopeId: scope.id,
                    layerIndex: idx,
                    path: [],
                    ty: 5,
                    score,
                    fingerprint: `T5|${txt.trim().toLowerCase()}`,
                });
            } else if (layer.ty === 4 && Array.isArray(layer.shapes) && layer.shapes.length) {
                const stats = analyzeShapeTree(layer.shapes, false);
                const allowShapeScore = layer.shapes.length === 1;
                const score = (isEmcName ? 110 : 0)
                    + (allowShapeScore ? stats.shapeScore : 0)
                    + 5
                    + scopeBonus;
                list.push({
                    kind: 'layer',
                    key: `L:${scope.id}:${idx}`,
                    scopeId: scope.id,
                    layerIndex: idx,
                    path: [],
                    ty: 4,
                    score,
                    fingerprint: `L4|${stats.fingerprint}`,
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
                    const isNestedSingleRoot = path.length === 0 && items.length === 1;

                    if (!isNestedSingleRoot && (hasGeom || isTextGroup || isTextLike)) {
                        const gStats = analyzeShapeTree(sh.it, true);
                        const score = (isTextGroup ? 160 : isTextLike ? 100 : gStats.shapeScore) + scopeBonus;
                        list.push({
                            kind: 'group',
                            key: `G:${scope.id}:${idx}:${curPath.join('.')}`,
                            scopeId: scope.id,
                            layerIndex: idx,
                            path: curPath,
                            ty: 'gr',
                            score,
                            fingerprint: `GR|${gStats.fingerprint}`,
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

function resolveTargets(data) {
    const candidates = listCandidateTargets(data);
    const sorted = [...candidates].sort((a, b) => b.score - a.score);
    const best = sorted[0];

    if (best && best.score >= 80) {
        const siblings = sorted.filter(
            (c) => c.score >= 80 && c.kind === best.kind && c.fingerprint === best.fingerprint
        );
        return { mode: 'multi', targets: siblings.length ? siblings : [best] };
    }

    const split = findSplitEmcGroup(data);
    if (split) return { mode: 'split', split };
    if (best) return { mode: 'multi', targets: [best] };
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

function buildEditedLottie(rawData) {
    const data = JSON.parse(JSON.stringify(rawData));
    const w = data.w || 512, h = data.h || 512;
    const protectedTextNodes = new WeakSet();

    const resolved = resolveTargets(data);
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

    if (resolved?.mode === 'multi') {
        for (const target of resolved.targets) {
            const scope = scopes.find((s) => s.id === target.scopeId);
            const layer = scope?.layers?.[target.layerIndex];
            if (!layer) continue;

            if (target.kind === 'group') {
                const grp = getGroupByPath(layer, target.path);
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
        for (let i = 0; i < shapes.length; i++) {
            const sh = shapes[i];
            if (!sh) continue;
            if (sh.ty === 'gr') {
                if (protectedTextNodes.has(sh) && S.textColorOn) continue;
                applyToLayerShapes(sh.it);
                continue;
            }
            if (sh.ty === 'fl' || sh.ty === 'st') {
                replaceColorProp(sh.c, (oldHex) => S.colorMap[oldHex]);
            }
        }
    };
    walkAllLayers(data, (layer) => {
        if (protectedTextNodes.has(layer) && S.textColorOn) return;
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
        container: box,
        renderer: 'svg',
        loop: true,
        autoplay: S.playing,
        animationData: JSON.parse(JSON.stringify(S.editedData)),
    });

    try {
        const bytes = await gzipText(JSON.stringify(S.editedData));
        S.lastTgsSize = bytes.length;
        const warn = $('#sizeWarning');
        if (bytes.length > 65536) {
            warn.textContent = `! ${(bytes.length / 1024).toFixed(1)} / 64 КБ`;
            warn.hidden = false;
        } else {
            warn.hidden = true;
        }
    } catch {
        S.lastTgsSize = null;
        $('#sizeWarning').hidden = true;
    }
}

function renderDetectedColors() {
    const wrap = $('#detectedColors');
    wrap.replaceChildren();
    if (!S.activeItem) return;

    const colors = extractColors(S.activeItem.data);
    if (!colors.length) {
        const msg = document.createElement('span');
        msg.className = 'row-hint';
        msg.textContent = 'Цвета не обнаружены';
        wrap.append(msg);
        return;
    }

    for (const orig of colors) {
        const cur = S.colorMap[orig] || orig;
        const chip = document.createElement('label');
        chip.className = 'color-pill-btn';

        const hexSpan = document.createElement('span');
        hexSpan.textContent = cur.replace('#', '');
        styleColorPill(chip, cur);

        const picker = document.createElement('input');
        picker.type = 'color';
        picker.value = cur;
        picker.addEventListener('input', (e) => {
            const val = e.target.value.toUpperCase();
            S.colorMap[orig] = val;
            hexSpan.textContent = val.replace('#', '');
            styleColorPill(chip, val);
            scheduleApply(40);
        });

        chip.append(hexSpan, picker);
        wrap.append(chip);
    }
}

/* ---------------- ВКЛАДКИ И ШТОРКА ---------------- */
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
    requestAnimationFrame(refreshAllSliders);
}

function openExportSheet() {
    $('#packLinkResult').hidden = true;
    $('#exportSheetBackdrop').hidden = false;
}

function closeExportSheet() {
    $('#exportSheetBackdrop').hidden = true;
}

function resetEditsToDefault(rerender = true) {
    S.colorMap = {};
    S.text = '';
    S.textScale = 1;
    S.textColorOn = false;
    S.textFill = '#FFFFFF';
    S.textStroke = '#000000';
    S.textStrokeWidth = 0;
    Object.assign(S, { offsetX: 0, offsetY: 0, scale: 1, rotation: 0 });

    $('#textInput').value = '';
    $('#textScale').value = 1;
    $('#textColorOn').checked = false;
    $('#textColorRows').hidden = true;

    $('#textFillPicker').value = S.textFill;
    $('#textFillLabel').textContent = S.textFill.replace('#', '');
    styleColorPill($('#textFillBtn'), S.textFill);

    $('#textStrokePicker').value = S.textStroke;
    $('#textStrokeLabel').textContent = S.textStroke.replace('#', '');
    styleColorPill($('#textStrokeBtn'), S.textStroke);
    $('#textStrokeWidth').value = 0;

    $('#posX').value = 0;
    $('#posY').value = 0;
    $('#posScale').value = 1;
    $('#posRot').value = 0;

    refreshAllSliders();

    if (rerender && S.activeItem) {
        renderDetectedColors();
        applyAndRender();
    }
}

function init() {
    if (tg) {
        tg.ready();
        tg.expand();
        tg.disableVerticalSwipes?.();
        tg.setHeaderColor?.('#090909');
        tg.setBackgroundColor?.('#090909');
        tg.BackButton?.onClick(() => showCatalogView());
    }

    $('#backToCatalogBtn').addEventListener('click', showCatalogView);
    $('#resetAllBtn').addEventListener('click', () => {
        haptic('light');
        resetEditsToDefault(true);
    });

    $('#packType').addEventListener('click', (e) => {
        const b = e.target.closest('button[data-value]');
        if (!b) return;
        S.packType = b.dataset.value;
        $('#packType').querySelectorAll('button').forEach((x) => x.classList.toggle('active', x === b));
        $('#previewBox').classList.toggle('small', S.packType === 'emoji');
    });

    $('#chatBubble').addEventListener('click', () => {
        S.playing = !S.playing;
        if (S.currentAnim) S.playing ? S.currentAnim.play() : S.currentAnim.pause();
    });

    document.querySelectorAll('.bench-tab').forEach((tabBtn) => {
        tabBtn.addEventListener('click', () => switchTab(tabBtn.dataset.tab));
    });

    $('#textInput').addEventListener('input', (e) => {
        S.text = e.target.value;
        scheduleApply(120);
    });

    $('#textScale').addEventListener('input', (e) => {
        S.textScale = Number(e.target.value);
        updateSliderVisual(e.target);
        scheduleApply(60);
    });

    $('#textColorOn').addEventListener('change', (e) => {
        S.textColorOn = e.target.checked;
        $('#textColorRows').hidden = !S.textColorOn;
        scheduleApply();
    });

    $('#textFillPicker').addEventListener('input', (e) => {
        const val = e.target.value.toUpperCase();
        S.textFill = val;
        $('#textFillLabel').textContent = val.replace('#', '');
        styleColorPill($('#textFillBtn'), val);
        scheduleApply(40);
    });

    $('#textStrokePicker').addEventListener('input', (e) => {
        const val = e.target.value.toUpperCase();
        S.textStroke = val;
        $('#textStrokeLabel').textContent = val.replace('#', '');
        styleColorPill($('#textStrokeBtn'), val);
        scheduleApply(40);
    });

    $('#textStrokeWidth').addEventListener('input', (e) => {
        S.textStrokeWidth = Math.max(0, Number(e.target.value) || 0);
        scheduleApply(60);
    });

    const bindTransformSlider = (id, key) => {
        $(id).addEventListener('input', (e) => {
            S[key] = Number(e.target.value);
            updateSliderVisual(e.target);
            scheduleApply(60);
        });
    };
    bindTransformSlider('#posX', 'offsetX');
    bindTransformSlider('#posY', 'offsetY');
    bindTransformSlider('#posScale', 'scale');
    bindTransformSlider('#posRot', 'rotation');

    $('#posReset').addEventListener('click', () => {
        Object.assign(S, { offsetX: 0, offsetY: 0, scale: 1, rotation: 0 });
        $('#posX').value = 0;
        $('#posY').value = 0;
        $('#posScale').value = 1;
        $('#posRot').value = 0;
        refreshAllSliders();
        scheduleApply(0);
    });

    $('#openPackSheetBtn').addEventListener('click', openExportSheet);
    $('#sheetCloseBtn').addEventListener('click', closeExportSheet);
    $('#exportSheetBackdrop').addEventListener('click', (e) => {
        if (e.target === $('#exportSheetBackdrop')) closeExportSheet();
    });
    $('#addToPackBtn').addEventListener('click', addStickerToTelegramPack);

    window.addEventListener('resize', refreshAllSliders);
    styleColorPill($('#textFillBtn'), S.textFill);
    styleColorPill($('#textStrokeBtn'), S.textStroke);
    refreshAllSliders();
    loadCatalog();
}

init();