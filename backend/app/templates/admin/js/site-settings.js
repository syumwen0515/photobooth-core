    // ═══════════════════════════════════════════════
    // Auth / Logout
    // ═══════════════════════════════════════════════
    async function logout() {
        try {
            await axios.post('/api/auth/logout');
            window.location.href = '/login';
        } catch (err) {
            showToast(t('err.logoutFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    // ═══════════════════════════════════════════════
    // Gallery 設定
    // ═══════════════════════════════════════════════
    async function loadGallerySettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/gallery-settings`);
            document.getElementById('galleryEnabled').checked = res.data.enabled !== false;
            document.getElementById('galleryWatermark').value = res.data.watermark_text || '';
            saveFormSnapshot('gallery');
            _settingsLoaded.add('gallery');
        } catch (_) {
            settingsLoadFailed('gallery');
        }
    }

    async function saveGallerySettings() {
        if (!(await ensureSettingsLoaded('gallery', loadGallerySettings))) return;
        try {
            await axios.post(`${API_URL}/api/admin/gallery-settings`, {
                enabled: document.getElementById('galleryEnabled').checked,
                watermark_text: document.getElementById('galleryWatermark').value.trim(),
            });
            saveFormSnapshot('gallery');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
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

    async function copyKioskUrl() {
        try {
            await navigator.clipboard.writeText(kioskUrl());
            showToast(t('selfie.kioskCopied'));
        } catch (_) {
            showToast(t('selfie.kioskCopyFail'), 'error');
        }
    }

    async function loadSelfieSettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/selfie-settings`);
            document.getElementById('selfieEnabled').checked = res.data.enabled === true;
            document.getElementById('selfieKioskIdle').value = String(res.data.kiosk_idle_seconds);
            document.getElementById('selfiePrivacy').value = res.data.privacy_notice || '';
            saveFormSnapshot('selfie');
            _settingsLoaded.add('selfie');
        } catch (_) {
            settingsLoadFailed('selfie');
        }
    }

    async function saveSelfieSettings() {
        if (!(await ensureSettingsLoaded('selfie', loadSelfieSettings))) return;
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
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

