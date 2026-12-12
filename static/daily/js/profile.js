// Функция для получения CSRF токена из куки
function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== '') {
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + '=')) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}

// Профиль: загрузка формы, подключение push-канала и сохранение изменений
document.addEventListener('DOMContentLoaded', function() {
    const profileModal = document.getElementById('editProfileModal');
    const profileFormContainer = document.getElementById('profile-form-container');
    const profileForm = document.getElementById('edit-profile-form');

    let pollTimer = null;
    let pollDeadline = 0;
    let lastStatus = null;

    function stopPolling() {
        if (pollTimer !== null) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    }

    function csrfToken() {
        return getCookie('csrftoken') ||
            document.querySelector('[name=csrfmiddlewaretoken]')?.value || '';
    }

    function apiRequest(url, options = {}) {
        const headers = {
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': csrfToken(),
            ...(options.headers || {})
        };
        return fetch(url, { ...options, headers }).then(response => {
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            return response.json();
        });
    }

    function connectionBlock() {
        return profileFormContainer
            ? profileFormContainer.querySelector('#push-connection')
            : null;
    }

    function setConnectionBlock(html) {
        const block = connectionBlock();
        if (block) {
            block.outerHTML = html;
        } else if (profileFormContainer) {
            profileFormContainer.insertAdjacentHTML('beforeend', html);
        }
    }

    function setMessage(text) {
        const message = profileFormContainer?.querySelector('#push-connect-message');
        if (message) {
            message.textContent = text;
        }
    }

    function notify(text, kind) {
        if (typeof window.showNotification === 'function') {
            window.showNotification(text, kind);
        }
    }

    // Короткий опрос каждые 2,5 с вместо удержания запроса на 60 с:
    // sync-воркеры gunicorn не блокируются, nginx не упирается в таймаут.
    function startPolling() {
        stopPolling();
        const block = connectionBlock();
        if (!block || block.dataset.status !== 'pending') {
            return;
        }
        const waitSeconds = Number(block.dataset.waitSeconds || 60);
        pollDeadline = Date.now() + waitSeconds * 1000;
        lastStatus = 'pending';
        setMessage('Ожидаем подтверждение из MobileGateway…');

        pollTimer = setInterval(function() {
            if (Date.now() >= pollDeadline) {
                stopPolling();
                setMessage(
                    'Время ожидания истекло. Код остаётся действительным — ' +
                    'нажмите «Подключиться» снова, чтобы перепоказать QR.'
                );
                return;
            }
            apiRequest('/users/api/v1/push-channel/status/')
                .then(data => {
                    if (data.status === lastStatus) {
                        return;
                    }
                    lastStatus = data.status;
                    setConnectionBlock(data.html);
                    if (data.status === 'connected') {
                        stopPolling();
                        notify('Push-уведомления подключены', 'success');
                    }
                })
                .catch(() => {});
        }, 2500);
    }

    // Загрузка формы профиля при открытии модального окна
    if (profileModal && profileFormContainer) {
        profileModal.addEventListener('show.bs.modal', function() {
            profileFormContainer.innerHTML = `
                <div class="text-center py-4">
                    <div class="spinner-border text-warning" role="status">
                        <span class="visually-hidden">Загрузка...</span>
                    </div>
                </div>`;

            fetch('/users/profile/', {
                headers: { 'X-Requested-With': 'XMLHttpRequest' }
            })
                .then(response => {
                    if (response.redirected && response.url.includes('/users/login/')) {
                        window.location.href = response.url;
                        throw new Error('redirected');
                    }
                    if (!response.ok) {
                        throw new Error(`HTTP ${response.status}`);
                    }
                    return response.text();
                })
                .then(html => {
                    profileFormContainer.innerHTML = html;
                    startPolling();
                })
                .catch(error => {
                    if (error.message === 'redirected') {
                        return;
                    }
                    profileFormContainer.innerHTML = `
                        <div class="alert alert-danger mb-0">
                            Не удалось загрузить форму профиля. Обновите страницу и попробуйте снова.
                        </div>`;
                });
        });

        profileModal.addEventListener('hide.bs.modal', stopPolling);
    }

    // Кнопки подключения/отключения живут внутри динамически загружаемой формы
    if (profileFormContainer) {
        profileFormContainer.addEventListener('click', function(e) {
            const connectButton = e.target.closest('[data-push-connect]');
            if (connectButton) {
                e.preventDefault();
                connectButton.disabled = true;
                apiRequest('/users/api/v1/push-channel/connect/', { method: 'POST' })
                    .then(data => {
                        setConnectionBlock(data.html);
                        startPolling();
                    })
                    .catch(() => notify('Не удалось начать подключение', 'error'))
                    .finally(() => { connectButton.disabled = false; });
                return;
            }

            const disconnectButton = e.target.closest('[data-push-disconnect]');
            if (disconnectButton) {
                e.preventDefault();
                stopPolling();
                apiRequest('/users/api/v1/push-channel/disconnect/', { method: 'POST' })
                    .then(data => {
                        setConnectionBlock(data.html);
                        notify('Push-уведомления отключены', 'success');
                    })
                    .catch(() => notify('Не удалось отключить канал', 'error'));
                return;
            }

            const copyButton = e.target.closest('[data-push-copy-link]');
            if (copyButton) {
                e.preventDefault();
                const link = copyButton.dataset.link;
                if (navigator.clipboard && link) {
                    navigator.clipboard.writeText(link).then(() => {
                        copyButton.textContent = 'Скопировано';
                    }).catch(() => {});
                }
            }
        });
    }

    // Обработка отправки формы
    if (profileForm) {
        profileForm.addEventListener('submit', function(e) {
            e.preventDefault();

            const formData = new FormData(this);
            const csrftoken = getCookie('csrftoken') ||
                this.querySelector('[name=csrfmiddlewaretoken]')?.value;

            fetch('/users/profile/', {
                method: 'POST',
                body: formData,
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'X-CSRFToken': csrftoken
                }
            })
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        const modal = bootstrap.Modal.getInstance(profileModal);
                        if (modal) {
                            modal.hide();
                        }
                        location.reload();
                        return;
                    }

                    // Показываем ошибки, не стирая уже введённые значения
                    const oldAlert = profileFormContainer.querySelector('.profile-save-errors');
                    if (oldAlert) {
                        oldAlert.remove();
                    }

                    const alert = document.createElement('div');
                    alert.className = 'alert alert-danger mb-3 profile-save-errors';

                    const errors = data.errors || {};
                    const entries = Object.entries(errors);
                    if (!entries.length) {
                        alert.textContent = 'Не удалось сохранить профиль. Проверьте введённые данные.';
                    } else {
                        for (const [field, fieldErrors] of entries) {
                            const messages = (Array.isArray(fieldErrors) ? fieldErrors : [fieldErrors])
                                .map(error => typeof error === 'string' ? error : (error.message || ''))
                                .filter(Boolean)
                                .join(', ');
                            const row = document.createElement('div');
                            row.textContent = `${field}: ${messages}`;
                            alert.appendChild(row);
                        }
                    }

                    profileFormContainer.prepend(alert);
                })
                .catch(error => {
                    notify('Ошибка при сохранении профиля', 'error');
                });
        });
    }
});
