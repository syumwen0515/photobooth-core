    // ═══════════════════════════════════════════════
    // 導覽：左側選單 / 手機下拉選單 → 一次顯示一個頁面
    // ═══════════════════════════════════════════════
    const PAGE_IDS = Array.from(document.querySelectorAll('.admin-page')).map(p => p.dataset.page);
    const DEFAULT_PAGE = 'overview';
    // 舊版分頁網址（#system 等）導向新頁面，書籤與文件連結仍可用
    const PAGE_ALIASES = {
        activities: 'selfie', home: 'look', appearance: 'look', connections: 'ngrok', services: 'ngrok',
        security: 'accounts', system: 'perf', maintenance: 'perf',
    };
    let _currentPage = null;

    function currentPage() { return _currentPage; }
    function isPageActive(pageId) { return _currentPage === pageId && !document.hidden; }

    function _pageCards(pageId) {
        return Array.from(document.getElementById(`page-${pageId}`).children);
    }

    function isPageAvailable(pageId) {
        if (pageId === DEFAULT_PAGE) return true;
        const cards = _pageCards(pageId);
        return cards.length > 0 && !cards.every(card => card.classList.contains('hidden'));
    }

    function renderPageHeader() {
        const page = document.getElementById(`page-${_currentPage}`);
        if (!page) return;
        document.getElementById('pageCrumb').textContent = t(`nav.group.${page.dataset.group}`);
        document.getElementById('pageTitle').textContent = t(`nav.${_currentPage}`);
        document.title = `${t(`nav.${_currentPage}`)} · ${t('brand.title')} ${t('page.titleSuffix')}`;

        // 一頁有兩張以上卡片時，標題下方列出跳轉標籤；只有一張時省略卡片自己的重複標題
        const visible = _pageCards(_currentPage).filter(card => !card.classList.contains('hidden') && card.id !== 'overviewCard');
        page.classList.toggle('single-card', visible.length === 1);
        const jump = document.getElementById('pageJump');
        jump.replaceChildren();
        if (visible.length > 1) {
            visible.forEach(card => {
                const title = card.querySelector('.card-title');
                if (!title) return;
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'page-jump-btn';
                btn.textContent = title.textContent.trim();
                btn.addEventListener('click', () => card.scrollIntoView({ behavior: 'smooth', block: 'start' }));
                jump.appendChild(btn);
            });
        }
        jump.classList.toggle('hidden', jump.childElementCount === 0);
    }

    // 每次切換頁面都留下瀏覽紀錄，上一頁才會回到剛才的頁面。
    // 紀錄裡存第幾筆，使用者選擇不離開時才知道要走回幾步
    let _historyIndex = 0;

    function _recordPage(pageId, replace) {
        if (!replace) _historyIndex += 1;
        history[replace ? 'replaceState' : 'pushState']({ pbIndex: _historyIndex }, '', `#${pageId}`);
    }

    let _askingToLeave = false;

    async function _onHistoryMove() {
        // 從網址列輸入 #頁面 時是新的一筆，還沒有編號
        if (history.state?.pbIndex === undefined) history.replaceState({ pbIndex: _historyIndex + 1 }, '');
        if (history.state.pbIndex === _historyIndex) return;
        const back = () => history.go(_historyIndex - history.state.pbIndex);
        // 正在問要不要放棄變更時又按一次上一頁：當成不離開
        if (_askingToLeave) { settleConfirmation(false); return; }
        // 視窗開著時按上一頁只關閉視窗
        if (closeOpenDialog()) { back(); return; }
        _askingToLeave = true;
        const leave = pageFromHash() === _currentPage || await confirmSectionChange();
        _askingToLeave = false;
        if (!leave) { back(); return; }
        _historyIndex = history.state.pbIndex;
        const target = pageFromHash();
        _activatePage(isPageAvailable(target) ? target : DEFAULT_PAGE, { replace: true });
        window.scrollTo(0, 0);
    }

    function closeOpenDialog() {
        if (_confirmResolver) { settleConfirmation(false); return true; }
        if (closePhotoViewer()) return true;
        if (_pwTarget) { closePwModal(); return true; }
        return false;
    }

    function _activatePage(pageId, { replace = false } = {}) {
        _currentPage = pageId;
        document.querySelectorAll('.admin-page').forEach(p => p.classList.toggle('active', p.dataset.page === pageId));
        document.querySelectorAll('.nav-item').forEach(item => {
            const on = item.dataset.page === pageId;
            item.classList.toggle('active', on);
            if (on) item.setAttribute('aria-current', 'page'); else item.removeAttribute('aria-current');
        });
        document.getElementById('navSelect').value = pageId;
        _recordPage(pageId, replace);
        renderPageHeader();
        onPageShown(pageId);
    }

    async function showPage(pageId, { focus = false } = {}) {
        if (!PAGE_IDS.includes(pageId) || !isPageAvailable(pageId)) pageId = DEFAULT_PAGE;
        if (pageId === _currentPage) return;
        if (_currentPage && hasUnsavedChanges() && !(await confirmSectionChange())) {
            document.getElementById('navSelect').value = _currentPage;
            return;
        }
        _activatePage(pageId);
        window.scrollTo(0, 0);
        if (focus) document.getElementById('pageMain').focus({ preventScroll: true });
    }

    // 切換頁面時才載入或輪詢的資料
    function onPageShown(pageId) {
        if (typeof updatePerfPolling === 'function') updatePerfPolling();
        if (typeof updateLogsPolling === 'function') updateLogsPolling();
        if (pageId === 'audit' && _logsIsSuperAdmin) loadAudit();
        if (pageId === 'logs' && _logsIsSuperAdmin) loadLogs();
        if (['overview', 'ngrok', 'cloudflare'].includes(pageId) && _tunnelCheckedAt) loadTunnelStatus();
        if (pageId === 'overview') { refreshOverview(); loadStorageStatus(); }
        if (pageId === 'stats') loadStats();
        if (pageId === 'cloudflare') loadCloudflareStatus();
    }

    // 頁面的卡片全部對目前帳號隱藏（例如子帳號的「系統」頁）時，連選單項目一起隱藏
    function updateNavVisibility({ redirect = true } = {}) {
        PAGE_IDS.forEach(pageId => {
            const available = isPageAvailable(pageId);
            document.querySelectorAll(`.nav-item[data-page="${pageId}"]`).forEach(el => el.classList.toggle('hidden', !available));
            const option = document.querySelector(`#navSelect option[value="${pageId}"]`);
            if (option) { option.hidden = !available; option.disabled = !available; }
        });
        document.querySelectorAll('.nav-group').forEach(group => {
            let el = group.nextElementSibling;
            let any = false;
            while (el && el.classList.contains('nav-item')) {
                if (!el.classList.contains('hidden')) any = true;
                el = el.nextElementSibling;
            }
            group.classList.toggle('hidden', !any);
        });
        document.querySelectorAll('#navSelect optgroup').forEach(group => {
            group.hidden = Array.from(group.children).every(option => option.hidden);
        });
        if (redirect && _currentPage && !isPageAvailable(_currentPage)) _activatePage(DEFAULT_PAGE, { replace: true });
        else if (_currentPage) renderPageHeader();
    }

    function pageFromHash() {
        const hash = location.hash.slice(1);
        const pageId = PAGE_ALIASES[hash] || hash;
        return PAGE_IDS.includes(pageId) ? pageId : DEFAULT_PAGE;
    }

    function initNavigation() {
        document.querySelectorAll('.nav-item, [data-page-link]').forEach(link => {
            link.addEventListener('click', event => {
                event.preventDefault();
                showPage(link.dataset.page || link.dataset.pageLink, { focus: true });
            });
        });
        document.getElementById('navSelect').addEventListener('change', event => showPage(event.target.value));
        document.addEventListener('click', event => {
            const target = event.target.closest('[data-goto]');
            if (target) showPage(target.dataset.goto, { focus: true });
        });
        history.scrollRestoration = 'manual';
        _historyIndex = history.state?.pbIndex ?? 0;
        window.addEventListener('popstate', _onHistoryMove);
        _activatePage(pageFromHash(), { replace: true });
        // 帳號權限載入前先隱藏只有 admin 才有內容的頁面，避免閃現；確定權限後（loadAccounts）才決定要不要導回總覽
        updateNavVisibility({ redirect: false });
    }

    // ═══════════════════════════════════════════════
    // 未儲存提示：每張卡片的動作列顯示「有幾項變更尚未儲存」
    // ═══════════════════════════════════════════════
    function updateUnsavedHints() {
        const counts = new Map();
        _formGroups.forEach(group => group.controls.forEach(control => {
            if (!control || control.dataset.dirty !== 'true') return;
            const card = control.closest('.wa-card');
            if (card) counts.set(card, (counts.get(card) || 0) + 1);
        }));
        document.querySelectorAll('.card-actions').forEach(row => {
            if (row.id === 'tplEdActions') return;  // 模板編輯器自己計算（_edUpdateDirty）
            const n = counts.get(row.closest('.wa-card')) || 0;
            if (n) row.dataset.unsaved = t('unsaved.count', n);
            else delete row.dataset.unsaved;
        });
    }

