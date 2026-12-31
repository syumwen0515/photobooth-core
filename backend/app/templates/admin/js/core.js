
    let _lang = pbStore.get('pb-lang') || 'zh-TW';

    function t(key, ...args) {
        let s = (TRANSLATIONS[_lang] || TRANSLATIONS['zh-TW'])[key] || key;
        args.forEach((a, i) => { s = s.replace('{' + i + '}', () => a); });
        return s;
    }

    // 自己按登出時，伺服器會先切斷即時更新才回覆，不能當成登入過期
    let _logout = '';  // ''、'pending'（等伺服器回覆）、'done'

    // 登入頁依 reason 說明原因；# 保留目前頁面，重新登入後回到這裡
    function goToLogin(reason) {
        if (_logout === 'pending') return;  // 收到回覆後由 logout() 前往登入頁
        if (_logout === 'done') { window.location.href = '/login'; return; }
        window.location.href = `/login?reason=${reason}#${currentPage() || ''}`;
    }

    // 失敗原因：伺服器的說明、欄位格式錯誤或網路中斷，一定會有內容
    function errorText(err) {
        if (!err.response) return err.request ? t('err.network') : err.message || '';
        const reason = err.response.data?.reason;
        if (reason === 'step_up_required') return t('stepUp.required');
        if (reason === 'clock' || reason === 'totp_unavailable') return t('stepUp.unavailable');  // 再次驗證不接受復原碼
        if (mfaReasonKey(err)) return t(mfaReasonKey(err));
        const detail = err.response.data?.detail;
        if (typeof detail === 'string' && detail) return detail;
        return t(err.response.status === 422 ? 'err.badInput' : 'err.server', err.response.status);
    }

    // 成功訊息幾秒後消失；錯誤訊息留到手動關閉，或重做同一個操作時
    let _toastTimer = null;
    let _lastAction = null;  // 最近按下的按鈕：錯誤訊息記住是哪個操作造成的

    function showToast(message, type = 'success', action = _lastAction) {
        if (type === 'error') { showErrorToast(message, action); return; }
        const toast = document.getElementById('toast');
        toast.textContent = message;
        toast.classList.remove('hidden');
        clearTimeout(_toastTimer);
        _toastTimer = setTimeout(() => toast.classList.add('hidden'), 4200);
    }

    function showErrorToast(message, action) {
        const list = document.getElementById('toastErrors');
        Array.from(list.children).find(item => item.firstChild.textContent === message)?.remove();
        const toast = document.createElement('div');
        toast.className = 'toast toast-error';
        toast.setAttribute('role', 'alert');
        const text = document.createElement('span');
        text.textContent = message;
        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'toast-close';
        close.setAttribute('aria-label', t('btn.close'));
        close.addEventListener('click', () => toast.remove());
        toast.append(text, close);
        toast._action = action;
        list.appendChild(toast);
    }

    document.addEventListener('click', event => {
        const button = event.target.closest?.('button, input');
        if (!button || button.closest('#confirmModal, .toast')) return;
        _lastAction = button;
        document.querySelectorAll('#toastErrors .toast').forEach(toast => {
            if (toast._action === button) toast.remove();
        });
    }, true);

    // 區域網路的 http:// 網址不提供 clipboard，改用選取文字後複製；都不行時留下選取的文字讓使用者自己複製
    async function copyText(text, element) {
        try {
            await navigator.clipboard.writeText(text);
        } catch (_) {
            if (element.select) {
                element.focus();
                element.select();
            } else {
                getSelection().selectAllChildren(element);
            }
            if (!document.execCommand('copy')) {
                showToast(t('copy.manual'), 'error');
                return;
            }
        }
        showToast(t('copy.done'));
    }

    let _confirmResolver = null;
    let _confirmReturnFocus = null;
    let _confirmFields = [];  // 必填的欄位：密碼，已開啟兩步驟驗證時還有驗證碼

    // accept、cancel 是兩個按鈕的文字，accept 要寫明動作；danger: true 用在刪除或放棄內容，視窗會停在「取消」。
    // requirePassword: true 用在每次都要再次驗證的操作：多顯示密碼欄，已開啟兩步驟驗證時還有驗證碼欄，確認後回傳
    // { password, code }，直接放進請求內容（取消回傳 false）；extra 是顯示在訊息下方的元素
    async function confirmAction(message, { accept, cancel = t('btn.cancel'), danger = false, requirePassword = false, extra = null }) {
        if (requirePassword && !await mfaStateReady()) return false;
        if (_confirmResolver) return false;
        return new Promise(resolve => {
            const modal = document.getElementById('confirmModal');
            const password = document.getElementById('confirmPassword');
            const code = document.getElementById('confirmCode');
            const needsCode = requirePassword && _mfa.enabled;
            _confirmReturnFocus = document.activeElement;
            _confirmResolver = resolve;
            _confirmFields = [...(requirePassword ? [password] : []), ...(needsCode ? [code] : [])];
            password.value = code.value = '';
            document.getElementById('confirmCodeRow').classList.toggle('hidden', !needsCode);
            document.getElementById('confirmPasswordWrap').classList.toggle('hidden', !requirePassword);
            document.getElementById('confirmMessage').textContent = message;
            document.getElementById('confirmExtra').replaceChildren(...(extra ? [extra] : []));
            const acceptBtn = document.getElementById('confirmAcceptBtn');
            const cancelBtn = document.getElementById('confirmCancelBtn');
            acceptBtn.textContent = accept;
            acceptBtn.className = danger ? 'btn-danger' : 'btn-primary';
            cancelBtn.textContent = cancel;
            modal.classList.remove('hidden');
            (requirePassword ? password : danger ? cancelBtn : acceptBtn).focus();
        });
    }

    function settleConfirmation(accepted) {
        if (!_confirmResolver) return;
        const invalid = accepted && document.querySelector('#confirmExtra :invalid');
        if (invalid) { invalid.reportValidity(); return; }  // 必選的項目沒有預設值，選了才能繼續
        if (accepted && _confirmFields.length) {
            const [password, code] = _confirmFields;
            const empty = !password.value ? password : code && !code.value.trim() ? code : null;  // 密碼可以有空白
            if (empty) { empty.focus(); return; }
            accepted = { password: password.value, ...(code && { code: code.value.trim() }) };
        }
        _confirmFields.forEach(input => { input.value = ''; });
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
        if (event.key === 'Enter' && _confirmFields.includes(event.target)) {
            event.preventDefault();
            settleConfirmation(true);
            return;
        }
        if (event.key !== 'Tab') return;
        const buttons = [
            ...document.querySelectorAll('#confirmExtra :is(input, select):enabled'),
            ..._confirmFields,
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
        updateLimits();
        updateUnsavedHints();
    }

    // 讀取完成前畫面上是空白預設值：先停用這些區塊，避免用預設值蓋掉真正的設定；讀取失敗時顯示重試。
    // key → [重新讀取的函式, 要停用的區塊]；重試列放在第一個區塊前面
    const LOAD_BLOCKS = {
        gallery: [() => loadGallerySettings(), '#galleryCard > :last-child'],
        selfie: [() => loadSelfieSettings(), '#selfieCard > :last-child'],
        homeText: [() => loadIndexText(), '#indexTextCard > :last-child'],
        announcement: [() => loadAnnouncementSettings(), '#announcementCard > :last-child'],
        templates: [() => loadTemplates(), '#templateList'],
        background: [() => loadBgStatus(), '#backgroundCard > :last-child'],
        favicon: [() => loadFaviconStatus(), '#faviconCard > :last-child'],
        fonts: [() => loadCustomFonts(), '#customFontsCard > :last-child'],
        ngrok: [() => loadNgrokStatus(), '#ngrokTokenRow, #ngrokDomainRow, #ngrokActions'],
        ngrokPolicy: [() => loadNgrokPolicy(), '#ngrokPolicyCard > :last-child'],
        cloudflare: [() => loadCloudflareStatus(), '#cloudflareCard .cf-admin-row'],
        line: [() => loadLineConfig(), '#lineCard > :last-child'],
        systemSettings: [() => loadSystemSettings(), '#systemSettingsCard > :last-child, #opsSettingsCard > :last-child, #accessSettingsCard > :last-child'],
        mfa: [() => loadMfa(), '#mfaCard > :last-child'],
        accounts: [() => loadAccounts(), '.admin-page'],
    };

    function setLoadState(key, state) {
        const [load, selector] = LOAD_BLOCKS[key];
        document.querySelectorAll(`.load-error[data-load="${key}"]`).forEach(row => row.remove());
        const blocks = Array.from(document.querySelectorAll(selector));
        if (key !== 'accounts') blocks.forEach(block => {
            block.inert = state !== 'ready';
            block.classList.toggle('load-failed', state === 'failed');
        });
        if (state !== 'failed') return;
        const parents = new Set();
        blocks.forEach(block => {
            if (parents.has(block.parentElement)) return;  // 同一張卡片只放一列
            parents.add(block.parentElement);
            const row = document.createElement('div');
            row.className = 'load-error';
            row.dataset.load = key;
            row.setAttribute('role', 'alert');
            const text = document.createElement('span');
            text.dataset.i18n = key === 'accounts' ? 'load.accountsFailed' : 'load.failed';
            text.textContent = t(text.dataset.i18n);
            const retry = document.createElement('button');
            retry.type = 'button';
            retry.className = 'btn-secondary';
            retry.dataset.i18n = 'load.retry';
            retry.textContent = t('load.retry');
            retry.addEventListener('click', () => withButtonLoading(retry, 'load.retry', load));
            row.append(text, retry);
            block.before(row);
        });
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
            // 依內容變化的部分（字數、儲存按鈕、顯示哪些欄位）跟著恢復
            control.dispatchEvent(new Event('input'));
            control.dispatchEvent(new Event('change'));
            delete control.dataset.dirty;
        }));
        updateUnsavedHints();
        if (_ed.tpl) closeTemplateEditor(); else await loadTemplates();
    }

    function confirmDiscard() {
        return confirmAction(t('unsaved.confirm'), { accept: t('unsaved.discard'), cancel: t('unsaved.keep'), danger: true });
    }

    async function confirmSectionChange() {
        if (!hasUnsavedChanges()) return true;
        const discard = await confirmDiscard();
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
            updateLimits();
        }
    }

    // ── 字數上限：data-limit 的欄位顯示「目前/上限」，超過時說明並停用同一張卡片的儲存按鈕 ──
    function textLength(control) {
        const value = control.dataset.limitTrim === undefined ? control.value : control.value.trim();
        return Array.from(value).length;
    }

    function updateLimits() {
        const blocked = new Map();
        document.querySelectorAll('[data-limit]').forEach(control => {
            const limit = Number(control.dataset.limit);
            const length = textLength(control);
            const over = length > limit;
            const counter = document.getElementById(`${control.id}Count`);
            counter.textContent = over ? t('limit.over', length, limit, length - limit) : `${length}/${limit}`;
            counter.classList.toggle('text-danger', over);
            control.setAttribute('aria-invalid', String(over));
            const save = document.getElementById(control.dataset.limitSave);
            blocked.set(save, blocked.get(save) || over);
        });
        blocked.forEach((over, save) => {
            if (over) save.dataset.overLimit = '';
            // 儲存進行中的按鈕由 withButtonLoading 控制
            if (over || save.dataset.overLimit !== undefined) save.disabled = over;
            if (!over) delete save.dataset.overLimit;
        });
    }

    function initLimits() {
        document.querySelectorAll('[data-limit]').forEach(control => {
            const counter = document.createElement('span');
            counter.id = `${control.id}Count`;
            counter.className = 'limit-count';
            counter.setAttribute('aria-live', 'polite');
            control.after(counter);
            control.setAttribute('aria-describedby', counter.id);
            control.addEventListener('input', updateLimits);
        });
        updateLimits();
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
        updateLimits();

        document.getElementById('langLabel').textContent = lang === 'zh-TW' ? 'EN' : '中';
        _renderPolicyTemplates();
        _applyPolicyBadge(_ngrokPolicySummary);
        // Re-sync theme label text with current language
        document.getElementById('themeLabel').textContent = _theme === 'dark' ? t('toolbar.dark') : t('toolbar.light');
        renderServiceStates();
        renderMfa();
        renderPickupStatus();
        renderSessions();
        translateTemplateCards();
    }

    function toggleLang() {
        applyLang(_lang === 'zh-TW' ? 'en' : 'zh-TW');
        loadIncoming();
        loadAccounts();
        loadCustomFonts();
        renderPerf();
    }

