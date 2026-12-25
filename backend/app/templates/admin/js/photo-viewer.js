    // ═══════════════════════════════════════════════
    // 看大圖：原圖、取件碼、拍攝時間、下載原檔；上一張／下一張只在目前這一頁
    // ═══════════════════════════════════════════════
    const _viewer = { filename: null, index: 0, info: null };

    function _viewerCards() { return Array.from(document.querySelectorAll('#incomingGrid .inc-card')); }

    function openPhotoViewer(filename) {
        const dialog = document.getElementById('photoViewer');
        _showPhoto(filename);
        if (!dialog.open) dialog.showModal();
        document.getElementById('viewerClose').focus();
    }

    // 回傳是否真的關閉了（上一頁按鈕用，見 navigation.js）
    function closePhotoViewer() {
        const dialog = document.getElementById('photoViewer');
        if (!dialog.open) return false;
        dialog.close();
        return true;
    }

    function _showPhoto(filename) {
        const card = findIncomingCard(filename);
        const url = `/static/incoming/${encodeURIComponent(filename)}`;
        const code = card?.querySelector('[data-action="delete"]').dataset.code;
        Object.assign(_viewer, { filename, info: null });
        document.getElementById('viewerCode').textContent = code || '—';
        const download = document.getElementById('viewerDownload');
        download.href = url;
        download.download = filename;

        // 先顯示已經載入的縮圖，原圖到了再換上，網路慢時不會只看到空白
        const image = document.getElementById('viewerImage');
        const status = document.getElementById('viewerStatus');
        const full = new Image();
        status.textContent = t('viewer.loading');
        image.alt = filename;
        image.src = card?.querySelector('img').src || url;
        full.onload = () => { if (_viewer.filename === filename) { image.src = url; status.textContent = ''; } };
        full.onerror = () => { if (_viewer.filename === filename) status.textContent = t('viewer.loadFailed'); };
        full.src = url;

        _renderPhotoInfo();
        axios.get(`${API_URL}/api/admin/incoming/${encodeURIComponent(filename)}/info`)
            .then(res => { if (_viewer.filename === filename) { _viewer.info = res.data; _renderPhotoInfo(); } })
            .catch(() => {});  // 照片看得到就好；讀不到資料時只是少一行說明
        _renderViewerSteps();
    }

    function _formatPhotoTime(date) {
        const pad = n => String(n).padStart(2, '0');
        return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
    }

    function _renderPhotoInfo() {
        const { info } = _viewer;
        const lines = [];
        if (info) {
            // 相機記錄的時間沒有時區，照原樣顯示；沒有記錄時改用系統收到的時間
            lines.push(info.taken_at
                ? t('viewer.takenAt', info.taken_at.slice(0, 16).replace('T', ' '))
                : t('viewer.receivedAt', _formatPhotoTime(new Date(info.received_at * 1000))));
            const size = info.size < 1024 * 1024 ? `${Math.ceil(info.size / 1024)} KB` : `${(info.size / 1024 / 1024).toFixed(1)} MB`;
            lines.push(info.width ? `${info.width}×${info.height} · ${size}` : size);
        }
        document.getElementById('viewerInfo').textContent = lines.join('\n');
    }

    function _renderViewerSteps() {
        const cards = _viewerCards();
        const found = cards.findIndex(card => card.dataset.filename === _viewer.filename);
        if (found >= 0) _viewer.index = found;
        document.getElementById('viewerPrev').disabled = _viewer.index <= 0;
        document.getElementById('viewerNext').disabled = _viewer.index >= cards.length - 1;
    }

    function _stepPhoto(delta) {
        const cards = _viewerCards();
        const found = cards.findIndex(card => card.dataset.filename === _viewer.filename);
        // 正在看的照片可能剛被其他管理員刪除：從原本的位置接著看
        const next = cards[found >= 0 ? found + delta : _viewer.index + Math.min(delta, 0)];
        if (next) _showPhoto(next.dataset.filename);
    }

    function initPhotoViewer() {
        const dialog = document.getElementById('photoViewer');
        document.getElementById('viewerClose').addEventListener('click', closePhotoViewer);
        document.getElementById('viewerPrev').addEventListener('click', () => _stepPhoto(-1));
        document.getElementById('viewerNext').addEventListener('click', () => _stepPhoto(1));
        dialog.addEventListener('click', event => { if (event.target === dialog) closePhotoViewer(); });
        dialog.addEventListener('keydown', event => {
            const delta = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
            if (delta) { event.preventDefault(); _stepPhoto(delta); }
        });
        dialog.addEventListener('close', () => {
            findIncomingCard(_viewer.filename)?.querySelector('.inc-thumb-wrap').focus();
            _viewer.filename = null;
            document.getElementById('viewerImage').removeAttribute('src');
        });
    }

