    // ═══════════════════════════════════════════════
    // 活動統計
    // ═══════════════════════════════════════════════
    const EVENT_REFRESH_MS = 30000;
    let _stats = null;

    function _statsEl(tag, className, text) {
        const el = document.createElement(tag);
        el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    function _pickedText(row) {
        return row.total ? `${row.picked}（${Math.round(row.picked / row.total * 100)}%）` : '0';
    }

    function renderStats() {
        document.getElementById('statsResetBtn').classList.toggle('hidden', !_logsIsSuperAdmin);
        if (!_stats) return;
        const { totals, templates, days, since } = _stats;
        document.getElementById('statsSince').textContent = t('stats.since', since.slice(0, 16).replace('T', ' '));

        document.getElementById('statsTotals').replaceChildren(...[
            ['stats.total', totals.total],
            ['stats.picked', _pickedText(totals)],
            ['stats.selfie', totals.selfie],
            ['stats.camera', totals.camera],
            ['stats.upload', totals.upload],
        ].map(([label, value]) => {
            const tile = _statsEl('div', 'stats-tile');
            tile.append(_statsEl('span', 'stats-tile-label', t(label)), _statsEl('span', 'stats-tile-value', value));
            return tile;
        }));

        const max = Math.max(1, ...templates.map(item => item.count));
        document.getElementById('statsTemplates').replaceChildren(...(templates.length ? templates.map(item => {
            const row = _statsEl('div', 'stats-bar');
            const head = _statsEl('div', 'stats-bar-head');
            head.append(_statsEl('span', '', item.name), _statsEl('span', '', t('stats.times', item.count)));
            const track = _statsEl('div', 'stats-bar-track');
            const fill = _statsEl('div', 'stats-bar-fill');
            fill.style.width = `${item.count / max * 100}%`;
            track.appendChild(fill);
            row.append(head, track);
            return row;
        }) : [_statsEl('p', 'stats-empty', t('stats.noTemplates'))]));

        document.getElementById('statsDays').replaceChildren(...(days.length
            ? days.map(day => _ovRow(day.date, t('stats.dayRow', day.total, _pickedText(day))))
            : [_ovRow(t('stats.noDays'))]));
    }

    async function loadStats() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/stats`);
            _stats = res.data;
            renderStats();
        } catch (err) {
            if (!_stats) showToast(t('stats.loadFail'), 'error');
        }
    }

    async function resetStats() {
        if (!await confirmAction(t('stats.resetConfirm'), { accept: t('stats.reset'), danger: true })) return;
        try {
            const res = await axios.post(`${API_URL}/api/admin/stats/reset`);
            _stats = res.data;
            renderStats();
            showToast(t('stats.resetDone'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    // 剩餘空間沒有其他頁面會載入，所以總覽自己讀取（所有帳號都看得到，現場人員才能及時處理）
    async function loadStorageStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/storage-status`);
            setOverview({ storage: res.data });
        } catch (_) {}
    }

    // 總覽與統計頁開著時定期更新
    setInterval(() => {
        if (isPageActive('overview')) loadStorageStatus();
        if (isPageActive('overview') || isPageActive('photos')) loadPickupStatus();
        if (isPageActive('stats')) loadStats();
    }, EVENT_REFRESH_MS);
