    // ═══════════════════════════════════════════════
    // 模板列表：卡片（縮圖、改名、編輯、刪除）＋拖放上傳
    // ═══════════════════════════════════════════════
    const _tplList = { items: [], generation: 0, urls: new Set() };

    function _templateImageUrl(tpl) {
        return `${API_URL}/api/admin/templates/${tpl.id}/image?v=${tpl.image_version || 0}`;
    }

    async function _loadTemplateBlobUrl(tpl) {
        const res = await axios.get(_templateImageUrl(tpl), { responseType: 'blob' });
        return URL.createObjectURL(res.data);
    }

    async function loadTemplates() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/templates`);
            _tplList.items = res.data.templates;
            setOverview({ templates: _tplList.items.length });
            renderTemplateList();
            setLoadState('templates', 'ready');
        } catch (_) {
            setLoadState('templates', 'failed');
        }
    }

    function renderTemplateList() {
        const generation = ++_tplList.generation;
        _tplList.urls.forEach(url => URL.revokeObjectURL(url));
        _tplList.urls.clear();
        const list = document.getElementById('templateList');
        document.getElementById('templateCount').textContent = _tplList.items.length ? t('tpl.count', _tplList.items.length) : '';
        list.replaceChildren(..._tplList.items.map(tpl => _buildTemplateItem(tpl, generation)), _buildTemplateDrop());
    }

    function _buildTemplateItem(tpl, generation) {
        const item = document.createElement('div');
        item.className = 'tpl-item';
        item.dataset.id = tpl.id;

        const thumb = document.createElement('button');
        thumb.type = 'button';
        thumb.className = 'tpl-thumb tpl-checker';
        thumb.setAttribute('aria-label', `${t('tpl.edit')} ${tpl.name}`);
        const img = document.createElement('img');
        img.alt = '';
        thumb.appendChild(img);
        thumb.addEventListener('click', () => openTemplateEditor(tpl.id));
        _loadTemplateBlobUrl(tpl).then(url => {
            if (generation !== _tplList.generation) { URL.revokeObjectURL(url); return; }
            _tplList.urls.add(url);
            img.src = url;
        }).catch(() => {});

        const body = document.createElement('div');
        body.className = 'tpl-body';
        const nameRow = document.createElement('div');
        nameRow.className = 'tpl-name-row';
        _renderNameView(nameRow, tpl);

        const meta = document.createElement('div');
        meta.className = 'tpl-meta';
        if (tpl.slots.length) {
            meta.textContent = t('tpl.meta', tpl.width, tpl.height, tpl.slots.length, tpl.photo_count);
        } else {
            meta.classList.add('tpl-warn');
            meta.textContent = t('tpl.noSlots', tpl.width, tpl.height);
        }

        const btns = document.createElement('div');
        btns.className = 'tpl-btns';
        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'btn-primary';
        editBtn.textContent = t('tpl.edit');
        editBtn.addEventListener('click', () => openTemplateEditor(tpl.id));
        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'btn-secondary';
        delBtn.textContent = t('tpl.delete');
        delBtn.addEventListener('click', async () => {
            if (!await confirmAction(t('tpl.deleteConfirm', tpl.name), { accept: t('tpl.deleteAccept'), danger: true })) return;
            try {
                await axios.delete(`${API_URL}/api/admin/templates/${tpl.id}`);
                showToast(t('tpl.deleted', tpl.name));
                loadTemplates();
            } catch (err) {
                showToast(t('err.delFail') + errorText(err), 'error');
            }
        });
        btns.append(editBtn, delBtn);
        body.append(nameRow, meta, btns);
        item.append(thumb, body);
        return item;
    }

    function _renderNameView(row, tpl) {
        const name = document.createElement('span');
        name.className = 'tpl-name';
        name.textContent = tpl.name;
        const pen = document.createElement('button');
        pen.type = 'button';
        pen.className = 'tpl-rename';
        pen.textContent = '✎';
        pen.title = t('tpl.rename');
        pen.setAttribute('aria-label', t('tpl.rename'));
        pen.addEventListener('click', () => _renderNameEdit(row, tpl));
        row.replaceChildren(name, pen);
    }

    const TEMPLATE_NAME_MAX = 40;  // 與 config.py 相同

    function templateNameTooLong(name) {
        const length = Array.from(name).length;
        if (length > TEMPLATE_NAME_MAX) showToast(t('tpl.nameTooLong', length, TEMPLATE_NAME_MAX), 'error');
        return length > TEMPLATE_NAME_MAX;
    }

    function _renderNameEdit(row, tpl) {
        const input = document.createElement('input');
        input.className = 'wa-input';
        input.value = tpl.name;
        input.setAttribute('aria-label', t('tpled.name'));
        const ok = document.createElement('button');
        ok.type = 'button';
        ok.className = 'btn-primary';
        ok.textContent = '✓';
        ok.title = t('tpl.renameSave');
        ok.setAttribute('aria-label', t('tpl.renameSave'));
        const save = async () => {
            const value = input.value.trim();
            if (!value) { showToast(t('tpl.nameEmpty'), 'error'); input.focus(); return; }
            if (templateNameTooLong(value)) { input.focus(); return; }
            if (value === tpl.name) { _renderNameView(row, tpl); return; }
            ok.disabled = true;
            try {
                const res = await axios.put(`${API_URL}/api/admin/templates/${tpl.id}`, { name: value });
                tpl.name = res.data.name;
                showToast(t('tpl.renamed'));
                _renderNameView(row, tpl);
            } catch (err) {
                ok.disabled = false;
                showToast(t('err.saveFail') + errorText(err), 'error');
            }
        };
        ok.addEventListener('click', save);
        input.addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); save(); }
            if (e.key === 'Escape') { e.preventDefault(); _renderNameView(row, tpl); }
        });
        row.replaceChildren(input, ok);
        input.focus();
        input.select();
    }

    function _buildTemplateDrop() {
        const drop = document.createElement('button');
        drop.type = 'button';
        drop.className = 'tpl-drop';
        const plus = document.createElement('b');
        plus.textContent = '＋';
        const title = document.createElement('span');
        title.className = 'tpl-drop-title';
        title.textContent = t('tpl.dropTitle');
        const hint = document.createElement('small');
        hint.textContent = t('tpl.dropHint');
        drop.append(plus, title, hint);
        drop.addEventListener('click', () => document.getElementById('templateUploadFile').click());
        drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('drag-over'); });
        drop.addEventListener('dragleave', () => drop.classList.remove('drag-over'));
        drop.addEventListener('drop', e => {
            e.preventDefault();
            drop.classList.remove('drag-over');
            const file = e.dataTransfer?.files?.[0];
            if (file) uploadTemplateFile(file);
        });
        return drop;
    }

    async function uploadTemplateFile(file) {
        const form = new FormData();
        form.append('file', file);
        try {
            const res = await trackTransfer(axios.post(`${API_URL}/api/admin/templates`, form));
            await loadTemplates();
            if (res.data.slots.length) {
                showToast(t('tpl.uploaded'));
            } else {
                showToast(t('tpl.uploadedNoSlots'));
                openTemplateEditor(res.data.id);
            }
        } catch (err) {
            showToast(t('tpl.uploadFail') + errorText(err), 'error');
        }
    }

    async function uploadTemplate(input) {
        const file = input.files[0];
        input.value = '';
        if (file) await uploadTemplateFile(file);
    }

    function translateTemplateCards() {
        if (_tplList.items.length || document.getElementById('templateList').childElementCount) renderTemplateList();
        if (_ed.tpl) renderEditor();
    }

