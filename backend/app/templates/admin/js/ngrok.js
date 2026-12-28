    // ═══════════════════════════════════════════════
    // ngrok
    // ═══════════════════════════════════════════════
    let _ngrok = null;   // 最近一次 /ngrok/status 的結果

    function applyNgrokUI() {
        const ngrok = _ngrok || {};
        const state = tunnelState('ngrok');
        const url = tunnelIsUp(state) ? _tunnel.public_url || '' : '';
        renderTunnelCard('ngrok', 'ngrok', t('status.running'));

        // Token 與網域只有 admin 能修改
        const editable = _logsIsSuperAdmin && !tunnelIsUp(state) && !tunnelIsBusy(state);
        ['ngrokTokenRow', 'ngrokDomainRow', 'ngrokActions'].forEach(id => {
            document.getElementById(id).classList.toggle('hidden', !editable);
        });
        const tokenInput = document.getElementById('ngrokTokenInput');
        tokenInput.disabled = Boolean(ngrok.token_from_env);
        tokenInput.placeholder = t(ngrok.token_from_env ? 'ngrok.tokenEnv' : ngrok.has_token ? 'ngrok.tokenKeep' : 'ngrok.tokenPlaceholder');
        document.getElementById('ngrokTokenSaved').classList.toggle('hidden', !ngrok.has_token || Boolean(ngrok.token_from_env));
        document.getElementById('ngrokTokenToggle').classList.toggle('hidden', Boolean(ngrok.token_from_env));
        const domainInput = document.getElementById('ngrokDomainInput');
        domainInput.disabled = Boolean(ngrok.domain_from_env);
        document.getElementById('ngrokDomainEnv').classList.toggle('hidden', !ngrok.domain_from_env);
        document.getElementById('ngrokSaveBtn').classList.toggle('hidden', Boolean(ngrok.token_from_env && ngrok.domain_from_env));
        document.getElementById('ngrokClearBtn').classList.toggle('hidden', !ngrok.has_stored);

        document.getElementById('ngrokUrlRow').classList.toggle('hidden', !url);
        const link = document.getElementById('ngrokUrlLink');
        link.href = url || '#';
        link.textContent = url;
    }

    async function loadNgrokStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/ngrok/status`);
            _ngrok = res.data;
            if (!isFormDirty('ngrok')) {
                document.getElementById('ngrokDomainInput').value = res.data.domain || '';
                saveFormSnapshot('ngrok');
            }
            applyNgrokUI();
            setLoadState('ngrok', 'ready');
        } catch (_) {
            setLoadState('ngrok', 'failed');
        }
    }

    function renderServiceStates() {
        renderTunnel();
        applyLineUI();
        toggleTokenVisibility(false);
        toggleCfTokenVisibility(false);
    }

    // 只送出有修改的欄位；沒有修改時回傳 false
    async function storeNgrokSettings() {
        const tokenInput = document.getElementById('ngrokTokenInput');
        const domainInput = document.getElementById('ngrokDomainInput');
        const token = tokenInput.value.trim();
        const domainChanged = domainInput.dataset.dirty === 'true';
        if (!token && !domainChanged) return false;
        if (domainChanged) await axios.post(`${API_URL}/api/admin/ngrok/domain`, { domain: domainInput.value.trim() });
        if (token) await axios.post(`${API_URL}/api/admin/ngrok/token`, { auth_token: token });
        tokenInput.value = '';
        saveFormSnapshot('ngrok');
        return true;
    }

    async function saveNgrokSettings() {
        try {
            showToast(t(await storeNgrokSettings() ? 'msg.saved' : 'msg.noChange'));
            await loadNgrokStatus();
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    function startNgrok() {
        if (tunnelNeedsException()) return startTunnelByException('ngrok', 'ngrok', 'ngrok');
        return runTunnelAction('ngrok', 'StartBtn', 'err.ngrokStartFail', async () => {
            await storeNgrokSettings();
            const res = await axios.post(`${API_URL}/api/admin/ngrok/start`, {});
            if (res.data.message) showToast(res.data.message);
        });
    }

    function stopNgrok() {
        return runTunnelAction('ngrok', 'StopBtn', 'err.ngrokStopFail',
            async () => {
                await axios.post(`${API_URL}/api/admin/ngrok/stop`);
                showToast(t('tunnel.stopped', TUNNEL_LABELS.ngrok));
            });
    }

    function clearNgrokCredentials() {
        return clearCredentials('ngrok.clearConfirm', `${API_URL}/api/admin/ngrok/config`, 'ngrok',
            ['ngrokTokenInput', 'ngrokDomainInput'], loadNgrokStatus);
    }

    function toggleTokenVisibility(shouldToggle = true) {
        const input  = document.getElementById('ngrokTokenInput');
        const toggleButton = document.getElementById('ngrokTokenToggle');
        if (shouldToggle) input.type = input.type === 'password' ? 'text' : 'password';
        toggleButton.textContent = input.type === 'password' ? t('btn.show') : t('btn.hide');
    }

    function copyNgrokUrl() {
        const link = document.getElementById('ngrokUrlLink');
        copyText(link.textContent, link);
    }

