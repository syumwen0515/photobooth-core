    // ═══════════════════════════════════════════════
    // 通道異常後的恢復：安全模式（預設）與限時的活動模式，資料來自 /tunnel/status
    // ═══════════════════════════════════════════════
    const EVENT_MODE_API = `${API_URL}/api/admin/tunnel/event-mode`;
    const EVENT_HOURS_MIN = 0.5, EVENT_HOURS_MAX = 24;
    let _eventModeBusy = false;

    function eventModeOn() { return _tunnel?.mode === 'event'; }

    function _eventRemainingText() {
        // 上次查詢之後經過的時間要扣掉；不滿一分鐘算一分鐘，才不會在到期前顯示 0
        const elapsed = _tunnelCheckedAt ? (Date.now() - _tunnelCheckedAt) / 1000 : 0;
        const minutes = Math.max(0, Math.ceil((_tunnel.event_remaining - elapsed) / 60));
        return t('event.remaining', Math.floor(minutes / 60), minutes % 60);
    }

    function _eventExpiryText() {
        return new Date(_tunnel.event_expires_at * 1000).toLocaleString(_lang, {
            month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
        });
    }

    // 連線頁的一行摘要
    function eventModeSummary() {
        if (!_tunnel) return '';
        return eventModeOn() ? t('event.summaryOn', _eventRemainingText(), _eventExpiryText())
            : t(_tunnel.event_may_return ? 'event.safeUnsaved' : 'event.summarySafe');
    }

    function renderEventMode() {
        const on = eventModeOn();
        document.getElementById('eventModeDot').className = `status-dot status-${on ? 'ok' : 'off'}`;
        document.getElementById('eventModeName').textContent = !_tunnel ? t('ov.loading') : t(on ? 'event.on' : 'event.safe');
        const rows = [];
        if (_tunnel) {
            const label = TUNNEL_LABELS[_tunnel.provider];
            const state = _tunnel.state === 'stopped' || !label ? t('tunnel.state.stopped') : `${label} · ${t(`tunnel.state.${_tunnel.state}`)}`;
            rows.push(_ovRow(t('event.tunnel'), _tunnelStale ? t('event.stale', state) : state));
            if (on) {
                rows.push(_ovRow(t('event.left'), _eventRemainingText()), _ovRow(t('event.expires'), _eventExpiryText()),
                    _ovRow(t('event.onNote')));
            } else {
                rows.push(_ovRow(t(_tunnel.event_may_return ? 'event.safeUnsaved' : 'event.safeNote')));
                if (_tunnel.event_ended) rows.push(_ovRow(t('event.ended', t(`event.reason.${_tunnel.event_ended}`))));
            }
            const problem = _logsIsSuperAdmin && _tunnel.event_unavailable;
            if (problem) rows.push(_ovRow(t(`event.unavailable.${problem}`)));
        }
        document.getElementById('eventModeRows').replaceChildren(...rows);
        document.getElementById('eventModeNotice').classList.toggle('hidden', !_tunnel?.policy_notice);
        document.getElementById('eventModeNoticeBtn').classList.toggle('hidden', !_logsIsSuperAdmin);
        const openable = Boolean(_tunnel) && _logsIsSuperAdmin && !_tunnel.event_unavailable;
        document.getElementById('eventModeControls').classList.toggle('hidden', !_logsIsSuperAdmin || !(openable || on));
        document.getElementById('eventModeOpenBtn').textContent = t(on ? 'event.extend' : 'event.open');
        document.getElementById('eventModeOpenBtn').disabled = _eventModeBusy || !openable || _tunnelStale;
        document.getElementById('eventModeEndBtn').disabled = _eventModeBusy;
        document.getElementById('eventModeEndBtn').classList.toggle('hidden', !on);
        document.getElementById('eventModeCustomField').classList.toggle('hidden', document.getElementById('eventModeHours').value !== 'custom');
        ['ngrokMode', 'cfMode'].forEach(id => { document.getElementById(id).textContent = eventModeSummary(); });
    }

    async function _runEventMode(action) {
        if (_eventModeBusy) return;
        _eventModeBusy = true;
        renderEventMode();
        try {
            await action();
        } catch (err) {
            showToast(t('event.fail') + errorText(err), 'error');
        } finally {
            _eventModeBusy = false;
            await loadTunnelStatus();
        }
    }

    async function openEventMode() {
        const choice = document.getElementById('eventModeHours').value;
        const input = document.getElementById('eventModeCustom');
        const minutes = Math.round(Number(choice === 'custom' ? input.value : choice) * 60);
        const hours = Math.round(minutes / 60 * 100) / 100;  // 顯示的和送出的是同一個期限
        if (!(hours >= EVENT_HOURS_MIN && hours <= EVENT_HOURS_MAX)) {
            showToast(t('event.badHours'), 'error');
            input.focus();
            return;
        }
        const on = eventModeOn();
        const proof = await confirmAction(t(on ? 'event.extendConfirm' : 'event.openConfirm', hours),
            { accept: t(on ? 'event.extendAccept' : 'event.openAccept', hours), requirePassword: true });
        if (!proof) return;
        await _runEventMode(async () => {
            const res = await axios.post(EVENT_MODE_API, { ...proof, minutes });
            showToast(t(res.data.extended ? 'event.extended' : 'event.opened', hours));
        });
    }

    async function endEventMode() {
        if (!(await confirmAction(t('event.endConfirm'), { accept: t('event.end') }))) return;
        await _runEventMode(async () => {
            await axios.delete(EVENT_MODE_API);
            showToast(t('event.endDone'));
        });
    }

    function dismissTunnelNotice() {
        return _runEventMode(() => axios.post(`${API_URL}/api/admin/tunnel/policy-notice`));
    }

