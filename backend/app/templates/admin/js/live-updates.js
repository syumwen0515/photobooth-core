    // ═══════════════════════════════════════════════
    // WebSocket
    // ═══════════════════════════════════════════════
    const WS_RETRY_MS = 3000;
    let ws = null;
    const PHOTOS_DELETED_WAIT_MS = 300;  // 連續刪除多張時只重新載入一次
    let _photosDeletedTimer = null;
    let _wsRetryTimer = null;
    let _wsMissedPhotos = false;  // 曾經斷線：連回來後要補抓這段期間的照片

    function connectWebSocket() {
        clearTimeout(_wsRetryTimer);
        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const socket = new WebSocket(`${protocol}//${window.location.host}/ws/photos`);
        let opened = false;
        ws = socket;
        socket.onopen = () => {
            opened = true;
            setLiveUpdates(true);
            if (_wsMissedPhotos) {
                _wsMissedPhotos = false;
                syncMissedPhotos();
            }
        };
        socket.onmessage = (event) => {
            const data = JSON.parse(event.data);
            if (data.type === 'new_incoming') {
                prependIncomingCard(data);
                if (data.pickup !== 'active') loadPickupStatus();
            } else if (data.type === 'pickup_changed') {
                loadPickupStatus();
                loadIncoming();
                if (currentPage() === 'sessions') loadSessions();
            } else if (data.type === 'unsupported_incoming') {
                showToast(t('unsupported.arrived', data.filename), 'error', null);
                loadIncoming();
            } else if (data.type === 'photos_deleted') {
                clearTimeout(_photosDeletedTimer);
                _photosDeletedTimer = setTimeout(loadIncoming, PHOTOS_DELETED_WAIT_MS);
            }
        };
        socket.onerror = () => socket.close();
        socket.onclose = async (event) => {
            if (ws !== socket) return;
            if (event.code === 1008) {
                goToLogin('expired');
                return;
            }
            _wsMissedPhotos = true;
            setLiveUpdates(false);
            // 連線在建立前就被拒絕時瀏覽器只給 1006，看不出是登入失效（例如伺服器重啟）還是網路不通
            if (!opened && await isLoggedOut()) {
                goToLogin('expired');
                return;
            }
            if (ws === socket) _wsRetryTimer = setTimeout(connectWebSocket, WS_RETRY_MS);
        };
    }

    async function isLoggedOut() {
        try {
            await axios.get(`${API_URL}/api/auth/me`);
            return false;
        } catch (err) {
            return err.response?.status === 401;
        }
    }

    function setLiveUpdates(connected) {
        document.getElementById('liveOffline').classList.toggle('hidden', connected);
    }

    async function syncMissedPhotos() {
        const before = _incoming.total;
        await loadIncoming();
        // 不在第一頁或正在搜尋時畫面看不到新照片，改用提示告知
        const missed = _incoming.total - before;
        if (missed > 0 && (_incoming.page !== 1 || _incoming.query)) {
            setIncomingNewHint(_incoming.pendingNew + missed);
        }
    }

    // 換網路時舊連線可能很久才被發現中斷：離線就先關閉，恢復連線或切回分頁時立即重連
    function reconnectWebSocketNow() {
        if (ws && ws.readyState === WebSocket.CLOSED) connectWebSocket();
    }
    window.addEventListener('offline', () => ws?.close());
    window.addEventListener('online', reconnectWebSocketNow);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) reconnectWebSocketNow(); });

    // ── Modal keyboard / backdrop ──────────────────────────
    document.getElementById('pwModal').addEventListener('click', (e) => {
        if (e.target === e.currentTarget) closePwModal();
    });
    document.getElementById('pwForm').addEventListener('submit', (e) => {
        e.preventDefault();
        submitChangePassword();
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') closePwModal();
    });

