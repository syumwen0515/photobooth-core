    // ═══════════════════════════════════════════════
    // 多選刪除：選取的照片換頁或搜尋後仍保留
    // ═══════════════════════════════════════════════
    const PHOTOS_DELETE_MAX = 500;  // 每次驗證最多刪除幾張；與 config.py 的 INCOMING_DELETE_MAX 相同
    const STAFF_DELETE_MAX = 50;    // 子帳號 10 分鐘內合計最多幾張；與 config.py 的 STAFF_DELETE_LIMIT 相同
    const _picked = { active: false, names: new Set() };

    function setPhotoSelecting(active) {
        _picked.active = active;
        _picked.names.clear();
        document.getElementById('incomingGrid').classList.toggle('selecting', active);
        document.getElementById('incomingSelectBtn').setAttribute('aria-pressed', String(active));
        document.getElementById('incomingSelectBar').classList.toggle('hidden', !active);
        updatePhotoSelection();
    }

    function togglePhotoPicked(filename) {
        if (!_picked.names.delete(filename)) _picked.names.add(filename);
        updatePhotoSelection();
    }

    // 照片列表重新產生、選取改變或切換語言後呼叫
    function updatePhotoSelection() {
        const cards = _viewerCards();
        cards.forEach(card => {
            const picked = _picked.names.has(card.dataset.filename);
            const thumb = card.querySelector('.inc-thumb-wrap');
            card.classList.toggle('picked', picked);
            thumb.setAttribute('aria-label', t(_picked.active ? 'photos.pick' : 'photos.view', card.querySelector('[data-action="delete"]').dataset.code));
            if (_picked.active) thumb.setAttribute('aria-pressed', String(picked)); else thumb.removeAttribute('aria-pressed');
        });
        const count = _picked.names.size;
        const deleteBtn = document.getElementById('incomingDeletePickedBtn');
        document.getElementById('incomingPickedCount').textContent = t('photos.picked', count);
        deleteBtn.textContent = count ? t('photos.clearAccept', count) : t('photos.delete');
        deleteBtn.disabled = !count;
        const allPicked = cards.length > 0 && cards.every(card => card.classList.contains('picked'));
        document.getElementById('incomingPickPageBtn').textContent = t(allPicked ? 'photos.unpickPage' : 'photos.pickPage');
    }

    function togglePagePicked() {
        const names = _viewerCards().map(card => card.dataset.filename);
        const allPicked = names.every(name => _picked.names.has(name));
        names.forEach(name => (allPicked ? _picked.names.delete(name) : _picked.names.add(name)));
        updatePhotoSelection();
    }

    async function deletePickedPhotos() {
        const names = [..._picked.names];
        if (names.length > PHOTOS_DELETE_MAX) { showToast(t('photos.pickedTooMany', PHOTOS_DELETE_MAX), 'error'); return; }
        // 先說明，不必輸入密碼才被拒絕；10 分鐘內已經刪掉的張數由伺服器計算
        if (!_logsIsSuperAdmin && names.length > STAFF_DELETE_MAX) { showToast(t('photos.pickedStaffLimit', STAFF_DELETE_MAX), 'error'); return; }
        const elsewhere = names.filter(name => !findIncomingCard(name)).length;
        const message = [t('confirm.deletePicked', names.length)];
        if (elsewhere) message.push(t('confirm.deletePickedElsewhere', elsewhere));
        const proof = await confirmAction(message.join('\n'), {
            accept: t('photos.clearAccept', names.length), danger: true, requirePassword: true,
        });
        if (!proof) return;
        try {
            const res = await axios.post(`${API_URL}/api/admin/incoming/delete`, { filenames: names, ...proof });
            const { deleted, errors: failed } = res.data;
            deleted.forEach(name => _incoming.seen.delete(name));
            setPhotoSelecting(false);
            if (failed.length) showToast(t('err.clearPartial', failed.length, failed.slice(0, 5).join('、')), 'error');
            else showToast(t('photos.pickedDeleted', deleted.length));
        } catch (err) {
            showToast(t('err.delFail') + errorText(err), 'error');
        }
        await loadIncoming(_incoming.page);
    }

    function initPhotoSelect() {
        document.getElementById('incomingSelectBtn').addEventListener('click', () => setPhotoSelecting(!_picked.active));
        document.getElementById('incomingPickDoneBtn').addEventListener('click', () => setPhotoSelecting(false));
        document.getElementById('incomingPickPageBtn').addEventListener('click', togglePagePicked);
        document.getElementById('incomingDeletePickedBtn').addEventListener('click', deletePickedPhotos);
        updatePhotoSelection();
    }

    // ═══════════════════════════════════════════════
    // 把檔案拖進頁面：照片頁直接上傳；其他頁面只擋掉瀏覽器開啟檔案而離開後台
    // ═══════════════════════════════════════════════
    const DROP_HINT_MS = 300;  // 拖曳中 dragover 會一直觸發，停了就代表離開視窗

    function initPhotoDrop() {
        const card = document.getElementById('incomingCard');
        let timer = null;
        const hasFiles = event => Array.from(event.dataTransfer?.types || []).includes('Files');
        const canUpload = () => isPageActive('photos') && !_confirmResolver && !document.getElementById('photoViewer').open;
        document.addEventListener('dragover', event => {
            if (!hasFiles(event) || event.target.closest?.('input[type="file"]')) return;
            event.preventDefault();
            clearTimeout(timer);
            card.dataset.dropHint = t('photos.dropHint');
            card.classList.toggle('drag-over', canUpload());
            timer = setTimeout(() => card.classList.remove('drag-over'), DROP_HINT_MS);
        });
        document.addEventListener('drop', event => {
            card.classList.remove('drag-over');
            if (!hasFiles(event) || event.defaultPrevented || event.target.closest?.('input[type="file"]')) return;
            event.preventDefault();
            if (canUpload()) uploadPhotoFiles(Array.from(event.dataTransfer.files));
        });
    }

