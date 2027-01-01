    // ═══════════════════════════════════════════════
    // 取件場次：目前的收件方式、建立與調整限時場次，以及照片的場次與期限
    // 時間一律以 UTC 秒和伺服器往來，畫面用這台裝置的時區；允許的範圍、需要哪一種再次驗證都由伺服器決定
    // ═══════════════════════════════════════════════
    const SESSIONS_REFRESH_MS = 10_000;  // 頁面開著時更新處理中的張數
    const GRACE_HOURS = [0, 12, 24, 72, 168];
    const GRACE_DEFAULT_HOURS = 24;
    const PICKUP_MOVE_MAX = 500;  // 一次最多移動幾張；與 config.py 的 PICKUP_MOVE_MAX 相同
    let _sessions = null;  // GET /sessions 的內容；readAt 是收到的時間
    let _sessionsShown = '';
    let _createRequest = null;  // 沒有收到回應時重送同一個要求，不會建立兩個場次
    let _sessionDeadline = null;

    function formatPickupTime(seconds) {
        const date = new Date(seconds * 1000);
        const year = date.getFullYear() === new Date().getFullYear() ? {} : { year: 'numeric' };
        return date.toLocaleString(_lang, { ...year, month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
    }

    function _localInput(seconds) {  // datetime-local 欄位的格式
        const date = new Date(seconds * 1000);
        return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
    }

    function _translated(tag, className, key) {  // 切換語言時由 applyLang() 更新
        const el = _ovEl(tag, className, t(key));
        el.dataset.i18n = key;
        return el;
    }

    function _sessionsField(key, control) {
        const label = _ovEl('label', 'sessions-field');
        label.append(_translated('span', '', key), control);
        return label;
    }

    function _timeInput(id) {
        const input = _ovEl('input', 'wa-input');
        Object.assign(input, { type: 'datetime-local', id, required: true });
        return input;
    }

    // 結束時間與寬限期；read() 回傳 { ends_at, grace_hours }
    function deadlineFields(id, { endsAt = null, graceHours = GRACE_DEFAULT_HOURS } = {}) {
        const box = _ovEl('div', 'sessions-fields');
        const end = _timeInput(`${id}End`);
        const original = endsAt === null ? '' : _localInput(endsAt);
        end.value = original;
        const grace = _ovEl('select', 'wa-select');
        grace.id = `${id}Grace`;
        [...GRACE_HOURS, 'custom'].forEach(hours => {
            const option = _translated('option', '', `sessions.grace.${hours}`);
            option.value = String(hours);
            grace.appendChild(option);
        });
        const custom = _ovEl('input', 'wa-input');
        Object.assign(custom, { type: 'number', id: `${id}Custom`, min: '0', max: '720', step: '1', value: String(graceHours), inputMode: 'numeric' });
        grace.value = GRACE_HOURS.includes(graceHours) ? String(graceHours) : 'custom';
        const customField = _sessionsField('sessions.graceCustom', custom);
        const update = () => {
            const shown = grace.value === 'custom';
            customField.classList.toggle('hidden', !shown);
            custom.required = shown;
            custom.disabled = !shown;
        };
        grace.addEventListener('change', update);
        update();
        box.append(_sessionsField('sessions.end', end), _sessionsField('sessions.graceLabel', grace), customField);
        return {
            element: box,
            read: () => ({
                ends_at: end.value === original && endsAt !== null ? endsAt : Math.floor(new Date(end.value).getTime() / 1000),
                grace_hours: Number(grace.value === 'custom' ? custom.value : grace.value),
            }),
        };
    }

    // 原本有沒有期限已經無法確認：一定要選一項，沒有預設。read() 回傳 API 的 terms
    function termsFields() {
        const box = _ovEl('div', 'confirm-extra');
        const until = _timeInput('termsUntil');
        const choice = (value, key) => {
            const label = document.createElement('label');
            const radio = document.createElement('input');
            Object.assign(radio, { type: 'radio', name: 'pickupTerms', value, required: true });
            label.append(radio, document.createTextNode(t(key)));
            return label;
        };
        const field = _sessionsField('terms.until', until);
        const update = () => {
            const limited = box.querySelector('input[name="pickupTerms"]:checked')?.value === 'until';
            field.classList.toggle('hidden', !limited);
            until.disabled = !limited;
        };
        box.append(_ovEl('p', '', t('terms.unknown')), choice('until', 'terms.limited'), field, choice('unlimited', 'terms.unlimited'));
        box.addEventListener('change', update);
        update();
        return {
            element: box,
            read: () => (until.disabled ? { unlimited: true } : { until: Math.floor(new Date(until.value).getTime() / 1000) }),
        };
    }

    // 送出改變期限的要求。伺服器要求每次驗證時才詢問密碼與驗證碼；取消時回傳 null
    async function sendPickupChange(path, body, question) {
        const url = `${PICKUP_API}/${path}`;
        try {
            return (await axios.post(url, body)).data;
        } catch (err) {
            const { reason, scope } = err.response?.data || {};
            if (reason !== 'step_up_required' || scope) throw err;
        }
        const proof = await confirmAction(`${question}\n${t('sessions.verify')}`, { accept: t('stepUp.accept'), requirePassword: true });
        return proof ? (await axios.post(url, { ...body, ...proof })).data : null;
    }

    async function _runSessionChange(action, done) {
        try {
            const result = await action();
            if (result) showToast(done(result));
            return result;
        } catch (err) {
            showToast(err.response ? t('pickup.fail') + errorText(err) : t('sessions.unknownResult'), 'error');
            return null;
        } finally {
            loadSessions();
            loadPickupStatus();
            loadIncoming();
        }
    }

    // ── 讀取與顯示 ─────────────────────────────────

    async function loadSessions() {
        try {
            const { data } = await axios.get(`${PICKUP_API}/sessions`);
            _sessions = { ...data, readAt: performance.now() };
            renderSessions();
        } catch (_) {
            if (!_sessions) document.getElementById('sessionsRows').replaceChildren(_ovRow(t('load.failed')));
        }
        return _sessions;
    }

    function _hostNow() {  // 主機時間：這台裝置的時間不一定正確
        return Math.floor(_sessions.now + (performance.now() - _sessions.readAt) / 1000);
    }

    function _currentSession() {
        return _sessions.sessions.find(session => session.id === _sessions.intake.id);
    }

    function _intakeText() {
        const session = _currentSession();
        if (session) return t('sessions.intakeSession', session.name, formatPickupTime(session.ends_at), formatPickupTime(session.until));
        return t(_sessions.intake.unlimited ? 'sessions.intakeUnlimited' : 'sessions.intakeUnknown');
    }

    function _arrivingText() {
        return [t('sessions.receiving', _sessions.receiving), t('sessions.notCounted')].join('\n');
    }

    function _countsText({ counts }) {
        const shown = ['active', 'expired', 'held', 'revoked', 'missing', 'clock', 'late', 'own_limit'].filter(name => counts[name]);
        return [t('sessions.count.total', counts.total), ...shown.map(name => t(`sessions.count.${name}`, counts[name]))].join(t('pickup.join'));
    }

    function _sessionRow(session) {
        const text = [t('sessions.times', formatPickupTime(session.starts_at), formatPickupTime(session.ends_at), t('sessions.graceHours', session.grace / 3600)),
            t('sessions.until', formatPickupTime(session.until)), _countsText(session)].join('\n');
        const row = _ovEl('div', 'ov-row pickup-row');
        row.dataset.session = session.id;
        const body = _ovEl('div', 'ov-row-text');
        const head = _ovEl('p', 'sessions-name', session.name);
        head.append(' ', _ovEl('span', `sessions-state sessions-state-${session.state}`, t(`sessions.state.${session.state}`)));
        if (session.receiving) head.append(' ', _ovEl('span', 'sessions-state', t('sessions.receivingHere')));
        body.append(head, _ovEl('p', 'sessions-lines', text));
        row.appendChild(body);
        if (_logsIsSuperAdmin && session.state !== 'revoked') {
            const group = _ovEl('div', 'pickup-buttons');
            const buttons = [['change', 'sessions.change'], ...(session.state === 'open' ? [['end', 'sessions.endNow']] : []), ['revoke', 'sessions.revoke']];
            buttons.forEach(([action, key]) => {
                const button = _ovEl('button', action === 'revoke' ? 'btn-danger' : 'btn-secondary', t(key));
                Object.assign(button, { type: 'button' });
                button.dataset.sessionAction = action;
                group.appendChild(button);
            });
            row.appendChild(group);
        }
        return row;
    }

    function renderSessions() {
        const admin = _logsIsSuperAdmin;
        document.getElementById('sessionsCreateCard').classList.toggle('hidden', !admin);
        if (currentPage() === 'sessions') renderPageHeader();
        if (!_sessions) return;
        const { now: _now, readAt: _readAt, latest_end: _latest, ...content } = _sessions;
        const shown = JSON.stringify([content, admin, _lang]);
        if (shown === _sessionsShown) return;  // 內容沒有改變就不重畫，焦點才不會跑掉
        _sessionsShown = shown;
        const { clock, problem } = _sessions;
        const intake = [];
        if (problem) intake.push(_pickupRow(t('pickup.problem'), true, []));
        if (clock.problem) intake.push(clockRow(clock.problem));
        const stop = _pickupButton(t('sessions.stop'), 'unlimited');
        intake.push(_pickupRow(_intakeText(), !_sessions.intake.unlimited && !_currentSession(), admin && !_sessions.intake.unlimited && !problem ? [stop] : []));
        intake.push(...[t('sessions.receiving', _sessions.receiving), t('sessions.notCounted'), t('sessions.unlimitedPhotos', _sessions.unlimited_photos)]
            .map(text => _pickupRow(text, false, [])));
        if (!admin) intake.push(_ovRow(t('sessions.adminOnly')));
        document.getElementById('sessionsIntakeRows').replaceChildren(...intake);
        const rows = _sessions.sessions.map(_sessionRow);
        document.getElementById('sessionsRows').replaceChildren(...(rows.length ? rows : [_ovRow(t('sessions.empty'))]));
    }

    // ── 操作 ───────────────────────────────────────

    async function createSession(event) {
        event.preventDefault();
        const times = _sessionDeadline.read();
        const name = document.getElementById('sessionsName').value.trim();
        if (!name || !await loadSessions()) return;  // 確認視窗要顯示現在的收件方式與處理中的張數
        const message = [t('sessions.createConfirm', name, formatPickupTime(times.ends_at), formatPickupTime(times.ends_at + times.grace_hours * 3600)),
            `${t('sessions.nowIs')}${_intakeText()}`, _arrivingText(), t('sessions.createEffect')];
        const intake = _sessions.intake.version;
        if (!await confirmAction(message.join('\n'), { accept: t('sessions.create') })) return;
        const wanted = JSON.stringify([name, times, intake]);
        if (_createRequest?.wanted !== wanted) {
            const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
            _createRequest = { wanted, id };
        }
        const created = await _runSessionChange(
            () => sendPickupChange('sessions', { name, ...times, request_id: _createRequest.id, intake }, t('sessions.createReopen')),
            () => t('sessions.created', name));
        if (!created) return;
        _createRequest = null;
        document.getElementById('sessionsForm').reset();
        updateLimits();
        _resetDeadline();
    }

    function _resetDeadline() {
        _sessionDeadline = deadlineFields('sessions');
        document.getElementById('sessionsDeadline').replaceChildren(_sessionDeadline.element);
    }

    // 縮短到已經過去的時間：伺服器先回覆會有幾張立刻過期，確認後才執行
    async function _sendSessionTimes(session, times) {
        const body = { session_id: session.id, version: session.version, ...times };
        const question = t('sessions.reopenConfirm', session.name, formatPickupTime(times.ends_at + times.grace_hours * 3600));
        for (;;) {
            try {
                return await sendPickupChange('sessions/change', body, question);
            } catch (err) {
                const headers = err.response?.headers ?? {};
                if (headers['x-pickup-reason'] !== 'would-expire') throw err;
                if (!await confirmAction(errorText(err), { accept: t('sessions.expireNow'), danger: true })) return null;
                body.confirm_expire = headers['x-pickup-expiring'];  // 確認期間又收到照片時，張數不同，會再問一次
            }
        }
    }

    async function _changeSession(session) {
        const fields = deadlineFields('sessionChange', { endsAt: session.ends_at, graceHours: session.grace / 3600 });
        const extra = _ovEl('div', 'confirm-extra');
        extra.append(fields.element, _ovEl('p', '', t('sessions.changeHint')));
        if (!await confirmAction(t('sessions.changeAsk', session.name), { accept: t('sessions.change'), extra })) return;
        await _runSessionChange(() => _sendSessionTimes(session, fields.read()), () => t('sessions.changed', session.name));
    }

    async function _endSession(session) {
        const message = [t('sessions.endAsk', session.name, t('sessions.graceHours', session.grace / 3600)), _arrivingText(), t('sessions.endEffect')];
        if (!await confirmAction(message.join('\n'), { accept: t('sessions.endNow'), danger: true })) return;
        await _runSessionChange(() => _sendSessionTimes(session, { ends_at: _hostNow(), grace_hours: session.grace / 3600 }),
            () => t('sessions.ended', session.name));
    }

    async function _revokeSession(session) {
        const message = [t('sessions.revokeAsk', session.name, session.counts.total - session.counts.revoked), t('sessions.revokeEffect'), _arrivingText()];
        const proof = await confirmAction(message.join('\n'), { accept: t('sessions.revoke'), danger: true, requirePassword: true });
        if (!proof) return;
        const body = { session_id: session.id, version: session.version, ...proof };
        await _runSessionChange(async () => (await axios.post(`${PICKUP_API}/sessions/revoke`, body)).data, data => t('sessions.revoked', data.revoked));
    }

    async function stopSessions() {
        if (!await loadSessions()) return;
        const message = [t('sessions.stopAsk'), `${t('sessions.nowIs')}${_intakeText()}`, _arrivingText()];
        const { version } = _sessions.intake;
        const proof = await confirmAction(message.join('\n'), { accept: t('sessions.stop'), requirePassword: true });
        if (!proof) return;
        await _runSessionChange(async () => (await axios.post(`${PICKUP_API}/intake`, { policy: 'unlimited', version, ...proof })).data,
            () => t('pickup.intakeDone'));
    }

    // ── 主機時間 ───────────────────────────────────

    function clockRow(problem) {
        return _pickupRow(t(`clock.${problem}`), true, _logsIsSuperAdmin ? [_pickupButton(t('clock.confirm'), 'clock')] : []);
    }

    async function confirmClock() {
        if (!await loadSessions()) return;
        const { problem, expiring, offset } = _sessions.clock;
        if (!problem) { loadPickupStatus(); return; }
        const message = [t('clock.ask', formatPickupTime(_hostNow())), t('clock.effect')];
        if (expiring) message.push(t('clock.expiring', expiring));
        const proof = await confirmAction(message.join('\n'), { accept: t('clock.confirm'), requirePassword: true });
        if (!proof) return;
        await _runSessionChange(async () => (await axios.post(`${PICKUP_API}/clock`, { problem, expiring, offset, ...proof })).data, () => t('clock.done'));
    }

    // ── 照片的場次與期限 ────────────────────────────

    // photos：[{ filename, version }]。只有一張時可以另外指定這一張自己的期限
    async function changePhotoTerms(photos, done = () => {}) {
        if (photos.length > PICKUP_MOVE_MAX) { showToast(t('terms.tooMany', PICKUP_MOVE_MAX), 'error'); return; }
        if (!await loadSessions()) { showToast(t('load.failed'), 'error'); return; }
        const extra = _ovEl('div', 'confirm-extra');
        const select = _ovEl('select', 'wa-select');
        Object.assign(select, { id: 'termsTarget', required: true });
        const option = (value, text) => { const item = _ovEl('option', '', text); item.value = value; select.appendChild(item); };
        option('', t('terms.choose'));
        if (photos.length === 1) option('own', t('terms.own'));
        const sessions = _sessions.sessions.filter(session => ['open', 'grace'].includes(session.state));
        sessions.forEach(session => option(session.id, t('terms.session', session.name, formatPickupTime(session.until))));
        option('unlimited', t('terms.toUnlimited'));
        const until = _timeInput('termsUntil');
        const field = _sessionsField('terms.until', until);
        const update = () => {
            const own = select.value === 'own';
            field.classList.toggle('hidden', !own);
            until.disabled = !own;
        };
        select.addEventListener('change', update);
        update();
        extra.append(_sessionsField('terms.target', select), field, _ovEl('p', '', t('terms.hint')));
        const subject = photos.length === 1 ? t('terms.askOne', photos[0].filename) : t('terms.askMany', photos.length);
        if (!await confirmAction(subject, { accept: t('terms.apply'), extra })) return;
        const session = sessions.find(item => item.id === select.value);
        const question = t('terms.reopen', select.selectedOptions[0].textContent);
        const result = await _runSessionChange(() => (select.value === 'own'
            ? sendPickupChange('limit', { ...photos[0], until: Math.floor(new Date(until.value).getTime() / 1000) }, question)
            : sendPickupChange('move', { photos, session_id: select.value, version: session?.version ?? 1 }, question)),
        () => t('terms.done', photos.length));
        if (result) done();
    }

    // 照片卡片：收到的時間、歸屬與期限
    function renderPhotoTerms(photo) {
        if (!photo.pickup_version) return [];
        const box = _ovEl('div', 'inc-terms');
        if (photo.received_at) box.appendChild(_ovEl('span', '', t('terms.received', formatPickupTime(photo.received_at))));
        if (photo.pickup_session_name) box.appendChild(_ovEl('span', '', photo.pickup_session_name));
        const limit = photo.pickup_until ? t(photo.pickup_own_limit ? 'terms.ownUntil' : 'terms.cardUntil', formatPickupTime(photo.pickup_until))
            : t(photo.pickup_needs_terms ? 'terms.cardUnknown' : 'terms.cardUnlimited');
        box.appendChild(_ovEl('span', '', limit));
        if (photo.pickup_late) box.appendChild(_ovEl('span', 'inc-terms-late', t('terms.cardLate')));
        return [box];
    }

    function initPickupSessions() {
        _resetDeadline();
        document.getElementById('sessionsForm').addEventListener('submit', event => {
            event.preventDefault();
            withButtonLoading(document.getElementById('sessionsCreateBtn'), 'sessions.create', () => createSession(event));
        });
        document.getElementById('sessionsIntakeRows').addEventListener('click', event => {
            const action = event.target.closest('[data-pickup]')?.dataset.pickup;
            if (action === 'clock') confirmClock();
            if (action === 'unlimited') stopSessions();
        });
        document.getElementById('sessionsRows').addEventListener('click', event => {
            const action = event.target.closest('[data-session-action]')?.dataset.sessionAction;
            const session = action && _sessions.sessions.find(item => item.id === event.target.closest('[data-session]').dataset.session);
            if (session) ({ change: _changeSession, end: _endSession, revoke: _revokeSession })[action](session);
        });
        setInterval(() => { if (isPageActive('sessions') && !_confirmResolver) loadSessions(); }, SESSIONS_REFRESH_MS);
    }
