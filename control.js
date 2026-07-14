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
    let _genlockPending = false;
    const T = (k) => (window.t ? window.t(k) : k);   // i18n (catalogue plugin.udc.*)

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
                // Ligne video_formats : Nom;W;H;FPS;Scan(i|p);Chroma;BitDepth;Colorimétrie.
                // Le BALAYAGE (champ 5) était ignoré jusqu'en 0.9.0 → un preset « 1080i50 »
                // déployait une sortie progressive. Il est désormais transmis (scan).
                return {
                    label: p[0] || '', w: parseInt(p[1]) || 0, h: parseInt(p[2]) || 0,
                    fps: parseFloat(p[3]) || 25,
                    scan: (p[4] || 'p').trim().toLowerCase().startsWith('i') ? 'i' : 'p',
                    chroma: ['420', '422', '444'].includes(p[5]) ? p[5] : '422',
                };
            }).filter(f => f.label && f.w && f.h);
        } catch (e) { formats = []; }
    }

    const key = (o) => `${o.width || o.w}x${o.height || o.h}@${o.fps}${o.scan === 'i' ? 'i' : 'p'}/${o.chroma}`;

    function buildSelects(out) {
        const presetSel = q('.udc-preset'), foSel = q('.udc-fo');
        if (!presetSel) return;
        const opts = formats.map(f =>
            `<option value="${key(f)}" data-w="${f.w}" data-h="${f.h}" data-fps="${f.fps}" data-scan="${f.scan}" data-chroma="${f.chroma}">${f.label}</option>`);
        presetSel.innerHTML = opts.join('');
        // Pré-sélectionne le format courant ; sinon ajoute une option « (courant) ».
        const want = key(out);
        const match = Array.from(presetSel.options).find(o => o.value === want);
        if (match) presetSel.value = want;
        else {
            const o = document.createElement('option');
            o.value = want;
            o.textContent = `${out.width}×${out.height}${out.scan === 'i' ? 'i' : 'p'}${out.fps} ${chromaTxt(out.chroma)} (${T('plugin.udc.current')})`;
            o.dataset.w = out.width; o.dataset.h = out.height; o.dataset.fps = out.fps;
            o.dataset.scan = out.scan || 'p'; o.dataset.chroma = out.chroma;
            presetSel.insertBefore(o, presetSel.firstChild); presetSel.value = want;
        }
        if (foSel) {
            foSel.innerHTML = ['tff', 'bff'].map(v =>
                `<option value="${v}">${T('plugin.udc.fo_' + v)}</option>`).join('');
            foSel.value = (out.field_order === 'bff') ? 'bff' : 'tff';
        }
        const foLbl = q('.udc-fo-label'); if (foLbl) foLbl.textContent = T('plugin.udc.field_order');
        presetSel.onchange = syncScanUI;
        syncScanUI();
    }

    // Ordre des champs : pertinent UNIQUEMENT si le format sélectionné est ENTRELACÉ.
    function syncScanUI() {
        const presetSel = q('.udc-preset'), fld = q('.udc-fo-fld'), help = q('.udc-scan-help');
        const o = presetSel && presetSel.selectedOptions[0];
        const il = !!(o && o.dataset.scan === 'i');
        if (fld) fld.hidden = !il;
        if (help) help.textContent = il ? T('plugin.udc.scan_i_help') : '';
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

    function renderLatency(st) {
        const el = q('.udc-latency');
        if (!el) return;
        const lat = st.inputs_latency_ms || {};
        const entries = Object.entries(lat);
        if (!entries.length || !st.converting) { el.textContent = ''; return; }
        const parts = entries.map(([shm, ms]) => `${shm} : ${ms} ms`);
        el.textContent = `Latence entrée : ${parts.join(' · ')}`;
    }

    function renderOutCur(out) {
        const el = q('.udc-outcur');
        if (!el) return;
        const il = out.scan === 'i';
        const scanTxt = il ? `i${out.field_order || 'tff'}` : 'p';
        el.textContent = `${T('plugin.udc.out_current')} : ${out.width}×${out.height}${scanTxt}${out.fps} · ${chromaTxt(out.chroma)}`;
    }

    function renderGenlock(st) {
        const chk = q('.udc-genlock-chk');
        if (chk && !_genlockPending) chk.checked = !!st.genlock;
    }

    async function refresh({ rebuild = false } = {}) {
        let st;
        try { st = await (await api('/state')).json(); } catch (e) { return; }
        if (!st || !EL) return;
        if (rebuild) buildSelects(st.out || {});
        renderInput(st);
        renderLatency(st);
        renderOutCur(st.out || {});
        renderGenlock(st);
    }

    async function apply() {
        const presetSel = q('.udc-preset'), foSel = q('.udc-fo'), msg = q('.udc-msg');
        const o = presetSel && presetSel.selectedOptions[0];
        if (!o) return;
        const il = o.dataset.scan === 'i';
        const body = {
            width: parseInt(o.dataset.w) || 1280, height: parseInt(o.dataset.h) || 720,
            fps: parseFloat(o.dataset.fps) || 25, chroma: o.dataset.chroma || '422',
            scan: il ? 'i' : 'p',
            field_order: il ? ((foSel && foSel.value) || 'tff') : '',
        };
        try {
            const r = await api('/params', body);
            if (r.ok) { if (msg) msg.textContent = '✓ format appliqué'; TOAST('Format de sortie appliqué', 'info'); }
            else { if (msg) msg.textContent = '✕ erreur'; }
        } catch (e) { if (msg) msg.textContent = '✕ ' + e.message; }
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
        refresh();
    }

    async function toggleGenlock(enabled) {
        const gMsg = q('.udc-genlock-msg');
        _genlockPending = true;
        try {
            const r = await api('/params', { genlock: enabled });
            if (r.ok) {
                if (gMsg) gMsg.textContent = enabled ? '✓ genlock activé' : '✓ genlock désactivé';
                TOAST(enabled ? 'Genlock activé' : 'Genlock désactivé', 'info');
            } else {
                if (gMsg) gMsg.textContent = '✕ erreur';
                const chk = q('.udc-genlock-chk'); if (chk) chk.checked = !enabled;
            }
        } catch (e) {
            if (gMsg) gMsg.textContent = '✕ ' + e.message;
            const chk = q('.udc-genlock-chk'); if (chk) chk.checked = !enabled;
        }
        _genlockPending = false;
        setTimeout(() => { if (gMsg) gMsg.textContent = ''; }, 3000);
        refresh();
    }

    return {
        async mount(el, vmid, ctx) {
            EL = el; VMID = vmid; TOAST = (ctx && ctx.toast) || (() => {});
            await loadFormats();
            const btn = q('.udc-apply'); if (btn) btn.onclick = apply;
            const chk = q('.udc-genlock-chk');
            if (chk) chk.onchange = (e) => toggleGenlock(e.target.checked);
            await refresh({ rebuild: true });
            poll = setInterval(() => refresh(), 3000);
        },
        unmount() { if (poll) clearInterval(poll); poll = null; EL = null; VMID = null; },
    };
})();
