// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 BOBI SAS, France
// Auteur : Cyril Mazouer, pour le compte de BOBI SAS
// Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

// UDC control panel — pilote le format de SORTIE à chaud (POST :8082/params via le proxy
// /api/containers/<vmid>/plugin) et affiche le format d'ENTRÉE détecté (GET /state).
// Monté par le shell générique Traitements (templates/traitements_plugin.html).
window.MXLPlugins = window.MXLPlugins || {};
window.MXLPlugins.udc = (function () {
    let EL = null, VMID = null, TOAST = () => {}, poll = null, formats = [];

    const COLO = [['709', 'BT.709'], ['2020', 'BT.2020'], ['2020pq', 'BT.2020 PQ (HDR)'],
                  ['2020hlg', 'BT.2020 HLG (HDR)'], ['601', 'BT.601']];

    const api = (path, body) => fetch(`/api/containers/${VMID}/plugin${path}`, {
        method: body === undefined ? 'GET' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body || {}),
    });

    const q = (sel) => EL ? EL.querySelector(sel) : null;
    const chromaTxt = (c) => c ? String(c).replace(/(.)(.)(.)/, '$1:$2:$3') : '';

    async function loadFormats() {
        try {
            const s = await (await fetch('/api/settings')).json();
            formats = (s.video_formats || '').split('\n').map(l => l.trim()).filter(Boolean).map(l => {
                const p = l.split(';').map(x => x.trim());
                return {
                    label: p[0] || '', w: parseInt(p[1]) || 0, h: parseInt(p[2]) || 0,
                    fps: parseFloat(p[3]) || 25,
                    chroma: ['420', '422', '444'].includes(p[5]) ? p[5] : '422',
                    colorimetry: (p[7] || '709').toLowerCase(),
                };
            }).filter(f => f.label && f.w && f.h);
        } catch (e) { formats = []; }
    }

    function buildSelects(out) {
        const presetSel = q('.udc-preset'), coloSel = q('.udc-colo');
        if (!presetSel || !coloSel) return;
        const opts = formats.map(f =>
            `<option value="${f.w}x${f.h}@${f.fps}/${f.chroma}" data-w="${f.w}" data-h="${f.h}" data-fps="${f.fps}" data-chroma="${f.chroma}" data-colo="${f.colorimetry}">${f.label}</option>`);
        presetSel.innerHTML = opts.join('');
        coloSel.innerHTML = COLO.map(([v, l]) => `<option value="${v}">${l}</option>`).join('');
        // Pré-sélectionne le format courant ; sinon ajoute une option « (courant) ».
        const want = `${out.width}x${out.height}@${out.fps}/${out.chroma}`;
        const match = Array.from(presetSel.options).find(o => o.value === want);
        if (match) presetSel.value = want;
        else {
            const o = document.createElement('option');
            o.value = want; o.textContent = `${out.width}×${out.height}@${out.fps} ${chromaTxt(out.chroma)} (courant)`;
            o.dataset.w = out.width; o.dataset.h = out.height; o.dataset.fps = out.fps;
            o.dataset.chroma = out.chroma; o.dataset.colo = out.colorimetry;
            presetSel.insertBefore(o, presetSel.firstChild); presetSel.value = want;
        }
        coloSel.value = out.colorimetry || '709';
        // Aligner la colorimétrie sur le preset choisi (surcharge manuelle possible).
        presetSel.onchange = () => {
            const op = presetSel.selectedOptions[0];
            if (op && op.dataset.colo) coloSel.value = op.dataset.colo;
        };
    }

    function renderInput(st) {
        const inEl = q('.udc-in');
        if (!inEl) return;
        const d = st.input_detected;
        if (!st.input_shm) { inEl.textContent = 'Aucune source câblée (sortie : noir). Câbler via la page Câbles.'; return; }
        const det = d ? `${d.width}×${d.height} · ${chromaTxt(d.chroma)} · ${d.fps} fps` : 'détection…';
        inEl.innerHTML = `Source <code>${st.input_shm}</code> — entrée ${det}` +
            (st.converting ? ` · conversion active (${st.fps || 0} fps)` : '');
    }

    function renderOutCur(out) {
        const el = q('.udc-outcur');
        if (el) el.textContent = `Sortie courante : ${out.width}×${out.height}@${out.fps} · ${chromaTxt(out.chroma)} · ${out.colorimetry}`;
    }

    async function refresh({ rebuild = false } = {}) {
        let st;
        try { st = await (await api('/state')).json(); } catch (e) { return; }
        if (!st || !EL) return;
        if (rebuild) buildSelects(st.out || {});
        renderInput(st);
        renderOutCur(st.out || {});
    }

    async function apply() {
        const presetSel = q('.udc-preset'), coloSel = q('.udc-colo'), msg = q('.udc-msg');
        const o = presetSel && presetSel.selectedOptions[0];
        if (!o) return;
        const body = {
            width: parseInt(o.dataset.w) || 1280, height: parseInt(o.dataset.h) || 720,
            fps: parseFloat(o.dataset.fps) || 25, chroma: o.dataset.chroma || '422',
            colorimetry: (coloSel && coloSel.value) || '709',
        };
        try {
            const r = await api('/params', body);
            if (r.ok) { if (msg) msg.textContent = '✓ format appliqué'; TOAST('Format de sortie appliqué', 'info'); }
            else { if (msg) msg.textContent = '✕ erreur'; }
        } catch (e) { if (msg) msg.textContent = '✕ ' + e.message; }
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
        refresh();
    }

    return {
        async mount(el, vmid, ctx) {
            EL = el; VMID = vmid; TOAST = (ctx && ctx.toast) || (() => {});
            await loadFormats();
            const btn = q('.udc-apply'); if (btn) btn.onclick = apply;
            await refresh({ rebuild: true });
            poll = setInterval(() => refresh(), 3000);
        },
        unmount() { if (poll) clearInterval(poll); poll = null; EL = null; VMID = null; },
    };
})();
