    // ═══════════════════════════════════════════════
    // Auth / Logout
    // ═══════════════════════════════════════════════
    async function logout() {
        _logout = 'pending';
        try {
            await axios.post('/api/auth/logout');
            _logout = 'done';
            goToLogin();
        } catch (err) {
            const loggedOut = await isLoggedOut();  // 可能只是沒收到回覆，其實已經登出
            _logout = loggedOut ? 'done' : '';
            if (loggedOut) { goToLogin(); return; }
            showToast(t('err.logoutFail') + errorText(err), 'error');
        }
    }

    // ═══════════════════════════════════════════════
    // 公開相簿設定
    // ═══════════════════════════════════════════════
    async function loadGallerySettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/gallery-settings`);
            document.getElementById('galleryEnabled').checked = res.data.enabled !== false;
            document.getElementById('galleryWatermark').value = res.data.watermark_text || '';
            saveFormSnapshot('gallery');
            setLoadState('gallery', 'ready');
        } catch (_) {
            setLoadState('gallery', 'failed');
        }
    }

    async function saveGallerySettings() {
        try {
            await axios.post(`${API_URL}/api/admin/gallery-settings`, {
                enabled: document.getElementById('galleryEnabled').checked,
                watermark_text: document.getElementById('galleryWatermark').value.trim(),
            });
            saveFormSnapshot('gallery');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    // ═══════════════════════════════════════════════
    // 自拍活動與模板
    // ═══════════════════════════════════════════════
    function kioskUrl() {
        return `${_tunnel?.public_base_url || window.location.origin}/app?kiosk=1`;
    }

    // 優先用外網網址；只有本機或沒有 HTTPS 的位址時，說明平板會遇到什麼問題
    function renderKioskUrl() {
        const url = new URL(kioskUrl());
        document.getElementById('kioskLink').textContent = url.href;
        const local = /^(localhost|127\.|\[::1\])/.test(url.hostname);
        const warning = document.getElementById('kioskWarning');
        warning.textContent = _tunnel && (local || url.protocol !== 'https:') ? `⚠ ${t(local ? 'selfie.kioskLocal' : 'selfie.kioskHttp')}` : '';
        warning.classList.toggle('hidden', !warning.textContent);
    }

    function copyKioskUrl() {
        copyText(kioskUrl(), document.getElementById('kioskLink'));
    }

    async function loadSelfieSettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/selfie-settings`);
            document.getElementById('selfieEnabled').checked = res.data.enabled === true;
            document.getElementById('selfieKioskIdle').value = String(res.data.kiosk_idle_seconds);
            document.getElementById('selfiePrivacy').value = res.data.privacy_notice || '';
            saveFormSnapshot('selfie');
            setLoadState('selfie', 'ready');
        } catch (_) {
            setLoadState('selfie', 'failed');
        }
    }

    async function saveSelfieSettings() {
        const idle = document.getElementById('selfieKioskIdle');
        if (!idle.reportValidity()) return;
        try {
            await axios.post(`${API_URL}/api/admin/selfie-settings`, {
                enabled: document.getElementById('selfieEnabled').checked,
                kiosk_idle_seconds: idle.valueAsNumber,
                privacy_notice: document.getElementById('selfiePrivacy').value.trim(),
            });
            saveFormSnapshot('selfie');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

