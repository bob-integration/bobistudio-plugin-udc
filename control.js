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
    // i18n (catalogue plugin.udc.*). `window.t` rend la CLÉ BRUTE si elle manque : on teste le
    // retour et on retombe sur le français passé en 2e argument — jamais un code à l'écran.
    const T = (k, repli) => {
        const v = window.t ? window.t(k) : k;
        return (v && v !== k) ? v : (repli !== undefined ? repli : k);
    };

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
            o.textContent = `${window.videoFormatLabel(out)} ${chromaTxt(out.chroma)} (${T('plugin.udc.current')})`;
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
        if (!st.input_shm) { inEl.textContent = T('plugin.udc.no_source', 'Aucune source câblée (sortie : noir). Câbler via la page Câbles.'); return; }
        const det = d ? `${d.width}×${d.height} · ${chromaTxt(d.chroma)} · ${d.fps} fps` : T('plugin.udc.detecting', 'détection…');
        inEl.innerHTML = T('plugin.udc.source_line', 'Source <code>{shm}</code> — entrée {det}')
                .replace('{shm}', st.input_shm).replace('{det}', det)
            + (st.converting ? T('plugin.udc.converting', ' · conversion active ({fps} fps)')
                                 .replace('{fps}', st.fps || 0) : '');
    }

    function renderLatency(st) {
        const el = q('.udc-latency');
        if (!el) return;
        const lat = st.inputs_latency_ms || {};
        const entries = Object.entries(lat);
        if (!entries.length || !st.converting) { el.textContent = ''; return; }
        const parts = entries.map(([shm, ms]) => `${shm} : ${ms} ms`);
        el.textContent = T('plugin.udc.in_latency', 'Latence entrée : {detail}').replace('{detail}', parts.join(' · '));
    }

    function renderOutCur(out) {
        const el = q('.udc-outcur');
        if (!el) return;
        const il = out.scan === 'i';
        // Libellé par la source unique, et l'ordre de trame À PART : il était collé dans le
        // balayage (« 1920×1080itff50 »), ce qui ne ressemblait à aucune autre étiquette du produit.
        const fo = il ? ` ${out.field_order || 'tff'}` : '';
        el.textContent = `${T('plugin.udc.out_current')} : ${window.videoFormatLabel(out)}${fo} · ${chromaTxt(out.chroma)}`;
    }

    // ── DÉSENTRELACEMENT (i → p) ────────────────────────────────────────────────────────────
    // Pertinent UNIQUEMENT quand l'entrée est ENTRELACÉE et la sortie PROGRESSIVE (i → i est
    // champ-natif : rien à désentrelacer ; p → * n'a pas de champs). Dans les autres cas les
    // contrôles sont DÉSACTIVÉS **avec la raison affichée** (règle du projet : jamais de
    // contrôle muet). bwdif est présenté en option DÉSACTIVÉE avec son coût mesuré — on ne le
    // masque pas (l'opérateur doit savoir qu'il existe et pourquoi il ne l'a pas).
    function renderDeint(st) {
        const sel = q('.udc-deint'), rateSel = q('.udc-rate'), help = q('.udc-deint-help'),
              why = q('.udc-deint-why'), title = q('.udc-deint-title'),
              lbl = q('.udc-deint-lbl'), rlbl = q('.udc-rate-lbl');
        if (!sel) return;
        const d = st.input_detected || {};
        const inIl = !!d.interlaced, outIl = (st.out || {}).scan === 'i';
        const on = inIl && !outIl;
        if (title) title.textContent = T('plugin.udc.deint_title');
        if (lbl) lbl.textContent = T('plugin.udc.deint_lbl');
        if (rlbl) rlbl.textContent = T('plugin.udc.rate_lbl');
        if (!sel.dataset.built) {
            // bwdif est ACTIF (noyau C, 0.13.0) ; il ne reste désactivé que si le script le
            // signale indisponible (deint_unavailable.bwdif — ne devrait plus arriver).
            const unavail = (st.deint_unavailable || {}).bwdif;
            sel.innerHTML =
                `<option value="bob">${T('plugin.udc.deint_bob')}</option>` +
                `<option value="weave">${T('plugin.udc.deint_weave')}</option>` +
                `<option value="bwdif"${unavail ? ' disabled' : ''}>${T('plugin.udc.deint_bwdif')}</option>`;
            sel.dataset.built = '1';
            sel.dataset.unavail = unavail || '';
            sel.onchange = () => setDeint(sel.value);
        }
        if (!sel.dataset.dirty) sel.value = st.deint || 'bob';
        // Cadence de sortie : dérivée de la CADENCE DE SORTIE seule (une seule source de vérité,
        // pas de second réglage qui pourrait la contredire) — le sélecteur POSTe simplement fps.
        const inFps = Math.round(d.fps || 25);            // cadence TRAME de la source
        const outFps = Math.round(st.out_frame_fps || 0);
        if (rateSel) {
            const opts = [
                { v: 2 * inFps, k: 'plugin.udc.rate_field' },
                { v: inFps, k: 'plugin.udc.rate_frame' },
            ];
            const html = opts.map(o => `<option value="${o.v}">${o.v}p · ${T(o.k)}</option>`).join('');
            if (rateSel.dataset.sig !== String(inFps)) {
                rateSel.innerHTML = html; rateSel.dataset.sig = String(inFps);
                rateSel.onchange = () => setRate(parseInt(rateSel.value));
            }
            const match = Array.from(rateSel.options).find(o => parseInt(o.value) === outFps);
            if (match) rateSel.value = match.value;
            else if (outFps) {
                // Cadence libre (cross-rate) : on ne ment pas, on l'affiche telle quelle.
                const o = document.createElement('option');
                o.value = outFps; o.textContent = `${outFps}p · ${T('plugin.udc.rate_free')}`;
                rateSel.insertBefore(o, rateSel.firstChild); rateSel.value = String(outFps);
            }
            rateSel.disabled = !on;
        }
        sel.disabled = !on;
        if (help) {
            help.textContent = on ? T('plugin.udc.deint_help')
                : (!inIl ? T('plugin.udc.deint_na_p') : T('plugin.udc.deint_na_i'));
        }
        // Note bwdif : son intérêt (adaptatif) + son coût (+1 champ de latence) quand il est
        // SÉLECTIONNÉ ; avertissement si le noyau C n'a pas pu charger (repli numpy lent).
        let whyTxt = '';
        if (on) {
            if ((st.deint_unavailable || {}).bwdif) whyTxt = T('plugin.udc.deint_bwdif_why');
            else if ((st.deint || 'bob') === 'bwdif') {
                whyTxt = T('plugin.udc.deint_bwdif_why');
                if (st.deint_bwdif_native === false) whyTxt += ' ' + T('plugin.udc.deint_bwdif_fallback');
            }
        }
        if (why) why.textContent = whyTxt;
    }

    async function setDeint(v) {
        const msg = q('.udc-deint-msg'), sel = q('.udc-deint');
        if (sel) sel.dataset.dirty = '1';
        try {
            const r = await api('/params', { deint: v });
            if (msg) msg.textContent = r.ok ? '✓ ' + T('plugin.udc.applied') : '✕';
            if (r.ok) TOAST(T('plugin.udc.deint_title') + ' : ' + v, 'info');
        } catch (e) { if (msg) msg.textContent = '✕ ' + e.message; }
        if (sel) delete sel.dataset.dirty;
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
        refresh();
    }

    async function setRate(fps) {
        const msg = q('.udc-deint-msg');
        if (!fps) return;
        try {
            const r = await api('/params', { fps: fps, scan: 'p' });
            if (msg) msg.textContent = r.ok ? '✓ ' + T('plugin.udc.applied') : '✕';
        } catch (e) { if (msg) msg.textContent = '✕ ' + e.message; }
        setTimeout(() => { if (msg) msg.textContent = ''; }, 3000);
        refresh();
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
        renderDeint(st);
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
            if (r.ok) { if (msg) msg.textContent = T('plugin.udc.fmt_applied', '✓ format appliqué'); TOAST(T('plugin.udc.fmt_applied_toast', 'Format de sortie appliqué'), 'info'); }
            else { if (msg) msg.textContent = T('plugin.udc.err_short', '✕ erreur'); }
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
                if (gMsg) gMsg.textContent = enabled ? T('plugin.udc.genlock_on', '✓ genlock activé') : T('plugin.udc.genlock_off', '✓ genlock désactivé');
                TOAST(enabled ? T('plugin.udc.genlock_on_toast', 'Genlock activé') : T('plugin.udc.genlock_off_toast', 'Genlock désactivé'), 'info');
            } else {
                if (gMsg) gMsg.textContent = T('plugin.udc.err_short', '✕ erreur');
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
            // Fragment statique : traduit AVANT le premier rendu (le panneau charge ses formats
            // ensuite, l'utilisateur voit donc l'en-tête pendant ce temps).
            if (window.t) el.querySelectorAll('[data-i18n]').forEach(n => {
                const v = window.t(n.dataset.i18n);
                if (v && v !== n.dataset.i18n) n.textContent = v;
            });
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
