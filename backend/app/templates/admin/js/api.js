    const API_URL = '';
    axios.interceptors.request.use(async config => {
        const method = (config.method || 'get').toLowerCase();
        const url = new URL(config.url, window.location.href);
        if (url.origin === window.location.origin && ['post', 'put', 'patch', 'delete'].includes(method)) {
            const response = await axios.get('/api/auth/csrf');
            config.headers['X-CSRF-Token'] = response.data.token;
        }
        return config;
    });
    const WEBP_SUPPORTED = (() => {
        const canvas = document.createElement('canvas');
        return canvas.toDataURL('image/webp').startsWith('data:image/webp');
    })();
    const IMAGE_ACCEPT = WEBP_SUPPORTED ? 'image/webp,image/png,image/*' : 'image/png,image/*';

