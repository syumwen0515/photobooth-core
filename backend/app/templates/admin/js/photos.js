    // ═══════════════════════════════════════════════
    // Incoming photos
    // ═══════════════════════════════════════════════
    // 照片清單分頁：伺服器回傳一頁；新照片在第一頁且沒有搜尋時才直接插入，否則顯示提示
    const _incoming = {
        page: 1,
        pageSize: Number(pbStore.get('pb-incoming-page-size')) || 24,
        query: '',
        pages: 1,
        count: 0,
        total: 0,
        unusable: 0,  // 相機資料夾裡不能使用的檔案數，清除全部時會一起刪除
        pendingNew: 0,
        requestSeq: 0,
        arrivals: 0,  // 收到過幾張新照片，用來發現載入期間又有新照片
        seen: new Set(),  // 已計入的新照片檔名：上傳完成與即時通知會各觸發一次
    };

    async function loadIncoming(page = _incoming.page) {
        const grid = document.getElementById('incomingGrid');
        const seq = ++_incoming.requestSeq;
        const { arrivals } = _incoming;
        try {
            const res = await axios.get(`${API_URL}/api/admin/incoming`, {
                params: { page, page_size: _incoming.pageSize, q: _incoming.query || undefined },
            });
            if (seq !== _incoming.requestSeq) return;  // 較新的請求已發出，丟掉舊結果
            // 載入期間有新照片：這份清單可能還沒有它，直接顯示會讓剛出現的照片消失
            if (arrivals !== _incoming.arrivals) return loadIncoming(page);
            const d = res.data;
            setOverview({ unsupported: d.unsupported || null });
            _incoming.page  = d.page ?? 1;
            _incoming.pages = d.pages ?? 1;
            _incoming.count = d.count ?? d.photos.length;
            _incoming.total = d.total ?? _incoming.count;
            _incoming.unusable = d.unsupported?.count || 0;
            _incoming.pendingNew = Math.min(_incoming.pendingNew, _incoming.total);
            setIncomingNewHint(_incoming.page === 1 && !_incoming.query ? 0 : _incoming.pendingNew);
            updateIncomingCount();
            renderIncomingPager();
            if (d.photos.length === 0) {
                grid.replaceChildren(createIncomingMessage(_incoming.query ? 'photos.noMatch' : 'photos.noPhotos'));
            } else {
                grid.replaceChildren(...d.photos.map(p => renderIncomingCard(p)));
            }
            updatePhotoSelection();
        } catch (_) {
            if (seq !== _incoming.requestSeq) return;
            const retry = document.createElement('button');
            retry.type = 'button';
            retry.className = 'btn-secondary inc-retry';
            retry.textContent = t('load.retry');
            retry.addEventListener('click', () => loadIncoming(page));
            const message = createIncomingMessage('load.failed');
            message.append(retry);
            grid.replaceChildren(message);
            document.getElementById('incomingPager').classList.add('hidden');
        }
    }

    function createIncomingMessage(key) {
        const message = document.createElement('div');
        message.className = 'col-span-full text-center py-12 text-sub font-light text-sm';
        message.textContent = t(key);
        return message;
    }

    function updateIncomingCount() {
        const { count, total, query } = _incoming;
        setOverview({ photos: total });
        document.getElementById('incomingCount').textContent =
            query ? t('photos.countFiltered', count, total) : (total > 0 ? `${total}` : '');
    }

    function setIncomingNewHint(n) {
        _incoming.pendingNew = n;
        const hint = document.getElementById('incomingNewHint');
        hint.textContent = n > 0 ? t('photos.newArrived', n) : '';
        hint.classList.toggle('hidden', n === 0);
    }

    // 頁碼：1 … p-1 p p+1 … N
    function incomingPageList(page, pages) {
        const wanted = new Set([1, pages, page - 1, page, page + 1]);
        const list = [];
        let last = 0;
        for (let i = 1; i <= pages; i++) {
            if (!wanted.has(i)) continue;
            if (i - last > 1) list.push(null);
            list.push(i);
            last = i;
        }
        return list;
    }

    function renderIncomingPager() {
        const nav = document.getElementById('incomingPager');
        const { page, pages } = _incoming;
        nav.setAttribute('aria-label', t('photos.pager'));
        if (pages <= 1) {
            nav.replaceChildren();
            nav.classList.add('hidden');
            return;
        }
        const makeBtn = (label, target, opts = {}) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'btn-secondary';
            btn.textContent = label;
            btn.dataset.page = String(target);
            if (opts.disabled) btn.disabled = true;
            if (opts.current) btn.setAttribute('aria-current', 'page');
            if (opts.aria) btn.setAttribute('aria-label', opts.aria);
            return btn;
        };
        const items = [makeBtn('‹', page - 1, { disabled: page <= 1, aria: t('photos.prev') })];
        incomingPageList(page, pages).forEach(n => {
            if (n === null) {
                const gap = document.createElement('span');
                gap.className = 'inc-pager-gap';
                gap.textContent = '…';
                items.push(gap);
            } else {
                items.push(makeBtn(String(n), n, { current: n === page, aria: t('photos.pageInfo', n, pages) }));
            }
        });
        items.push(makeBtn('›', page + 1, { disabled: page >= pages, aria: t('photos.next') }));
        nav.replaceChildren(...items);
        nav.classList.remove('hidden');
    }

    function goIncomingPage(page) {
        if (page < 1 || page > _incoming.pages || page === _incoming.page) return;
        loadIncoming(page).then(() => {
            document.getElementById('incomingCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
    }

    document.getElementById('incomingPager').addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-page]');
        if (btn && !btn.disabled) goIncomingPage(Number(btn.dataset.page));
    });

    document.getElementById('incomingNewHint').addEventListener('click', () => {
        const search = document.getElementById('incomingSearch');
        search.value = '';
        _incoming.query = '';
        setIncomingNewHint(0);
        loadIncoming(1);
    });

    (function initIncomingControls() {
        const sizeSel = document.getElementById('incomingPageSize');
        if (![...sizeSel.options].some(o => Number(o.value) === _incoming.pageSize)) _incoming.pageSize = 24;
        sizeSel.value = String(_incoming.pageSize);
        sizeSel.addEventListener('change', () => {
            _incoming.pageSize = Number(sizeSel.value) || 24;
            pbStore.set('pb-incoming-page-size', String(_incoming.pageSize));
            loadIncoming(1);
        });
        let timer = null;
        document.getElementById('incomingSearch').addEventListener('input', (e) => {
            clearTimeout(timer);
            timer = setTimeout(() => {
                const q = e.target.value.trim();
                if (q === _incoming.query) return;
                _incoming.query = q;
                loadIncoming(1);
            }, 250);
        });
    })();

    // photo：伺服器回傳的一張照片，包含取件碼與取件狀態、場次與期限（pickup_*、received_at）
    function renderIncomingCard(photo) {
        const { filename, code } = photo;
        const card = document.createElement('div');
        card.className = 'rounded-lg border overflow-hidden inc-card-bg inc-card';
        card.dataset.filename = filename;
        card.dataset.pickupVersion = photo.pickup_version || '';
        card.dataset.pickupRevoked = String(Boolean(photo.pickup_revoked));

        const thumbWrap = document.createElement('button');
        thumbWrap.type = 'button';
        thumbWrap.className = 'w-full aspect-square overflow-hidden inc-thumb-bg inc-thumb-wrap';
        const img = document.createElement('img');
        img.src = `/api/admin/incoming/thumb/${encodeURIComponent(filename)}`;
        img.className = 'w-full h-full object-cover';
        img.alt = '';
        img.loading = 'lazy';
        thumbWrap.appendChild(img);
        const hiddenBadge = document.createElement('span');
        hiddenBadge.className = 'inc-hidden-badge';
        thumbWrap.appendChild(hiddenBadge);

        const body = document.createElement('div');
        body.className = 'p-2.5 space-y-2';
        const codeWrap = document.createElement('div');
        codeWrap.className = 'flex items-center justify-between rounded px-2.5 py-1.5 inc-code-bg inc-code';
        const codeLabel = document.createElement('span');
        codeLabel.className = 'text-xs text-sub font-light';
        codeLabel.textContent = t('photos.code');
        const codeValue = document.createElement('span');
        codeValue.className = 'font-mono text-base font-medium tracking-[0.2em] text-wa-gray select-all';
        codeValue.textContent = code || '—';
        codeWrap.append(codeLabel, codeValue);
        const pickupNote = renderPickupNote(photo);

        const printBtn = document.createElement('button');
        printBtn.dataset.filename = filename;
        printBtn.className = 'btn-secondary photo-action';
        printBtn.dataset.action = 'print';
        printBtn.textContent = t('print.btn');
        const galleryBtn = document.createElement('button');
        galleryBtn.className = 'btn-secondary photo-action';
        galleryBtn.dataset.filename = filename;
        galleryBtn.dataset.action = 'gallery';
        const deleteBtn = document.createElement('button');
        deleteBtn.dataset.filename = filename;
        deleteBtn.dataset.code = code || '';
        deleteBtn.className = 'btn-danger photo-action';
        deleteBtn.dataset.action = 'delete';
        deleteBtn.textContent = t('photos.delete');
        const actions = document.createElement('div');
        actions.className = 'photo-actions';
        actions.append(printBtn, galleryBtn, ...renderPickupActions(photo), deleteBtn);
        body.append(codeWrap, ...(pickupNote ? [pickupNote] : []), ...renderPhotoTerms(photo), actions);
        card.append(thumbWrap, body);
        applyGalleryHidden(card, Boolean(photo.gallery_hidden));
        return card;
    }

    function applyGalleryHidden(card, hidden) {
        card.dataset.galleryHidden = String(hidden);
        const badge = card.querySelector('.inc-hidden-badge');
        badge.textContent = t('photos.galleryHidden');
        badge.classList.toggle('hidden', !hidden);
        card.querySelector('[data-action="gallery"]').textContent = t(hidden ? 'photos.galleryShow' : 'photos.galleryHide');
    }

    async function togglePhotoGallery(btn) {
        const card = btn.closest('.inc-card');
        const hidden = card.dataset.galleryHidden !== 'true';
        btn.disabled = true;
        try {
            await axios.put(`${API_URL}/api/admin/incoming/${encodeURIComponent(btn.dataset.filename)}/gallery`, { hidden });
            applyGalleryHidden(card, hidden);
            showToast(t(hidden ? 'photos.galleryHiddenDone' : 'photos.galleryShownDone'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    document.getElementById('incomingGrid').addEventListener('click', (e) => {
        const card = e.target.closest('.inc-card');
        if (!card) return;
        if (_picked.active) { togglePhotoPicked(card.dataset.filename); return; }
        if (e.target.closest('.inc-thumb-wrap')) { openPhotoViewer(card.dataset.filename); return; }
        const btn = e.target.closest('[data-action="delete"]');
        if (btn) deleteIncomingPhoto(btn.dataset.filename, btn.dataset.code);
        const printBtn = e.target.closest('[data-action="print"]');
        if (printBtn) printIncomingPhoto(printBtn);
        const galleryBtn = e.target.closest('[data-action="gallery"]');
        if (galleryBtn) togglePhotoGallery(galleryBtn);
    });

    // 在管理員自己的瀏覽器開啟系統列印視窗（遠端經 ngrok 也可使用）
    function printIncomingPhoto(btn) {
        const area = document.getElementById('printArea');
        const img = document.createElement('img');
        img.onload = () => {
            window.print();
        };
        img.onerror = () => {
            area.textContent = '';
            showToast(t('print.fail'), 'error');
        };
        area.textContent = '';
        area.appendChild(img);
        img.src = `/static/incoming/${encodeURIComponent(btn.dataset.filename)}`;
    }
    window.addEventListener('afterprint', () => { document.getElementById('printArea').textContent = ''; });

    function prependIncomingCard(photo) {
        const { filename } = photo;
        const grid  = document.getElementById('incomingGrid');
        if (_incoming.seen.has(filename) || findIncomingCard(filename)) return;
        _incoming.seen.add(filename);
        _incoming.arrivals += 1;
        _incoming.total += 1;
        if (_incoming.page !== 1 || _incoming.query) {
            // 不在第一頁或正在搜尋：不打亂目前畫面，只提示有新照片
            setIncomingNewHint(_incoming.pendingNew + 1);
            updateIncomingCount();
            return;
        }
        _incoming.count += 1;
        const empty = grid.querySelector('.col-span-full');
        if (empty) empty.remove();
        grid.prepend(renderIncomingCard(photo));
        // 第一頁超過每頁數量時，把最舊的一張推到下一頁
        const cards = grid.querySelectorAll('.inc-card');
        if (cards.length > _incoming.pageSize) cards[cards.length - 1].remove();
        _incoming.pages = Math.max(1, Math.ceil(_incoming.count / _incoming.pageSize));
        updateIncomingCount();
        renderIncomingPager();
        updatePhotoSelection();
    }

    function findIncomingCard(filename) {
        return Array.from(document.querySelectorAll('#incomingGrid .inc-card'))
            .find(card => card.dataset.filename === filename);
    }

    async function deleteIncomingPhoto(filename, code) {
        if (!await confirmAction(t('confirm.deletePhoto', code || filename), { accept: t('photos.deleteAccept'), danger: true })) return;
        try {
            await axios.delete(`${API_URL}/api/admin/incoming/${encodeURIComponent(filename)}`);
            findIncomingCard(filename)?.remove();
            _picked.names.delete(filename);
            _incoming.seen.delete(filename);
            showToast(t('photos.deleted'));
            // 重新載入目前頁，讓下一頁的照片補上空位；伺服器會把超出範圍的頁碼夾回最後一頁
            await loadIncoming(_incoming.page);
        } catch (err) {
            showToast(t('err.delFail') + errorText(err), 'error');
        }
    }

    async function clearIncoming() {
        await loadIncoming();  // 張數以現在為準
        const { total, unusable, query } = _incoming;
        if (!total && !unusable) { showToast(t('photos.noPhotos')); return; }
        const message = [t('confirm.clearAll', total)];
        if (query) message.push(t('confirm.clearAllSearch'));
        if (unusable) message.push(t('confirm.clearAllUnusable', unusable));
        const proof = await confirmAction(message.join('\n'), {
            accept: total ? t('photos.clearAccept', total) : t('photos.clearUnusableAccept'), danger: true, requirePassword: true,
        });
        if (!proof) return;
        try {
            const res = await axios.delete(`${API_URL}/api/admin/incoming`, { data: proof });
            _incoming.seen.clear();
            setPhotoSelecting(false);
            setIncomingNewHint(0);
            loadIncoming(1);
            const failed = res.data.errors || [];
            if (failed.length) showToast(t('err.clearPartial', failed.length, failed.slice(0, 5).join('、')), 'error');
            else showToast(t('photos.cleared', res.data.count));
        } catch (err) {
            showToast(t('err.clearFail') + errorText(err), 'error');
        }
    }

    (function () {
        const isLocal = ['localhost', '127.0.0.1', '::1'].includes(window.location.hostname);
        if (!isLocal) {
            const btn = document.getElementById('openFolderBtn');
            if (btn) btn.style.display = 'none';
        }
    })();

    async function openIncomingFolder() {
        try {
            await axios.post(`${API_URL}/api/admin/open-incoming-folder`);
            showToast(t('photos.folderOpened'));
        } catch (err) {
            showToast(t('err.openFolderFail') + errorText(err), 'error');
        }
    }

