    // ═══════════════════════════════════════════════
    // Background image
    // ═══════════════════════════════════════════════
    async function loadBgStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/bg-status`);
            applyBgUI(res.data.exists, res.data.url, res.data.version);
            setLoadState('background', 'ready');
        } catch (_) {
            setLoadState('background', 'failed');
        }
    }

    async function loadFaviconStatus() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/favicon-status`);
            applyFaviconUI(res.data.exists, res.data.version);
            setLoadState('favicon', 'ready');
        } catch (_) {
            setLoadState('favicon', 'failed');
        }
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

    function uploadFavicon(input) {
        const files = Array.from(input.files);
        input.value = '';
        enqueueUploads(files, '/api/admin/favicon', () => {
            showToast(t('favicon.updated'));
            return loadFaviconStatus();
        });
    }

    async function deleteFavicon() {
        if (!await confirmAction(t('confirm.deleteFavicon'), { accept: t('favicon.delete'), danger: true })) return;
        try {
            await axios.delete(`${API_URL}/api/admin/favicon`);
            applyFaviconUI(false);
            showToast(t('favicon.deleted'));
        } catch (err) {
            showToast(t('err.faviconDeleteFail') + errorText(err), 'error');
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

    function uploadBg(input) {
        const files = Array.from(input.files);
        input.value = '';
        enqueueUploads(files, '/api/admin/upload-bg', () => {
            showToast(t('bg.updated'));
            return loadBgStatus();
        });
    }

    async function deleteBg() {
        if (!await confirmAction(t('confirm.deleteBg'), { accept: t('bg.delete'), danger: true })) return;
        try {
            await axios.delete(`${API_URL}/api/admin/bg`);
            applyBgUI(false, null);
            showToast(t('bg.deleted'));
        } catch (err) {
            showToast(t('err.bgDeleteFail') + errorText(err), 'error');
        }
    }

