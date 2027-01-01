    // ═══════════════════════════════════════════════
    // Accounts
    // ═══════════════════════════════════════════════
    let _currentUser = null;
    axios.interceptors.response.use(r => r, err => {
        if (err.response?.status === 401 && !err.config?.url?.includes('/api/auth/')) {
            goToLogin('expired');
        }
        return Promise.reject(err);
    });

    // 備份建立中執行會改動資料的操作：伺服器回 409 + backup_running，確認後帶標頭重送（伺服器會先停止備份）
    let _backupInterruptPrompt = null;
    axios.interceptors.response.use(r => r, async err => {
        const config = err.config;
        if (err.response?.status !== 409 || !config || config._backupConfirmed) return Promise.reject(err);
        let data = err.response.data;
        if (data instanceof Blob) {
            try { data = JSON.parse(await data.text()); } catch (_) { data = null; }
        }
        if (!data?.backup_running) return Promise.reject(err);
        // 同時有多個請求（例如並行上傳）時只詢問一次
        if (!_backupInterruptPrompt) {
            _backupInterruptPrompt = confirmAction(t('backup.interruptConfirm'), { accept: t('backup.interruptAccept'), danger: true })
                .finally(() => setTimeout(() => { _backupInterruptPrompt = null; }, 0));
        }
        if (!await _backupInterruptPrompt) return Promise.reject(err);
        config._backupConfirmed = true;
        if (config.headers && typeof config.headers.set === 'function') {
            config.headers.set('X-Backup-Cancel-Confirm', '1');
        } else {
            config.headers = { ...(config.headers || {}), 'X-Backup-Cancel-Confirm': '1' };
        }
        const response = await axios.request(config);
        loadBackupStatus();
        return response;
    });

    // 10 分鐘內免重複驗證的操作：伺服器回 403 + step_up_required 與範圍時，先再次驗證再重送原本的請求
    const _stepUpPrompts = {};

    async function _stepUp(scope) {
        let problem = null;
        for (;;) {
            const proof = await confirmAction(t(`stepUp.${scope}`), { accept: t('stepUp.accept'), requirePassword: true, extra: problem });
            if (!proof) return false;
            try {
                await axios.post(`${API_URL}/api/admin/step-up`, { scope, ...proof });
                return true;
            } catch (err) {
                if (err.response?.status === 401) return false;
                problem = document.createElement('p');
                problem.className = 'confirm-error';
                problem.setAttribute('role', 'alert');
                problem.textContent = errorText(err);
            }
        }
    }

    axios.interceptors.response.use(r => r, async err => {
        const { reason, scope } = err.response?.data || {};
        if (reason !== 'step_up_required' || !scope || !err.config) return Promise.reject(err);
        // 同時有多個請求時只詢問一次
        _stepUpPrompts[scope] ??= _stepUp(scope).finally(() => { delete _stepUpPrompts[scope]; });
        return await _stepUpPrompts[scope] ? axios.request(err.config) : Promise.reject(err);
    });

    async function loadAccounts() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/accounts`);
            _currentUser = res.data.current;
            const isSuperAdmin = res.data.current === res.data.super_admin;
            document.getElementById('perfCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('resetCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('backupCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('systemSettingsCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('accessSettingsCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('restoreCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('logsCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('auditCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('ngrokPolicyCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('opsSettingsCard').classList.toggle('hidden', !isSuperAdmin);
            document.getElementById('clearIncomingBtn').classList.toggle('hidden', !isSuperAdmin);
            _logsIsSuperAdmin = isSuperAdmin;
            applyGalleryAccess();
            renderStats();
            renderPickupStatus();
            renderSessions();
            renderServiceStates();
            document.getElementById('sidebarUser').textContent =
                t(isSuperAdmin ? 'nav.roleAdmin' : 'nav.roleSub', res.data.current);
            setLoadState('accounts', 'ready');
            updateNavVisibility();
            if (isSuperAdmin) {
                loadSystemSettings();
                loadNgrokPolicy();
                loadBackupStatus();
                loadRestoreStatus();
                loadPreviousStorage();
                if (currentPage() === 'logs') loadLogs();
                if (currentPage() === 'audit') loadAudit();
                if (currentPage() === 'overview') refreshOverview();
            }
            updateLogsPolling();
            renderAccounts(res.data.accounts, res.data.current, res.data.super_admin, res.data.mfa_enabled || []);
            updatePerfPolling();
        } catch (err) {
            setLoadState('accounts', 'failed');
            if (err.response?.status === 401) return;  // 正要回到登入頁，不必再顯示後台
        }
        document.body.classList.remove('booting');
    }

    function renderAccounts(accounts, current, superAdmin, mfaEnabled) {
        const isSuper = current === superAdmin;
        const el = document.getElementById('accountsList');
        // 只有 admin 能新增帳號（伺服器端同樣限制）
        document.getElementById('addAccountSection').classList.toggle('hidden', !isSuper);
        el.innerHTML = '';
        if (!accounts.length) return;
        accounts.forEach(u => {
            const row = document.createElement('div');
            row.className = 'rounded-lg px-3 py-2.5 flex items-center justify-between gap-3 account-row';
            row.style.cssText = 'border:1px solid var(--border); background:var(--bg-card);';

            const nameSpan = document.createElement('span');
            nameSpan.className = 'text-sm font-light';
            nameSpan.style.color = 'var(--text-main)';
            nameSpan.textContent = u;
            if (mfaEnabled.includes(u)) {
                const badge = document.createElement('span');
                badge.className = 'sys-badge';
                badge.textContent = t('mfa.badge');
                nameSpan.appendChild(badge);
            }

            const btnGroup = document.createElement('div');
            btnGroup.className = 'flex items-center gap-2';

            const pwBtn = document.createElement('button');
            pwBtn.className = 'btn-secondary';
            pwBtn.classList.add('account-action');
            pwBtn.textContent = t('accounts.changepw');
            pwBtn.addEventListener('click', () => changePassword(u));

            const delBtn = document.createElement('button');
            delBtn.className = 'btn-danger';
            delBtn.classList.add('account-action');
            delBtn.textContent = t('accounts.delete');
            delBtn.addEventListener('click', () => deleteAccount(u));

            if (isSuper && u !== superAdmin && mfaEnabled.includes(u)) {
                const resetBtn = document.createElement('button');
                resetBtn.className = 'btn-secondary account-action';
                resetBtn.textContent = t('mfa.reset');
                resetBtn.addEventListener('click', () => openMfaDialog('reset', u));
                btnGroup.appendChild(resetBtn);
            }
            if (isSuper || u === current) btnGroup.appendChild(pwBtn);
            if (isSuper && u !== superAdmin) btnGroup.appendChild(delBtn);
            row.appendChild(nameSpan);
            row.appendChild(btnGroup);
            el.appendChild(row);
        });
    }

    const ACCOUNT_NAME_PATTERN = /^[A-Za-z0-9_.\-\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,32}$/;  // 與 config.py 相同

    async function addAccount() {
        const username = document.getElementById('newUsername').value.trim();
        const password = document.getElementById('newPassword').value;
        if (!username || !password) { showToast(t('err.fillFields'), 'error'); return; }
        if (!ACCOUNT_NAME_PATTERN.test(username)) { showToast(t('accounts.nameRule'), 'error'); return; }
        if (password.length < 12) { showToast(t('err.pwShort'), 'error'); return; }
        try {
            await axios.post(`${API_URL}/api/admin/accounts`, { username, password });
            document.getElementById('newUsername').value = '';
            document.getElementById('newPassword').value = '';
            showToast(t('accounts.added', username));
            loadAccounts();
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function deleteAccount(username) {
        if (!await confirmAction(t('confirm.deleteAccount', username), { accept: t('accounts.deleteAccept'), danger: true })) return;
        try {
            await axios.delete(`${API_URL}/api/admin/accounts`, { params: { username } });
            showToast(t('accounts.deleted', username));
            loadAccounts();
        } catch (err) {
            showToast(t('err.delFail') + errorText(err), 'error');
        }
    }

    let _pwTarget = null;

    async function changePassword(username) {
        if (!await mfaStateReady()) return;
        _pwTarget = username;
        document.getElementById('pwModalUser').textContent = t('pw.userLabel') + username;
        document.getElementById('pwCurrentInput').value = '';
        document.getElementById('pwInput').value = '';
        document.getElementById('pwConfirmInput').value = '';
        document.getElementById('pwCodeInput').value = '';
        document.getElementById('pwCodeRow').classList.toggle('hidden', !_mfa.enabled);
        document.getElementById('pwModalErr').classList.add('hidden');
        const modal = document.getElementById('pwModal');
        modal.classList.remove('hidden');
        modal.classList.add('flex');
        document.getElementById('pwCurrentInput').focus();
    }

    function closePwModal() {
        const modal = document.getElementById('pwModal');
        modal.classList.add('hidden');
        modal.classList.remove('flex');
        ['pwCurrentInput', 'pwInput', 'pwConfirmInput', 'pwCodeInput'].forEach(id => { document.getElementById(id).value = ''; });
        _pwTarget = null;
    }

    async function submitChangePassword() {
        const target = _pwTarget;
        if (!target) return;
        const current = document.getElementById('pwCurrentInput').value;
        const pw      = document.getElementById('pwInput').value;
        const confirm = document.getElementById('pwConfirmInput').value;
        const code    = document.getElementById('pwCodeInput').value.trim();
        const errEl   = document.getElementById('pwModalErr');
        errEl.classList.add('hidden');

        if (!current) { errEl.textContent = t('err.currentPwEmpty'); errEl.classList.remove('hidden'); return; }
        if (!pw) { errEl.textContent = t('err.pwEmpty'); errEl.classList.remove('hidden'); return; }
        if (pw.length < 12) { errEl.textContent = t('err.pwShort'); errEl.classList.remove('hidden'); return; }
        if (pw !== confirm) { errEl.textContent = t('err.pwMismatch'); errEl.classList.remove('hidden'); return; }
        if (_mfa.enabled && !code) { errEl.textContent = t('mfa.err.incomplete'); errEl.classList.remove('hidden'); return; }

        try {
            await axios.put(`${API_URL}/api/admin/accounts/password`, { username: target, new_password: pw, current_password: current, code });
            closePwModal();
            if (target === _currentUser) {
                goToLogin('password');
                return;
            }
            showToast(t('pw.changed', target));
        } catch (err) {
            errEl.textContent = t('err.pwFail') + errorText(err);
            errEl.classList.remove('hidden');
        }
    }

