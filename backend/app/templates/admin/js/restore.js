    // ═══════════════════════════════════════════════
    // Restore Backup
    // ═══════════════════════════════════════════════
    const RESTORE_API = `${API_URL}/api/admin/restore`;
    let _restorePollTimer = null;
    let _restorePendingId = null;
    let _restoreRunning = false;
    let _restoreWindowMinutes = 60;

    function _fmtTime(seconds) {
        return seconds ? new Date(seconds * 1000).toLocaleString() : '';
    }

    function _fill(key, values) {
        return Object.entries(values).reduce((text, [k, v]) => text.replace(`{${k}}`, v), t(key));
    }

    function _setRestoreProgress(text, pct) {
        const box = document.getElementById('restoreProgress');
        box.classList.toggle('hidden', text === null);
        if (text === null) return;
        document.getElementById('restoreProgressFill').style.width = `${pct ?? 100}%`;
        document.getElementById('restoreProgressText').textContent = text;
    }

    function renderRestoreResult(result) {
        const el = document.getElementById('restoreLastResult');
        el.classList.toggle('hidden', !result);
        if (!result) return;
        el.className = 'rounded-lg px-4 py-3 text-xs font-light space-y-1 '
            + (result.state === 'done' ? 'bg-wa-cream' : 'reset-warning-box');
        const lines = [];
        if (result.state === 'done') {
            lines.push(_fill('restore.done', { time: _fmtTime(result.finished_at), file: result.filename }));
            if (result.previous) lines.push(_fill('restore.doneKept', { name: result.previous }));
        } else {
            lines.push(_fill('restore.failed', { time: _fmtTime(result.finished_at), error: result.error || '' }));
        }
        (result.warnings || []).forEach(w => lines.push(_fill('restore.warning', { v: w })));
        el.replaceChildren(...lines.map(text => {
            const p = document.createElement('p');
            p.textContent = text;
            return p;
        }));
    }

    function renderRestorePending(pending) {
        const verified = document.getElementById('restoreVerified');
        const form = document.getElementById('restoreUploadForm');
        const keyRetry = document.getElementById('restoreKeyRetry');
        verified.classList.add('hidden');
        keyRetry.classList.add('hidden');
        form.classList.remove('hidden');
        _restorePendingId = null;
        if (!pending) {
            if (!_restoreRunning) _setRestoreProgress(null);
            return;
        }
        if (pending.state === 'awaiting_key') {
            _setRestoreProgress(null);
            form.classList.add('hidden');
            keyRetry.classList.remove('hidden');
            _restorePendingId = pending.id;
            document.getElementById('restoreKeyRetryText').textContent = _fill('restore.awaitingKey', { v: pending.filename });
            document.getElementById('restoreKeyRetryError').textContent = pending.error || '';
            document.getElementById('restoreKeyDeadline').textContent =
                pending.deadline ? _fill('restore.keyDeadline', { time: _fmtTime(pending.deadline) }) : '';
        } else if (pending.state === 'verifying' || pending.state === 'uploading') {
            form.classList.add('hidden');
            _setRestoreProgress(t('restore.verifying'), 100);
            _scheduleRestorePoll();
        } else if (pending.state === 'verified') {
            _setRestoreProgress(null);
            form.classList.add('hidden');
            verified.classList.remove('hidden');
            _restorePendingId = pending.id;
            const info = pending.info || {};
            const items = [
                _fill('restore.fileName', { v: pending.filename }),
                _fill('restore.createdAt', { v: info.created_at ? new Date(info.created_at).toLocaleString() : '—' }),
                _fill('restore.photos', { v: info.photo_count }),
                _fill('restore.files', { v: info.file_count, size: _formatBytes(info.total_bytes) }),
            ];
            document.getElementById('restoreSummary').replaceChildren(...items.map(text => {
                const li = document.createElement('li');
                li.textContent = text;
                return li;
            }));
            document.getElementById('restoreSensitiveNote').textContent =
                t(info.includes_sensitive ? 'restore.withSensitive' : 'restore.withoutSensitive');
        } else if (pending.state === 'invalid') {
            _setRestoreProgress(null);
            showToast(t('restore.invalid') + (pending.error || ''), 'error');
            axios.delete(`${RESTORE_API}/upload`).catch(() => {});
        } else if (pending.state === 'restoring') {
            form.classList.add('hidden');
            _restoreRunning = true;
            _setRestoreProgress(t('restore.running'), 100);
            _scheduleRestorePoll();
        }
    }

    function _scheduleRestorePoll() {
        clearTimeout(_restorePollTimer);
        _restorePollTimer = setTimeout(loadRestoreStatus, 1500);
    }

    async function loadRestoreStatus() {
        try {
            const res = await axios.get(`${RESTORE_API}/status`);
            const data = res.data;
            if (data.maintenance) {
                _restoreRunning = true;
                _setRestoreProgress(t('restore.running'), 100);
                _scheduleRestorePoll();
                return;
            }
            if (_restoreRunning) {
                _restoreRunning = false;
                loadPreviousStorage();
            }
            renderRestoreResult(data.last_result);
            renderRestorePending(data.pending);
            _restoreWindowMinutes = Math.round((data.window_seconds || 3600) / 60);
            const hint = [_fill('restore.windowHint', { minutes: _restoreWindowMinutes })];
            if (data.last_expired && !data.pending) {
                hint.push(_fill('restore.expired', { file: data.last_expired.filename, time: _fmtTime(data.last_expired.at) }));
            }
            document.getElementById('restoreWindowHint').textContent = hint.join(' ');
        } catch (err) {
            // 還原完成後所有 session 失效：401 攔截器會導向登入頁
            if (_restoreRunning && err.response?.status !== 401) _scheduleRestorePoll();
        }
    }

    // 備份檔開頭固定是 PBBAKENC（見 backup_crypto.MAGIC）
    async function _looksLikeBackupFile(file) {
        try {
            const head = new Uint8Array(await file.slice(0, 8).arrayBuffer());
            return String.fromCharCode(...head) === 'PBBAKENC';
        } catch (_) {
            return false;
        }
    }

    // 金鑰檔是小型 JSON，format 固定（見 backup_keys.KEY_FILE_FORMAT）
    async function _looksLikeKeyFile(file) {
        if (!file || file.size > 4096) return false;
        try {
            const data = JSON.parse((await file.text()).replace(/^\uFEFF/, ''));
            return data?.format === 'photobooth-backup-key';
        } catch (_) {
            return false;
        }
    }

    async function uploadRestoreBackup() {
        const file = document.getElementById('restoreFile').files[0];
        const keyFile = document.getElementById('restoreKeyFile').files[0];
        if (!file) {
            showToast(t('restore.chooseFile'), 'error');
            return;
        }
        if (!keyFile) {
            showToast(t('restore.chooseKey'), 'error');
            return;
        }
        // 不用 accept 限制副檔名（iPhone/iPad 會把 .pbbak/.pbkey 變成灰色無法點選），改在這裡先檢查內容；
        // 伺服器仍會完整驗證。
        const backupIsKey = await _looksLikeKeyFile(file);
        if (!(await _looksLikeBackupFile(file))) {
            const swapped = backupIsKey && await _looksLikeBackupFile(keyFile);
            showToast(swapped ? t('restore.swapped') : _fill('restore.notBackup', { v: file.name }), 'error');
            return;
        }
        if (!(await _looksLikeKeyFile(keyFile))) {
            showToast(_fill('restore.notKey', { v: keyFile.name }), 'error');
            return;
        }
        // 伺服器上限 4096，超過一定不是有效金鑰檔
        const keyContent = await keyFile.slice(0, 4096).text();
        const btn = document.getElementById('restoreUploadBtn');
        btn.disabled = true;
        _setRestoreProgress(`${t('restore.uploading')} 0%`, 0);
        try {
            const res = await trackTransfer(axios.post(`${RESTORE_API}/upload`, file, {
                headers: {
                    'Content-Type': 'application/octet-stream',
                    'X-Backup-Filename': encodeURIComponent(file.name),
                },
                timeout: 0,
                onUploadProgress: e => {
                    const pct = e.total ? Math.round(e.loaded / e.total * 100) : 0;
                    _setRestoreProgress(
                        `${t('restore.uploading')} ${pct}%（${_formatBytes(e.loaded)} / ${_formatBytes(e.total || file.size)}）`, pct);
                },
            }));
            document.getElementById('restoreFile').value = '';
            document.getElementById('restoreKeyFile').value = '';
            await _submitRestoreKey(res.data.pending.id, keyContent);
        } catch (err) {
            _setRestoreProgress(null);
            showToast(t('restore.failedAction') + errorText(err), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    async function _submitRestoreKey(pendingId, content) {
        try {
            await axios.post(`${RESTORE_API}/${encodeURIComponent(pendingId)}/key`, {content});
            _setRestoreProgress(t('restore.verifying'), 100);
            _scheduleRestorePoll();
        } catch (err) {
            showToast(t('restore.failedAction') + errorText(err), 'error');
            loadRestoreStatus();
        }
    }

    async function retryRestoreKey() {
        const input = document.getElementById('restoreRetryKeyFile');
        const keyFile = input.files[0];
        if (!keyFile || !_restorePendingId) {
            showToast(t('restore.chooseKey'), 'error');
            return;
        }
        if (!(await _looksLikeKeyFile(keyFile))) {
            showToast(_fill('restore.notKey', { v: keyFile.name }), 'error');
            return;
        }
        const btn = document.getElementById('restoreRetryKeyBtn');
        btn.disabled = true;
        try {
            const content = await keyFile.slice(0, 4096).text();
            input.value = '';
            await _submitRestoreKey(_restorePendingId, content);
        } finally {
            btn.disabled = false;
        }
    }

    async function confirmRestore() {
        if (!_restorePendingId) return;
        const password = await confirmAction(t('restore.confirmDialog'), { accept: t('restore.confirmAccept'), danger: true, requirePassword: true });
        if (!password) return;
        const btn = document.getElementById('restoreConfirmBtn');
        btn.disabled = true;
        try {
            await axios.post(`${RESTORE_API}/${encodeURIComponent(_restorePendingId)}/confirm`, { password });
            document.getElementById('restoreVerified').classList.add('hidden');
            _restoreRunning = true;
            _setRestoreProgress(t('restore.running'), 100);
            _scheduleRestorePoll();
        } catch (err) {
            showToast(t('restore.failedAction') + errorText(err), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    async function cancelRestore() {
        try {
            await axios.delete(`${RESTORE_API}/upload`);
            renderRestorePending(null);
            showToast(t('restore.cancelled'));
        } catch (err) {
            showToast(t('restore.failedAction') + errorText(err), 'error');
        }
    }

    async function loadPreviousStorage() {
        const list = document.getElementById('restorePreviousList');
        try {
            const res = await axios.get(`${RESTORE_API}/previous`);
            const entries = res.data.entries || [];
            if (!entries.length) {
                const empty = document.createElement('p');
                empty.className = 'text-xs text-sub font-light';
                empty.textContent = t('restore.previousEmpty');
                list.replaceChildren(empty);
                return;
            }
            list.replaceChildren(...entries.map(entry => {
                const row = document.createElement('div');
                row.className = 'flex items-center justify-between gap-3';
                const label = document.createElement('div');
                const name = document.createElement('span');
                name.className = 'block text-xs text-wa-gray font-light';
                name.textContent = entry.name;
                const meta = document.createElement('span');
                meta.className = 'block text-xs text-sub font-light';
                meta.textContent = _fill('restore.previousItem', {
                    time: _fmtTime(entry.modified_at), count: entry.file_count, size: _formatBytes(entry.total_bytes),
                });
                label.append(name, meta);
                const btn = document.createElement('button');
                btn.className = 'btn-danger';
                btn.dataset.previousName = entry.name;
                btn.textContent = t('restore.previousDelete');
                row.append(label, btn);
                return row;
            }));
        } catch (_) {}
    }

    async function deletePreviousStorage(name, btn) {
        const password = await confirmAction(t('restore.previousConfirm'), { accept: t('restore.previousAccept'), danger: true, requirePassword: true });
        if (!password) return;
        btn.disabled = true;
        try {
            await axios.post(`${RESTORE_API}/previous/${encodeURIComponent(name)}/delete`, { password });
            showToast(t('restore.previousDeleted'));
            loadPreviousStorage();
        } catch (err) {
            btn.disabled = false;
            showToast(t('restore.failedAction') + errorText(err), 'error');
        }
    }

