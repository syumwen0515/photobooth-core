    // ═══════════════════════════════════════════════
    // Init
    // ═══════════════════════════════════════════════
    window.addEventListener('DOMContentLoaded', async () => {
        Object.keys(LOAD_BLOCKS).forEach(key => setLoadState(key, 'loading'));
        initLimits();
        trackFormGroup('gallery', ['galleryEnabled', 'galleryWatermark']);
        trackFormGroup('selfie', ['selfieEnabled', 'selfieKioskIdle', 'selfiePrivacy']);
        trackFormGroup('ngrok', ['ngrokTokenInput', 'ngrokDomainInput']);
        trackFormGroup('cloudflare', ['cfModeSelect', 'cfTokenInput', 'cfHostnameInput']);
        trackFormGroup('ngrokPolicy', ['ngrokPolicyEditor']);
        trackFormGroup('line', ['lineChannelSecret', 'lineAccessToken']);
        trackFormGroup('homeText', ['idxMainTitle', 'idxSubtitle', 'idxMiddleText', 'idxFont', 'idxSnowEffect']);
        trackFormGroup('announcement', ['announcementEnabled', 'announcementContent']);
        applyTheme(_theme);
        applyLang(_lang);
        initNavigation();

        document.getElementById('themeToggle').addEventListener('click', toggleTheme);
        document.getElementById('langToggle').addEventListener('click', toggleLang);
        document.getElementById('logoutBtn').addEventListener('click', logout);
        document.getElementById('bgFile').addEventListener('change', e => uploadBg(e.target));
        document.getElementById('deleteBgBtn').addEventListener('click', deleteBg);
        document.getElementById('faviconFile').addEventListener('change', e => uploadFavicon(e.target));
        document.getElementById('deleteFaviconBtn').addEventListener('click', deleteFavicon);
        document.getElementById('fontFile').addEventListener('change', e => uploadFont(e.target));
        bindLoadingAction('saveIndexTextBtn', 'btn.saveApply', saveIndexText);
        document.getElementById('copyWebhookBtn').addEventListener('click', copyWebhookUrl);
        bindLoadingAction('saveLineConfigBtn', 'btn.saveApply', saveLineConfig);
        bindLoadingAction('lineVerifyBtn', 'line.verify', verifyLine);
        document.getElementById('lineClearBtn').addEventListener('click', clearLineCredentials);
        bindLoadingAction('ngrokSaveBtn', 'btn.save', saveNgrokSettings);
        document.getElementById('ngrokClearBtn').addEventListener('click', clearNgrokCredentials);
        bindLoadingAction('cfSaveBtn', 'btn.save', saveCloudflareSettings);
        document.getElementById('cfClearBtn').addEventListener('click', clearCloudflareCredentials);
        document.getElementById('ngrokStartBtn').addEventListener('click', startNgrok);
        document.getElementById('ngrokPolicyTemplate').addEventListener('change', _showPolicyTemplateHint);
        document.getElementById('ngrokPolicyInsertBtn').addEventListener('click', insertNgrokPolicyTemplate);
        document.getElementById('ngrokPolicyValidateBtn').addEventListener('click', validateNgrokPolicy);
        document.getElementById('ngrokPolicySaveBtn').addEventListener('click', saveNgrokPolicy);
        document.getElementById('ngrokPolicyEditor').addEventListener('keydown', handlePolicyEditorKeydown);
        document.getElementById('ngrokPolicyEditor').addEventListener('keyup', event => {
            if (event.key === 'Escape') event.target.dataset.tabEscape = '1';
        });
        document.getElementById('ngrokStopBtn').addEventListener('click', stopNgrok);
        document.getElementById('ngrokDismissBtn').addEventListener('click', () => dismissLeftovers('ngrok', 'ngrok'));
        document.getElementById('ngrokTokenToggle').addEventListener('click', toggleTokenVisibility);
        document.getElementById('copyNgrokUrlBtn').addEventListener('click', copyNgrokUrl);
        document.getElementById('eventModeHours').addEventListener('change', renderEventMode);
        document.getElementById('eventModeOpenBtn').addEventListener('click', openEventMode);
        document.getElementById('eventModeEndBtn').addEventListener('click', endEventMode);
        document.getElementById('eventModeNoticeBtn').addEventListener('click', dismissTunnelNotice);
        document.getElementById('cfStartBtn').addEventListener('click', startCloudflare);
        document.getElementById('cfStopBtn').addEventListener('click', stopCloudflare);
        document.getElementById('cfDismissBtn').addEventListener('click', () => dismissLeftovers('cloudflare', 'cf'));
        bindLoadingAction('cfInstallBtn', 'cf.install', installCloudflared);
        document.getElementById('cfModeSelect').addEventListener('change', updateCloudflareFormRows);
        document.getElementById('cfTokenToggle').addEventListener('click', toggleCfTokenVisibility);
        document.getElementById('copyCfUrlBtn').addEventListener('click', () => {
            const url = tunnelIsUp(tunnelState('cloudflare')) && _tunnel.public_url;
            if (url) copyText(url, document.getElementById('cfUrlLink'));
        });
        bindLoadingAction('saveGalleryBtn', 'btn.saveApply', saveGallerySettings);
        SYSTEM_SETTING_LAYOUT.forEach(({ group, save, reset }) => {
            bindLoadingAction(save, 'btn.saveApply', () => saveSystemSettings(group));
            document.getElementById(reset).addEventListener('click', () => resetSystemSettings(group));
        });
        bindLoadingAction('saveAccessSettingsBtn', 'btn.saveApply', saveAccessSettings);
        document.getElementById('accessSettingsList').addEventListener('click', event => {
            const key = event.target?.dataset?.resetKey;
            if (key) _submitAccessSettings({ [key]: null });
        });
        bindLoadingAction('saveAnnouncementBtn', 'btn.saveApply', saveAnnouncementSettings);
        bindLoadingAction('saveSelfieBtn', 'btn.saveApply', saveSelfieSettings);
        document.getElementById('templateUploadFile').addEventListener('change', e => uploadTemplate(e.target));
        initTemplateEditor();
        document.getElementById('statsResetBtn').addEventListener('click', resetStats);
        document.getElementById('copyKioskBtn').addEventListener('click', copyKioskUrl);
        document.getElementById('openFolderBtn').addEventListener('click', openIncomingFolder);
        document.getElementById('incomingUploadFile').addEventListener('change', e => uploadIncomingPhotos(e.target));
        initPhotoViewer();
        initPhotoSelect();
        initPickupAccess();
        initPickupSessions();
        initPhotoDrop();
        document.getElementById('clearIncomingBtn').addEventListener('click', clearIncoming);
        initMfa();
        bindLoadingAction('addAccountBtn', 'accounts.add', addAccount);
        document.getElementById('resetBtn').addEventListener('click', resetSystem);
        document.getElementById('backupCreateBtn').addEventListener('click', createBackup);
        document.getElementById('backupCancelBtn').addEventListener('click', cancelBackup);
        document.getElementById('backupDeleteBtn').addEventListener('click', deleteBackup);
        document.getElementById('backupKeyDownloadBtn').addEventListener('click', downloadBackupKey);
        document.getElementById('restoreRetryKeyBtn').addEventListener('click', retryRestoreKey);
        document.getElementById('restoreRetryCancelBtn').addEventListener('click', cancelRestore);
        document.getElementById('restoreUploadBtn').addEventListener('click', uploadRestoreBackup);
        document.getElementById('restoreConfirmBtn').addEventListener('click', confirmRestore);
        document.getElementById('restoreCancelBtn').addEventListener('click', cancelRestore);
        document.getElementById('restorePreviousList').addEventListener('click', event => {
            const btn = event.target.closest('[data-previous-name]');
            if (btn) deletePreviousStorage(btn.dataset.previousName, btn);
        });
        document.getElementById('backupDownloadBtn').addEventListener('click', downloadBackup);
        document.getElementById('pwCancelBtn').addEventListener('click', closePwModal);
        document.getElementById('confirmAcceptBtn').addEventListener('click', () => settleConfirmation(true));
        document.getElementById('confirmCancelBtn').addEventListener('click', () => settleConfirmation(false));
        document.getElementById('confirmModal').addEventListener('click', e => {
            if (e.target === e.currentTarget) settleConfirmation(false);
        });
        document.addEventListener('keydown', handleConfirmationKeydown);
        window.addEventListener('beforeunload', e => {
            if (hasUnsavedChanges() || hasActiveUploads()) {
                e.preventDefault();
                e.returnValue = '';
            }
        });
        document.getElementById('uploadPanelCloseBtn').addEventListener('click', _onUploadPanelClose);
        document.getElementById('uploadFloatList').addEventListener('click', e => {
            const btn = e.target.closest('.upload-retry-btn');
            if (btn && btn.dataset.uid) _retryUpload(btn.dataset.uid);
        });

        // 按鈕都能按之後才開始讀取：讀取很慢或卡住時，已經讀到的部分仍可操作
        loadAccounts();  // 有結果後才顯示後台，所以最先讀取
        loadMfa();
        loadIncoming();
        loadPickupStatus();
        loadGallerySettings();
        loadSelfieSettings();
        loadTemplates();
        loadTunnelStatus();
        loadNgrokStatus();
        loadCloudflareStatus();
        loadLineConfig();
        loadBgStatus();
        loadFaviconStatus();
        loadAnnouncementSettings();
        connectWebSocket();
        await loadCustomFonts();  // 字型選單有了自訂字型，才能選到目前使用的字型
        loadIndexText();
    });
