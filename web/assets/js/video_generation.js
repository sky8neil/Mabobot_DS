/* Video generation settings panel. */
const VideoGeneration = {
    data: null,
    busy: false,
    notice: '',

    esc(value) {
        if (window.UI && typeof UI.escapeHtml === 'function') return UI.escapeHtml(String(value ?? ''));
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    },

    async load() {
        const root = document.getElementById('videoGenerationRoot');
        if (!root) return;
        root.innerHTML = '<div class="text-secondary small">正在读取视频生成配置…</div>';
        try {
            this.data = await API.get('/api/video-generation');
            this.notice = '';
            this.render();
        } catch (error) {
            root.innerHTML = `<div class="alert alert-danger" role="alert">${this.esc(error.message)} <button class="btn btn-sm btn-outline-secondary" onclick="VideoGeneration.load()">重试</button></div>`;
        }
    },

    render() {
        const root = document.getElementById('videoGenerationRoot');
        if (!root || !this.data) return;
        const data = this.data;
        const keywords = (data.keywords || []).join('\n');
        root.innerHTML = `<section class="image-channels" aria-labelledby="videoGenerationTitle">
            <div class="image-channels-heading">
                <h5 id="videoGenerationTitle"><i class="bi bi-camera-reels me-2" aria-hidden="true"></i>视频生成</h5>
            </div>
            <p class="image-generation-hint">在群里 @我 并包含关键词时直接调用视频模型；引用图片后发送即可图生视频。</p>
            <form id="videoGenerationForm" onsubmit="VideoGeneration.save(); return false;">
                <div class="row g-2">
                    <div class="col-12">
                        <label class="form-check form-switch">
                            <input class="form-check-input" type="checkbox" name="enabled" id="videoGenerationEnabled" ${data.enabled ? 'checked' : ''}>
                            <span class="form-check-label" for="videoGenerationEnabled">启用视频生成</span>
                        </label>
                    </div>
                    <div class="col-md-6">
                        <label class="form-label" for="videoGenerationModel">模型</label>
                        <input class="form-control form-control-sm" id="videoGenerationModel" name="model" maxlength="128" value="${this.esc(data.model)}" required>
                    </div>
                    <div class="col-md-6">
                        <label class="form-label" for="videoGenerationBaseUrl">Base URL</label>
                        <input class="form-control form-control-sm" id="videoGenerationBaseUrl" name="base_url" value="${this.esc(data.base_url)}" required>
                    </div>
                    <div class="col-md-6">
                        <label class="form-label" for="videoGenerationApiKey">API Key</label>
                        <input class="form-control form-control-sm" id="videoGenerationApiKey" name="api_key" type="password" autocomplete="new-password"
                            placeholder="${data.key_configured ? '已配置，留空保持不变' : '输入视频模型 API Key'}">
                    </div>
                    <div class="col-md-6">
                        <label class="form-label" for="videoGenerationDefaultSize">默认分辨率（如 854x480）</label>
                        <input class="form-control form-control-sm" id="videoGenerationDefaultSize" name="default_size" value="${this.esc(data.default_size)}" required>
                    </div>
                    <div class="col-md-4">
                        <label class="form-label" for="videoGenerationSeconds">默认时长（秒）</label>
                        <input class="form-control form-control-sm" id="videoGenerationSeconds" name="default_seconds" type="number" min="1" max="30" value="${this.esc(data.default_seconds)}" required>
                    </div>
                    <div class="col-md-4">
                        <label class="form-label" for="videoGenerationTimeout">超时（秒）</label>
                        <input class="form-control form-control-sm" id="videoGenerationTimeout" name="timeout" type="number" min="60" max="3600" value="${this.esc(data.timeout)}" required>
                    </div>
                    <div class="col-md-4">
                        <label class="form-label" for="videoGenerationRetention">保留时长（小时）</label>
                        <input class="form-control form-control-sm" id="videoGenerationRetention" name="retention_hours" type="number" min="0.1" max="720" step="0.1" value="${this.esc(data.retention_hours)}" required>
                    </div>
                    <div class="col-12">
                        <label class="form-label" for="videoGenerationKeywords">关键词（每行一个，或用逗号分隔）</label>
                        <textarea class="form-control form-control-sm" id="videoGenerationKeywords" name="keywords" rows="4">${this.esc(keywords)}</textarea>
                    </div>
                </div>
                <div class="d-flex align-items-center gap-2 mt-3">
                    <button type="submit" class="btn btn-primary btn-sm" data-video-save>保存</button>
                    <span class="small ${this.notice ? 'text-success' : 'text-secondary'}" id="videoGenerationStatus" role="status">${this.esc(this.notice || '')}</span>
                </div>
            </form>
        </section>`;
    },

    async save() {
        const root = document.getElementById('videoGenerationRoot');
        if (!root || !this.data || this.busy) return;
        const form = document.getElementById('videoGenerationForm');
        if (!form) return;
        const value = name => form.elements[name]?.value ?? '';
        const keywords = value('keywords')
            .split(/[\n,，]+/)
            .map(item => item.trim())
            .filter(Boolean);
        const status = document.getElementById('videoGenerationStatus');
        const showError = message => {
            if (!status) return;
            status.className = 'small text-danger';
            status.textContent = message;
        };
        const defaultSeconds = Number(value('default_seconds'));
        if (!Number.isInteger(defaultSeconds) || defaultSeconds < 1 || defaultSeconds > 30) {
            return showError('默认时长必须为 1–30 的整数');
        }
        const defaultSize = value('default_size').trim();
        const sizeMatch = /^(\d{2,5})x(\d{2,5})$/.exec(defaultSize);
        if (!sizeMatch) {
            return showError('默认分辨率格式应为 宽x高');
        }
        const width = Number(sizeMatch[1]);
        const height = Number(sizeMatch[2]);
        const shortSide = Math.min(width, height);
        const longSide = Math.max(width, height);
        if (width % 2 !== 0 || height % 2 !== 0) {
            return showError('默认分辨率宽高必须为偶数');
        }
        if (shortSide < 240 || shortSide > 2160) {
            return showError('默认分辨率短边必须为 240–2160');
        }
        if (longSide > 5040) {
            return showError('默认分辨率长边不能超过 5040');
        }
        const payload = {
            version: this.data.version,
            enabled: form.elements.enabled.checked,
            model: value('model').trim(),
            base_url: value('base_url').trim(),
            default_seconds: defaultSeconds,
            default_size: defaultSize,
            timeout: Number(value('timeout')),
            retention_hours: Number(value('retention_hours')),
            keywords,
        };
        const apiKey = value('api_key').trim();
        if (apiKey) payload.api_key = apiKey;
        const button = form.querySelector('[data-video-save]');
        this.busy = true;
        if (button) button.disabled = true;
        if (status) {
            status.className = 'small text-secondary';
            status.textContent = '正在保存…';
        }
        try {
            this.data = await API.put('/api/video-generation', payload);
            this.notice = '已保存';
            this.busy = false;
            this.render();
        } catch (error) {
            this.busy = false;
            if (button) button.disabled = false;
            if (status) {
                status.className = 'small text-danger';
                status.textContent = error.message || '保存失败';
            }
        }
    },
};
