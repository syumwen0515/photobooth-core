    // ═══════════════════════════════════════════════
    // 取件狀態、停用與補發；暫停中的取件、被換掉的照片與收件政策需要 admin 確認後才開放
    // ═══════════════════════════════════════════════
    const PICKUP_API = `${API_URL}/api/admin/pickup`;
    const PICKUP_NOTES = ['held', 'changed', 'revoked', 'expired', 'clock'];  // 不能取件的狀態
    const PICKUP_REISSUABLE = ['active', 'held', 'revoked'];  // 過期的要先延長；檔案被換掉的要先確認是哪一張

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
        if (status.unconfirmed) rows.push([t('pickup.unconfirmed'), true]);
        else if (status.unsaved) rows.push([t('pickup.unsaved'), true]);
        if (status.clock) rows.push([t(`clock.${status.clock}`), true, 'clock']);
        if (status.clock_unsaved) rows.push([t('clock.unsaved'), true]);
        if (status.upgrade) rows.push([t('pickup.upgrade', status.upgrade.count), true, 'upgrade']);
        if (status.intake === 'unknown') rows.push([t('pickup.intake'), true, 'intake']);
        if (status.held > (status.upgrade ? status.reasons.upgrade || 0 : 0)) rows.push([t('pickup.held', status.held, _pickupReasons(status)), true, status.openable ? 'open' : null]);
        if (status.late) rows.push([t('pickup.late', status.late), false]);
        if (status.without_code) rows.push([t('pickup.withoutCode', status.without_code), false]);
        if (status.without_reissue) rows.push([t('pickup.withoutReissue', status.without_reissue), false]);
        if (status.interrupted) rows.push([t('pickup.interrupted', status.interrupted), false]);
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
        document.querySelectorAll('[data-pickup="open-one"], [data-pickup="reissue"], [data-pickup="terms"]').forEach(button => button.classList.toggle('hidden', !_logsIsSuperAdmin));
        ['incomingRevokePickedBtn', 'incomingTermsPickedBtn'].forEach(id => document.getElementById(id).classList.toggle('hidden', !_logsIsSuperAdmin));
        document.getElementById('pickupCard').classList.toggle('hidden', !warnings.length);
        if (!warnings.length) return;
        const actions = { clock: () => _pickupButton(t('clock.confirm'), 'clock'), open: () => _pickupButton(t('pickup.openAll', status.openable), 'open'),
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

    // 照片卡片：目前能不能取件；不能時說明原因，暫停中的可以單張開放
    function renderPickupNote({ filename, pickup: state, pickup_token: token, pickup_needs_terms: terms }) {
        if (state === 'active') return _ovEl('div', 'inc-pickup-active', t('pickup.state.active'));
        if (!PICKUP_NOTES.includes(state)) return null;
        const note = _ovEl('div', 'inc-pickup-note');
        note.appendChild(_ovEl('span', '', t(`pickup.state.${state}`)));
        if (state === 'held' && token) {  // 帳號資料可能還沒讀到，是不是 admin 由 renderPickupStatus() 再更新
            const button = _ovEl('button', `ov-link${_logsIsSuperAdmin ? '' : ' hidden'}`, t('pickup.openOne'));
            button.type = 'button';
            button.dataset.pickup = 'open-one';
            Object.assign(button.dataset, { filename, token, terms });
            note.appendChild(button);
        }
        return note;
    }

    // 停用（所有帳號）與補發（只有 admin）；是不是 admin 由 renderPickupStatus() 再更新
    function renderPickupActions({ filename, pickup: state, pickup_version: version, pickup_revoked: revoked, pickup_needs_terms: terms }) {
        if (!version) return [];
        const button = (action, label, title, hidden) => {
            const item = _ovEl('button', `btn-secondary photo-action${hidden ? ' hidden' : ''}`, t(label));
            item.type = 'button';
            item.title = t(title);
            Object.assign(item.dataset, { pickup: action, filename, version, state, terms });
            return item;
        };
        const group = _ovEl('div', 'pickup-actions');
        if (!revoked) group.append(button('revoke', 'pickup.revoke', 'pickup.revokeTitle', false));
        if (PICKUP_REISSUABLE.includes(state)) group.append(button('reissue', 'pickup.reissue', 'pickup.reissueTitle', !_logsIsSuperAdmin));
        if (!revoked && state !== 'changed') group.append(button('terms', 'terms.button', 'terms.buttonTitle', !_logsIsSuperAdmin));
        return group.children.length ? [group] : [];
    }

    // 停用前的確認視窗：不可恢復的警告，以及要不要同時從公開相簿隱藏（預設勾選）
    function revokeOptions() {
        const box = _ovEl('div', 'confirm-extra');
        box.appendChild(_ovEl('p', '', t('confirm.revokeWarning')));
        const label = document.createElement('label');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.checked = true;
        checkbox.id = 'revokeHideGallery';
        label.append(checkbox, document.createTextNode(t('confirm.revokeGallery')));
        box.appendChild(label);
        return box;
    }

    // 送出停用。只有伺服器確認已經保存才顯示完成；其他情況都顯示原因，並重新讀取目前的狀態
    async function sendRevoke(path, body, extra, done = () => {}) {
        const hide = extra.querySelector('#revokeHideGallery').checked;
        try {
            const { data } = await axios.post(`${PICKUP_API}/${path}`, { ...body, hide_gallery: hide });
            done();
            if (data.gallery_error) showToast(data.gallery_error, 'error');
            else showToast(t(hide ? 'pickup.revokedHidden' : 'pickup.revoked', data.revoked + data.already));
        } catch (err) {
            if (err.response?.status === 409 && !err.response.data?.backup_running) done();  // 選取的版本已經過時，要看過現在的狀態再選
            showToast(err.response ? t('pickup.fail') + errorText(err) : t('pickup.unknownResult'), 'error');
        }
        loadPickupStatus();
        await loadIncoming();
    }

    async function _revokeOne({ filename, version }) {
        const extra = revokeOptions();
        if (!await confirmAction(t('confirm.revoke', filename), { accept: t('pickup.revoke'), danger: true, extra })) return;
        await sendRevoke('revoke', { filename, version }, extra);
    }

    // 目前可以取件的補發，10 分鐘內驗證過就不再詢問；已停用或暫停中的等於重新開放，每次都要驗證
    async function _reissueOne({ filename, version, state, terms }) {
        const reopening = state !== 'active';
        const message = [t(reopening ? 'confirm.reissueReopen' : 'confirm.reissue', filename), t(terms === 'true' ? 'confirm.reissueTerms' : 'confirm.reissueSame')].join('\n');
        const chosen = terms === 'true' ? termsFields() : null;
        const proof = await confirmAction(message, { accept: t('pickup.reissueTitle'), danger: !reopening, requirePassword: reopening, extra: chosen?.element });
        if (!proof) return;
        try {
            const { data } = await axios.post(`${PICKUP_API}/reissue`, { ...(reopening && proof), filename, version, ...(chosen && { terms: chosen.read() }) });
            showToast(t('pickup.reissued', data.code));
        } catch (err) {
            showToast(err.response ? t('pickup.fail') + errorText(err) : t('pickup.unknownResult'), 'error');
        }
        loadPickupStatus();
        loadIncoming();
    }

    async function _confirmPickup(path, body, message, { terms = false, ...options }, done) {
        const chosen = terms ? termsFields() : null;  // 不知道原本有沒有期限：一定要選
        const proof = await confirmAction(message, { requirePassword: true, extra: chosen?.element, ...options });
        if (!proof) return;
        try {
            const res = await axios.post(`${PICKUP_API}/${path}`, { ...proof, ...body, ...(chosen && { terms: chosen.read() }) });
            showToast(done(res.data));
        } catch (err) {
            showToast(t('pickup.fail') + errorText(err), 'error');
        }
        loadPickupStatus();
        loadIncoming();
    }

    function runPickupAction({ pickup: action, filename, revision, token, version, state, terms }) {
        if (action === 'view') return openPhotoViewer(filename);
        if (action === 'revoke') return _revokeOne({ filename, version });
        if (action === 'reissue') return _reissueOne({ filename, version, state, terms });
        if (action === 'terms') return changePhotoTerms([{ filename, version }]);
        if (action === 'clock') return confirmClock();
        if (action === 'open' || action === 'open-one') {
            const { openable, open_token: all, needs_terms: unknown } = _ov.pickup;
            return _confirmPickup('open', action === 'open' ? { token: all } : { token, filenames: [filename] },
                action === 'open' ? t('pickup.openConfirm', openable) : t('pickup.openOneConfirm', filename),
                { accept: action === 'open' ? t('pickup.openAll', openable) : t('pickup.openOne'), terms: action === 'open' ? unknown > 0 : terms === 'true' }, data => t('pickup.opened', data.opened));
        }
        if (action === 'upgrade') {
            const { count, token: seen } = _ov.pickup.upgrade;
            return _confirmPickup('upgrade', { token: seen }, t('pickup.upgradeAsk', count), { accept: t('pickup.upgradeConfirm'), terms: true },
                data => t('pickup.upgradeDone', data.opened));
        }
        if (action === 'intake') {
            return _confirmPickup('intake', { policy: 'unlimited', version: _ov.pickup.intake_version }, t('pickup.intakeConfirm'), { accept: t('pickup.setIntake') },
                () => t('pickup.intakeDone'));
        }
        const same = action === 'same';
        return _confirmPickup('replacement', { filename, revision, same }, t(same ? 'pickup.sameConfirm' : 'pickup.otherConfirm', filename),
            { accept: t(same ? 'pickup.same' : 'pickup.other'), danger: !same }, data => t(same ? 'pickup.sameDone' : data.pickup === 'active' ? 'pickup.otherDone' : 'pickup.otherHeld'));
    }

    function initPickupAccess() {
        ['pickupRows', 'incomingGrid'].forEach(id => document.getElementById(id).addEventListener('click', event => {
            const button = event.target.closest('[data-pickup]');
            if (button && !_picked.active) runPickupAction(button.dataset);
        }));
    }

