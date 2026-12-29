    // ═══════════════════════════════════════════════
    // 上傳進度懸浮視窗：照片、首頁底圖與網站圖示共用
    // ═══════════════════════════════════════════════
    let _uploadAutoCloseTimer = null;
    const _uploadControllers  = new Map(); // uid → AbortController（進行中的請求）
    const _cancelledUids      = new Set(); // 已取消的 uid
    const _uploadTasks        = new Map(); // uid → {file, url, onDone}（供失敗後重傳使用）
    const _uploadQueue        = [];        // 全域等待佇列（uid）
    let _uploadActiveCount    = 0;         // 進行中的上傳數
    const _UPLOAD_CONCURRENCY = 2;        // 最大並發數
    let _transferCount        = 0;         // 不在這個視窗顯示的上傳（還原檔、字型、模板）

    // 上傳中關閉分頁會中斷，離開前提醒（見 init.js 的 beforeunload）
    function hasActiveUploads() {
        return _uploadActiveCount > 0 || _uploadQueue.length > 0 || _transferCount > 0;
    }

    async function trackTransfer(request) {
        _transferCount++;
        try {
            return await request;
        } finally {
            _transferCount--;
        }
    }

    function showUploadPanel() {
        const panel = document.getElementById('uploadFloatPanel');
        clearTimeout(_uploadAutoCloseTimer);
        if (getComputedStyle(panel).display === 'none') {
            panel.style.display = 'block';
            panel.classList.remove('upload-panel-enter');
            void panel.offsetWidth;   // reflow 觸發重播
            panel.classList.add('upload-panel-enter');
        }
    }

    function closeUploadPanel() {
        clearTimeout(_uploadAutoCloseTimer);
        document.getElementById('uploadFloatPanel').style.display = 'none';
        document.getElementById('uploadFloatList').innerHTML = '';
        _uploadTasks.clear();
    }

    // X 按鈕進入點：有進行中的上傳才詢問確認，否則直接關閉
    async function _onUploadPanelClose() {
        const active = document.querySelectorAll('.upload-bar-active').length;
        if (active > 0) {
            if (!await confirmAction(t('confirm.cancelUpload', active), { accept: t('upload.cancelAccept'), cancel: t('upload.keep'), danger: true })) return;
            _cancelAllUploads();
        }
        closeUploadPanel();
    }

    // 中止所有進行中與排隊中的上傳
    function _cancelAllUploads() {
        // 清空等待佇列
        _uploadQueue.splice(0);
        // 將所有進行中與排隊中的項目標記為已取消
        document.querySelectorAll('.upload-bar-active').forEach(bar => {
            const uid = bar.id.replace('upload-bar-', '');
            _cancelledUids.add(uid);
            _setUploadCancelled(uid);
        });
        // 中止所有進行中的 HTTP 請求
        _uploadControllers.forEach(ctrl => ctrl.abort());
        _uploadControllers.clear();
    }

    function _scheduleUploadAutoClose() {
        clearTimeout(_uploadAutoCloseTimer);
        _uploadAutoCloseTimer = setTimeout(() => {
            const stillActive = document.querySelectorAll('.upload-bar-active').length;
            const hasFailed   = document.querySelectorAll('[data-upload-failed]').length;
            if (!stillActive && !hasFailed) {
                _cancelledUids.clear();
                closeUploadPanel();
            }
        }, 3000);
    }

    function _addUploadItem(uid, filename) {
        const list = document.getElementById('uploadFloatList');
        const item = document.createElement('div');
        item.id = `upload-item-${uid}`;

        const row = document.createElement('div');
        row.className = 'upload-item-row';
        const name = document.createElement('span');
        name.className = 'text-xs font-light truncate upload-item-name';
        name.textContent = filename.length > 28 ? filename.slice(0, 25) + '…' : filename;

        const percentage = document.createElement('span');
        percentage.id = `upload-pct-${uid}`;
        percentage.className = 'text-xs font-light flex-shrink-0 text-sub';
        percentage.textContent = '0%';

        const retry = document.createElement('button');
        retry.type = 'button';
        retry.id = `upload-retry-${uid}`;
        retry.className = 'btn-secondary btn-icon upload-retry-btn';
        retry.dataset.uid = uid;
        retry.dataset.i18nTitle = 'upload.retry';
        retry.setAttribute('aria-label', t('upload.retry'));
        retry.title = t('upload.retry');
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('width', '12');
        svg.setAttribute('height', '12');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2.5');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        [
            'M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8',
            'M21 3v5h-5',
            'M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16',
            'M8 16H3v5',
        ].forEach(d => {
            const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
            path.setAttribute('d', d);
            svg.appendChild(path);
        });
        retry.appendChild(svg);
        row.append(name, percentage, retry);

        const track = document.createElement('div');
        track.className = 'progress-track';
        const bar = document.createElement('div');
        bar.id = `upload-bar-${uid}`;
        bar.className = 'upload-bar-active progress-fill';
        track.appendChild(bar);
        item.append(row, track);
        list.appendChild(item);
    }

    function _setUploadProgress(uid, pct) {
        const bar   = document.getElementById(`upload-bar-${uid}`);
        const pctEl = document.getElementById(`upload-pct-${uid}`);
        if (bar)   bar.style.width    = `${pct}%`;
        if (pctEl) pctEl.textContent  = pct < 100 ? `${pct}%` : t('upload.processing');
    }

    function _setUploadDone(uid) {
        const bar   = document.getElementById(`upload-bar-${uid}`);
        const pctEl = document.getElementById(`upload-pct-${uid}`);
        if (bar)   { bar.style.width = '100%'; bar.style.background = '#86c89a'; bar.classList.remove('upload-bar-active'); }
        if (pctEl) { pctEl.textContent = '✓'; pctEl.style.color = 'var(--success-text)'; }
    }

    function _setUploadCancelled(uid) {
        const bar   = document.getElementById(`upload-bar-${uid}`);
        const pctEl = document.getElementById(`upload-pct-${uid}`);
        if (bar)   { bar.style.background = 'var(--wa-light)'; bar.classList.remove('upload-bar-active'); }
        if (pctEl) { pctEl.textContent = '—'; pctEl.style.color = 'var(--text-sub)'; }
    }

    function _setUploadError(uid, errMsg) {
        const bar   = document.getElementById(`upload-bar-${uid}`);
        const pctEl = document.getElementById(`upload-pct-${uid}`);
        const retry = document.getElementById(`upload-retry-${uid}`);
        const item  = document.getElementById(`upload-item-${uid}`);
        if (bar)   { bar.style.background = 'rgba(248,113,113,0.65)'; bar.classList.remove('upload-bar-active'); }
        if (pctEl) { pctEl.textContent = ''; }
        if (retry) retry.style.display = 'inline-flex';
        if (item)  item.dataset.uploadFailed = '1';
        if (item && errMsg) {
            const el = document.createElement('div');
            el.className = 'upload-float-item-err';
            el.textContent = errMsg;
            item.appendChild(el);
        }
    }

    function _retryUpload(uid) {
        if (!_uploadTasks.has(uid)) return;

        const bar   = document.getElementById(`upload-bar-${uid}`);
        const pctEl = document.getElementById(`upload-pct-${uid}`);
        const retry = document.getElementById(`upload-retry-${uid}`);
        const item  = document.getElementById(`upload-item-${uid}`);

        // 清除舊的錯誤訊息與失敗標記
        item?.querySelector('.upload-float-item-err')?.remove();
        if (item) delete item.dataset.uploadFailed;

        // 重置進度條
        if (bar) { bar.style.width = '0%'; bar.style.background = 'var(--accent)'; bar.classList.add('upload-bar-active'); }
        if (pctEl) { pctEl.textContent = '0%'; pctEl.style.color = 'var(--text-sub)'; }
        if (retry) retry.style.display = 'none';

        // 確保不在取消名單中
        _cancelledUids.delete(uid);

        // 重新排隊
        _uploadQueue.push(uid);
        _drainUploadQueue();
    }

    async function _uploadSingleFile(uid) {
        if (_cancelledUids.has(uid)) return;
        const { file, url, onDone } = _uploadTasks.get(uid);
        const controller = new AbortController();
        _uploadControllers.set(uid, controller);
        const formData = new FormData();
        formData.append('file', file);
        try {
            const res = await axios.post(`${API_URL}${url}`, formData, {
                headers: { 'Content-Type': 'multipart/form-data' },
                signal: controller.signal,
                onUploadProgress: (e) => {
                    const pct = e.total ? Math.round((e.loaded / e.total) * 100) : 0;
                    _setUploadProgress(uid, pct);
                },
            });
            _setUploadDone(uid);
            onDone(res.data);
        } finally {
            _uploadControllers.delete(uid);
        }
    }

    async function _uploadOneSafe(uid) {
        try {
            await _uploadSingleFile(uid);
        } catch (err) {
            if (err.code !== 'ERR_CANCELED' && !axios.isCancel(err)) {
                _setUploadError(uid, errorText(err));
            }
        }
    }

    // 持續從佇列中取出任務，保持最多 _UPLOAD_CONCURRENCY 個並發
    // 第一次點擊：佇列空 → 立刻啟動最多 2 個 worker
    // 第二次點擊（有上傳進行中）：只把檔案加入佇列，現有 worker 完成後自動取用
    function _drainUploadQueue() {
        while (_uploadActiveCount < _UPLOAD_CONCURRENCY && _uploadQueue.length > 0) {
            const uid = _uploadQueue.shift();
            _uploadActiveCount++;
            _uploadOneSafe(uid).finally(() => {
                _uploadActiveCount--;
                _drainUploadQueue();
                if (_uploadActiveCount === 0 && _uploadQueue.length === 0) {
                    _scheduleUploadAutoClose();
                }
            });
        }
    }

    function uploadIncomingPhotos(input) {
        const files = Array.from(input.files);
        input.value = '';
        uploadPhotoFiles(files);
    }

    function uploadPhotoFiles(files) {
        enqueueUploads(files, '/api/admin/upload-incoming', photo => prependIncomingCard(photo.filename, photo.code, photo.pickup, photo.pickup_token));
    }

    function enqueueUploads(files, url, onDone) {
        if (!files.length) return;

        showUploadPanel();

        // 將所有選取的檔案加入全域佇列（顯示進度列後立即可見）
        files.forEach(file => {
            const uid = Math.random().toString(36).slice(2, 9);
            _addUploadItem(uid, file.name);
            _uploadTasks.set(uid, { file, url, onDone });
            _uploadQueue.push(uid);
        });

        // 嘗試啟動 worker；若已有 2 個進行中則不做任何事，新項目會排隊等待
        _drainUploadQueue();
    }

