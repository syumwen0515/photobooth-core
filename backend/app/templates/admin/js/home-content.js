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
            _settingsLoaded.add('homeText');
        } catch (_) {
            settingsLoadFailed('homeText');
        }
    }

    async function saveIndexText() {
        if (!(await ensureSettingsLoaded('homeText', loadIndexText))) return;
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
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    function updateAnnouncementCharCount() {
        const content = document.getElementById('announcementContent').value;
        const length = Array.from(content).length;
        const counter = document.getElementById('announcementCharCount');
        counter.textContent = `${length}/800`;
        counter.classList.toggle('text-red-500', length > 800);
        document.getElementById('saveAnnouncementBtn').disabled = length > 800;
    }

    async function loadAnnouncementSettings() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/announcement-settings`);
            document.getElementById('announcementEnabled').checked = res.data.enabled === true;
            document.getElementById('announcementContent').value = res.data.content || '';
            updateAnnouncementCharCount();
            saveFormSnapshot('announcement');
            _settingsLoaded.add('announcement');
        } catch (err) {
            _settingsLoaded.delete('announcement');
            showToast(t('announcement.loadFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    async function saveAnnouncementSettings() {
        if (!(await ensureSettingsLoaded('announcement', loadAnnouncementSettings))) return;
        const content = document.getElementById('announcementContent').value;
        if (Array.from(content).length > 800) {
            showToast(t('announcement.tooLong'), 'error');
            return;
        }
        try {
            await axios.post(`${API_URL}/api/admin/announcement-settings`, {
                enabled: document.getElementById('announcementEnabled').checked,
                content,
            });
            saveFormSnapshot('announcement');
            showToast(t('msg.saved'));
        } catch (err) {
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

