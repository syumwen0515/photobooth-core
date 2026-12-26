    // ═══════════════════════════════════════════════
    // Index Text
    // ═══════════════════════════════════════════════
    async function loadIndexText() {
        try {
            const res = await axios.get(`${API_URL}/api/index-text`);
            document.getElementById('idxMainTitle').value  = res.data.main_title  || '';
            document.getElementById('idxSubtitle').value   = res.data.subtitle    || '';
            document.getElementById('idxMiddleText').value = res.data.middle_text || '';
            document.getElementById('idxFont').value       = res.data.font        || 'Noto Sans JP';
            document.getElementById('idxSnowEffect').value = res.data.snow_effect || 'auto';
            saveFormSnapshot('homeText');
            setLoadState('homeText', 'ready');
        } catch (_) {
            setLoadState('homeText', 'failed');
        }
    }

    async function saveIndexText() {
        try {
            await axios.post(`${API_URL}/api/admin/index-text`, {
                main_title:  document.getElementById('idxMainTitle').value.trim(),
                subtitle:    document.getElementById('idxSubtitle').value.trim(),
                middle_text: document.getElementById('idxMiddleText').value.trim(),
                font:        document.getElementById('idxFont').value,
                snow_effect: document.getElementById('idxSnowEffect').value,
            });
            saveFormSnapshot('homeText');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function loadAnnouncementSettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/announcement-settings`);
            document.getElementById('announcementEnabled').checked = res.data.enabled === true;
            document.getElementById('announcementContent').value = res.data.content || '';
            saveFormSnapshot('announcement');
            setLoadState('announcement', 'ready');
        } catch (_) {
            setLoadState('announcement', 'failed');
        }
    }

    async function saveAnnouncementSettings() {
        const content = document.getElementById('announcementContent').value;
        try {
            await axios.post(`${API_URL}/api/admin/announcement-settings`, {
                enabled: document.getElementById('announcementEnabled').checked,
                content,
            });
            saveFormSnapshot('announcement');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

