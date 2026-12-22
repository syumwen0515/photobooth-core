    // ═══════════════════════════════════════════════
    // 系統日誌（僅 admin）
    // ═══════════════════════════════════════════════
    const LOGS_API = `${API_URL}/api/admin/logs`;
    let _logsIsSuperAdmin = false;
    let _logsTimer = null;
    let _logsCursor = null;
    let _logsSeq = 0;
    let _logsQueryTimer = null;

    function _logsParams() {
        return {
            level: document.getElementById('logsLevel').value,
            q: document.getElementById('logsQuery').value.trim(),
            hide_ips: document.getElementById('logsHideIps').checked,
        };
    }

    function _renderLogEntry(entry) {
        const el = document.createElement('pre');
        el.className = `logs-entry lv-${entry.level}`;
        el.textContent = entry.text;
        return el;
    }

    async function loadLogs(older = false) {
        if (!_logsIsSuperAdmin) return;
        if (older && !_logsCursor) return;
        const seq = ++_logsSeq;  // 條件改變時較早送出的請求結果直接丟棄
        const viewer = document.getElementById('logsViewer');
        const list = document.getElementById('logsEntries');
        const params = _logsParams();
        if (older) Object.assign(params, _logsCursor);
        try {
            const res = await axios.get(LOGS_API, {params});
            if (seq !== _logsSeq) return;
            const data = res.data;
            const frag = document.createDocumentFragment();
            data.entries.forEach(entry => frag.appendChild(_renderLogEntry(entry)));
            if (older) {
                const prevHeight = viewer.scrollHeight;
                list.prepend(frag);
                viewer.scrollTop += viewer.scrollHeight - prevHeight;
            } else {
                list.replaceChildren(frag);
                viewer.scrollTop = viewer.scrollHeight;
            }
            _logsCursor = data.cursor;
            document.getElementById('logsMoreBtn').classList.toggle('hidden', !data.has_more);
            document.getElementById('logsEmpty').classList.toggle('hidden', list.childElementCount > 0);
            const info = document.getElementById('logsInfo');
            if (data.enabled) {
                info.textContent = t('logs.info', _formatBytes(data.size_bytes), _formatBytes(data.max_bytes), data.log_level);
            } else {
                info.textContent = data.error ? t('logs.disabled', data.error) : t('logs.disabledEnv');
            }
        } catch (err) {
            if (seq === _logsSeq && err.response?.status !== 403) {
                showToast(t('logs.loadFail') + (err.response?.data?.detail || ''), 'error');
            }
        }
    }

    function _logsAtBottom() {
        const viewer = document.getElementById('logsViewer');
        return viewer.scrollHeight - viewer.scrollTop - viewer.clientHeight < 24;
    }

    function updateLogsPolling() {
        const active = _logsIsSuperAdmin
            && document.getElementById('logsAutoRefresh').checked
            && isPageActive('logs');
        if (active && !_logsTimer) {
            // 使用者往上捲動閱讀舊紀錄時不自動更新，避免畫面跳動
            _logsTimer = setInterval(() => { if (_logsAtBottom()) loadLogs(); }, 5000);
        } else if (!active && _logsTimer) {
            clearInterval(_logsTimer);
            _logsTimer = null;
        }
    }
    document.addEventListener('visibilitychange', updateLogsPolling);

    async function downloadLogs() {
        const btn = document.getElementById('logsDownloadBtn');
        btn.disabled = true;
        try {
            const res = await axios.get(`${LOGS_API}/download`, {params: _logsParams(), responseType: 'blob'});
            _saveBlob(res, 'photobooth.log');
        } catch (err) {
            showToast(t('logs.downloadFail') + (await _errorDetail(err)), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    document.getElementById('logsRefreshBtn').addEventListener('click', () => loadLogs());
    document.getElementById('logsMoreBtn').addEventListener('click', () => loadLogs(true));
    document.getElementById('logsDownloadBtn').addEventListener('click', downloadLogs);
    document.getElementById('logsLevel').addEventListener('change', () => loadLogs());
    document.getElementById('logsHideIps').addEventListener('change', () => loadLogs());
    document.getElementById('logsAutoRefresh').addEventListener('change', () => {
        if (document.getElementById('logsAutoRefresh').checked) loadLogs();
        updateLogsPolling();
    });
    document.getElementById('logsQuery').addEventListener('input', () => {
        clearTimeout(_logsQueryTimer);
        _logsQueryTimer = setTimeout(() => loadLogs(), 400);
    });

