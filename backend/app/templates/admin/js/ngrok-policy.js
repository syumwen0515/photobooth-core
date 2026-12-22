    // ── ngrok 防護規則（Traffic Policy，僅 admin） ──
    let _ngrokPolicyTemplates = [];
    let _ngrokPolicySummary = null;

    function _setPolicyStatus(message, isError = false) {
        const el = document.getElementById('ngrokPolicyStatus');
        el.textContent = message || '';
        el.classList.toggle('policy-error', !!isError);
    }

    function _policySummaryText(summary) {
        if (!summary?.enabled) return t('policy.none');
        return t('policy.summary', summary.rules, summary.actions.join(', '));
    }

    function _applyPolicyBadge(summary) {
        _ngrokPolicySummary = summary || null;
        const badge = document.getElementById('ngrokPolicyBadge');
        badge.textContent = summary?.enabled ? t('policy.badgeOn', summary.rules) : '';
    }

    function _renderPolicyTemplates() {
        const select = document.getElementById('ngrokPolicyTemplate');
        const current = select.value;
        select.innerHTML = '';
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = t('policy.pickTemplate');
        select.appendChild(placeholder);
        _ngrokPolicyTemplates.forEach(tpl => {
            const option = document.createElement('option');
            option.value = tpl.id;
            option.textContent = tpl.title;
            select.appendChild(option);
        });
        select.value = current;
        _showPolicyTemplateHint();
    }

    function _showPolicyTemplateHint() {
        const tpl = _ngrokPolicyTemplates.find(item => item.id === document.getElementById('ngrokPolicyTemplate').value);
        document.getElementById('ngrokPolicyTemplateHint').textContent = tpl ? tpl.description : '';
    }

    async function loadNgrokPolicy() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/ngrok/traffic-policy`);
            const editor = document.getElementById('ngrokPolicyEditor');
            _ngrokPolicyTemplates = res.data.templates || [];
            _renderPolicyTemplates();
            if (editor.dataset.dirty !== 'true') {
                editor.value = res.data.yaml || '';
                saveFormSnapshot('ngrokPolicy');
            }
            _applyPolicyBadge(res.data.summary);
            if (res.data.error) _setPolicyStatus(t('policy.fileError', res.data.error), true);
            else _setPolicyStatus(_policySummaryText(res.data.summary));
            _settingsLoaded.add('ngrokPolicy');
        } catch (_) {
            settingsLoadFailed('ngrokPolicy');
        }
    }

    async function insertNgrokPolicyTemplate() {
        const tpl = _ngrokPolicyTemplates.find(item => item.id === document.getElementById('ngrokPolicyTemplate').value);
        if (!tpl) return;
        const editor = document.getElementById('ngrokPolicyEditor');
        if (editor.value.trim() && editor.value !== tpl.yaml && !(await confirmAction(t('policy.replaceConfirm')))) return;
        editor.value = tpl.yaml;
        editor.dispatchEvent(new Event('input', { bubbles: true }));
        editor.focus();
        _setPolicyStatus('');
    }

    async function validateNgrokPolicy() {
        const yaml = document.getElementById('ngrokPolicyEditor').value;
        try {
            const res = await axios.post(`${API_URL}/api/admin/ngrok/traffic-policy/validate`, { yaml });
            const summary = res.data.summary;
            _setPolicyStatus(summary.enabled ? t('policy.valid', summary.rules, summary.actions.join(', ')) : t('policy.validEmpty'));
            return true;
        } catch (err) {
            _setPolicyStatus(err.response?.data?.detail || t('err.saveFail'), true);
            return false;
        }
    }

    async function saveNgrokPolicy() {
        if (!(await ensureSettingsLoaded('ngrokPolicy', loadNgrokPolicy))) return;
        const btn = document.getElementById('ngrokPolicySaveBtn');
        const yaml = document.getElementById('ngrokPolicyEditor').value;
        if (!(await validateNgrokPolicy())) return;
        const password = await confirmAction(t(yaml.trim() ? 'policy.saveConfirm' : 'policy.clearConfirm'), { requirePassword: true });
        if (!password) return;
        btn.disabled = true;
        try {
            const res = await axios.put(`${API_URL}/api/admin/ngrok/traffic-policy`, { yaml, password });
            saveFormSnapshot('ngrokPolicy');
            _applyPolicyBadge(res.data.summary);
            const detail = res.data.apply_error ? `\n${res.data.apply_error}` : '';
            _setPolicyStatus(`${res.data.message}${detail}\n${_policySummaryText(res.data.summary)}`, res.data.applied === false);
            showToast(res.data.message, res.data.applied === false ? 'error' : 'success');
        } catch (err) {
            _setPolicyStatus(err.response?.data?.detail || t('err.saveFail'), true);
            showToast(t('err.saveFail') + (err.response?.data?.detail || ''), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    function handlePolicyEditorKeydown(event) {
        // Tab 鍵在 YAML 編輯器內插入兩個空白（YAML 不允許 tab 縮排）；Esc 後再按 Tab 可離開
        if (event.key !== 'Tab' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
        const editor = event.target;
        if (editor.dataset.tabEscape === '1') { delete editor.dataset.tabEscape; return; }
        event.preventDefault();
        const { selectionStart: start, selectionEnd: end } = editor;
        editor.setRangeText('  ', start, end, 'end');
        editor.dispatchEvent(new Event('input', { bubbles: true }));
    }

