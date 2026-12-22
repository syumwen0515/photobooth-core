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
        const running = Boolean(_cf && (_cf.active || _cf.starting));
        const mode = document.getElementById('cfModeSelect').value;
        document.querySelectorAll('#cloudflareCard .cf-admin-row').forEach(row => {
            const tokenOnly = row.classList.contains('cf-token-row');
            row.classList.toggle('hidden', !isAdmin || running || (tokenOnly && mode !== 'token'));
        });
        const port = _cf?.port || location.port || '8000';
        document.getElementById('cfHint').textContent =
            (running ? _cf.mode : mode) === 'token' ? t('cf.hintToken', port) : t('cf.hintQuick');
    }

    function applyCloudflareUI(data) {
        if (data) _cf = data;
        const cf = _cf || {};
        const active = Boolean(cf.active);
        const url = cf.public_url || '';
        setOverview({ cloudflare: active, cloudflareUrl: url });
        const dot = document.getElementById('cfDot');
        dot.style.background = active ? (url ? '#4ade80' : '#f59e0b') : 'var(--wa-light)';
        document.getElementById('cfStatus').textContent = active ? t('cf.modeRunning', _cfModeLabel(cf.mode)) : t('status.stopped');
        document.getElementById('cfBadge').textContent = active ? t('status.connected') : '';
        document.getElementById('cfStartBtn').classList.toggle('hidden', active);
        document.getElementById('cfStopBtn').classList.toggle('hidden', !active);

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
        tokenInput.placeholder = t(cf.token_from_env ? 'cf.tokenEnv' : 'cf.tokenPlaceholder');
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
            const modeSelect = document.getElementById('cfModeSelect');
            const hostInput = document.getElementById('cfHostnameInput');
            if (!res.data.active && document.activeElement !== hostInput && document.activeElement !== modeSelect) {
                modeSelect.value = res.data.configured_mode || 'quick';
                hostInput.value = res.data.hostname || '';
                document.getElementById('cfTokenInput').value = '';
                saveFormSnapshot('cloudflare');
            }
            applyCloudflareUI(res.data);
            _settingsLoaded.add('cloudflare');
        } catch (_) {
            settingsLoadFailed('cloudflare');
        }
    }

    async function startCloudflare() {
        if (_logsIsSuperAdmin && !(await ensureSettingsLoaded('cloudflare', loadCloudflareStatus))) return;
        const btn = document.getElementById('cfStartBtn');
        btn.disabled = true;
        btn.textContent = t('loading');
        try {
            if (_logsIsSuperAdmin) {
                await axios.post(`${CF_API}/config`, {
                    mode: document.getElementById('cfModeSelect').value,
                    token: document.getElementById('cfTokenInput').value.trim(),
                    hostname: document.getElementById('cfHostnameInput').value.trim(),
                });
                document.getElementById('cfTokenInput').value = '';
                saveFormSnapshot('cloudflare');
            }
            const res = await axios.post(`${CF_API}/start`);
            applyCloudflareUI(res.data);
            showToast(res.data.message, res.data.public_url ? 'success' : 'error');
            loadLineConfig();
        } catch (err) {
            showToast(t('err.cfStartFail') + (err.response?.data?.detail || ''), 'error');
            loadCloudflareStatus();
        } finally {
            btn.disabled = false;
            btn.textContent = t('cf.start');
        }
    }

    async function stopCloudflare() {
        const btn = document.getElementById('cfStopBtn');
        btn.disabled = true;
        btn.textContent = t('loading');
        try {
            await axios.post(`${CF_API}/stop`);
            await loadCloudflareStatus();
            loadLineConfig();
        } catch (err) {
            showToast(t('err.cfStopFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            btn.disabled = false;
            btn.textContent = t('cf.stop');
        }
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

