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
    async function loadSelfieSettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/selfie-settings`);
            document.getElementById('selfieEnabled').checked = res.data.enabled === true;
            saveFormSnapshot('selfie');
            _settingsLoaded.add('selfie');
        } catch (_) {
            settingsLoadFailed('selfie');
        }
    }

    async function saveSelfieSettings() {
        if (!(await ensureSettingsLoaded('selfie', loadSelfieSettings))) return;
        try {
            await axios.post(`${API_URL}/api/admin/selfie-settings`, {
                enabled: document.getElementById('selfieEnabled').checked,
            });
            saveFormSnapshot('selfie');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

