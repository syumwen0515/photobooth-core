    // ═══════════════════════════════════════════════
    // LINE BOT
    // ═══════════════════════════════════════════════
    const LINE_API = `${API_URL}/api/admin/line`;
    const LINE_VERIFY_WAIT_MS = 5000;
    let _line = null;   // 最近一次 /line/config 的結果

    async function loadLineConfig() {
        try {
            const res = await axios.get(`${LINE_API}/config`);
            _line = res.data;
            applyLineUI();
            setLoadState('line', 'ready');
            // 服務剛啟動時還在背景驗證，稍後再看結果
            if (_line.configured && !_line.verification.checked_at) setTimeout(loadLineConfig, LINE_VERIFY_WAIT_MS);
        } catch (_) {
            setLoadState('line', 'failed');
        }
    }

    function lineWarnings() {
        if (!_line?.configured) return [];
        const { state, detail } = _line.verification;
        const warnings = [];
        if (state === 'invalid') warnings.push(t('line.invalid'));
        if (state === 'unverified' && _line.verification.checked_at) warnings.push(t('line.unverified', detail || ''));
        if (_line.signature_rejected) warnings.push(t('line.signatureRejected'));
        return warnings;
    }

    function applyLineUI() {
        if (!_line) return;
        const { configured, webhook_url: webhookUrl, from_env: fromEnv, has_stored: hasStored, verification } = _line;
        const state = configured ? verification.state : 'off';
        setOverview({
            line: configured, lineWebhook: webhookUrl || '', lineState: state,
            lineName: verification.name || '', lineWarnings: lineWarnings(),
        });
        document.getElementById('lineDot').className =
            `status-dot status-${{ verified: 'ok', unverified: 'warn', invalid: 'error', off: 'off' }[state]}`;
        document.getElementById('lineStatus').textContent =
            state === 'verified' ? t('line.verified', verification.name) : t(configured ? `line.state.${state}` : 'status.notset');
        document.getElementById('lineBadge').textContent = configured ? t('status.enabled') : '';
        const notice = document.getElementById('lineNotice');
        const warnings = lineWarnings();
        notice.textContent = warnings.map(text => `⚠ ${text}`).join('\n');
        notice.classList.toggle('hidden', !warnings.length);

        document.getElementById('lineWebhookRow').classList.toggle('hidden', !webhookUrl);
        document.getElementById('lineWebhookUrl').value = webhookUrl || '';

        [['lineChannelSecret', 'line.secretEnv', 'line.secretPlaceholder'],
            ['lineAccessToken', 'line.tokenEnv', 'line.tokenPlaceholder']].forEach(([id, envKey, key]) => {
            const input = document.getElementById(id);
            input.disabled = fromEnv;
            input.placeholder = t(fromEnv ? envKey : hasStored ? 'line.savedPlaceholder' : key);
        });
        document.getElementById('saveLineConfigBtn').classList.toggle('hidden', fromEnv);
        document.getElementById('lineVerifyBtn').classList.toggle('hidden', !configured);
        document.getElementById('lineClearBtn').classList.toggle('hidden', !hasStored || !_logsIsSuperAdmin);
    }

    function showLineVerification(verification, savedPrefix = '') {
        if (verification.state === 'verified') showToast(savedPrefix + t('line.verified', verification.name));
        else showToast(savedPrefix + verification.detail, 'error');
    }

    async function saveLineConfig() {
        const inputs = ['lineChannelSecret', 'lineAccessToken'].map(id => document.getElementById(id));
        const [secret, token] = inputs.map(input => input.value.trim());
        if (!secret || !token) { showToast(t('err.fillLine'), 'error'); return; }
        try {
            const res = await axios.post(`${LINE_API}/config`, { channel_secret: secret, channel_access_token: token });
            inputs.forEach(input => { input.value = ''; });
            saveFormSnapshot('line');
            showLineVerification(res.data.verification, t('line.savedPrefix'));
            loadLineConfig();
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function verifyLine() {
        try {
            const res = await axios.post(`${LINE_API}/verify`);
            showLineVerification(res.data.verification);
        } catch (err) {
            showToast(errorText(err), 'error');
        }
        await loadLineConfig();
    }

    function clearLineCredentials() {
        return clearCredentials('line.clearConfirm', `${LINE_API}/config`, 'line',
            ['lineChannelSecret', 'lineAccessToken'], loadLineConfig);
    }

    function copyWebhookUrl() {
        const input = document.getElementById('lineWebhookUrl');
        copyText(input.value, input);
    }

