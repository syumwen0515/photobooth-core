    // 兩步驟驗證：登入頁首次設定與後台共用的 QR Code、復原碼與錯誤原因
    function drawAuthenticatorQr(canvas, uri) {
        const qr = qrcode(0, 'M');
        qr.addData(uri);
        qr.make();
        const count = qr.getModuleCount();
        const scale = Math.max(3, Math.floor(240 / (count + 8)));
        canvas.width = canvas.height = (count + 8) * scale;
        const ctx = canvas.getContext('2d');
        ctx.fillStyle = '#fff';
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.fillStyle = '#000';
        for (let row = 0; row < count; row++) {
            for (let col = 0; col < count; col++) {
                if (qr.isDark(row, col)) ctx.fillRect((col + 4) * scale, (row + 4) * scale, scale, scale);
            }
        }
    }

    function showRecoveryCodes(list, codes) {
        list.replaceChildren(...codes.map(code => {
            const item = document.createElement('li');
            item.textContent = code;
            return item;
        }));
    }

    function saveRecoveryCodes(list, title) {
        const codes = Array.from(list.children, item => item.textContent);
        const url = URL.createObjectURL(new Blob([[title, location.host, '', ...codes, ''].join('\r\n')], { type: 'text/plain' }));
        const link = document.createElement('a');
        link.href = url;
        link.download = 'photobooth-recovery-codes.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    const MFA_REASONS = new Set([
        'wrong_password', 'password_paused',
        'wrong_code', 'used_code', 'paused', 'clock', 'totp_unavailable', 'expired', 'setup_expired', 'no_setup_code', 'already_enabled',
    ]);

    // 伺服器回報的原因 → 兩種語言共用的文字代號；不是驗證問題時回傳空字串
    function mfaReasonKey(err) {
        const reason = err.response?.data?.reason;
        return MFA_REASONS.has(reason) ? `mfa.err.${reason}` : '';
    }
