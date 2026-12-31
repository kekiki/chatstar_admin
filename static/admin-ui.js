function showToast(msg, type = 'success') {
    const tone = {error: 'danger', warning: 'warning', success: 'success'}[type] || 'success';
    const toast = document.createElement('div');
    toast.className = `toast admin-toast admin-toast-${tone} align-items-center`;
    toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
    toast.innerHTML = '<div class="d-flex align-items-center"><div class="toast-body"></div>' +
        '<button type="button" class="btn-close me-3" data-bs-dismiss="toast" aria-label="关闭"></button></div>';
    toast.querySelector('.toast-body').textContent = String(msg);
    document.querySelector('.toast-container').append(toast);
    toast.addEventListener('hidden.bs.toast', () => toast.remove(), {once: true});
    new bootstrap.Toast(toast, {delay: 2800}).show();
}

function apiRequest(url, method, body, opts = {}) {
    const fetchOpts = {method, headers: {'Content-Type': 'application/json'}};
    if (body) fetchOpts.body = JSON.stringify(body);
    return fetch(url, fetchOpts).then(async response => {
        if (response.status === 401) {
            showToast('登录已过期，请重新登录', 'error');
            setTimeout(() => { window.location.href = '/login'; }, 1500);
            return;
        }
        const data = await response.json();
        if (response.ok && data.code === 200) {
            if (opts.successMsg !== false) showToast(opts.successMsg || data.msg || '操作成功');
            opts.onSuccess?.(data);
        } else {
            const detail = Array.isArray(data.detail) ? data.detail.map(item => item.msg || item.type).join('；') : data.detail;
            showToast(data.msg || detail || '操作失败', 'error');
            opts.onError?.(data);
        }
    }).catch(error => {
        console.error(error);
        showToast('网络错误，请稍后重试', 'error');
    });
}

function setupModalEnter(modalId, submitBtnId) {
    $('#' + modalId).on('keydown', function (event) {
        if (event.key === 'Enter' && !$(event.target).is('textarea')) {
            event.preventDefault();
            $('#' + submitBtnId).click();
        }
    });
}

document.addEventListener('DOMContentLoaded', () => {
    const dialog = document.getElementById('adminMenuSearch');
    if (!dialog) return;
    const query = document.getElementById('adminMenuQuery');
    const items = [...document.getElementById('adminMenuResults').children];
    const empty = document.getElementById('adminMenuEmpty');
    const filter = () => {
        const words = query.value.toLocaleLowerCase().trim().split(/\s+/);
        for (const item of items) {
            const text = item.textContent.toLocaleLowerCase();
            item.hidden = !words.every(word => text.includes(word));
        }
        empty.hidden = items.some(item => !item.hidden);
    };
    dialog.addEventListener('show.bs.modal', () => { query.value = ''; filter(); });
    dialog.addEventListener('shown.bs.modal', () => query.focus());
    query.addEventListener('input', filter);
    query.addEventListener('keydown', event => {
        if (event.isComposing || !['ArrowDown', 'Enter'].includes(event.key)) return;
        const first = items.find(item => !item.hidden)?.querySelector('a');
        if (!first) return;
        event.preventDefault();
        if (event.key === 'Enter' && query.value.trim()) first.click();
        else first.focus();
    });
});
