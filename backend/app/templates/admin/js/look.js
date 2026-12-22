    // ═══════════════════════════════════════════════
    // Background image
    // ═══════════════════════════════════════════════
    async function loadBgStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/bg-status`);
            applyBgUI(res.data.exists, res.data.url, res.data.version);
        } catch (_) {}
    }

    async function loadFaviconStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/favicon-status`);
            applyFaviconUI(res.data.exists, res.data.version);
        } catch (_) {}
    }

    // 網址帶檔案版本：同一張圖重新整理時直接用瀏覽器快取，換圖後版本改變才重新下載
    function applyFaviconUI(exists, version) {
        const preview = document.getElementById('faviconPreview');
        const empty = document.getElementById('faviconEmpty');
        const deleteBtn = document.getElementById('deleteFaviconBtn');
        const img = document.getElementById('faviconImg');
        preview.classList.toggle('hidden', !exists);
        empty.classList.toggle('hidden', exists);
        deleteBtn.classList.toggle('hidden', !exists);
        if (exists) img.src = `/favicon.ico?v=${encodeURIComponent(version || '')}`;
        else img.removeAttribute('src');
    }

    async function uploadFavicon(input) {
        const file = input.files[0];
        if (!file) return;
        const formData = new FormData();
        formData.append('file', file);
        try {
            await axios.post(`${API_URL}/api/admin/favicon`, formData, {
                headers: { 'Content-Type': 'multipart/form-data' }
            });
            await loadFaviconStatus();
        } catch (err) {
            showToast(t('err.uploadFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            input.value = '';
        }
    }

    async function deleteFavicon() {
        if (!await confirmAction(t('confirm.deleteFavicon'))) return;
        try {
            await axios.delete(`${API_URL}/api/admin/favicon`);
            applyFaviconUI(false);
        } catch (err) {
            showToast(t('err.faviconDeleteFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

    function applyBgUI(exists, url, version) {
        const preview   = document.getElementById('bgPreview');
        const noBg      = document.getElementById('noBg');
        const deleteBtn = document.getElementById('deleteBgBtn');
        const img       = document.getElementById('bgImg');
        if (exists && url) {
            preview.classList.remove('hidden');
            noBg.classList.add('hidden');
            deleteBtn.classList.remove('hidden');
            const query = '?v=' + encodeURIComponent(version || '');
            const fallbackUrl = url + query;
            const webpUrl = url.replace(/\.jpg$/, '.webp') + query;
            img.onerror = function () {
                if (WEBP_SUPPORTED && img.src !== new URL(fallbackUrl, location.href).href) {
                    img.src = fallbackUrl;
                } else {
                    img.onerror = null;
                }
            };
            img.src = WEBP_SUPPORTED ? webpUrl : fallbackUrl;
        } else {
            img.onerror = null;
            preview.classList.add('hidden');
            noBg.classList.remove('hidden');
            deleteBtn.classList.add('hidden');
        }
    }

    async function uploadBg(input) {
        const file = input.files[0];
        if (!file) return;
        const formData = new FormData();
        formData.append('file', file);
        try {
            await axios.post(`${API_URL}/api/admin/upload-bg`, formData, {
                headers: { 'Content-Type': 'multipart/form-data' }
            });
            await loadBgStatus();
        } catch (err) {
            showToast(t('err.uploadFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            input.value = '';
        }
    }

    async function deleteBg() {
        if (!await confirmAction(t('confirm.deleteBg'))) return;
        try {
            await axios.delete(`${API_URL}/api/admin/bg`);
            applyBgUI(false, null);
        } catch (err) {
            showToast(t('err.bgDeleteFail') + (err.response?.data?.detail || ''), 'error');
        }
    }

