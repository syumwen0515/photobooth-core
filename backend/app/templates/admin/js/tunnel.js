    // ═══════════════════════════════════════════════
    // 外網通道共用狀態：ngrok 與 Cloudflare 卡片、總覽、平板網址都看這份
    // ═══════════════════════════════════════════════
    const TUNNEL_LABELS = { ngrok: 'ngrok', cloudflare: 'Cloudflare Tunnel' };
    const BLOCKED_WITH_REASON = ['unconfirmed', 'crashed', 'upgraded', 'reused', 'leftover', 'exception'];  // 沒有自動恢復，而且不是因為改過設定
    const TUNNEL_POLL_MS = 30000;
    const TUNNEL_POLL_BUSY_MS = 5000;  // 啟動中、重試中等會自己變化的狀態
    let _tunnel = null;                // 最近一次 /tunnel/status 的結果
    let _tunnelCheckedAt = null;       // 最後一次確認成功的時間（這台裝置的時間）
    let _tunnelStale = false;          // 最近一次查詢失敗，畫面上是舊狀態
    let _tunnelTimer = null;
    let _tunnelLocalAction = false;    // 這個頁面正在執行啟動或停止，按鈕由它控制

    function tunnelState(provider) {
        return _tunnel?.provider === provider ? _tunnel.state : 'stopped';
    }

    function tunnelIsUp(state) { return state === 'running' || state === 'reconnecting'; }
    function tunnelIsBusy(state) { return state === 'starting' || state === 'stopping'; }

    function tunnelCheckedText() {
        if (!_tunnelCheckedAt) return '';
        return t('tunnel.checked', _tunnelCheckedAt.toLocaleTimeString(_lang, { hour12: false }));
    }

    // 紀錄沒有寫入磁碟時的說明；只有確實記在備用位置時，才能說重開後不會啟動
    function tunnelUnsavedText(tunnel) {
        if (!tunnel.unsaved) return '';
        const stopped = tunnel.state === 'stopped' || tunnel.state === 'unconfirmed';
        return t(tunnel.record_certain ? 'tunnel.unsavedCertain' : stopped ? 'tunnel.unsavedStopped' : 'tunnel.unsaved')
            + (tunnel.save_problem ? t('tunnel.reason', t(`tunnel.disk.${tunnel.save_problem}`)) : '');
    }

    // 伺服器的訊息只有中文；英文介面依剛讀到的狀態說明同樣的事：程序有沒有結束、紀錄有沒有保存
    function tunnelStopProblem(provider, err) {
        if (_lang !== 'en' || _tunnelStale || err.response?.status !== 500 || !(_tunnel?.leftover || _tunnel?.unsaved)) return errorText(err);
        return [t(_tunnel.leftover ? 'tunnel.leftover' : 'tunnel.stopped', TUNNEL_LABELS[provider]), tunnelUnsavedText(_tunnel)].filter(Boolean).join('. ');
    }

    // 需要讓管理員知道的事；沒有就是空陣列
    function tunnelWarnings() {
        const tunnel = _tunnel || {};
        const label = TUNNEL_LABELS[tunnel.provider];
        const reason = tunnel.last_error ? t('tunnel.reason', tunnel.last_error) : '';
        const warnings = [];
        if (_tunnelStale) warnings.push(t('tunnel.stale'));
        const unsaved = tunnelUnsavedText(tunnel);
        if (unsaved) warnings.push(unsaved);
        if (['damaged', 'unreadable'].includes(tunnel.blocked)) warnings.push(t(`tunnel.blocked.${tunnel.blocked}`));
        if (tunnel.leftover && tunnel.leftover_kinds?.own !== 0) warnings.push(t('tunnel.leftover'));
        if (tunnel.leftover_state) warnings.push(t('tunnel.leftoverUnverified'));
        if (tunnel.state === 'reconnecting') warnings.push(t('tunnel.reconnecting', label));
        if (tunnel.state === 'retrying') {
            warnings.push(t('tunnel.retrying', label, Math.min(tunnel.attempt + 1, tunnel.max_attempts), tunnel.max_attempts, tunnel.retry_in ?? 0) + reason);
        }
        if (tunnel.state === 'failed') warnings.push(t('tunnel.failed', label, tunnel.max_attempts) + reason);
        if (tunnel.state === 'unapproved') warnings.push(t(tunnel.leftover ? 'tunnel.blocked.leftover' : tunnel.blocked === 'leftover' ? 'tunnel.blocked.leftoverGone' : BLOCKED_WITH_REASON.includes(tunnel.blocked) ? `tunnel.blocked.${tunnel.blocked}` : 'tunnel.unapproved', label));
        else if (tunnelIsUp(tunnel.state) && tunnel.auto_recover === false) warnings.push(t(tunnel.blocked === 'exception' ? 'tunnel.exceptionRunning' : tunnel.unsaved && !tunnel.record_certain ? 'tunnel.noAutoRecoverUnsaved' : 'tunnel.noAutoRecover', label));
        if (tunnel.url_changed) warnings.push(t('tunnel.urlChanged'));
        if (tunnel.temporary) warnings.push(t(tunnel.provider === 'ngrok' ? 'tunnel.temporaryNgrok' : 'tunnel.temporary'));
        return warnings;
    }

    // 兩張卡片相同的部分：燈號、狀態文字、確認時間、提醒與啟動／停止按鈕
    function renderTunnelCard(provider, prefix, runningText) {
        const el = suffix => document.getElementById(prefix + suffix);
        const state = tunnelState(provider);
        const up = tunnelIsUp(state);
        const color = state === 'running' ? 'ok' : state === 'failed' || state === 'unapproved' ? 'error' : state === 'stopped' ? 'off' : 'warn';
        el('Dot').className = `status-dot status-${color}`;
        el('Status').textContent = state === 'running' ? runningText : t(`tunnel.state.${state}`);
        el('Checked').textContent = tunnelCheckedText();
        // 舊程序的警告擋下兩種通道的啟動，所以兩張卡片都說明
        const warnings = _tunnel?.provider === provider ? tunnelWarnings() : _tunnel?.leftover_state ? [t('tunnel.leftoverUnverified')] : [];
        const waiting = ['retrying', 'failed', 'unapproved', 'unconfirmed'].includes(state);
        const reconfirm = up && _tunnel.auto_recover === false && !_tunnel.leftover_state;  // 設定改過：admin 再按一次啟動，不中斷通道
        const startable = (!up || reconfirm) && state !== 'stopping';
        const notes = warnings.map(text => `⚠ ${text}`);
        if (startable && !_logsIsSuperAdmin) notes.push(t('tunnel.adminOnly'));  // 伺服器端同樣限制
        el('Notice').textContent = notes.join('\n');
        el('Notice').classList.toggle('hidden', !notes.length);
        const startBtn = el('StartBtn'), stopBtn = el('StopBtn');
        startBtn.classList.toggle('hidden', !startable || !_logsIsSuperAdmin);
        const dismissBtn = el('DismissBtn');
        dismissBtn.classList.toggle('hidden', !_logsIsSuperAdmin || !_tunnel?.leftover_state);
        stopBtn.classList.toggle('hidden', !(up || waiting || state === 'stopping'));
        if (_tunnelLocalAction) return;
        const busy = tunnelIsBusy(_tunnel?.state);
        startBtn.disabled = stopBtn.disabled = dismissBtn.disabled = busy;
        startBtn.textContent = state === 'starting' ? t('loading') : t(reconfirm ? 'tunnel.reconfirm' : state === 'retrying' || state === 'failed' ? 'tunnel.retryNow' : `${prefix}.start`);
        stopBtn.textContent = state === 'stopping' ? t('loading') : t(state === 'retrying' ? 'tunnel.stopRetry' : `${prefix}.stop`);
    }

    function renderTunnel() {
        const provider = _tunnel?.provider;
        const up = tunnelIsUp(_tunnel?.state);
        const url = _tunnel?.public_url || '';
        setOverview({
            tunnel: _tunnel, tunnelStale: _tunnelStale,
            ngrok: _tunnel && provider === 'ngrok' && up, ngrokUrl: provider === 'ngrok' ? url : '',
            cloudflare: _tunnel && provider === 'cloudflare' && up, cloudflareUrl: provider === 'cloudflare' ? url : '',
        });
        applyNgrokUI();
        applyCloudflareUI();
        renderKioskUrl();
    }

    async function loadTunnelStatus() {
        clearTimeout(_tunnelTimer);
        const before = _tunnel;
        try {
            const res = await axios.get(`${API_URL}/api/admin/tunnel/status`);
            _tunnel = res.data;
            _tunnelCheckedAt = new Date();
            _tunnelStale = false;
        } catch (_) {
            _tunnelStale = true;
        }
        renderTunnel();
        const changed = ['provider', 'state', 'public_base_url'].some(key => before?.[key] !== _tunnel?.[key]);
        if (before && changed) {
            loadNgrokStatus();
            loadCloudflareStatus();
            loadLineConfig();
        }
        clearTimeout(_tunnelTimer);
        const settled = ['running', 'stopped', 'failed', 'unapproved', 'unconfirmed'].includes(_tunnel?.state);
        _tunnelTimer = setTimeout(pollTunnelStatus, settled ? TUNNEL_POLL_MS : TUNNEL_POLL_BUSY_MS);
    }

    // 頁面在背景時不查詢，切回來立刻更新
    function pollTunnelStatus() {
        if (!document.hidden) loadTunnelStatus();
    }
    document.addEventListener('visibilitychange', () => { if (!document.hidden && _tunnelCheckedAt) loadTunnelStatus(); });

    // 啟動或停止：進行中鎖住兩個按鈕，完成後重新讀取狀態
    async function runTunnelAction(prefix, button, failKey, action) {
        if (_tunnelLocalAction) return;
        _tunnelLocalAction = true;
        const buttons = ['ngrokStartBtn', 'ngrokStopBtn', 'ngrokDismissBtn', 'cfStartBtn', 'cfStopBtn', 'cfDismissBtn'].map(id => document.getElementById(id));
        buttons.forEach(item => { item.disabled = true; });
        document.getElementById(prefix + button).textContent = t('loading');
        let failure = null;
        try {
            await action();
        } catch (err) {
            failure = err;
        } finally {
            _tunnelLocalAction = false;
            await loadTunnelStatus();
        }
        if (!failure) return;
        const provider = prefix === 'ngrok' ? 'ngrok' : 'cloudflare';
        showToast(t(failKey) + (button === 'StopBtn' ? tunnelStopProblem(provider, failure) : errorText(failure)), 'error');
    }

    // 舊程序認不出來或屬於另一份安裝：一般啟動不算同意，要看過說明並重新驗證。伺服器會核對畫面上看到的狀態
    function tunnelNeedsException() {
        return Boolean(_tunnel?.leftover_state) && !_tunnel.leftover_kinds.own && !tunnelIsUp(_tunnel.state);
    }

    async function _confirmLeftovers(key, accept, provider) {
        const { leftover_state, leftover_kinds } = _tunnel;
        const found = ['unidentified', 'foreign'].filter(kind => leftover_kinds[kind]).map(kind => t(`tunnel.kind.${kind}`, leftover_kinds[kind]));
        const proof = await confirmAction(t(key, found.join(t('list.separator')), TUNNEL_LABELS[provider]),
            { accept: t(accept), danger: true, requirePassword: true });
        return proof && { ...proof, leftover_state };
    }

    async function startTunnelByException(provider, prefix, formKey) {
        if (_formGroups.get(formKey).controls.some(control => control.dataset.dirty === 'true')) {
            showToast(t('tunnel.saveFirst'), 'error');
            return;
        }
        const body = await _confirmLeftovers('tunnel.exceptionConfirm', 'tunnel.exceptionAccept', provider);
        if (!body) return;
        await runTunnelAction(prefix, 'StartBtn', `err.${prefix}StartFail`, async () => {
            await axios.post(`${API_URL}/api/admin/tunnel/exception-start`, { ...body, provider });
            showToast(t('tunnel.exceptionStarted', TUNNEL_LABELS[provider]));
        });
    }

    async function dismissLeftovers(provider, prefix) {
        const body = await _confirmLeftovers('tunnel.dismissConfirm', 'tunnel.dismissAccept', provider);
        if (!body) return;
        await runTunnelAction(prefix, 'DismissBtn', 'err.dismissFail', async () => {
            const res = await axios.post(`${API_URL}/api/admin/tunnel/leftovers/dismiss`, body);
            showToast(t(res.data.saved ? 'tunnel.dismissed' : 'tunnel.dismissedUnsaved'), res.data.saved ? 'success' : 'error');
        });
    }

    // 清除憑證：確認後刪除，並清空畫面上的欄位
    async function clearCredentials(confirmKey, url, formKey, inputIds, reload) {
        if (!(await confirmAction(t(confirmKey), { accept: t('btn.clearCredentials'), danger: true }))) return;
        try {
            const res = await axios.delete(url);
            inputIds.forEach(id => { document.getElementById(id).value = ''; });
            saveFormSnapshot(formKey);
            showToast(res.data.message);
            await reload();
        } catch (err) {
            showToast(t('err.clearFail') + errorText(err), 'error');
        }
    }

