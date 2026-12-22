    // ═══════════════════════════════════════════════
    // System Reset
    // ═══════════════════════════════════════════════
    async function resetSystem() {
        const password = await confirmAction(t('confirm.reset'), { requirePassword: true });
        if (!password) return;
        const btn = document.getElementById('resetBtn');
        const resultEl = document.getElementById('resetResult');
        btn.disabled = true;
        btn.textContent = t('loading');
        try {
            const res = await axios.post(`${API_URL}/api/admin/reset`, { password });
            const details = res.data.details;
            resultEl.replaceChildren(...Object.entries(details).map(([key, value]) => {
                const row = document.createElement('div');
                const name = document.createElement('span');
                name.className = 'text-wa-blue';
                name.textContent = key;
                row.append(name, document.createTextNode(`：${value}`));
                return row;
            }));
            resultEl.classList.remove('hidden');
            if (res.data.ok) showToast(t('msg.saved'));
            else showToast(res.data.message, 'error');
            _incoming.seen.clear();
            loadIncoming();
            loadGallerySettings();
            loadSelfieSettings();
            loadTemplates();
            loadNgrokStatus();
            loadCloudflareStatus();
            loadLineConfig();
            loadBgStatus();
            loadFaviconStatus();
            await loadCustomFonts();
            loadIndexText();
            loadAnnouncementSettings();
            loadSystemSettings();
        } catch (err) {
            showToast(t('err.resetFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            btn.disabled = false;
            btn.textContent = t('reset.btn');
        }
    }

