    // ═══════════════════════════════════════════════
    // Custom Fonts
    // ═══════════════════════════════════════════════
    async function loadCustomFonts() {
        try {
            const res   = await axios.get(`${API_URL}/api/fonts`);
            const fonts = res.data.fonts || [];
            const listEl   = document.getElementById('customFontList');
            const optgroup = document.getElementById('customFontOptgroup');

            listEl.replaceChildren();
            if (fonts.length === 0) {
                const empty = document.createElement('div');
                empty.className = 'text-xs text-sub font-light';
                empty.textContent = t('fonts.empty');
                listEl.appendChild(empty);
            } else {
                fonts.forEach(f => {
                    const ext = f.filename.split('.').pop().toUpperCase();
                    const row = document.createElement('div');
                    row.className = 'flex items-center justify-between rounded-lg px-3 py-2';
                    row.style.cssText = 'border:1px solid var(--border);';
                    const info = document.createElement('div');
                    info.className = 'flex items-center gap-2';
                    const family = document.createElement('span');
                    family.className = 'text-sm font-light font-name';
                    family.textContent = f.family;
                    const extension = document.createElement('span');
                    extension.className = 'text-xs text-sub font-light';
                    extension.textContent = `.${ext}`;
                    info.append(family, extension);
                    const btn = document.createElement('button');
                    btn.className = 'btn-danger';
                    btn.classList.add('font-delete-btn');
                    btn.textContent = t('accounts.delete');
                    btn.addEventListener('click', () => deleteCustomFont(f.filename, f.family));
                    row.appendChild(info);
                    row.appendChild(btn);
                    listEl.appendChild(row);
                });
            }

            // 重建選項會讓下拉選單跳回第一個字體：記住目前選的（可能還沒儲存）再選回去
            const select = document.getElementById('idxFont');
            const selected = select.value;
            optgroup.replaceChildren(...fonts.map(f => new Option(f.family, f.family)));
            select.value = selected;
            if (select.selectedIndex === -1) {
                // 選用中的字型剛被刪除：改用預設字體，並提示尚未儲存
                select.selectedIndex = 0;
                select.dispatchEvent(new Event('change'));
            }
            setLoadState('fonts', 'ready');
        } catch (_) {
            setLoadState('fonts', 'failed');
        }
    }

    async function uploadFont(input) {
        const files = Array.from(input.files);
        if (!files.length) return;
        const label  = document.getElementById('fontUploadLabel');
        const formData = new FormData();
        files.forEach(f => formData.append('files', f));
        label.style.pointerEvents = 'none';
        label.style.opacity = '0.6';
        try {
            const res = await trackTransfer(axios.post(`${API_URL}/api/admin/fonts`, formData, {
                headers: { 'Content-Type': 'multipart/form-data' }
            }));
            await loadCustomFonts();
            const n = res.data.uploaded?.length ?? 0;
            if (res.data.errors?.length) {
                const errList = res.data.errors.map(e => `${e.filename}: ${e.error}`).join('\n');
                showToast(t('fonts.partial') + errList, 'error');
            } else {
                showToast(t('fonts.uploaded', n));
            }
        } catch (err) {
            showToast(t('err.uploadFail') + errorText(err), 'error');
        } finally {
            label.style.pointerEvents = '';
            label.style.opacity = '';
            input.value = '';
        }
    }

    async function deleteCustomFont(filename, family) {
        if (!await confirmAction(t('confirm.deleteFont', family), { accept: t('fonts.deleteAccept'), danger: true })) return;
        try {
            await axios.delete(`${API_URL}/api/admin/fonts/${encodeURIComponent(filename)}`);
            showToast(t('fonts.deleted', family));
            await loadCustomFonts();
        } catch (err) {
            showToast(t('err.delFail') + errorText(err), 'error');
        }
    }

