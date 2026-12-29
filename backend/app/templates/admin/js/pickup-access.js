    // ═══════════════════════════════════════════════
    // 取件狀態：暫停中的取件、被換掉的照片與收件政策，需要 admin 確認後才開放
    // ═══════════════════════════════════════════════
    const PICKUP_API = `${API_URL}/api/admin/pickup`;
    const PICKUP_NOTES = ['held', 'changed', 'revoked', 'expired'];  // 照片卡片上要說明的狀態

    async function loadPickupStatus() {
        try {
            const res = await axios.get(`${PICKUP_API}/status`);
            setOverview({ pickup: res.data });
            renderPickupStatus();
        } catch (_) {}
    }

    function _pickupReasons(status) {
        return Object.entries(status.reasons).map(([reason, count]) => t('pickup.reasonItem', t(`pickup.reason.${reason}`), count)).join(t('pickup.join'));
    }

    // 總覽與照片頁共用的說明：[文字, 是否要標成警告, 動作]
    function pickupWarnings() {
        const status = _ov.pickup;
        if (!status) return [];
        if (status.problem) return [[t('pickup.problem'), true]];
        const rows = [];
        if (status.unsaved) rows.push([t('pickup.unsaved'), true]);
        if (status.upgrade) rows.push([t('pickup.upgrade', status.upgrade.count), true, 'upgrade']);
        if (status.intake === 'unknown') rows.push([t('pickup.intake'), true, 'intake']);
        if (status.held > (status.upgrade ? status.reasons.upgrade || 0 : 0)) rows.push([t('pickup.held', status.held, _pickupReasons(status)), true, status.openable ? 'open' : null]);
        if (status.without_code) rows.push([t('pickup.withoutCode', status.without_code), false]);
        if (status.changed) rows.push([t('pickup.changed', status.changed), true]);
        if (!status.history_complete && !status.upgrade) rows.push([t('pickup.history'), false]);
        if (status.history_full) rows.push([t('pickup.historyFull', status.history_count), true]);
        else if (status.history_warning) rows.push([t('pickup.historyNearlyFull', Math.floor(status.history_ratio * 100), status.history_count), true]);
        if (status.change_time === false) rows.push([t('pickup.changeTime'), false]);
        return rows;
    }

    function _pickupButton(text, action, data = {}) {
        const button = _ovEl('button', 'btn-secondary', text);
        button.type = 'button';
        button.dataset.pickup = action;
        Object.assign(button.dataset, data);
        return button;
    }

    function _pickupRow(text, serious, buttons) {
        const row = _ovRow(text);
        row.classList.add('pickup-row');
        if (serious) row.classList.add('ov-row-warn');
        if (buttons.length) {
            const group = _ovEl('div', 'pickup-buttons');
            group.append(...buttons);
            row.appendChild(group);
        }
        return row;
    }

    function renderPickupStatus() {
        const status = _ov.pickup;
        const warnings = pickupWarnings();
        document.querySelectorAll('[data-pickup="open-one"]').forEach(button => button.classList.toggle('hidden', !_logsIsSuperAdmin));
        document.getElementById('pickupCard').classList.toggle('hidden', !warnings.length);
        if (!warnings.length) return;
        const actions = { open: () => _pickupButton(t('pickup.openAll', status.openable), 'open'),
            upgrade: () => _pickupButton(t('pickup.upgradeConfirm'), 'upgrade'),
            intake: () => _pickupButton(t('pickup.setIntake'), 'intake') };
        const rows = warnings.map(([text, serious, action]) =>
            _pickupRow(text, serious, action && _logsIsSuperAdmin ? [actions[action]()] : []));
        (status.problem ? [] : status.changed_files).forEach(file => {
            const at = new Date(file.at * 1000).toLocaleString(_lang, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
            const text = t('pickup.changedFile', file.filename, at) + (file.verified ? '' : t('pickup.unverified'));
            const data = { filename: file.filename, revision: file.revision };
            rows.push(_pickupRow(text, false, [_pickupButton(t('pickup.view'), 'view', data),
                ...(_logsIsSuperAdmin ? [_pickupButton(t('pickup.same'), 'same', data), _pickupButton(t('pickup.other'), 'other', data)] : [])]));
        });
        if (!_logsIsSuperAdmin && (status.held || status.changed || status.intake === 'unknown')) rows.push(_ovRow(t('pickup.adminOnly')));
        document.getElementById('pickupRows').replaceChildren(...rows);
    }

    // 照片卡片：不能取件時說明原因，暫停中的可以單張開放
    function renderPickupNote(filename, state, token) {
        if (!PICKUP_NOTES.includes(state)) return null;
        const note = _ovEl('div', 'inc-pickup-note');
        note.appendChild(_ovEl('span', '', t(`pickup.state.${state}`)));
        if (state === 'held' && token) {  // 帳號資料可能還沒讀到，是不是 admin 由 renderPickupStatus() 再更新
            const button = _ovEl('button', `ov-link${_logsIsSuperAdmin ? '' : ' hidden'}`, t('pickup.openOne'));
            button.type = 'button';
            button.dataset.pickup = 'open-one';
            Object.assign(button.dataset, { filename, token });
            note.appendChild(button);
        }
        return note;
    }

    async function _confirmPickup(path, body, message, options, done) {
        const proof = await confirmAction(message, { requirePassword: true, ...options });
        if (!proof) return;
        try {
            const res = await axios.post(`${PICKUP_API}/${path}`, { ...proof, ...body });
            showToast(done(res.data));
        } catch (err) {
            showToast(t('pickup.fail') + errorText(err), 'error');
        }
        loadPickupStatus();
        loadIncoming();
    }

    function runPickupAction({ pickup: action, filename, revision, token }) {
        if (action === 'view') return openPhotoViewer(filename);
        if (action === 'open' || action === 'open-one') {
            const { openable, open_token: all } = _ov.pickup;
            return _confirmPickup('open', action === 'open' ? { token: all } : { token, filenames: [filename] },
                action === 'open' ? t('pickup.openConfirm', openable) : t('pickup.openOneConfirm', filename),
                { accept: action === 'open' ? t('pickup.openAll', openable) : t('pickup.openOne') }, data => t('pickup.opened', data.opened));
        }
        if (action === 'upgrade') {
            const { count, token: seen } = _ov.pickup.upgrade;
            return _confirmPickup('upgrade', { token: seen }, t('pickup.upgradeAsk', count), { accept: t('pickup.upgradeConfirm') },
                data => t('pickup.upgradeDone', data.opened));
        }
        if (action === 'intake') {
            return _confirmPickup('intake', { policy: 'unlimited' }, t('pickup.intakeConfirm'), { accept: t('pickup.setIntake') },
                () => t('pickup.intakeDone'));
        }
        const same = action === 'same';
        return _confirmPickup('replacement', { filename, revision, same }, t(same ? 'pickup.sameConfirm' : 'pickup.otherConfirm', filename),
            { accept: t(same ? 'pickup.same' : 'pickup.other'), danger: !same }, () => t(same ? 'pickup.sameDone' : 'pickup.otherDone'));
    }

    function initPickupAccess() {
        ['pickupRows', 'incomingGrid'].forEach(id => document.getElementById(id).addEventListener('click', event => {
            const button = event.target.closest('[data-pickup]');
            if (button && !_picked.active) runPickupAction(button.dataset);
        }));
    }

