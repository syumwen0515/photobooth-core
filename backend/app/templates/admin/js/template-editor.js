    // ═══════════════════════════════════════════════
    // 模板編輯器：拖曳／縮放相片框、吸附對齊、對齊工具、拍攝順序、預覽合成
    // 座標一律以模板原始像素保存，畫面上依縮放比例換算
    // ═══════════════════════════════════════════════
    const TPL_RATIOS = { '4:3': 4 / 3, '3:4': 3 / 4, '1:1': 1, '3:2': 3 / 2, '2:3': 2 / 3 };
    const TPL_ZOOMS = [0.5, 0.75, 1, 1.5, 2, 3];
    const TPL_MIN_SIZE = 20;
    const TPL_SNAP_PX = 7;  // 螢幕像素
    const TPL_TAP_PX = 8;   // 手指移動小於這個距離算點一下
    const TPL_UNDO_MAX = 100;
    const TPL_NUDGE_MS = 800;  // 連續按方向鍵算同一步
    const _ed = {
        tpl: null, slots: [], sel: [], share: 'each', order: [], ratios: new Map(),
        zoom: 1, fit: 1, snap: true, preview: false, alpha: null, imgUrl: null,
        saved: '', drag: null, tap: null, multi: false, guides: [], samples: null,
        undo: [], redo: [], current: '', nudgedAt: 0,
    };

    function _edMaxSlots() { return 12; }
    function _edSlot(id) { return _ed.slots.find(s => s.slot_id === id); }
    function _edScale() { return _ed.fit * _ed.zoom; }
    function _edVisible() { return !document.getElementById('templateEditorCard').classList.contains('hidden'); }

    // 與後端 template_service.group_rows 相同：垂直方向重疊超過一半的框視為同一列
    function _groupRows(slots) {
        const rows = [], spans = [];
        slots.slice().sort((a, b) => a.y - b.y || a.x - b.x).forEach(slot => {
            const top = slot.y, bottom = slot.y + slot.height;
            const i = spans.findIndex(([rt, rb]) => (Math.min(bottom, rb) - Math.max(top, rt)) * 2 > Math.min(bottom - top, rb - rt));
            if (i >= 0) { rows[i].push(slot); spans[i] = [Math.min(top, spans[i][0]), Math.max(bottom, spans[i][1])]; }
            else { rows.push([slot]); spans.push([top, bottom]); }
        });
        return rows.map(r => r.sort((a, b) => a.x - b.x));
    }

    function _groupKey(group) { return group.map(s => s.slot_id).sort((a, b) => a - b).join(','); }

    // 依目前的共用方式分組，並盡量保留使用者排好的拍攝順序；新的組排在最後（由上而下）
    function _edGroups() {
        const groups = _ed.share === 'rows' ? _groupRows(_ed.slots) : _ed.slots.map(s => [s]);
        // 舊順序裡的每一組，對應到現在與它共用最多框的那一組（例如同一列多了一個框，仍排在原位）
        const remaining = groups.slice();
        const ordered = [];
        _ed.order.forEach(key => {
            const ids = key.split(',').map(Number);
            let best = -1, bestShared = 0;
            remaining.forEach((g, i) => {
                const shared = g.filter(s => ids.includes(s.slot_id)).length;
                if (shared > bestShared) { best = i; bestShared = shared; }
            });
            if (best >= 0) ordered.push(remaining.splice(best, 1)[0]);
        });
        remaining.sort((a, b) => Math.min(...a.map(s => s.y)) - Math.min(...b.map(s => s.y)) || Math.min(...a.map(s => s.x)) - Math.min(...b.map(s => s.x)));
        const result = ordered.concat(remaining);
        _ed.order = result.map(_groupKey);
        return result;
    }

    function _edInitialOrder() {
        const groups = _ed.share === 'rows' ? _groupRows(_ed.slots) : _ed.slots.map(s => [s]);
        const rank = s => (Number.isInteger(s.photo) ? s.photo : s.slot_id);
        _ed.order = groups
            .sort((a, b) => Math.min(...a.map(rank)) - Math.min(...b.map(rank)) || Math.min(...a.map(s => s.slot_id)) - Math.min(...b.map(s => s.slot_id)))
            .map(_groupKey);
    }

    function _inferRatio(slot) {
        for (const [key, r] of Object.entries(TPL_RATIOS)) {
            if (Math.abs(slot.width / r - slot.height) <= 1.5) return key;
        }
        return 'free';
    }

    function _edSerialize() {
        const photoOf = new Map();
        _edGroups().forEach((g, i) => g.forEach(s => photoOf.set(s.slot_id, i + 1)));
        return {
            name: document.getElementById('tplEdName').value.trim(),
            mirror_rows: _ed.share === 'rows',
            slots: _ed.slots.slice().sort((a, b) => a.slot_id - b.slot_id).map(s => ({
                slot_id: s.slot_id, x: s.x, y: s.y, width: s.width, height: s.height,
                layer: s.layer === 'over' ? 'over' : 'under', photo: photoOf.get(s.slot_id),
            })),
        };
    }

    // ── 復原／重做：每一步保存整份編輯狀態（最多 12 個框，資料很小）──
    function _edSnapshot() {
        _edGroups();  // 先整理好拍攝順序，同樣的內容才會得到同樣的結果
        return JSON.stringify({
            name: document.getElementById('tplEdName').value, slots: _ed.slots, share: _ed.share,
            order: _ed.order, ratios: [..._ed.ratios],
        });
    }

    function _edResetHistory() {
        Object.assign(_ed, { undo: [], redo: [], current: _edSnapshot(), nudgedAt: 0 });
    }

    function _edCommit(nudge = false) {
        const next = _edSnapshot();
        if (next === _ed.current) return;
        const sameStep = nudge && Date.now() - _ed.nudgedAt < TPL_NUDGE_MS;
        if (!sameStep) _ed.undo = _ed.undo.concat(_ed.current).slice(-TPL_UNDO_MAX);
        _ed.nudgedAt = nudge ? Date.now() : 0;
        _ed.redo = [];
        _ed.current = next;
    }

    function _edStepHistory(from, to) {
        if (_ed.drag || !_ed[from].length) return;
        _ed[to].push(_ed.current);
        _ed.current = _ed[from].pop();
        const state = JSON.parse(_ed.current);
        document.getElementById('tplEdName').value = state.name;
        Object.assign(_ed, { slots: state.slots, share: state.share, order: state.order, ratios: new Map(state.ratios), nudgedAt: 0 });
        _ed.sel = _ed.sel.filter(id => _edSlot(id));
        renderEditor();
        _edUpdateDirty();
    }

    function _edChangeCount() {
        if (!_ed.tpl) return 0;
        const now = _edSerialize();
        const before = JSON.parse(_ed.saved);
        let n = now.name !== before.name ? 1 : 0;
        if (now.mirror_rows !== before.mirror_rows) n++;
        const ids = new Set([...now.slots, ...before.slots].map(s => s.slot_id));
        ids.forEach(id => {
            const a = now.slots.find(s => s.slot_id === id), b = before.slots.find(s => s.slot_id === id);
            if (JSON.stringify(a) !== JSON.stringify(b)) n++;
        });
        return n;
    }

    function _edUpdateDirty() {
        const n = _edChangeCount();
        const card = document.getElementById('templateEditorCard');
        const row = document.getElementById('tplEdActions');
        if (n) { card.dataset.dirty = 'true'; row.dataset.unsaved = t('unsaved.count', n); }
        else { delete card.dataset.dirty; delete row.dataset.unsaved; }
    }

    async function openTemplateEditor(id) {
        if (_ed.tpl && _ed.tpl.id !== id && document.getElementById('templateEditorCard').dataset.dirty === 'true') {
            if (!await confirmDiscard()) return;
        }
        let tpl = _tplList.items.find(item => item.id === id);
        if (!tpl) {
            await loadTemplates();
            tpl = _tplList.items.find(item => item.id === id);
            if (!tpl) return;
        }
        _ed.tpl = JSON.parse(JSON.stringify(tpl));
        _ed.slots = _ed.tpl.slots.map(s => ({ ...s, layer: s.layer === 'over' ? 'over' : 'under' }));
        _ed.share = _ed.tpl.mirror_rows ? 'rows' : 'each';
        _edInitialOrder();
        _ed.ratios = new Map(_ed.slots.map(s => [s.slot_id, _inferRatio(s)]));
        _ed.sel = [];
        _ed.zoom = 1;
        _ed.preview = false;
        _ed.alpha = null;
        document.getElementById('tplEdName').value = _ed.tpl.name;
        _ed.saved = JSON.stringify(_edSerialize());
        _ed.tap = null;
        _ed.multi = false;
        _edResetHistory();
        document.getElementById('selfieCard').classList.add('hidden');
        document.getElementById('templatesCard').classList.add('hidden');
        document.getElementById('templateEditorCard').classList.remove('hidden');
        renderPageHeader();
        window.scrollTo(0, 0);
        await _edLoadImage();
        _edFit();
        renderEditor();
        _edUpdateDirty();
    }

    async function _edLoadImage() {
        if (_ed.imgUrl) URL.revokeObjectURL(_ed.imgUrl);
        _ed.imgUrl = null;
        const img = document.getElementById('tplEdImg');
        try {
            _ed.imgUrl = await _loadTemplateBlobUrl(_ed.tpl);
            img.src = _ed.imgUrl;
            await img.decode().catch(() => {});
            _ed.alpha = _edAlphaMap(img);
        } catch (_) {
            showToast(t('tpled.loadFail'), 'error');
        }
    }

    // 縮小取樣模板的 Alpha，用來判斷相片框是否落在透明處
    function _edAlphaMap(img) {
        try {
            const max = 600;
            const k = Math.min(1, max / Math.max(img.naturalWidth, img.naturalHeight));
            const w = Math.max(1, Math.round(img.naturalWidth * k)), h = Math.max(1, Math.round(img.naturalHeight * k));
            const c = document.createElement('canvas');
            c.width = w; c.height = h;
            const ctx = c.getContext('2d', { willReadFrequently: true });
            ctx.drawImage(img, 0, 0, w, h);
            return { w, h, data: ctx.getImageData(0, 0, w, h).data };
        } catch (_) { return null; }
    }

    function _edTransparentFraction(rect) {
        const a = _ed.alpha;
        if (!a) return 1;
        const W = _ed.tpl.width, H = _ed.tpl.height;
        let clear = 0, total = 0;
        const steps = 24;
        for (let i = 0; i < steps; i++) {
            for (let j = 0; j < steps; j++) {
                const x = Math.min(a.w - 1, Math.floor((rect.x + (i + 0.5) * rect.width / steps) / W * a.w));
                const y = Math.min(a.h - 1, Math.floor((rect.y + (j + 0.5) * rect.height / steps) / H * a.h));
                total++;
                if (a.data[(y * a.w + x) * 4 + 3] <= 10) clear++;
            }
        }
        return clear / total;
    }

    function closeTemplateEditor() {
        _ed.tpl = null;
        _ed.drag = null;
        if (_ed.imgUrl) URL.revokeObjectURL(_ed.imgUrl);
        _ed.imgUrl = null;
        document.getElementById('tplEdImg').removeAttribute('src');
        const card = document.getElementById('templateEditorCard');
        delete card.dataset.dirty;
        delete document.getElementById('tplEdActions').dataset.unsaved;
        card.classList.add('hidden');
        document.getElementById('selfieCard').classList.remove('hidden');
        document.getElementById('templatesCard').classList.remove('hidden');
        renderPageHeader();
        loadTemplates();
    }

    async function _edRequestClose() {
        if (document.getElementById('templateEditorCard').dataset.dirty === 'true'
            && !await confirmDiscard()) return;
        closeTemplateEditor();
    }

    function _edFit() {
        const stage = document.getElementById('tplEdStage');
        const style = getComputedStyle(stage);
        const padX = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
        const padY = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
        const availW = Math.max(120, stage.clientWidth - padX);
        const availH = Math.max(200, Math.min(window.innerHeight * 0.7, 900) - padY);
        _ed.fit = Math.min(availW / _ed.tpl.width, availH / _ed.tpl.height);
    }

    function _sampleImages() {
        if (_ed.samples) return _ed.samples;
        const palette = [['#f6c9aa', '#7f98c8'], ['#b6dcc8', '#567095'], ['#f0bdd2', '#76608f'], ['#f6e2b0', '#c47a5a']];
        _ed.samples = palette.map(([top, bottom]) => {
            const c = document.createElement('canvas');
            c.width = 480; c.height = 360;
            const ctx = c.getContext('2d');
            const g = ctx.createLinearGradient(0, 0, 0, 360);
            g.addColorStop(0, top); g.addColorStop(1, bottom);
            ctx.fillStyle = g; ctx.fillRect(0, 0, 480, 360);
            ctx.fillStyle = 'rgba(55,50,65,0.9)';
            [175, 305].forEach(cx => {
                ctx.beginPath(); ctx.arc(cx, 130, 42, 0, Math.PI * 2); ctx.fill();
                ctx.beginPath(); ctx.roundRect(cx - 70, 180, 140, 220, 36); ctx.fill();
            });
            return c.toDataURL('image/jpeg', 0.85);
        });
        return _ed.samples;
    }

    function renderEditor() {
        if (!_ed.tpl) return;
        const s = _edScale();
        const W = _ed.tpl.width, H = _ed.tpl.height;
        const canvas = document.getElementById('tplEdCanvas');
        canvas.style.width = `${W * s}px`;
        canvas.style.height = `${H * s}px`;
        canvas.classList.toggle('previewing', _ed.preview);
        canvas.querySelectorAll('.tpl-ed-slot, .tpl-ed-photo, .tpl-ed-handle, .tpl-ed-guide, .tpl-ed-dim').forEach(el => el.remove());
        const groups = _edGroups();
        const numberOf = new Map();
        groups.forEach((g, i) => g.forEach(slot => numberOf.set(slot.slot_id, i)));
        const place = (el, x, y, w, h) => {
            el.style.left = `${x * s}px`; el.style.top = `${y * s}px`;
            el.style.width = `${w * s}px`; el.style.height = `${h * s}px`;
        };

        if (_ed.preview) {
            const samples = _sampleImages();
            _ed.slots.forEach(slot => {
                const photo = document.createElement('img');
                photo.className = 'tpl-ed-photo' + (slot.layer === 'over' ? ' over' : '');
                photo.alt = '';
                photo.src = samples[(numberOf.get(slot.slot_id) || 0) % samples.length];
                place(photo, slot.x, slot.y, slot.width, slot.height);
                canvas.appendChild(photo);
            });
        }

        _ed.slots.forEach(slot => {
            const el = document.createElement('div');
            const selected = _ed.sel.includes(slot.slot_id);
            el.className = 'tpl-ed-slot' + (selected ? ' sel' : '') + (slot.layer === 'over' ? ' over' : '');
            el.dataset.slot = slot.slot_id;
            place(el, slot.x, slot.y, slot.width, slot.height);
            const num = document.createElement('span');
            num.className = 'tpl-ed-num';
            num.textContent = numberOf.get(slot.slot_id) + 1;  // 第幾張照片；共用照片的框數字相同
            el.appendChild(num);
            if (slot.layer === 'over' && !_ed.preview) {
                const tag = document.createElement('span');
                tag.className = 'tpl-ed-tag';
                tag.textContent = t('tpled.layerTag');
                el.appendChild(tag);
            }
            canvas.appendChild(el);
        });

        if (_ed.sel.length === 1) {
            const slot = _edSlot(_ed.sel[0]);
            const L = slot.x * s, T = slot.y * s, R = (slot.x + slot.width) * s, B = (slot.y + slot.height) * s;
            const pts = { nw: [L, T], n: [(L + R) / 2, T], ne: [R, T], e: [R, (T + B) / 2], se: [R, B], s: [(L + R) / 2, B], sw: [L, B], w: [L, (T + B) / 2] };
            Object.entries(pts).forEach(([h, [x, y]]) => {
                const handle = document.createElement('div');
                handle.className = 'tpl-ed-handle';
                handle.dataset.h = h;
                handle.style.left = `${x}px`;
                handle.style.top = `${y}px`;
                canvas.appendChild(handle);
            });
            if (_ed.drag) {
                const dim = document.createElement('div');
                dim.className = 'tpl-ed-dim';
                dim.textContent = `${slot.width} × ${slot.height}`;
                dim.style.left = `${(L + R) / 2}px`;
                dim.style.top = `${Math.min(B + 8, H * s - 20)}px`;
                canvas.appendChild(dim);
            }
        }
        _ed.guides.forEach(g => {
            const line = document.createElement('div');
            line.className = 'tpl-ed-guide';
            if (g.axis === 'x') { line.style.left = `${g.at * s - 0.5}px`; line.style.top = '0'; line.style.width = '1px'; line.style.height = `${H * s}px`; }
            else { line.style.top = `${g.at * s - 0.5}px`; line.style.left = '0'; line.style.height = '1px'; line.style.width = `${W * s}px`; }
            canvas.appendChild(line);
        });

        document.getElementById('tplEdMeta').textContent = t('tpled.meta', W, H, _ed.slots.length, _edMaxSlots());
        document.getElementById('tplEdZoom').textContent = `${Math.round(_ed.zoom * 100)}%`;
        document.getElementById('tplEdSnap').setAttribute('aria-pressed', String(_ed.snap));
        document.getElementById('tplEdPreview').setAttribute('aria-pressed', String(_ed.preview));
        document.getElementById('tplEdMultiBtn').setAttribute('aria-pressed', String(_ed.multi));
        document.querySelector('[data-ed-action="undo"]').disabled = !_ed.undo.length;
        document.querySelector('[data-ed-action="redo"]').disabled = !_ed.redo.length;
        document.querySelectorAll('#templateEditorCard [data-needs]').forEach(btn => {
            const need = Number(btn.dataset.needs);
            btn.disabled = _ed.sel.length < need;
        });
        document.querySelector('[data-ed-action="add"]').disabled = _ed.slots.length >= _edMaxSlots();
        _edRenderSide(groups);
    }

    function _edRenderSide(groups) {
        const one = _ed.sel.length === 1 ? _edSlot(_ed.sel[0]) : null;
        document.getElementById('tplEdNoSel').classList.toggle('hidden', _ed.sel.length > 0);
        const multi = document.getElementById('tplEdMulti');
        multi.classList.toggle('hidden', _ed.sel.length < 2);
        multi.textContent = _ed.sel.length > 1 ? t('tpled.multi', _ed.sel.length) : '';
        document.getElementById('tplEdProps').classList.toggle('hidden', !one);
        if (one) {
            document.getElementById('tplEdPropsTitle').textContent = t('tpled.slotTitle', groups.findIndex(g => g.includes(one)) + 1);
            document.querySelectorAll('#tplEdProps [data-prop]').forEach(input => {
                if (!input.dataset.typing) input.value = one[input.dataset.prop];
                input.max = input.dataset.prop === 'x' || input.dataset.prop === 'width' ? _ed.tpl.width : _ed.tpl.height;
            });
            const ratio = _ed.ratios.get(one.slot_id) || 'free';
            document.querySelectorAll('#tplEdRatio [data-ratio]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.ratio === ratio)));
            document.querySelectorAll('#tplEdLayer [data-layer]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.layer === one.layer)));
            document.getElementById('tplEdLayerWarn').classList.toggle('hidden', one.layer === 'over' || _edTransparentFraction(one) >= 0.6);
        }
        document.getElementById('tplEdOrderTitle').textContent = t('tpled.orderTitle', groups.length);
        document.querySelectorAll('#tplEdShare [data-share]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.share === _ed.share)));
        const list = document.getElementById('tplEdOrder');
        list.replaceChildren(...groups.map((g, i) => {
            const li = document.createElement('li');
            const ids = g.map(s => s.slot_id).sort((a, b) => a - b);
            if (ids.some(id => _ed.sel.includes(id))) li.classList.add('sel');
            const label = document.createElement('span');
            label.textContent = ids.length > 1 ? t('tpled.orderItemShared', i + 1, ids.length) : t('tpled.orderItem', i + 1);
            const up = document.createElement('button');
            up.type = 'button'; up.textContent = '↑'; up.disabled = i === 0;
            up.setAttribute('aria-label', t('tpled.moveUp'));
            const down = document.createElement('button');
            down.type = 'button'; down.textContent = '↓'; down.disabled = i === groups.length - 1;
            down.setAttribute('aria-label', t('tpled.moveDown'));
            const move = delta => e => {
                e.stopPropagation();
                const order = _ed.order.slice();
                [order[i], order[i + delta]] = [order[i + delta], order[i]];
                _ed.order = order;
                _edChanged();
            };
            up.addEventListener('click', move(-1));
            down.addEventListener('click', move(1));
            li.addEventListener('click', () => { _ed.sel = ids.slice(); renderEditor(); });
            li.append(label, up, down);
            return li;
        }));
    }

    function _edChanged({ nudge = false } = {}) {
        _edCommit(nudge);
        renderEditor();
        _edUpdateDirty();
    }

    function _clampRect(r) {
        const W = _ed.tpl.width, H = _ed.tpl.height;
        r.width = Math.max(1, Math.min(Math.round(r.width), W));
        r.height = Math.max(1, Math.min(Math.round(r.height), H));
        r.x = Math.max(0, Math.min(Math.round(r.x), W - r.width));
        r.y = Math.max(0, Math.min(Math.round(r.y), H - r.height));
        return r;
    }

    // 吸附目標：模板邊緣與中線、其他（未在拖曳中的）相片框的邊與中線
    function _snapTargets(axis, exclude) {
        const size = axis === 'x' ? _ed.tpl.width : _ed.tpl.height;
        const out = [0, size / 2, size];
        _ed.slots.forEach(s => {
            if (exclude.includes(s.slot_id)) return;
            const a = axis === 'x' ? s.x : s.y, len = axis === 'x' ? s.width : s.height;
            out.push(a, a + len / 2, a + len);
        });
        return out;
    }

    // 回傳 { delta, at }：讓 edges 其中之一對齊最近的目標所需的位移
    function _bestSnap(edges, targets) {
        const limit = TPL_SNAP_PX / _edScale();
        let best = null;
        edges.forEach(e => targets.forEach(tg => {
            const d = tg - e;
            if (Math.abs(d) <= limit && (!best || Math.abs(d) < Math.abs(best.delta))) best = { delta: d, at: tg };
        }));
        return best;
    }

    function _edPointerDown(e) {
        if (!_ed.tpl || e.button > 0) return;
        // 正在打的數字先套用到原本的框，才換選取
        if (document.activeElement.matches('#templateEditorCard input')) document.activeElement.blur();
        const canvas = document.getElementById('tplEdCanvas');
        const handle = e.target.closest('.tpl-ed-handle');
        const slotEl = e.target.closest('.tpl-ed-slot');
        const id = slotEl && !handle ? Number(slotEl.dataset.slot) : null;
        const selected = _ed.sel.includes(id);
        const adding = e.shiftKey || _ed.multi;
        // 觸控按在空白處或還沒選取的框：可能是要捲動頁面，等手指放開而且沒有移動才算點選
        if (!handle && !selected && (e.pointerType !== 'mouse' || id === null)) {
            _ed.tap = { id, adding, x: e.clientX, y: e.clientY };
            return;
        }
        e.preventDefault();
        if (!handle) {
            if (!selected) _ed.sel = adding ? _ed.sel.concat(id) : [id];
            _ed.drag = { mode: 'move', primary: id, moved: false, deselect: adding && selected, startX: e.clientX, startY: e.clientY,
                start: new Map(_ed.sel.map(sid => [sid, { ..._edSlot(sid) }])) };
        } else {
            const slot = _edSlot(_ed.sel[0]);
            _ed.drag = { mode: 'resize', h: handle.dataset.h, startX: e.clientX, startY: e.clientY, start: { ...slot }, id: slot.slot_id };
        }
        canvas.setPointerCapture(e.pointerId);
        renderEditor();
    }

    function _edPointerMove(e) {
        const drag = _ed.drag;
        if (!drag) return;
        e.preventDefault();
        const s = _edScale();
        // 點一下時的輕微晃動不算拖曳
        if (!drag.moved && Math.hypot(e.clientX - drag.startX, e.clientY - drag.startY) < (e.pointerType === 'mouse' ? 1 : TPL_TAP_PX)) return;
        drag.moved = true;
        const dx = (e.clientX - drag.startX) / s, dy = (e.clientY - drag.startY) / s;
        const W = _ed.tpl.width, H = _ed.tpl.height;
        _ed.guides = [];
        if (drag.mode === 'move') {
            const ids = [...drag.start.keys()];
            const p = drag.start.get(drag.primary);
            let mx = dx, my = dy;
            if (_ed.snap && !e.altKey) {
                const sx = _bestSnap([p.x + mx, p.x + mx + p.width / 2, p.x + mx + p.width], _snapTargets('x', ids));
                const sy = _bestSnap([p.y + my, p.y + my + p.height / 2, p.y + my + p.height], _snapTargets('y', ids));
                if (sx) { mx += sx.delta; _ed.guides.push({ axis: 'x', at: sx.at }); }
                if (sy) { my += sy.delta; _ed.guides.push({ axis: 'y', at: sy.at }); }
            }
            // 整組一起移動，不超出模板
            const starts = [...drag.start.values()];
            mx = Math.max(-Math.min(...starts.map(r => r.x)), Math.min(mx, W - Math.max(...starts.map(r => r.x + r.width))));
            my = Math.max(-Math.min(...starts.map(r => r.y)), Math.min(my, H - Math.max(...starts.map(r => r.y + r.height))));
            drag.start.forEach((r, id) => {
                const slot = _edSlot(id);
                slot.x = Math.round(r.x + mx);
                slot.y = Math.round(r.y + my);
            });
        } else {
            const r = drag.start, h = drag.h;
            let left = r.x, top = r.y, right = r.x + r.width, bottom = r.y + r.height;
            if (h.includes('w')) left += dx;
            if (h.includes('e')) right += dx;
            if (h.includes('n')) top += dy;
            if (h.includes('s')) bottom += dy;
            if (_ed.snap && !e.altKey) {
                const tx = _snapTargets('x', [drag.id]), ty = _snapTargets('y', [drag.id]);
                if (h.includes('w')) { const sn = _bestSnap([left], tx); if (sn) { left += sn.delta; _ed.guides.push({ axis: 'x', at: sn.at }); } }
                if (h.includes('e')) { const sn = _bestSnap([right], tx); if (sn) { right += sn.delta; _ed.guides.push({ axis: 'x', at: sn.at }); } }
                if (h.includes('n')) { const sn = _bestSnap([top], ty); if (sn) { top += sn.delta; _ed.guides.push({ axis: 'y', at: sn.at }); } }
                if (h.includes('s')) { const sn = _bestSnap([bottom], ty); if (sn) { bottom += sn.delta; _ed.guides.push({ axis: 'y', at: sn.at }); } }
            }
            left = Math.max(0, Math.min(left, right - TPL_MIN_SIZE));
            top = Math.max(0, Math.min(top, bottom - TPL_MIN_SIZE));
            right = Math.min(W, Math.max(right, left + TPL_MIN_SIZE));
            bottom = Math.min(H, Math.max(bottom, top + TPL_MIN_SIZE));
            const ratio = TPL_RATIOS[_ed.ratios.get(drag.id)];
            if (ratio) {
                // 鎖定比例：角落以寬為準、上下邊以高為準，固定對角／對邊
                let w = right - left, hgt = bottom - top;
                if (h === 'n' || h === 's') w = hgt * ratio; else hgt = w / ratio;
                if (hgt > H) { hgt = H; w = hgt * ratio; }
                if (w > W) { w = W; hgt = w / ratio; }
                if (h === 'n' || h === 's') { const cx = (r.x + r.width / 2); left = cx - w / 2; right = cx + w / 2; }
                if (h === 'e' || h === 'w') { const cy = (r.y + r.height / 2); top = cy - hgt / 2; bottom = cy + hgt / 2; }
                if (h.includes('w')) left = right - w; else if (h.includes('e')) right = left + w;
                if (h.includes('n')) top = bottom - hgt; else if (h.includes('s')) bottom = top + hgt;
                _ed.guides = [];
            }
            const slot = _edSlot(drag.id);
            Object.assign(slot, _clampRect({ x: left, y: top, width: right - left, height: bottom - top }));
        }
        renderEditor();
    }

    function _edPointerUp(e) {
        const { drag, tap } = _ed;
        _ed.tap = null;
        if (tap && e.type === 'pointerup' && Math.hypot(e.clientX - tap.x, e.clientY - tap.y) < TPL_TAP_PX) {
            if (tap.id !== null) _ed.sel = tap.adding ? _ed.sel.concat(tap.id) : [tap.id];
            else if (!tap.adding) _ed.sel = [];
            renderEditor();
            return;
        }
        if (!drag) return;
        if (drag.deselect && !drag.moved) _ed.sel = _ed.sel.filter(id => id !== drag.primary);
        _ed.drag = null;
        _ed.guides = [];
        _edChanged();
    }

    function _edAdd() {
        if (_ed.slots.length >= _edMaxSlots()) { showToast(t('tpled.maxSlots', _edMaxSlots()), 'error'); return; }
        const W = _ed.tpl.width, H = _ed.tpl.height;
        let width = Math.round(W * 0.4), height = Math.round(width * 3 / 4);
        if (height > H * 0.8) { height = Math.round(H * 0.4); width = Math.round(height * 4 / 3); }
        const offset = Math.round(Math.min(W, H) * 0.03) * (_ed.slots.length % 5);
        const rect = _clampRect({ x: (W - width) / 2 + offset, y: (H - height) / 2 + offset, width, height });
        const id = Math.max(0, ..._ed.slots.map(s => s.slot_id)) + 1;
        const layer = _edTransparentFraction(rect) >= 0.9 ? 'under' : 'over';
        _ed.slots.push({ slot_id: id, ...rect, layer });
        _ed.ratios.set(id, '4:3');
        _ed.sel = [id];
        _edChanged();
    }

    function _edDuplicate() {
        const room = _edMaxSlots() - _ed.slots.length;
        if (room < _ed.sel.length) { showToast(t('tpled.maxSlots', _edMaxSlots()), 'error'); return; }
        let next = Math.max(0, ..._ed.slots.map(s => s.slot_id)) + 1;
        const shift = Math.round(Math.min(_ed.tpl.width, _ed.tpl.height) * 0.03);
        const created = _ed.sel.map(id => {
            const src = _edSlot(id);
            const copy = { ...src, ..._clampRect({ x: src.x + shift, y: src.y + shift, width: src.width, height: src.height }), slot_id: next++ };
            delete copy.photo;
            _ed.ratios.set(copy.slot_id, _ed.ratios.get(id) || 'free');
            return copy;
        });
        _ed.slots.push(...created);
        _ed.sel = created.map(s => s.slot_id);
        _edChanged();
    }

    // 刪除後把編號重新排成 1..N（保留原本的先後），拍攝順序跟著換算
    function _edRemove() {
        if (!_ed.sel.length) return;
        const groupsBefore = _edGroups().map(g => g.map(s => s.slot_id));
        _ed.slots = _ed.slots.filter(s => !_ed.sel.includes(s.slot_id));
        const remap = new Map();
        _ed.slots.sort((a, b) => a.slot_id - b.slot_id).forEach((s, i) => remap.set(s.slot_id, i + 1));
        const ratios = new Map();
        _ed.slots.forEach(s => { ratios.set(remap.get(s.slot_id), _ed.ratios.get(s.slot_id) || 'free'); s.slot_id = remap.get(s.slot_id); });
        _ed.ratios = ratios;
        _ed.order = groupsBefore
            .map(ids => ids.filter(id => remap.has(id)).map(id => remap.get(id)))
            .filter(ids => ids.length)
            .map(ids => ids.sort((a, b) => a - b).join(','));
        _ed.sel = [];
        _edChanged();
    }

    function _edAlign(kind) {
        const sel = _ed.sel.map(_edSlot);
        if (!sel.length) return;
        const box = sel.length === 1
            ? { x: 0, y: 0, r: _ed.tpl.width, b: _ed.tpl.height }
            : { x: Math.min(...sel.map(s => s.x)), y: Math.min(...sel.map(s => s.y)), r: Math.max(...sel.map(s => s.x + s.width)), b: Math.max(...sel.map(s => s.y + s.height)) };
        sel.forEach(s => {
            if (kind === 'align-left') s.x = box.x;
            if (kind === 'align-right') s.x = box.r - s.width;
            if (kind === 'align-hcenter') s.x = Math.round((box.x + box.r - s.width) / 2);
            if (kind === 'align-top') s.y = box.y;
            if (kind === 'align-bottom') s.y = box.b - s.height;
            if (kind === 'align-vcenter') s.y = Math.round((box.y + box.b - s.height) / 2);
            Object.assign(s, _clampRect({ x: s.x, y: s.y, width: s.width, height: s.height }));
        });
        _edChanged();
    }

    // 平均分佈：沿著分得比較開的方向，讓相鄰框的間距相等
    function _edDistribute() {
        const sel = _ed.sel.map(_edSlot);
        if (sel.length < 3) return;
        const cx = sel.map(s => s.x + s.width / 2), cy = sel.map(s => s.y + s.height / 2);
        const horizontal = Math.max(...cx) - Math.min(...cx) >= Math.max(...cy) - Math.min(...cy);
        const pos = horizontal ? 'x' : 'y', len = horizontal ? 'width' : 'height';
        sel.sort((a, b) => a[pos] - b[pos]);
        const start = sel[0][pos], end = Math.max(...sel.map(s => s[pos] + s[len]));
        const gap = (end - start - sel.reduce((n, s) => n + s[len], 0)) / (sel.length - 1);
        let at = start;
        sel.forEach(s => { s[pos] = Math.round(at); at += s[len] + gap; });
        sel.forEach(s => Object.assign(s, _clampRect({ x: s.x, y: s.y, width: s.width, height: s.height })));
        _edChanged();
    }

    function _edSameSize() {
        const [first, ...rest] = _ed.sel.map(_edSlot);
        if (!rest.length) return;
        rest.forEach(s => {
            Object.assign(s, _clampRect({ x: s.x, y: s.y, width: first.width, height: first.height }));
            _ed.ratios.set(s.slot_id, _ed.ratios.get(first.slot_id) || 'free');
        });
        _edChanged();
    }

    function _edSetRatio(key) {
        const slot = _ed.sel.length === 1 ? _edSlot(_ed.sel[0]) : null;
        if (!slot) return;
        _ed.ratios.set(slot.slot_id, key);
        const r = TPL_RATIOS[key];
        if (r) {
            let w = slot.width, h = Math.round(w / r);
            if (slot.y + h > _ed.tpl.height) { h = _ed.tpl.height - slot.y; w = Math.round(h * r); }
            Object.assign(slot, _clampRect({ x: slot.x, y: slot.y, width: w, height: h }));
        }
        _edChanged();
    }

    function _edSetZoom(dir) {
        const i = TPL_ZOOMS.indexOf(_ed.zoom);
        const next = TPL_ZOOMS[Math.max(0, Math.min(TPL_ZOOMS.length - 1, (i < 0 ? 2 : i) + dir))];
        if (next === _ed.zoom) return;
        _ed.zoom = next;
        renderEditor();
    }

    function _edKeydown(e) {
        if (!_ed.tpl || !_edVisible() || !isPageActive('selfie') || _confirmResolver) return;
        if (e.target.closest('input, textarea, select')) return;
        const key = e.key.toLowerCase();
        if ((e.ctrlKey || e.metaKey) && !e.altKey && (key === 'z' || key === 'y')) {
            e.preventDefault();
            if (key === 'y' || e.shiftKey) _edStepHistory('redo', 'undo'); else _edStepHistory('undo', 'redo');
            return;
        }
        if (!_ed.sel.length) return;
        const step = e.shiftKey ? 10 : 1;
        const moves = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
        if (moves[e.key]) {
            e.preventDefault();
            const [dx, dy] = moves[e.key];
            _ed.sel.map(_edSlot).forEach(s => Object.assign(s, _clampRect({ x: s.x + dx, y: s.y + dy, width: s.width, height: s.height })));
            _edChanged({ nudge: true });
        } else if (e.key === 'Delete' || e.key === 'Backspace') {
            e.preventDefault();
            _edRemove();
        } else if (e.key === 'Escape') {
            _ed.sel = [];
            renderEditor();
        }
    }

    async function _edSave() {
        const body = _edSerialize();
        if (!body.name) { showToast(t('tpl.nameEmpty'), 'error'); document.getElementById('tplEdName').focus(); return false; }
        if (templateNameTooLong(body.name)) { document.getElementById('tplEdName').focus(); return false; }
        if (!body.slots.length) { showToast(t('tpled.needSlot'), 'error'); return false; }
        try {
            const res = await axios.put(`${API_URL}/api/admin/templates/${_ed.tpl.id}`, body);
            Object.assign(_ed.tpl, res.data);
            document.getElementById('tplEdName').value = res.data.name;
            _ed.current = _edSnapshot();  // 伺服器可能整理過名稱
            _ed.saved = JSON.stringify(_edSerialize());
            _edUpdateDirty();
            const idx = _tplList.items.findIndex(item => item.id === res.data.id);
            if (idx >= 0) _tplList.items[idx] = res.data;
            showToast(t('tpled.saved'));
            return true;
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
            return false;
        }
    }

    async function _edReplaceImage(input) {
        const file = input.files[0];
        input.value = '';
        if (!file || !_ed.tpl) return;
        if (document.getElementById('templateEditorCard').dataset.dirty === 'true') {
            if (!await confirmAction(t('tpled.replaceConfirm'), { accept: t('tpled.replaceAccept') })) return;
            if (!await _edSave()) return;
        }
        const form = new FormData();
        form.append('template_id', _ed.tpl.id);
        form.append('file', file);
        try {
            const res = await axios.post(`${API_URL}/api/admin/templates/replace-image`, form);
            const idx = _tplList.items.findIndex(item => item.id === res.data.id);
            if (idx >= 0) _tplList.items[idx] = res.data; else _tplList.items.push(res.data);
            const order = _ed.order;
            await openTemplateEditor(res.data.id);
            _ed.order = order;
            _edResetHistory();
            renderEditor();
            showToast(t('tpled.replaced'));
        } catch (err) {
            showToast(t('tpl.uploadFail') + errorText(err), 'error');
        }
    }

    function initTemplateEditor() {
        const canvas = document.getElementById('tplEdCanvas');
        canvas.addEventListener('pointerdown', _edPointerDown);
        canvas.addEventListener('pointermove', _edPointerMove);
        canvas.addEventListener('pointerup', _edPointerUp);
        canvas.addEventListener('pointercancel', _edPointerUp);
        // 畫布外圍的空白：點一下取消選取（捲動不算，所以用 click）
        document.getElementById('tplEdStage').addEventListener('click', e => {
            if (e.target.id === 'tplEdStage' && _ed.sel.length && !_ed.multi) { _ed.sel = []; renderEditor(); }
        });
        document.addEventListener('keydown', _edKeydown);
        document.querySelector('#templateEditorCard .tpl-ed-tools').addEventListener('click', e => {
            const btn = e.target.closest('[data-ed-action]');
            if (!btn || btn.disabled) return;
            const action = btn.dataset.edAction;
            if (action === 'undo') _edStepHistory('undo', 'redo');
            else if (action === 'redo') _edStepHistory('redo', 'undo');
            else if (action === 'add') _edAdd();
            else if (action === 'duplicate') _edDuplicate();
            else if (action === 'remove') _edRemove();
            else if (action.startsWith('align-')) _edAlign(action);
            else if (action === 'distribute') _edDistribute();
            else if (action === 'same-size') _edSameSize();
            else if (action === 'zoom-in') _edSetZoom(1);
            else if (action === 'zoom-out') _edSetZoom(-1);
        });
        document.getElementById('tplEdSnap').addEventListener('click', () => { _ed.snap = !_ed.snap; renderEditor(); });
        document.getElementById('tplEdMultiBtn').addEventListener('click', () => { _ed.multi = !_ed.multi; renderEditor(); });
        document.getElementById('tplEdPreview').addEventListener('click', () => { _ed.preview = !_ed.preview; renderEditor(); });
        document.getElementById('tplEdRatio').addEventListener('click', e => {
            const b = e.target.closest('[data-ratio]');
            if (b) _edSetRatio(b.dataset.ratio);
        });
        document.getElementById('tplEdLayer').addEventListener('click', e => {
            const b = e.target.closest('[data-layer]');
            if (!b || _ed.sel.length !== 1) return;
            _edSlot(_ed.sel[0]).layer = b.dataset.layer;
            _edChanged();
        });
        document.getElementById('tplEdShare').addEventListener('click', e => {
            const b = e.target.closest('[data-share]');
            if (!b || b.dataset.share === _ed.share) return;
            _ed.share = b.dataset.share;
            _ed.order = [];
            _edChanged();
        });
        document.querySelectorAll('#tplEdProps [data-prop]').forEach(input => {
            // 打字時不動相片框，離開欄位或按 Enter 才套用並檢查範圍；空白或不是數字就恢復原值
            input.addEventListener('input', () => { input.dataset.typing = '1'; });
            input.addEventListener('blur', () => { delete input.dataset.typing; renderEditor(); });
            input.addEventListener('keydown', e => {
                if (e.key === 'Enter') input.dispatchEvent(new Event('change'));
            });
            input.addEventListener('change', () => {
                delete input.dataset.typing;
                const slot = _ed.sel.length === 1 ? _edSlot(_ed.sel[0]) : null;
                const value = Number(input.value);
                if (!slot || input.value === '' || !Number.isFinite(value)) { renderEditor(); return; }
                if (value === slot[input.dataset.prop]) return;
                const next = { x: slot.x, y: slot.y, width: slot.width, height: slot.height, [input.dataset.prop]: value };
                const ratio = TPL_RATIOS[_ed.ratios.get(slot.slot_id)];
                if (ratio && input.dataset.prop === 'width') next.height = next.width / ratio;
                if (ratio && input.dataset.prop === 'height') next.width = next.height * ratio;
                Object.assign(slot, _clampRect(next));
                _edChanged();
            });
        });
        document.getElementById('tplEdName').addEventListener('input', _edUpdateDirty);
        document.getElementById('tplEdName').addEventListener('change', () => _edChanged());
        document.getElementById('tplEdBack').addEventListener('click', _edRequestClose);
        document.getElementById('tplEdCancel').addEventListener('click', _edRequestClose);
        const saveBtn = document.getElementById('tplEdSave');
        saveBtn.addEventListener('click', () => withButtonLoading(saveBtn, 'tpled.save', _edSave));
        document.getElementById('tplEdReplaceFile').addEventListener('change', e => _edReplaceImage(e.target));
        let resizeTimer = null;
        window.addEventListener('resize', () => {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(() => { if (_ed.tpl && _edVisible()) { _edFit(); renderEditor(); } }, 120);
        });
    }

