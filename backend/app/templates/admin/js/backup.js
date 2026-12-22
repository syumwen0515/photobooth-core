    // ═══════════════════════════════════════════════
    // Encrypted Backup
    // ═══════════════════════════════════════════════
    const BACKUP_API = `${API_URL}/api/admin/backup`;
    let _backupPollTimer = null;
    let _backupTtlMinutes = 30;
    let _backupLastRunning = null;

    function _formatBytes(bytes) {
        if (!bytes) return '0 B';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
        return `${(bytes / Math.pow(1024, i)).toFixed(i ? 1 : 0)} ${units[i]}`;
    }

    function renderBackupJob(job) {
        const progress = document.getElementById('backupProgress');
        const ready = document.getElementById('backupReady');
        const createBtn = document.getElementById('backupCreateBtn');
        progress.classList.add('hidden');
        ready.classList.add('hidden');
        createBtn.disabled = false;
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
            document.getElementById('backupDownloadBtn').classList.toggle('hidden', !!job.backup_downloaded);
            document.getElementById('backupReadyText').textContent = t('backup.ready')
                .replace('{size}', _formatBytes(job.size))
                .replace('{minutes}', String(_backupTtlMinutes));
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
            showToast(t('backup.failed') + (err.response?.data?.detail || ''), 'error');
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
                showToast(t('backup.failed') + (err.response?.data?.detail || ''), 'error');
            }
        }, 1000);
    }

