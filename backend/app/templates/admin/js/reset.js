    // ═══════════════════════════════════════════════
    // System Reset
    // ═══════════════════════════════════════════════
    function _keptCopyText(entry) {
        return _fill('restore.previousItem', {
            time: _fmtTime(entry.modified_at), count: entry.file_count,
            size: _formatBytes(entry.total_bytes),
        });
    }

    // 還原備份時保留的舊資料也有照片：在確認視窗列出，讓管理員決定要不要一起刪除
    function _keptCopiesNotice(entries) {
        const box = document.createElement('div');
        box.className = 'confirm-extra';
        const intro = document.createElement('p');
        box.appendChild(intro);
        if (!entries) {
            intro.textContent = t('reset.keptUnknown');
            return box;
        }
        intro.textContent = t('reset.kept', entries.length);
        const list = document.createElement('ul');
        list.append(...entries.map(entry => {
            const item = document.createElement('li');
            item.textContent = _keptCopyText(entry);
            return item;
        }));
        const label = document.createElement('label');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.id = 'resetDeleteKept';
        label.append(checkbox, document.createTextNode(t('reset.keptDelete')));
        box.append(list, label);
        return box;
    }

    function _resetResultRow(name, value) {
        const row = document.createElement('div');
        const label = document.createElement('span');
        label.className = 'text-sub';
        label.textContent = name;
        row.append(label, document.createTextNode(`：${value}`));
        return row;
    }

    function _keptRemainRow(entries) {
        const row = document.createElement('div');
        const size = _formatBytes(entries.reduce((sum, entry) => sum + entry.total_bytes, 0));
        const link = document.createElement('button');
        link.type = 'button';
        link.className = 'ov-link';
        link.dataset.goto = 'backup';
        link.textContent = t('reset.keptGo');
        row.append(document.createTextNode(t('reset.keptRemain', entries.length, size) + ' '), link);
        return row;
    }

    async function resetSystem() {
        let kept = null;
        try { kept = (await axios.get(`${RESTORE_API}/previous`)).data.entries; } catch (_) {}
        const extra = kept?.length === 0 ? null : _keptCopiesNotice(kept);
        const proof = await confirmAction([t('confirm.reset', _incoming.total), ...(_ov.pickup?.intake_name ? [t('reset.session', _ov.pickup.intake_name)] : [])].join('\n'), { accept: t('reset.btn'), danger: true, requirePassword: true, extra });
        if (!proof) return;
        const deleteKept = extra?.querySelector('#resetDeleteKept')?.checked ? kept.map(entry => entry.name) : [];
        const btn = document.getElementById('resetBtn');
        const resultEl = document.getElementById('resetResult');
        btn.disabled = true;
        btn.textContent = t('loading');
        try {
            const res = await axios.post(`${API_URL}/api/admin/reset`, { ...proof, delete_previous: deleteKept });
            const details = res.data.details;
            const remaining = res.data.remaining_previous || [];
            resultEl.replaceChildren(
                ...Object.entries(details).map(([key, value]) => _resetResultRow(t(`reset.step.${key}`), value)),
                ...(remaining.length ? [_keptRemainRow(remaining)] : []),
            );
            resultEl.classList.remove('hidden');
            if (res.data.ok) showToast(t('reset.done'));
            else showToast(res.data.message, 'error');
            _incoming.seen.clear();
            loadIncoming();
            loadGallerySettings();
            loadSelfieSettings();
            loadTemplates();
            loadNgrokStatus();
            loadCloudflareStatus();
            loadLineConfig();
            loadBgStatus();
            loadFaviconStatus();
            await loadCustomFonts();
            loadIndexText();
            loadAnnouncementSettings();
            loadSystemSettings();
            loadPreviousStorage();
        } catch (err) {
            showToast(t('err.resetFail') + errorText(err), 'error');
        } finally {
            btn.disabled = false;
            btn.textContent = t('reset.btn');
        }
    }

