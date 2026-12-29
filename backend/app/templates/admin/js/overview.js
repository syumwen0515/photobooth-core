    // ═══════════════════════════════════════════════
    // 總覽：從各頁已載入的資料彙整，不另外打 API（最近操作除外）
    // ═══════════════════════════════════════════════
    const _ov = {
        photos: null, selfie: null, templates: null, templatesShown: null, ngrok: null, ngrokUrl: '', cloudflare: null, cloudflareUrl: '',
        tunnel: null, tunnelStale: false,
        line: null, lineWebhook: '', lineState: 'off', lineName: '', lineWarnings: [],
        gallery: null, announcement: null, snow: null, proxyWarning: false, recent: null, storage: null, unsupported: null, mfa: null, pickup: null,
    };
    let _ovRenderQueued = false;

    function setOverview(patch) {
        Object.assign(_ov, patch);
        if (_ovRenderQueued) return;
        _ovRenderQueued = true;
        requestAnimationFrame(() => { _ovRenderQueued = false; renderOverview(); });
    }

    function _snowActiveToday() {
        const now = new Date();
        const month = now.getMonth() + 1;
        return month === 12 || (month === 1 && now.getDate() <= 6);
    }

    function _ovEl(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    function _ovStatus(state) {
        // state: 'ok' | 'warn' | 'off' | null(載入中)
        return _ovEl('span', `status-dot status-${state || 'off'}`);
    }

    function _ovTile(page, label, state, value, sub) {
        const tile = _ovEl('button', 'ov-tile');
        tile.type = 'button';
        tile.dataset.goto = page;
        tile.appendChild(_ovEl('span', 'ov-tile-label', label));
        const val = _ovEl('span', 'ov-tile-value');
        if (state !== undefined) val.appendChild(_ovStatus(state));
        val.appendChild(document.createTextNode(value));
        tile.appendChild(val);
        tile.appendChild(_ovEl('span', 'ov-tile-sub', sub));
        return tile;
    }

    function _ovRow(text, value, goto) {
        const row = _ovEl('div', 'ov-row');
        row.appendChild(_ovEl('span', 'ov-row-text', text));
        if (goto) {
            const link = _ovEl('button', 'ov-link', value);
            link.type = 'button';
            link.dataset.goto = goto;
            row.appendChild(link);
        } else if (value !== undefined) {
            row.appendChild(_ovEl('span', 'ov-row-value', value));
        }
        return row;
    }

    function _formatFreeSpace(bytes) {
        const mb = bytes / 1048576;
        return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.floor(mb)} MB`;
    }

    function _setNavDot(page, state) {
        const dot = document.getElementById(`navDot-${page}`);
        if (dot) dot.className = `nav-dot status-dot status-${state}`;
    }

    // 損壞的設定檔 → 可以重新設定的頁面
    const DAMAGED_FILE_PAGES = {
        'templates.json': 'selfie', 'selfie_config.json': 'selfie', 'gallery_config.json': 'content',
        'gallery_hidden.json': 'content', 'announcement_config.json': 'content', 'index_text.json': 'content',
        'fonts_meta.json': 'look', 'photo_stats.json': 'stats', 'ngrok_config.json': 'ngrok',
        'cloudflare_tunnel.json': 'cloudflare', 'line_config.json': 'line', 'system_settings.json': 'settings',
        'pickup_access.json': 'photos', 'photo_codes.json': 'photos',
    };
    const DAMAGED_FILE_WARNINGS = {
        'gallery_hidden.json': 'ov.warn.damagedHidden', 'photo_stats.json': 'ov.warn.damagedStats',
        'pickup_access.json': 'ov.warn.damagedPickup', 'photo_codes.json': 'ov.warn.damagedPickup',
    };

    function mfaWarnings() {
        if (!_ov.mfa) return [];
        const texts = _ov.mfa.alerts.map(alert => t(`ov.warn.mfa.${alert.name}`, alert.username));
        if (_ov.mfa.key_unavailable) texts.unshift(t('ov.warn.mfaKey'));
        if (_ov.mfa.low_recovery_codes) texts.push(t('ov.warn.mfaLow', _ov.mfa.recovery_codes_left));
        return texts;
    }

    function renderOverview() {
        const loading = t('ov.loading');
        const onOff = v => v === null ? loading : t(v ? 'ov.on' : 'ov.off');
        const tunnelDot = _ov.tunnel?.state === 'stopped' ? 'off'
            : _ov.tunnel?.state === 'running' && !_ov.tunnelStale ? 'ok' : 'warn';
        const lineDot = !_ov.line ? 'off' : _ov.lineState === 'verified' && !_ov.lineWarnings.length ? 'ok' : 'warn';
        const tiles = [
            _ovTile('photos', t('nav.photos'), undefined,
                _ov.photos === null ? loading : t('ov.photoCount', _ov.photos), t('ov.photosSub')),
            _ovTile('selfie', t('ov.selfie'), _ov.selfie === null ? null : (_ov.selfie ? 'ok' : 'off'),
                _ov.selfie === null ? loading : t(_ov.selfie ? 'ov.open' : 'ov.closed'),
                _ov.templates === null ? '' : t('ov.templateCount', _ov.templates)),
            // 外網發布：ngrok 與 Cloudflare Tunnel 同時只會有一個執行
            _ovTile(_ov.tunnel?.provider || 'ngrok', t('ov.tunnel'), _ov.tunnel ? tunnelDot : null,
                !_ov.tunnel ? loading
                    : _ov.tunnel.state === 'stopped' ? t('status.stopped')
                    : `${_ov.tunnel.provider === 'ngrok' ? 'ngrok' : 'Cloudflare'} · ${t(`tunnel.state.${_ov.tunnel.state}`)}`,
                [tunnelCheckedText(), _ov.tunnel?.public_url].filter(Boolean).join(' · ')),
            _ovTile('line', t('nav.line'), _ov.line === null ? null : lineDot,
                _ov.line === null ? loading : t(_ov.line ? 'status.configured' : 'status.notset'),
                _ov.line ? (_ov.lineName || t(`line.state.${_ov.lineState}`)) : ''),
        ];
        document.getElementById('ovTiles').replaceChildren(...tiles);

        renderEventMode();

        const attention = [];
        if (_ov.storage?.low) {
            const row = _ovRow(t(_ov.storage.blocked ? 'ov.warn.storageFull' : 'ov.warn.storageLow'),
                t('ov.storageFree', _formatFreeSpace(_ov.storage.free_bytes)));
            row.classList.add('ov-row-warn');
            attention.push(row);
        }
        const settingsProblem = _ov.storage?.settings_problem;
        if (settingsProblem) {
            const row = _ovRow(t(settingsProblem.restricted ? 'ov.warn.settingsRestricted' : 'ov.warn.settings',
                t(`settings.problem.${settingsProblem.reason}`)));
            row.classList.add('ov-row-warn');
            attention.push(row);
        }
        (_ov.storage?.damaged_files || []).filter(name => !settingsProblem || name !== 'system_settings.json').forEach(name => {
            const page = DAMAGED_FILE_PAGES[name];
            const text = t(DAMAGED_FILE_WARNINGS[name] || 'ov.warn.damaged', t(`damaged.${name}`));
            const row = page && isPageAvailable(page) ? _ovRow(text, t('ov.check'), page) : _ovRow(text);
            row.classList.add('ov-row-warn');
            attention.push(row);
        });
        if (_ov.unsupported?.count) {
            const { count, files } = _ov.unsupported;
            // 同一種原因只寫一次：HEIC 常常一次來好幾張
            const reasons = [...new Set(files.map(file => file.reason))].map(reason => t('unsupported.item',
                files.filter(file => file.reason === reason).map(file => file.filename).join('、'), t(`unsupported.${reason}`)));
            const names = reasons.join('、');
            const row = _ovRow(t('ov.warn.unsupported', count,
                count > files.length ? t('ov.warn.unsupportedMore', names) : names));
            row.classList.add('ov-row-warn');
            attention.push(row);
        }
        pickupWarnings().forEach(([text, serious]) => {
            const row = _ovRow(text, t('ov.check'), 'photos');
            if (serious) row.classList.add('ov-row-warn');
            attention.push(row);
        });
        mfaWarnings().forEach(text => {
            const row = _ovRow(text, t('ov.check'), 'accounts');
            row.classList.add('ov-row-warn');
            attention.push(row);
        });
        tunnelWarnings().forEach(text => {
            const row = _ovRow(text, t('ov.check'), _ov.tunnel?.provider || 'ngrok');
            if (_ov.tunnelStale || _ov.tunnel?.unsaved || _ov.tunnel?.leftover || ['damaged', 'unreadable'].includes(_ov.tunnel?.blocked) || !['running', 'stopped'].includes(_ov.tunnel?.state)) row.classList.add('ov-row-warn');
            attention.push(row);
        });
        _ov.lineWarnings.forEach(text => attention.push(_ovRow(text, t('ov.check'), 'line')));
        if (_ov.selfie && _ov.templatesShown === 0) attention.push(_ovRow(t('ov.warn.noTemplates'), t('ov.fix'), 'selfie'));
        if (_ov.line && !_ov.lineWebhook) attention.push(_ovRow(t('ov.warn.lineNoUrl'), t('ov.fix'), 'ngrok'));
        if (_ov.cloudflare && !_ov.cloudflareUrl) attention.push(_ovRow(t('cf.warnNoUrl'), t('ov.fix'), 'cloudflare'));
        if (_ov.gallery) attention.push(_ovRow(t('ov.warn.galleryPublic'), t('ov.check'), 'content'));
        if (_ov.proxyWarning) attention.push(_ovRow(t('ov.warn.proxy'), t('ov.check'), 'access'));
        if (!attention.length) attention.push(_ovRow(t('ov.allGood')));
        document.getElementById('ovAttention').replaceChildren(...attention);

        const snowText = _ov.snow === null ? loading
            : _ov.snow === 'auto' ? t(_snowActiveToday() ? 'ov.snowAutoOn' : 'ov.snowAutoOff')
            : onOff(_ov.snow === 'on');
        document.getElementById('ovPublic').replaceChildren(
            _ovRow(t('ov.pub.selfie'), _ov.selfie === null ? loading : t(_ov.selfie ? 'ov.open' : 'ov.closed')),
            _ovRow(t('ov.pub.gallery'), onOff(_ov.gallery)),
            _ovRow(t('ov.pub.announcement'), onOff(_ov.announcement)),
            _ovRow(t('ov.pub.snow'), snowText),
        );

        const recentCard = document.getElementById('ovRecentCard');
        recentCard.classList.toggle('hidden', !_logsIsSuperAdmin);
        if (_logsIsSuperAdmin) {
            const rows = (_ov.recent || []).map(entry => {
                // 時間不斷行；IP 固定欄寬、太長就換行，不擠壓左邊的帳號與操作
                const row = _ovEl('div', 'ov-row ov-recent-row');
                row.appendChild(_ovEl('span', 'ov-row-text', `${entry.actor} · ${auditActionName(entry)}`));
                const meta = _ovEl('span', 'ov-recent-meta');
                meta.append(_ovEl('span', 'ov-recent-time', _formatAuditTime(entry).slice(5, 16)),
                    _ipBreakable(_ovEl('span', 'ov-recent-ip'), entry.ip));
                row.appendChild(meta);
                if (entry.result !== 'ok') row.classList.add('ov-row-warn');
                return row;
            });
            if (_ov.recent && !rows.length) rows.push(_ovRow(t('ov.recentEmpty')));
            if (!_ov.recent) rows.push(_ovRow(loading));
            document.getElementById('ovRecent').replaceChildren(...rows);
        }

        if (_ov.selfie !== null) _setNavDot('selfie', _ov.selfie ? 'ok' : 'off');
        if (_ov.tunnel) {
            _setNavDot('ngrok', _ov.tunnel.provider === 'ngrok' ? tunnelDot : 'off');
            _setNavDot('cloudflare', _ov.tunnel.provider !== 'cloudflare' ? 'off'
                : tunnelDot === 'ok' && !_ov.cloudflareUrl ? 'warn' : tunnelDot);
        }
        if (_ov.line !== null) _setNavDot('line', lineDot === 'ok' && !_ov.lineWebhook ? 'warn' : lineDot);
    }

    async function refreshOverview() {
        renderOverview();
        loadMfa();
        if (!_logsIsSuperAdmin) return;
        try {
            const res = await axios.get(AUDIT_API, { params: { limit: 5 } });
            setOverview({ recent: res.data.entries || [] });
        } catch (_) {}
    }

