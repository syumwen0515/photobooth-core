    // ═══════════════════════════════════════════════
    // Cloudflare Tunnel（cloudflared）
    // ═══════════════════════════════════════════════
    const CF_API = `${API_URL}/api/admin/cloudflare`;
    let _cf = null;   // 最近一次 /cloudflare/status 的結果

    function _cfModeLabel(mode) {
        return t(mode === 'token' ? 'cf.modeToken' : 'cf.modeQuick').replace(/（.*$|\s*\(.*$/, '');
    }

    function updateCloudflareFormRows() {
        const isAdmin = _logsIsSuperAdmin;
        const state = tunnelState('cloudflare');
        const running = tunnelIsUp(state) || tunnelIsBusy(state);
        const mode = document.getElementById('cfModeSelect').value;
        document.querySelectorAll('#cloudflareCard .cf-admin-row').forEach(row => {
            const tokenOnly = row.classList.contains('cf-token-row');
            row.classList.toggle('hidden', !isAdmin || running || (tokenOnly && mode !== 'token'));
        });
        const port = _cf?.port || location.port || '8000';
        document.getElementById('cfHint').textContent =
            (running && _cf?.mode || mode) === 'token' ? t('cf.hintToken', port) : t('cf.hintQuick');
    }

    function applyCloudflareUI() {
        const cf = _cf || {};
        const active = tunnelIsUp(tunnelState('cloudflare'));
        const url = active ? _tunnel.public_url || '' : '';
        renderTunnelCard('cloudflare', 'cf', cf.mode ? t('cf.modeRunning', _cfModeLabel(cf.mode)) : t('status.running'));
        document.getElementById('cfClearBtn').classList.toggle('hidden', !cf.has_stored);
        if (!_cf) { updateCloudflareFormRows(); return; }

        const binaryStatus = document.getElementById('cfBinaryStatus');
        const installBtn = document.getElementById('cfInstallBtn');
        if (cf.binary_found) {
            binaryStatus.textContent = t('cf.binaryFound', cf.binary_version || '');
        } else if (!cf.can_download) {
            binaryStatus.textContent = t('cf.binaryManual');
        } else {
            binaryStatus.textContent = t(_logsIsSuperAdmin ? 'cf.binaryMissing' : 'cf.binaryMissingSub');
        }
        installBtn.classList.toggle('hidden', Boolean(cf.binary_found) || !cf.can_download || !_logsIsSuperAdmin);
        document.getElementById('cfBinaryRow').classList.toggle('hidden', active && cf.binary_found);

        const urlRow = document.getElementById('cfUrlRow');
        urlRow.classList.toggle('hidden', !(active && url));
        const link = document.getElementById('cfUrlLink');
        link.href = url || '#';
        link.textContent = url;

        const tokenInput = document.getElementById('cfTokenInput');
        tokenInput.disabled = Boolean(cf.token_from_env);
        tokenInput.placeholder = t(cf.token_from_env ? 'cf.tokenEnv' : cf.has_token ? 'ngrok.tokenKeep' : 'cf.tokenPlaceholder');
        document.getElementById('cfTokenSaved').classList.toggle('hidden', !cf.has_token || Boolean(cf.token_from_env));
        const hostInput = document.getElementById('cfHostnameInput');
        hostInput.disabled = Boolean(cf.hostname_from_env);
        hostInput.placeholder = t(cf.hostname_from_env ? 'cf.hostnameEnv' : 'cf.hostnamePlaceholder');

        const warnings = [];
        if (!active && cf.ngrok_active) warnings.push(t('cf.warnNgrok'));
        if (active && !url) warnings.push(t('cf.warnNoUrl'));
        if (active && cf.ingress_mismatch) warnings.push(t('cf.warnIngress', cf.ingress_mismatch, cf.port));
        const warn = document.getElementById('cfWarning');
        warn.textContent = warnings.join('\n');
        warn.classList.toggle('hidden', !warnings.length);
        const error = document.getElementById('cfError');
        error.textContent = cf.last_error ? t('cf.lastError', cf.last_error) : '';
        error.classList.toggle('hidden', !cf.last_error);
        const output = cf.recent_output || [];
        document.getElementById('cfOutput').textContent = output.join('\n');
        const outputBox = document.getElementById('cfOutputBox');
        outputBox.classList.toggle('hidden', !output.length);
        if (cf.last_error && output.length) outputBox.open = true;
        updateCloudflareFormRows();
    }

    async function loadCloudflareStatus() {
        try {
            const res = await axios.get(`${CF_API}/status`);
            _cf = res.data;
            if (!isFormDirty('cloudflare')) {
                document.getElementById('cfModeSelect').value = res.data.configured_mode || 'quick';
                document.getElementById('cfHostnameInput').value = res.data.hostname || '';
                saveFormSnapshot('cloudflare');
            }
            applyCloudflareUI();
            _settingsLoaded.add('cloudflare');
        } catch (_) {
            settingsLoadFailed('cloudflare');
        }
    }

    async function storeCloudflareSettings() {
        await axios.post(`${CF_API}/config`, {
            mode: document.getElementById('cfModeSelect').value,
            token: document.getElementById('cfTokenInput').value.trim(),
            hostname: document.getElementById('cfHostnameInput').value.trim(),
        });
        document.getElementById('cfTokenInput').value = '';
        saveFormSnapshot('cloudflare');
    }

    async function saveCloudflareSettings() {
        if (!(await ensureSettingsLoaded('cloudflare', loadCloudflareStatus))) return;
        try {
            await storeCloudflareSettings();
            showToast(t('msg.saved'));
            await loadCloudflareStatus();
        } catch (err) {
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    async function startCloudflare() {
        if (_logsIsSuperAdmin && !(await ensureSettingsLoaded('cloudflare', loadCloudflareStatus))) return;
        await runTunnelAction('cf', 'StartBtn', 'err.cfStartFail', async () => {
            if (_logsIsSuperAdmin) await storeCloudflareSettings();
            const res = await axios.post(`${CF_API}/start`);
            showToast(res.data.message, res.data.public_url ? 'success' : 'error');
        });
        loadCloudflareStatus();  // 失敗時也要更新「最近輸出」與原因
    }

    function stopCloudflare() {
        return runTunnelAction('cf', 'StopBtn', 'err.cfStopFail', () => axios.post(`${CF_API}/stop`));
    }

    function clearCloudflareCredentials() {
        return clearCredentials('cf.clearConfirm', `${CF_API}/config`, 'cloudflare',
            ['cfTokenInput', 'cfHostnameInput'], loadCloudflareStatus);
    }

    async function installCloudflared() {
        try {
            const res = await axios.post(`${CF_API}/install`);
            showToast(res.data.message);
            await loadCloudflareStatus();
        } catch (err) {
            showToast(t('err.cfInstallFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    function toggleCfTokenVisibility(shouldToggle = true) {
        const input = document.getElementById('cfTokenInput');
        if (shouldToggle) input.type = input.type === 'password' ? 'text' : 'password';
        document.getElementById('cfTokenToggle').textContent = input.type === 'password' ? t('btn.show') : t('btn.hide');
    }

