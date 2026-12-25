
    let _lang = pbStore.get('pb-lang') || 'zh-TW';

    function t(key, ...args) {
        let s = (TRANSLATIONS[_lang] || TRANSLATIONS['zh-TW'])[key] || key;
        args.forEach((a, i) => { s = s.replace('{' + i + '}', a); });
        return s;
    }

    // 登入頁依 reason 說明原因；# 保留目前頁面，重新登入後回到這裡
    function goToLogin(reason) {
        window.location.href = `/login?reason=${reason}#${currentPage() || ''}`;
    }

    let _toastTimer = null;
    function showToast(message, type = 'success') {
        const toast = document.getElementById('toast');
        toast.textContent = message;
        toast.classList.toggle('toast-error', type === 'error');
        toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
        toast.setAttribute('aria-live', type === 'error' ? 'assertive' : 'polite');
        toast.classList.remove('hidden');
        clearTimeout(_toastTimer);
        _toastTimer = setTimeout(() => toast.classList.add('hidden'), 4200);
    }

    let _confirmResolver = null;
    let _confirmReturnFocus = null;
    let _confirmNeedsPassword = false;

    // requirePassword: true 時多顯示密碼欄，確認後回傳輸入的密碼（取消回傳 false）；extra 是顯示在訊息下方的元素
    function confirmAction(message, { requirePassword = false, extra = null } = {}) {
        if (_confirmResolver) return Promise.resolve(false);
        return new Promise(resolve => {
            const modal = document.getElementById('confirmModal');
            const pwWrap = document.getElementById('confirmPassword');
            _confirmReturnFocus = document.activeElement;
            _confirmResolver = resolve;
            _confirmNeedsPassword = requirePassword;
            pwWrap.value = '';
            document.getElementById('confirmPasswordWrap').classList.toggle('hidden', !requirePassword);
            document.getElementById('confirmMessage').textContent = message;
            document.getElementById('confirmExtra').replaceChildren(...(extra ? [extra] : []));
            modal.classList.remove('hidden');
            (requirePassword ? pwWrap : document.getElementById('confirmAcceptBtn')).focus();
        });
    }

    function settleConfirmation(accepted) {
        if (!_confirmResolver) return;
        if (accepted && _confirmNeedsPassword) {
            const input = document.getElementById('confirmPassword');
            if (!input.value) { input.focus(); return; }
            accepted = input.value;
            input.value = '';
        }
        const resolve = _confirmResolver;
        _confirmResolver = null;
        document.getElementById('confirmModal').classList.add('hidden');
        resolve(accepted);
        if (_confirmReturnFocus?.isConnected) _confirmReturnFocus.focus();
        _confirmReturnFocus = null;
    }

    function handleConfirmationKeydown(event) {
        if (!_confirmResolver) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            settleConfirmation(false);
            return;
        }
        if (event.key === 'Enter' && _confirmNeedsPassword && event.target.id === 'confirmPassword') {
            event.preventDefault();
            settleConfirmation(true);
            return;
        }
        if (event.key !== 'Tab') return;
        const buttons = [
            ...document.querySelectorAll('#confirmExtra input'),
            ...(_confirmNeedsPassword ? [document.getElementById('confirmPassword')] : []),
            document.getElementById('confirmCancelBtn'),
            document.getElementById('confirmAcceptBtn'),
        ];
        const first = buttons[0];
        const last = buttons[buttons.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    }

    const _formGroups = new Map();
    function trackFormGroup(key, controlIds) {
        const controls = controlIds.map(id => document.getElementById(id));
        const group = { controls };
        _formGroups.set(key, group);
        controls.forEach(control => {
            const updateDirtyState = () => {
                control.dataset.dirty = String(controlValue(control) !== control.dataset.savedValue);
                updateUnsavedHints();
            };
            control.addEventListener('input', updateDirtyState);
            control.addEventListener('change', updateDirtyState);
        });
        saveFormSnapshot(key, { overview: false });
    }

    // 已儲存（＝伺服器目前生效）的表單值同步到總覽
    const OVERVIEW_FROM_FORM = {
        gallery: () => ({ gallery: document.getElementById('galleryEnabled').checked }),
        selfie: () => ({ selfie: document.getElementById('selfieEnabled').checked }),
        announcement: () => ({ announcement: document.getElementById('announcementEnabled').checked }),
        homeText: () => ({ snow: document.getElementById('idxSnowEffect').value }),
    };

    function controlValue(control) {
        return control.type === 'checkbox' ? String(control.checked) : control.value;
    }

    function saveFormSnapshot(key, { overview = true } = {}) {
        const group = _formGroups.get(key);
        if (!group) return;
        if (overview && OVERVIEW_FROM_FORM[key]) setOverview(OVERVIEW_FROM_FORM[key]());
        group.controls.forEach(control => {
            control.dataset.savedValue = controlValue(control);
            delete control.dataset.dirty;
        });
        updateUnsavedHints();
    }

    // 設定讀取失敗時畫面上是空白預設值：先擋下儲存並重新讀取，避免用預設值蓋掉真正的設定
    const _settingsLoaded = new Set();

    function settingsLoadFailed(key) {
        _settingsLoaded.delete(key);
        showToast(t('err.loadFail'), 'error');
    }

    async function ensureSettingsLoaded(key, load) {
        if (_settingsLoaded.has(key)) return true;
        await load();
        if (_settingsLoaded.has(key)) showToast(t('err.reloaded'), 'error');
        return false;
    }

    function isFormDirty(key) {
        return _formGroups.get(key).controls.some(control => control.dataset.dirty === 'true' || control === document.activeElement);
    }

    function hasUnsavedChanges() {
        return document.querySelector('#templateEditorCard[data-dirty="true"]') !== null
            || Array.from(_formGroups.values()).some(group =>
            group.controls.some(control => control.dataset.dirty === 'true')
        );
    }

    async function discardUnsavedChanges() {
        _formGroups.forEach(group => group.controls.forEach(control => {
            if (control.type === 'checkbox') control.checked = control.dataset.savedValue === 'true';
            else control.value = control.dataset.savedValue || '';
            delete control.dataset.dirty;
        }));
        updateUnsavedHints();
        if (_ed.tpl) closeTemplateEditor(); else await loadTemplates();
    }

    async function confirmSectionChange() {
        if (!hasUnsavedChanges()) return true;
        const discard = await confirmAction(t('unsaved.confirm'));
        if (discard) await discardUnsavedChanges();
        return discard;
    }

    async function withButtonLoading(button, labelKey, action) {
        if (button.disabled) return;
        button.disabled = true;
        button.textContent = t('loading');
        try {
            await action();
        } finally {
            button.disabled = false;
            button.textContent = t(labelKey);
        }
    }

    function bindLoadingAction(id, labelKey, action) {
        const button = document.getElementById(id);
        button.addEventListener('click', () => withButtonLoading(button, labelKey, action));
    }

    function applyLang(lang) {
        _lang = lang;
        pbStore.set('pb-lang', lang);
        document.documentElement.lang = lang;

        document.querySelectorAll('[data-i18n]').forEach(el => {
            const key = el.dataset.i18n;
            const val = t(key);
            if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
                el.placeholder = val;
            } else if (el.tagName === 'LABEL' && el.querySelector('input')) {
                // Label with hidden file input — only update non-whitespace text nodes
                el.childNodes.forEach(n => {
                    if (n.nodeType === 3 && n.textContent.trim()) n.textContent = val;
                });
            } else if (val.includes('\n')) {
                el.replaceChildren();
                val.split('\n').forEach((line, index) => {
                    if (index) el.appendChild(document.createElement('br'));
                    el.appendChild(document.createTextNode(line));
                });
            } else {
                el.textContent = val;
            }
        });

        document.querySelectorAll('[data-i18n-placeholder]').forEach(el => {
            el.placeholder = t(el.dataset.i18nPlaceholder);
        });

        document.querySelectorAll('[data-i18n-title]').forEach(el => {
            el.title = t(el.dataset.i18nTitle);
            el.setAttribute('aria-label', el.title);
        });

        document.querySelectorAll('[data-i18n-optgroup]').forEach(el => {
            el.label = t(el.dataset.i18nOptgroup);
        });

        document.querySelectorAll('[data-i18n-aria]').forEach(el => {
            el.setAttribute('aria-label', t(el.dataset.i18nAria));
        });
        if (currentPage()) renderPageHeader();
        renderOverview();
        renderStats();
        updateUnsavedHints();

        document.getElementById('langLabel').textContent = lang === 'zh-TW' ? 'EN' : '中';
        _renderPolicyTemplates();
        _applyPolicyBadge(_ngrokPolicySummary);
        // Re-sync theme label text with current language
        document.getElementById('themeLabel').textContent = _theme === 'dark' ? t('toolbar.dark') : t('toolbar.light');
        renderServiceStates();
        translateTemplateCards();
    }

    function toggleLang() {
        applyLang(_lang === 'zh-TW' ? 'en' : 'zh-TW');
        loadIncoming();
        loadAccounts();
        loadCustomFonts();
        renderPerf();
    }

