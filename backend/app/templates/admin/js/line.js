    // ═══════════════════════════════════════════════
    // LINE BOT
    // ═══════════════════════════════════════════════
    async function loadLineConfig() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/line/config`);
            applyLineUI(res.data.configured, res.data.webhook_url);
            saveFormSnapshot('line');
        } catch (_) {}
    }

    function applyLineUI(configured, webhookUrl) {
        const dot        = document.getElementById('lineDot');
        const label      = document.getElementById('lineStatus');
        const badge      = document.getElementById('lineBadge');
        const webhookRow = document.getElementById('lineWebhookRow');
        const urlInput   = document.getElementById('lineWebhookUrl');

        _lineUiState = { configured, webhookUrl };
        setOverview({ line: Boolean(configured), lineWebhook: webhookUrl || '' });
        dot.style.background = configured ? '#4ade80' : 'var(--wa-light)';
        label.textContent    = configured ? t('status.configured') : t('status.notset');
        badge.textContent    = configured ? t('status.enabled') : '';

        if (webhookUrl) {
            webhookRow.classList.remove('hidden');
            urlInput.value = webhookUrl;
        } else {
            webhookRow.classList.add('hidden');
        }
    }

    async function saveLineConfig() {
        const secret = document.getElementById('lineChannelSecret').value.trim();
        const token  = document.getElementById('lineAccessToken').value.trim();
        if (!secret || !token) { showToast(t('err.fillLine'), 'error'); return; }
        try {
            await axios.post(`${API_URL}/api/admin/line/config`, {
                channel_secret: secret,
                channel_access_token: token,
            });
            saveFormSnapshot('line');
            showToast(t('msg.saved'));
            loadLineConfig();
        } catch (err) {
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    function copyWebhookUrl() {
        const url = document.getElementById('lineWebhookUrl').value;
        if (url) navigator.clipboard.writeText(url);
    }

