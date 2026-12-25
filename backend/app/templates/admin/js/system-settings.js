    // ═══════════════════════════════════════════════
    // 系統參數（僅 admin）
    // ═══════════════════════════════════════════════
    const SYSTEM_SETTINGS_API = `${API_URL}/api/admin/system-settings`;
    // 防護參數（安全）與維運參數（系統）共用同一個 API，分別顯示在兩張卡片
    const SYSTEM_SETTING_LAYOUT = [
        { group: 'security', list: 'systemSettingsList', save: 'saveSystemSettingsBtn', reset: 'resetSystemSettingsBtn', keys: [
            ['login_rate_limit', 'perMinute'],
            ['selfie_rate_limit', 'perMinute'],
            ['public_rate_limit', 'perMinute'],
            ['pickup_fail_limit', 'times'],
            ['pickup_fail_window_seconds', 'minutes'],
            ['pickup_block_duration_seconds', 'minutes'],
            ['scan_block_threshold', 'times'],
            ['scan_not_found_threshold', 'times'],
            ['scan_detect_window_seconds', 'seconds'],
            ['scan_block_duration_seconds', 'seconds'],
        ] },
        { group: 'operations', list: 'opsSettingsList', save: 'saveOpsSettingsBtn', reset: 'resetOpsSettingsBtn', keys: [
            ['low_storage_warning_bytes', 'mb'],
            ['min_free_storage_bytes', 'mb'],
            ['backup_restore_window_seconds', 'minutes'],
            ['log_level', null],
        ] },
    ];
    let _systemSettings = {};
    function _systemLayoutKeys(group) {
        return SYSTEM_SETTING_LAYOUT.filter(section => !group || section.group === group)
            .flatMap(({ keys }) => keys.map(([key]) => key));
    }

    function _sysScaled(item, value) {
        return Number((value / (item.ui_scale || 1)).toFixed(2));
    }

    // 重新畫欄位前先記下還沒儲存的輸入，畫完再放回去；savedKeys 是這次送出的項目，改用伺服器回覆的值
    function _pendingSettings(selector, savedKeys) {
        const pending = {};
        document.querySelectorAll(selector).forEach(input => {
            const key = input.dataset.settingKey;
            if (input.dataset.dirty === 'true' && !savedKeys.includes(key)) pending[key] = input.value;
        });
        return pending;
    }

    function _restorePendingSettings(ids, pending) {
        ids.forEach(id => {
            const input = document.getElementById(id);
            const key = input.dataset.settingKey;
            if (key in pending && pending[key] !== input.value) {
                input.value = pending[key];
                input.dataset.dirty = 'true';
            }
        });
    }

    function renderSystemSettings(items, savedKeys = []) {
        _systemSettings = Object.fromEntries(items.map(item => [item.key, item]));
        const pending = _pendingSettings('.sys-row [data-setting-key]', savedKeys);
        SYSTEM_SETTING_LAYOUT.forEach(({ group, list: listId, reset: resetId, keys }) => {
            const list = document.getElementById(listId);
            list.innerHTML = '';
            const ids = [];
            keys.forEach(([key, unit]) => {
                const item = _systemSettings[key];
                if (!item) return;
                const row = document.createElement('div');
                row.className = 'sys-row';
                const info = document.createElement('div');
                const label = document.createElement('label');
                label.className = 'text-sm font-light text-wa-gray';
                label.htmlFor = `sys-${key}`;
                label.textContent = t(`sys.${key}`);
                info.appendChild(label);
                if (item.env_locked || item.customized) {
                    const badge = document.createElement('span');
                    badge.className = 'sys-badge';
                    badge.textContent = item.env_locked ? t('sys.envLocked') : t('sys.customized');
                    info.appendChild(badge);
                }
                const hint = document.createElement('span');
                hint.className = 'block text-xs text-sub font-light mt-0.5';
                let hintText = t(`sys.${key}.hint`);
                if (item.env_locked) hintText += ' ' + t('sys.envHint', item.env);
                else if (item.kind === 'int') hintText += ' ' + t('sys.defaultHint',
                    _sysScaled(item, item.default), _sysScaled(item, item.min), _sysScaled(item, item.max));
                hint.textContent = hintText;
                info.appendChild(hint);

                const control = document.createElement('div');
                control.className = 'sys-control';
                let input;
                if (item.kind === 'choice') {
                    input = document.createElement('select');
                    input.className = 'wa-select';
                    item.choices.forEach(choice => {
                        const option = document.createElement('option');
                        option.value = choice;
                        option.textContent = choice;
                        input.appendChild(option);
                    });
                    input.value = item.value;
                } else {
                    input = document.createElement('input');
                    input.type = 'number';
                    input.className = 'wa-input';
                    input.step = '1';
                    input.min = String(_sysScaled(item, item.min));
                    input.max = String(_sysScaled(item, item.max));
                    input.value = String(_sysScaled(item, item.value));
                }
                input.id = `sys-${key}`;
                input.dataset.settingKey = key;
                input.disabled = item.env_locked;
                control.appendChild(input);
                if (unit) {
                    const unitEl = document.createElement('span');
                    unitEl.className = 'sys-unit';
                    unitEl.textContent = t(`sys.unit.${unit}`);
                    control.appendChild(unitEl);
                }
                row.append(info, control);
                list.appendChild(row);
                if (!item.env_locked) ids.push(input.id);
            });
            trackFormGroup(`systemSettings.${group}`, ids);
            _restorePendingSettings(ids, pending);
            document.getElementById(resetId).disabled =
                !_systemLayoutKeys(group).some(key => _systemSettings[key]?.customized && !_systemSettings[key].env_locked);
        });
        updateUnsavedHints();
    }

    async function loadSystemSettings() {
        try {
            const res = await axios.get(SYSTEM_SETTINGS_API);
            renderSystemSettings(res.data.settings);
            renderAccessSettings(res.data);
            setLoadState('systemSettings', 'ready');
        } catch (_) {
            setLoadState('systemSettings', 'failed');
        }
    }

    async function _putSystemSettings(values, password) {
        const body = { values };
        if (password) body.password = password;
        const res = await axios.put(SYSTEM_SETTINGS_API, body);
        renderSystemSettings(res.data.settings, Object.keys(values));
        renderAccessSettings(res.data, Object.keys(values));
        showToast(res.data.changed.length ? t('msg.saved') : t('sys.nothingChanged'));
    }

    const ACCESS_SETTING_LAYOUT = [
        { group: 'admin', keys: ['admin_allowed_networks', 'csrf_trusted_origins', 'cors_origins'] },
        { group: 'scan', keys: ['scan_sensitive_paths', 'scan_nested_sensitive_suffixes'] },
    ];

    function renderAccessSettings(data, savedKeys = []) {
        const pending = _pendingSettings('#accessSettingsList [data-setting-key]', savedKeys);
        const ipKey = data.direct_local ? 'access.clientLocal' : 'access.clientIp';
        document.getElementById('accessClientIp').textContent = t(ipKey, data.client_ip || '-');
        const proxyWarning = document.getElementById('accessProxyWarning');
        proxyWarning.textContent = data.forwarded_ip_ignored ? t('access.proxyIgnored') : '';
        proxyWarning.classList.toggle('hidden', !data.forwarded_ip_ignored);
        setOverview({ proxyWarning: Boolean(data.forwarded_ip_ignored) });
        const list = document.getElementById('accessSettingsList');
        list.innerHTML = '';
        const ids = [];
        ACCESS_SETTING_LAYOUT.forEach(({ group, keys }) => {
            const title = document.createElement('p');
            title.className = 'sys-group-title';
            title.textContent = t(`access.group.${group}`);
            list.appendChild(title);
            keys.forEach(key => {
                const item = _systemSettings[key];
                if (!item) return;
                const row = document.createElement('div');
                row.className = 'access-row';
                const label = document.createElement('label');
                label.className = 'text-sm font-light text-wa-gray';
                label.htmlFor = `access-${key}`;
                label.textContent = t(`access.${key}`);
                row.appendChild(label);
                if (item.env_locked || item.customized) {
                    const badge = document.createElement('span');
                    badge.className = 'sys-badge';
                    badge.textContent = item.env_locked ? t('sys.envLocked') : t('sys.customized');
                    row.appendChild(badge);
                }
                if (item.customized && !item.env_locked) {
                    const reset = document.createElement('button');
                    reset.type = 'button';
                    reset.className = 'access-reset';
                    reset.dataset.resetKey = key;
                    reset.textContent = t('access.resetOne');
                    row.appendChild(reset);
                }
                const hint = document.createElement('span');
                hint.className = 'block text-xs text-sub font-light mt-0.5';
                hint.textContent = t(`access.${key}.hint`) + (item.env_locked ? ' ' + t('sys.envHint', item.env) : '');
                row.appendChild(hint);
                const area = document.createElement('textarea');
                area.className = 'wa-input access-textarea';
                area.id = `access-${key}`;
                area.dataset.settingKey = key;
                area.spellcheck = false;
                area.placeholder = t('access.empty');
                area.value = item.value.join('\n');
                area.disabled = item.env_locked;
                row.appendChild(area);
                list.appendChild(row);
                if (!item.env_locked) ids.push(area.id);
            });
        });
        trackFormGroup('accessSettings', ids);
        _restorePendingSettings(ids, pending);
        updateUnsavedHints();
    }

    function _accessNeedsPassword(keys) {
        return keys.some(key => _systemSettings[key]?.password);
    }

    async function _submitAccessSettings(values) {
        // 需要密碼的項目（白名單、信任來源、CORS）按下儲存後才跳出視窗確認密碼；
        // 伺服器端仍會再次驗證密碼。
        let password = null;
        if (_accessNeedsPassword(Object.keys(values))) {
            password = await confirmAction(t('access.saveConfirm'), { accept: t('btn.saveApply'), requirePassword: true });
            if (!password) return;
        }
        try {
            await _putSystemSettings(values, password);
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function saveAccessSettings() {
        const values = {};
        document.querySelectorAll('#accessSettingsList textarea[data-setting-key]').forEach(area => {
            if (area.disabled || area.value === area.dataset.savedValue) return;
            values[area.dataset.settingKey] = area.value.split('\n').map(line => line.trim()).filter(Boolean);
        });
        if (!Object.keys(values).length) {
            showToast(t('sys.nothingChanged'));
            return;
        }
        await _submitAccessSettings(values);
    }

    async function saveSystemSettings(group) {
        const section = SYSTEM_SETTING_LAYOUT.find(s => s.group === group);
        const values = {};
        for (const input of document.querySelectorAll(`#${section.list} [data-setting-key]`)) {
            if (input.disabled || input.value === input.dataset.savedValue) continue;
            const item = _systemSettings[input.dataset.settingKey];
            if (item.kind === 'choice') {
                values[item.key] = input.value;
                continue;
            }
            const scaled = Number(input.value);
            const [, unit] = section.keys.find(([key]) => key === item.key);
            const raw = Math.round(scaled * (item.ui_scale || 1));
            if (input.value.trim() === '' || !Number.isInteger(scaled) || raw < item.min || raw > item.max) {
                showToast(t('sys.invalid', t(`sys.${item.key}`), _sysScaled(item, item.min), _sysScaled(item, item.max), t(`sys.unit.${unit}`)), 'error');
                input.focus();
                return;
            }
            values[item.key] = raw;
        }
        if (!Object.keys(values).length) {
            showToast(t('sys.nothingChanged'));
            return;
        }
        try {
            await _putSystemSettings(values);
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function resetSystemSettings(group) {
        const values = {};
        _systemLayoutKeys(group).forEach(key => {
            const item = _systemSettings[key];
            if (item?.customized && !item.env_locked) values[key] = null;
        });
        if (!Object.keys(values).length) return;
        if (!(await confirmAction(t('sys.resetConfirm', t(`nav.${group === 'security' ? 'limits' : 'settings'}`), Object.keys(values).map(key => t(`sys.${key}`)).join(t('list.separator'))),
            { accept: t('sys.resetAccept'), danger: true }))) return;
        try {
            await _putSystemSettings(values);
        } catch (err) {
            showToast(t('err.saveFail') + errorText(err), 'error');
        }
    }

    async function loadBackupStatus() {
        try {
            const res = await axios.get(`${BACKUP_API}/status`);
            _backupTtlMinutes = Math.round((res.data.download_ttl_seconds || 1800) / 60);
            const job = res.data.job;
            renderBackupJob(job && !['failed', 'cancelled'].includes(job.state) ? job : null);
        } catch (_) {}
    }

    async function _errorDetail(err) {
        const data = err.response?.data;
        if (data instanceof Blob) {
            try { return JSON.parse(await data.text()).detail || ''; } catch (_) { return ''; }
        }
        return errorText(err);
    }

    function _saveBlob(res, fallbackName) {
        const match = /filename="([^"]+)"/.exec(res.headers['content-disposition'] || '');
        const url = URL.createObjectURL(res.data);
        const link = document.createElement('a');
        link.href = url;
        link.download = match ? match[1] : fallbackName;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async function downloadBackupKey() {
        const jobId = document.getElementById('backupReady').dataset.jobId;
        if (!jobId) return;
        try {
            const res = await axios.get(`${BACKUP_API}/${encodeURIComponent(jobId)}/key`, {responseType: 'blob'});
            _saveBlob(res, 'photobooth-backup.pbkey');
            showToast(t('backup.keyDownloaded'));
        } catch (err) {
            showToast(t('backup.failed') + await _errorDetail(err), 'error');
            loadBackupStatus();
        }
    }

    async function createBackup() {
        const includeSensitive = document.getElementById('backupIncludeSensitive').checked;
        const password = await confirmAction(
            t(includeSensitive ? 'backup.confirmSensitive' : 'backup.confirm'), { accept: t('backup.create'), requirePassword: true });
        if (!password) return;
        const btn = document.getElementById('backupCreateBtn');
        btn.disabled = true;
        try {
            const res = await axios.post(BACKUP_API, {
                password,
                include_sensitive: includeSensitive,
            });
            renderBackupJob(res.data.job);
        } catch (err) {
            btn.disabled = false;
            showToast(t('backup.failed') + errorText(err), 'error');
        }
    }

    function downloadBackup(jobId) {
        if (!jobId) return;
        // 讓瀏覽器直接串流存檔，避免把 GB 級檔案載入記憶體
        const link = document.createElement('a');
        link.href = `${BACKUP_API}/${encodeURIComponent(jobId)}/download`;
        link.download = '';
        link.rel = 'noopener';
        document.body.appendChild(link);
        link.click();
        link.remove();
        // 備份檔只能下載一次，觸發後隱藏按鈕；金鑰檔在逾時前仍可下載
        document.getElementById('backupDownloadBtn').classList.add('hidden');
        showToast(t('backup.started'));
    }

