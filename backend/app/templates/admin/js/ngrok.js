    // ═══════════════════════════════════════════════
    // ngrok
    // ═══════════════════════════════════════════════
    function applyNgrokUI(active, url, hasToken) {
        _ngrokUiState = { active, url, hasToken: hasToken ?? _ngrokUiState.hasToken };
        setOverview({ ngrok: Boolean(active && url), ngrokUrl: url || '' });
        const dot       = document.getElementById('ngrokDot');
        const label     = document.getElementById('ngrokStatus');
        const badge     = document.getElementById('ngrokBadge');
        const startBtn  = document.getElementById('ngrokStartBtn');
        const stopBtn   = document.getElementById('ngrokStopBtn');
        const tokenRow  = document.getElementById('ngrokTokenRow');
        const domainRow = document.getElementById('ngrokDomainRow');
        const urlRow    = document.getElementById('ngrokUrlRow');
        const urlLink   = document.getElementById('ngrokUrlLink');
        const savedBadge = document.getElementById('ngrokTokenSaved');

        if (active && url) {
            dot.style.background = '#4ade80';
            label.textContent    = t('status.running');
            badge.textContent    = t('status.connected');
            startBtn.classList.add('hidden');
            stopBtn.classList.remove('hidden');
            tokenRow.classList.add('hidden');
            domainRow.classList.add('hidden');
            urlRow.classList.remove('hidden');
            urlLink.href        = url;
            urlLink.textContent = url;
        } else {
            dot.style.background = 'var(--wa-light)';
            label.textContent    = t('status.stopped');
            badge.textContent    = '';
            startBtn.classList.remove('hidden');
            stopBtn.classList.add('hidden');
            // Token 與網域只有 admin 能修改，子帳號以既有設定啟動
            tokenRow.classList.toggle('hidden', !_logsIsSuperAdmin);
            domainRow.classList.toggle('hidden', !_logsIsSuperAdmin);
            urlRow.classList.add('hidden');
            if (savedBadge) {
                savedBadge.textContent = t('ngrok.tokenSaved');
                savedBadge.classList.toggle('hidden', !_ngrokUiState.hasToken);
            }
        }
    }

    async function loadNgrokStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/ngrok/status`);
            applyNgrokUI(res.data.active, res.data.public_url, res.data.has_token);
            const domainInput = document.getElementById('ngrokDomainInput');
            if (!res.data.active && document.activeElement !== domainInput) {
                domainInput.value = res.data.domain || '';
            }
            saveFormSnapshot('ngrok');
        } catch (_) {}
    }

    let _ngrokUiState = { active: false, url: null, hasToken: false };
    let _lineUiState = { configured: false, webhookUrl: null };

    function renderServiceStates() {
        applyNgrokUI(_ngrokUiState.active, _ngrokUiState.url, _ngrokUiState.hasToken);
        applyLineUI(_lineUiState.configured, _lineUiState.webhookUrl);
        toggleTokenVisibility(false);
        if (_cf) applyCloudflareUI();
        toggleCfTokenVisibility(false);
    }

    async function startNgrok() {
        const btn   = document.getElementById('ngrokStartBtn');
        const token = document.getElementById('ngrokTokenInput').value.trim();
        btn.disabled    = true;
        btn.textContent = t('loading');
        try {
            const domainInput = document.getElementById('ngrokDomainInput');
            if (_logsIsSuperAdmin && token) {
                await axios.post(`${API_URL}/api/admin/ngrok/token`, { auth_token: token });
            }
            if (_logsIsSuperAdmin && domainInput.dataset.dirty === 'true') {
                await axios.post(`${API_URL}/api/admin/ngrok/domain`, { domain: domainInput.value.trim() });
            }
            const res = await axios.post(`${API_URL}/api/admin/ngrok/start`, {});
            applyNgrokUI(res.data.active, res.data.public_url);
            saveFormSnapshot('ngrok');
            if (res.data.message) showToast(res.data.message);
            loadLineConfig();
            loadCloudflareStatus();
        } catch (err) {
            showToast(t('err.ngrokStartFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            btn.disabled    = false;
            btn.textContent = t('ngrok.start');
        }
    }

    async function stopNgrok() {
        const btn = document.getElementById('ngrokStopBtn');
        btn.disabled = true;
        btn.textContent = t('loading');
        try {
            await axios.post(`${API_URL}/api/admin/ngrok/stop`);
            applyNgrokUI(false, null);
            loadLineConfig();
            loadCloudflareStatus();
        } catch (err) {
            showToast(t('err.ngrokStopFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            btn.disabled = false;
            btn.textContent = t('ngrok.stop');
        }
    }

    function toggleTokenVisibility(shouldToggle = true) {
        const input  = document.getElementById('ngrokTokenInput');
        const toggleButton = document.getElementById('ngrokTokenToggle');
        if (shouldToggle) input.type = input.type === 'password' ? 'text' : 'password';
        toggleButton.textContent = input.type === 'password' ? t('btn.show') : t('btn.hide');
    }

    function copyNgrokUrl() {
        const url = document.getElementById('ngrokUrlLink').href;
        if (url && url !== location.href) navigator.clipboard.writeText(url);
    }

