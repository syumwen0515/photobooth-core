    // ═══════════════════════════════════════════════
    // Theme
    // ═══════════════════════════════════════════════
    // 沒有手動選過時跟隨裝置，和登入頁一致
    const _deviceTheme = () => matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    let _theme = pbStore.get('pb-theme') || _deviceTheme();

    function applyTheme(theme) {
        _theme = theme;
        document.documentElement.setAttribute('data-theme', theme);
        const icon  = document.getElementById('themeIcon');
        const label = document.getElementById('themeLabel');
        if (theme === 'dark') {
            icon.textContent  = '☾';
            label.textContent = t('toolbar.dark');
        } else {
            icon.textContent  = '☀';
            label.textContent = t('toolbar.light');
        }
    }

    function toggleTheme() {
        applyTheme(_theme === 'light' ? 'dark' : 'light');
        if (_theme === _deviceTheme()) pbStore.remove('pb-theme');
        else pbStore.set('pb-theme', _theme);
    }

