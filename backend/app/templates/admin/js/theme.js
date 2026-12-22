    // ═══════════════════════════════════════════════
    // Theme
    // ═══════════════════════════════════════════════
    let _theme = localStorage.getItem('pb-theme') || 'light';

    function applyTheme(theme) {
        _theme = theme;
        localStorage.setItem('pb-theme', theme);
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
    }

