    // ═══════════════════════════════════════════════
    // Encrypted Backup
    // ═══════════════════════════════════════════════
    const BACKUP_API = `${API_URL}/api/admin/backup`;
    let _backupPollTimer = null;
    let _backupExpiryTimer = null;
    let _backupReadyId = null;
    let _backupLastRunning = null;

    function _formatBytes(bytes) {
        if (!bytes) return '0 B';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
        return `${(bytes / Math.pow(1024, i)).toFixed(i ? 1 : 0)} ${units[i]}`;
    }

    // 期限只需要到分鐘；跨日時看得出是哪一天
    function _fmtDeadline(seconds) {
        return new Date(seconds * 1000).toLocaleString(_lang, {
            month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
        });
    }

    // 到期時重新讀取狀態。已經超過卻還在（正在下載，或手機時間與伺服器不同）就晚一點再看
    function _untilDeadline(seconds) {
        const left = seconds * 1000 - Date.now();
        return left > 0 ? left + 1000 : 30000;
    }

    function renderBackupJob(job) {
        const progress = document.getElementById('backupProgress');
        const ready = document.getElementById('backupReady');
        const createBtn = document.getElementById('backupCreateBtn');
        progress.classList.add('hidden');
        ready.classList.add('hidden');
        createBtn.disabled = false;
        clearTimeout(_backupExpiryTimer);
        _backupReadyId = job?.state === 'ready' ? job.id : null;
        if (!job) return;
        if (job.state === 'running') {
            createBtn.disabled = true;
            progress.classList.remove('hidden');
            _backupLastRunning = job.id;
            const pct = job.bytes_total ? Math.min(100, Math.round(job.bytes_done / job.bytes_total * 100)) : 0;
            document.getElementById('backupProgressFill').style.width = `${pct}%`;
            document.getElementById('backupProgressText').textContent =
                `${t('backup.running')} ${pct}%（${_formatBytes(job.bytes_done)} / ${_formatBytes(job.bytes_total)}）`;
            _scheduleBackupPoll(job.id);
        } else if (job.state === 'ready') {
            ready.classList.remove('hidden');
            ready.dataset.jobId = job.id;
            document.getElementById('backupReadyText').textContent = t('backup.ready')
                .replace('{name}', t(job.include_sensitive ? 'backup.full' : 'backup.activity'))
                .replace('{size}', _formatBytes(job.size))
                .replace('{time}', _fmtDeadline(job.expires_at));
            _backupExpiryTimer = setTimeout(loadBackupStatus, _untilDeadline(job.expires_at));
        } else if (job.state === 'failed') {
            showToast(t('backup.failed') + (job.error || ''), 'error');
        } else if (job.state === 'cancelled') {
            if (_backupLastRunning === job.id) showToast(t('backup.cancelled'));
            _backupLastRunning = null;
        }
    }

    async function cancelBackup() {
        const jobId = _backupLastRunning;
        if (!jobId) return;
        const btn = document.getElementById('backupCancelBtn');
        btn.disabled = true;
        try {
            const res = await axios.delete(`${BACKUP_API}/${encodeURIComponent(jobId)}`);
            clearTimeout(_backupPollTimer);
            renderBackupJob(res.data.job);
        } catch (err) {
            showToast(errorText(err), 'error');  // 例如剛好建立完成，已經不能取消
            loadBackupStatus();
        } finally {
            btn.disabled = false;
        }
    }

    function _scheduleBackupPoll(jobId) {
        clearTimeout(_backupPollTimer);
        _backupPollTimer = setTimeout(async () => {
            try {
                const res = await axios.get(`${BACKUP_API}/${encodeURIComponent(jobId)}`);
                const job = res.data.job;
                renderBackupJob(job);
                if (job.state === 'ready' && _backupLastRunning === job.id) _backupLastRunning = null;
            } catch (err) {
                renderBackupJob(null);
                showToast(t('backup.failed') + errorText(err), 'error');
            }
        }, 1000);
    }

    async function loadBackupStatus() {
        try {
            const res = await axios.get(`${BACKUP_API}/status`);
            const job = res.data.job;
            if (_backupReadyId && _backupReadyId !== job?.id) showToast(t('backup.expired'));
            renderBackupJob(job && !['failed', 'cancelled'].includes(job.state) ? job : null);
        } catch (_) {}
    }

    async function _errorDetail(err) {
        if (err.response?.data instanceof Blob) {
            try { err.response.data = JSON.parse(await err.response.data.text()); } catch (_) { return ''; }
        }
        return errorText(err);
    }

    function _saveBlob(res, fallbackName) {
        const match = /filename="([^"]+)"/.exec(res.headers['content-disposition'] || '');
        const url = URL.createObjectURL(res.data);
        const link = document.createElement('a');
        link.href = url;
        link.download = match ? match[1] : fallbackName;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async function downloadBackupKey() {
        const jobId = document.getElementById('backupReady').dataset.jobId;
        if (!jobId) return;
        const proof = await confirmAction(t('backup.keyConfirm'), { accept: t('backup.keyAccept'), requirePassword: true });
        if (!proof) return;
        try {
            const res = await axios.post(`${BACKUP_API}/${encodeURIComponent(jobId)}/key`, proof, { responseType: 'blob' });
            _saveBlob(res, 'photobooth-backup.pbkey');
            showToast(t('backup.keyDownloaded'));
        } catch (err) {
            showToast(t('backup.failed') + await _errorDetail(err), 'error');
            loadBackupStatus();
        }
    }

    async function createBackup() {
        const includeSensitive = document.getElementById('backupIncludeSensitive').checked;
        let extra = null;
        if (_backupReadyId) {
            extra = document.createElement('p');
            extra.className = 'confirm-extra';
            extra.textContent = t('backup.replaceNotice');
        }
        const proof = await confirmAction(
            t(includeSensitive ? 'backup.confirmSensitive' : 'backup.confirm'), { accept: t('backup.create'), requirePassword: true, extra });
        if (!proof) return;
        const btn = document.getElementById('backupCreateBtn');
        btn.disabled = true;
        try {
            const res = await axios.post(BACKUP_API, {
                ...proof,
                include_sensitive: includeSensitive,
            });
            renderBackupJob(res.data.job);
        } catch (err) {
            btn.disabled = false;
            showToast(t('backup.failed') + errorText(err), 'error');
        }
    }

    async function downloadBackup() {
        const jobId = document.getElementById('backupReady').dataset.jobId;
        if (!jobId) return;
        // 瀏覽器直接下載時不能附上密碼：先再次驗證，伺服器會允許這個登入下載一次
        const proof = await confirmAction(t('backup.downloadConfirm'), { accept: t('backup.downloadAccept'), requirePassword: true });
        if (!proof) return;
        try {
            await axios.post(`${BACKUP_API}/${encodeURIComponent(jobId)}/download`, proof);
        } catch (err) {
            showToast(t('backup.downloadFailed') + errorText(err), 'error');
            loadBackupStatus();
            return;
        }
        // 讓瀏覽器直接串流存檔，避免把 GB 級檔案載入記憶體
        const link = document.createElement('a');
        link.href = `${BACKUP_API}/${encodeURIComponent(jobId)}/download`;
        link.download = '';
        link.rel = 'noopener';
        document.body.appendChild(link);
        link.click();
        link.remove();
        showToast(t('backup.started'));
    }

    async function deleteBackup() {
        const jobId = _backupReadyId;
        if (!jobId) return;
        const proof = await confirmAction(t('backup.deleteConfirm'), { accept: t('backup.delete'), danger: true, requirePassword: true });
        if (!proof) return;
        const btn = document.getElementById('backupDeleteBtn');
        btn.disabled = true;
        try {
            await axios.delete(`${BACKUP_API}/${encodeURIComponent(jobId)}`, { data: proof });
            renderBackupJob(null);
            showToast(t('backup.deleted'));
        } catch (err) {
            showToast(errorText(err), 'error');
            loadBackupStatus();
        } finally {
            btn.disabled = false;
        }
    }
