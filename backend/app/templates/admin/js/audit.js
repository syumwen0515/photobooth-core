    // ═══════════════════════════════════════════════
    // 操作紀錄（僅 admin）
    // ═══════════════════════════════════════════════
    const AUDIT_API = `${API_URL}/api/admin/audit-log`;
    let _auditNextBefore = null;
    let _auditSeq = 0;
    let _auditQueryTimer = null;

    function _auditParams() {
        return {
            actor: document.getElementById('auditActor').value,
            result: document.getElementById('auditResult').value,
            q: document.getElementById('auditQuery').value.trim(),
        };
    }

    function _formatAuditTime(entry) {
        const d = new Date(entry.ts * 1000);
        if (isNaN(d)) return entry.time || '';
        const pad = n => String(n).padStart(2, '0');
        return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    }

    // IPv6 很長：在每個冒號後面允許換行（<wbr> 不影響複製），避免從數字中間斷開
    function _ipBreakable(el, ip) {
        el.replaceChildren();
        String(ip || '').split(':').forEach((part, i, parts) => {
            el.append(part + (i < parts.length - 1 ? ':' : ''));
            if (i < parts.length - 1) el.appendChild(document.createElement('wbr'));
        });
        return el;
    }

    function _auditCell(text, className = '') {
        const el = document.createElement('span');
        if (className) el.className = className;
        el.textContent = text;
        return el;
    }

    function auditActionName(entry) {
        return _lang === 'en' ? entry.action_en || entry.action : entry.action;
    }

    function _renderAuditEntry(entry) {
        const row = document.createElement('div');
        row.className = `audit-row res-${entry.result}`;
        row.setAttribute('role', 'row');
        row.title = `${entry.method} ${entry.path} → ${entry.status}`;
        row.appendChild(_auditCell(_formatAuditTime(entry), 'audit-time audit-mono'));
        row.appendChild(_auditCell(entry.actor, 'audit-actor'));
        row.appendChild(_auditCell(auditActionName(entry), 'audit-action'));
        row.appendChild(_ipBreakable(_auditCell('', 'audit-ip audit-mono'), entry.ip));
        row.appendChild(_auditCell(`${t('audit.res.' + entry.result)} ${entry.status}`, 'audit-result'));
        const detail = Object.entries(entry.detail || {})
            .map(([k, v]) => `${k}: ${Array.isArray(v) ? (v.length ? v.join(', ') : '—') : v}`)
            .join('　');
        if (detail) row.appendChild(_auditCell(detail, 'audit-detail audit-mono'));
        return row;
    }

    function _updateAuditActors(actors) {
        const select = document.getElementById('auditActor');
        const current = select.value;
        const wanted = new Set(actors);
        if (current) wanted.add(current);
        const existing = Array.from(select.options).slice(1).map(o => o.value);
        if (existing.join('\n') === Array.from(wanted).sort().join('\n')) return;
        while (select.options.length > 1) select.remove(1);
        Array.from(wanted).sort().forEach(name => {
            const opt = document.createElement('option');
            opt.value = name;
            opt.textContent = name;
            select.appendChild(opt);
        });
        select.value = current;
    }

    async function loadAudit(older = false) {
        if (!_logsIsSuperAdmin) return;
        if (older && !_auditNextBefore) return;
        const seq = ++_auditSeq;
        const params = _auditParams();
        if (older) params.before_id = _auditNextBefore;
        try {
            const res = await axios.get(AUDIT_API, {params});
            if (seq !== _auditSeq) return;
            const data = res.data;
            const list = document.getElementById('auditEntries');
            const frag = document.createDocumentFragment();
            data.entries.forEach(entry => frag.appendChild(_renderAuditEntry(entry)));
            if (older) list.appendChild(frag); else list.replaceChildren(frag);
            _auditNextBefore = data.next_before_id;
            document.getElementById('auditMoreBtn').classList.toggle('hidden', !data.has_more);
            document.getElementById('auditEmpty').classList.toggle('hidden', list.childElementCount > 0);
            _updateAuditActors(data.actors || []);
            const info = document.getElementById('auditInfo');
            info.textContent = data.error
                ? t('audit.error', data.error)
                : t('audit.info', _formatBytes(data.size_bytes), _formatBytes(data.max_bytes));
        } catch (err) {
            if (seq === _auditSeq && err.response?.status !== 403) {
                showToast(t('audit.loadFail') + errorText(err), 'error');
            }
        }
    }

    async function downloadAudit() {
        const btn = document.getElementById('auditDownloadBtn');
        btn.disabled = true;
        try {
            const res = await axios.get(`${AUDIT_API}/download`, {params: _auditParams(), responseType: 'blob'});
            _saveBlob(res, 'photobooth-audit.csv');
            loadAudit();  // 下載本身也會留下一筆紀錄
        } catch (err) {
            showToast(t('audit.downloadFail') + await _errorDetail(err), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    document.getElementById('auditRefreshBtn').addEventListener('click', () => loadAudit());
    document.getElementById('auditMoreBtn').addEventListener('click', () => loadAudit(true));
    document.getElementById('auditDownloadBtn').addEventListener('click', downloadAudit);
    document.getElementById('auditActor').addEventListener('change', () => loadAudit());
    document.getElementById('auditResult').addEventListener('change', () => loadAudit());
    document.getElementById('auditQuery').addEventListener('input', () => {
        clearTimeout(_auditQueryTimer);
        _auditQueryTimer = setTimeout(() => loadAudit(), 400);
    });

