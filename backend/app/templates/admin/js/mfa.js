    // ═══════════════════════════════════════════════
    // 兩步驟驗證：自己的開啟、更換與關閉，以及 admin 重設子帳號
    // ═══════════════════════════════════════════════
    const MFA_API = `${API_URL}/api/admin/mfa`;
    let _mfa = null;       // 自己的狀態
    let _mfaDialog = null;  // 開啟中的視窗：{ action, step, username, recovery }

    // 再次驗證要不要顯示驗證碼欄，取決於自己有沒有開啟兩步驟驗證；還不知道時先問伺服器
    async function mfaStateReady() {
        if (!_mfa) await loadMfa();
        if (!_mfa) showToast(t('stepUp.stateUnknown'), 'error');
        return Boolean(_mfa);
    }

    async function loadMfa() {
        try {
            _mfa = (await axios.get(MFA_API)).data;
        } catch (_) {
            setLoadState('mfa', 'failed');
            return;
        }
        setLoadState('mfa', 'ready');
        renderMfa();
        setOverview({ mfa: _mfa });
    }

    function renderMfa() {
        if (!_mfa) return;
        document.getElementById('mfaStatus').textContent = _mfa.enabled ? t('mfa.on', _mfa.recovery_codes_left) : t('mfa.off');
        document.getElementById('mfaGrant').classList.toggle('hidden', !_mfa.can_replace_without_code);
        const enroll = document.getElementById('mfaEnrollBtn');
        enroll.textContent = t(_mfa.enabled ? 'mfa.replace' : 'mfa.enable');
        enroll.classList.remove('hidden');
        document.getElementById('mfaRegenerateBtn').classList.toggle('hidden', !_mfa.enabled);
        document.getElementById('mfaDisableBtn').classList.toggle('hidden', !_mfa.enabled || _mfa.required);
    }

    const MFA_TITLES = { regenerate: 'mfa.regenerate', disable: 'mfa.disable', reset: 'mfa.reset' };
    const MFA_NOTES = { regenerate: 'mfa.regenerateNote', disable: 'mfa.disableNote', reset: 'mfa.resetNote' };
    const MFA_DANGER = new Set(['disable', 'reset']);

    function openMfaDialog(action, username = '') {
        const enabled = _mfa?.enabled;
        _mfaDialog = { action, username, needsCode: enabled && !(action === 'enroll' && _mfa.can_replace_without_code) };
        document.getElementById('mfaModalTitle').textContent = t(MFA_TITLES[action] || (enabled ? 'mfa.replace' : 'mfa.enable'));
        document.getElementById('mfaPassword').value = '';
        document.getElementById('mfaSecondRow').classList.toggle('hidden', !_mfaDialog.needsCode);
        setMfaRecovery(false);
        showMfaStep('confirm', t(MFA_NOTES[action] || (enabled ? 'mfa.replaceNote' : 'mfa.off'), username));
        document.getElementById('mfaModal').classList.remove('hidden');
        document.getElementById('mfaPassword').focus();
    }

    function setMfaRecovery(recovery) {
        _mfaDialog.recovery = recovery;
        const input = document.getElementById('mfaSecond');
        input.value = '';
        input.inputMode = recovery ? 'text' : 'numeric';
        input.autocomplete = recovery ? 'off' : 'one-time-code';
        document.getElementById('mfaSecondLabel').textContent = t(recovery ? 'mfa.recovery' : 'mfa.code');
        document.getElementById('mfaRecoveryToggle').textContent = t(recovery ? 'mfa.useCode' : 'mfa.useRecovery');
    }

    function showMfaStep(step, note) {
        _mfaDialog.step = step;
        document.querySelectorAll('[data-mfa-step]').forEach(el => el.classList.toggle('hidden', el.dataset.mfaStep !== step));
        document.getElementById('mfaNote').textContent = note;
        showMfaError('');
        const submit = document.getElementById('mfaSubmitBtn');
        const danger = step === 'confirm' && MFA_DANGER.has(_mfaDialog.action);
        submit.className = danger ? 'btn-danger' : 'btn-primary';
        submit.textContent = mfaSubmitText();
        document.getElementById('mfaCancelBtn').classList.toggle('hidden', step === 'codes');
    }

    function mfaSubmitText() {
        if (_mfaDialog.step === 'codes') return t('mfa.saved');
        if (_mfaDialog.step === 'scan') return t('mfa.confirm');
        return t(_mfaDialog.action === 'enroll' ? 'mfa.next' : MFA_TITLES[_mfaDialog.action]);
    }

    function showMfaError(message) {
        const el = document.getElementById('mfaErr');
        el.textContent = message;
        el.classList.toggle('hidden', !message);
    }

    function closeMfaDialog() {
        if (!_mfaDialog) return;
        _mfaDialog = null;
        ['mfaPassword', 'mfaSecond', 'mfaNewCode'].forEach(id => { document.getElementById(id).value = ''; });
        document.getElementById('mfaKey').textContent = '';
        document.getElementById('mfaCodes').replaceChildren();
        document.getElementById('mfaModal').classList.add('hidden');
        loadMfa();
    }

    // 復原碼只顯示一次：等待伺服器回覆或正在顯示時，不能因為取消、按到背景或 Esc 就關掉
    function dismissMfaDialog() {
        const busy = document.getElementById('mfaSubmitBtn').disabled;
        if (_mfaDialog && !busy && _mfaDialog.step !== 'codes') closeMfaDialog();
    }

    function showNewRecoveryCodes(codes) {
        showRecoveryCodes(document.getElementById('mfaCodes'), codes);
        showMfaStep('codes', t('mfa.saveCodes'));
    }

    // 開啟、更換或關閉會讓這個帳號的登入全部失效，伺服器先切斷即時更新才回覆，不能當成登入過期
    async function _postMfaSignOut(path, body) {
        _logout = 'pending';
        try {
            const res = await axios.post(`${MFA_API}${path}`, body);
            _logout = '';
            return res.data;
        } catch (err) {
            _logout = '';
            if (ws?.readyState === WebSocket.CLOSED) connectWebSocket();
            throw err;
        }
    }

    async function submitMfa() {
        const { action, step, username, needsCode, recovery } = _mfaDialog;
        if (step === 'codes') { closeMfaDialog(); return; }
        if (step === 'scan') {
            const data = await _postMfaSignOut('/enroll/confirm', { code: document.getElementById('mfaNewCode').value.trim() });
            connectWebSocket();
            showNewRecoveryCodes(data.recovery_codes);
            return;
        }
        const second = document.getElementById('mfaSecond').value.trim();
        const body = { password: document.getElementById('mfaPassword').value };
        if (needsCode) body[recovery ? 'recovery_code' : 'code'] = second;
        if (!body.password || (needsCode && !second)) { showMfaError(t('mfa.err.incomplete')); return; }
        if (action === 'enroll') {
            const { data } = await axios.post(`${MFA_API}/enroll`, body);
            drawAuthenticatorQr(document.getElementById('mfaQr'), data.uri);
            document.getElementById('mfaKey').textContent = data.secret;
            document.getElementById('mfaNewCode').value = '';
            showMfaStep('scan', t('mfa.scan'));
            document.getElementById('mfaNewCode').focus();
        } else if (action === 'regenerate') {
            showNewRecoveryCodes((await axios.post(`${MFA_API}/recovery-codes`, body)).data.recovery_codes);
        } else if (action === 'disable') {
            await _postMfaSignOut('/disable', body);
            goToLogin('mfa');
        } else {
            await axios.post(`${MFA_API}/reset`, { ...body, username });
            closeMfaDialog();
            showToast(t('mfa.resetDone', username));
            loadAccounts();
        }
    }

    function initMfa() {
        document.getElementById('mfaEnrollBtn').addEventListener('click', () => openMfaDialog('enroll'));
        document.getElementById('mfaRegenerateBtn').addEventListener('click', () => openMfaDialog('regenerate'));
        document.getElementById('mfaDisableBtn').addEventListener('click', () => openMfaDialog('disable'));
        document.getElementById('mfaCancelBtn').addEventListener('click', dismissMfaDialog);
        document.getElementById('mfaRecoveryToggle').addEventListener('click', () => {
            setMfaRecovery(!_mfaDialog.recovery);
            document.getElementById('mfaSecond').focus();
        });
        document.getElementById('mfaDownloadBtn').addEventListener('click', () => {
            saveRecoveryCodes(document.getElementById('mfaCodes'), t('mfa.fileTitle'));
        });
        document.getElementById('mfaModal').addEventListener('click', event => {
            if (event.target === event.currentTarget) dismissMfaDialog();
        });
        document.addEventListener('keydown', event => { if (event.key === 'Escape') dismissMfaDialog(); });
        document.getElementById('mfaForm').addEventListener('submit', async event => {
            event.preventDefault();
            const button = document.getElementById('mfaSubmitBtn');
            if (button.disabled) return;
            const cancel = document.getElementById('mfaCancelBtn');
            button.disabled = cancel.disabled = true;
            button.textContent = t('loading');
            showMfaError('');
            try {
                await submitMfa();
            } catch (err) {
                if (err.response?.data?.reason === 'setup_expired') openMfaDialog('enroll');
                showMfaError(mfaReasonKey(err) ? t(mfaReasonKey(err)) : errorText(err));
            } finally {
                button.disabled = cancel.disabled = false;
                if (_mfaDialog) button.textContent = mfaSubmitText();
            }
        });
    }
