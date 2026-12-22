    // ═══════════════════════════════════════════════
    // 系統效能（僅 admin）
    // ═══════════════════════════════════════════════
    let _perfTimer = null;
    let _perfData = null;
    const PERF_CHARTS = [
        { key: 'cpu',         label: 'perf.cpu', color: 'var(--accent)' },
        { key: 'rss_mb',      label: 'perf.mem', color: '#8fb8a0' },
        { key: 'loop_lag_ms', label: 'perf.lag', color: '#e0a77a' },
    ];

    function _sparkline(values, color) {
        const W = 300, H = 48;
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('class', 'w-full');
        svg.setAttribute('height', H);
        const nums = values.filter(v => v !== null && v !== undefined);
        if (nums.length < 2) return svg;
        const max = Math.max(...nums, 1);
        const pts = values.map((v, i) => `${(i / (values.length - 1)) * W},${H - 2 - ((v || 0) / max) * (H - 4)}`).join(' ');
        const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
        line.setAttribute('points', pts);
        line.setAttribute('fill', 'none');
        line.setAttribute('stroke', color);
        line.setAttribute('stroke-width', '1.5');
        line.setAttribute('vector-effect', 'non-scaling-stroke');
        svg.appendChild(line);
        return svg;
    }

    function renderPerf() {
        const d = _perfData;
        if (!d) return;
        const last = d.history[d.history.length - 1] || {};
        const fmt = v => (v === null || v === undefined) ? t('perf.na') : v;
        const stats = [
            ['perf.ws', d.ws_connections],
            ['perf.thumbs', `${d.thumb_files} / ${d.thumb_mb} MB`],
            ['perf.incoming', d.incoming_files],
            ['perf.inflight', d.thumb_inflight],
            ['perf.threads', fmt(last.threads)],
        ];
        const statsEl = document.getElementById('perfStats');
        statsEl.replaceChildren(...stats.map(([k, v]) => {
            const box = document.createElement('div');
            box.className = 'perf-stat';
            const val = document.createElement('div');
            val.className = 'text-base font-light text-wa-gray';
            val.textContent = v;
            const lab = document.createElement('div');
            lab.className = 'text-xs text-wa-blue font-light';
            lab.textContent = t(k);
            box.append(val, lab);
            return box;
        }));
        const chartsEl = document.getElementById('perfCharts');
        chartsEl.replaceChildren(...PERF_CHARTS.map(c => {
            const vals = d.history.map(h => h[c.key]);
            const cur = vals.length ? vals[vals.length - 1] : null;
            const wrap = document.createElement('div');
            const head = document.createElement('div');
            head.className = 'flex justify-between text-xs font-light text-wa-blue';
            const l = document.createElement('span');
            l.textContent = t(c.label);
            const r = document.createElement('span');
            r.textContent = fmt(cur);
            head.append(l, r);
            wrap.append(head, _sparkline(vals, c.color));
            return wrap;
        }));
        document.getElementById('perfHint').textContent = t('perf.hint').replace('{s}', d.sample_interval);
    }

    async function loadPerf() {
        try {
            const res = await axios.get(`${API_URL}/api/admin/diagnostics`);
            _perfData = res.data;
            renderPerf();
        } catch (e) { /* 非 admin 或暫時失敗：略過 */ }
    }

    function updatePerfPolling() {
        const visible = !document.getElementById('perfCard').classList.contains('hidden')
            && isPageActive('perf');
        if (visible && !_perfTimer) {
            loadPerf();
            _perfTimer = setInterval(loadPerf, 5000);
        } else if (!visible && _perfTimer) {
            clearInterval(_perfTimer);
            _perfTimer = null;
        }
    }
    document.addEventListener('visibilitychange', updatePerfPolling);

