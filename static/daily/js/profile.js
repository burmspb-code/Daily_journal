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

// Профиль: редактируемая галочка push-уведомлений и окно подключения
document.addEventListener('DOMContentLoaded', function() {
    const profileModal = document.getElementById('editProfileModal');
    const profileFormContainer = document.getElementById('profile-form-container');
    const profileForm = document.getElementById('edit-profile-form');
    const connectModal = document.getElementById('pushConnectModal');
    const connectArtifacts = document.getElementById('push-connect-artifacts');
    const countdownLabel = document.getElementById('push-countdown');
    const connectStatus = document.getElementById('push-connect-status');

    const profileModalInstance = profileModal ? bootstrap.Modal.getOrCreateInstance(profileModal) : null;
    const connectModalInstance = connectModal ? bootstrap.Modal.getOrCreateInstance(connectModal) : null;

    let pollTimer = null;
    let countdownTimer = null;
    let waitSeconds = 180;
    let connectionFinished = false;
    let skipProfileReload = false;
    let pushCheckbox = null;

    function stopPolling() {
        if (pollTimer !== null) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    }

    function stopCountdown() {
        if (countdownTimer !== null) {
            clearInterval(countdownTimer);
            countdownTimer = null;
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
                return response.json().catch(() => ({})).then(data => {
                    throw new Error(data.detail || `HTTP ${response.status}`);
                });
            }
            return response.json();
        });
    }

    function notify(text, kind) {
        if (typeof window.showNotification === 'function') {
            window.showNotification(text, kind);
        }
    }

    function setCountdown(value) {
        if (countdownLabel) {
            countdownLabel.textContent = `${value} сек`;
        }
    }

    function finishConnection() {
        connectionFinished = true;
        stopPolling();
        stopCountdown();
        if (pushCheckbox) {
            pushCheckbox.checked = true;
        }
        if (connectModalInstance) {
            connectModalInstance.hide();
        }
        notify('Push-уведомления подключены', 'success');
    }

    function cancelConnection(message) {
        connectionFinished = true;
        stopPolling();
        stopCountdown();
        if (pushCheckbox) {
            pushCheckbox.checked = false;
        }
        apiRequest('/users/api/v1/push-channel/disconnect/', { method: 'POST' })
            .catch(() => {});
        if (connectModalInstance) {
            connectModalInstance.hide();
        }
        if (message) {
            notify(message, 'error');
        }
    }

    // Окно живёт 180 секунд; по истечении подключение отменяется полностью.
    function startCountdown() {
        stopCountdown();
        let left = waitSeconds;
        setCountdown(left);
        if (connectStatus) {
            connectStatus.textContent = 'Отсканируйте QR-код или откройте ссылку в MobileGateway.';
        }
        countdownTimer = setInterval(function() {
            left -= 1;
            setCountdown(Math.max(left, 0));
            if (left <= 0) {
                cancelConnection('Время вышло — подключение отменено.');
            }
        }, 1000);
    }

    // Короткий опрос вместо long polling: sync-воркеры gunicorn не блокируются.
    function startConnectPolling() {
        stopPolling();
        pollTimer = setInterval(function() {
            apiRequest('/users/api/v1/push-channel/status/')
                .then(data => {
                    if (data.status === 'connected') {
                        finishConnection();
                    }
                })
                .catch(() => {});
        }, 2500);
    }

    function handlePushToggle() {
        if (!pushCheckbox) {
            return;
        }
        if (pushCheckbox.checked) {
            const deviceIdInput = profileFormContainer
                ? profileFormContainer.querySelector('[name=trusted_device_id]')
                : null;
            const options = {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
            };
            if (deviceIdInput) {
                options.body = JSON.stringify({
                    trusted_device_id: deviceIdInput.value,
                });
            }
            apiRequest('/users/api/v1/push-channel/connect/', options)
                .then(data => {
                    waitSeconds = data.wait_seconds || 180;
                    if (connectArtifacts) {
                        connectArtifacts.innerHTML = data.artifacts_html;
                    }
                    connectionFinished = false;
                    if (profileModalInstance) {
                        profileModalInstance.hide();
                    }
                    if (connectModalInstance) {
                        connectModalInstance.show();
                    }
                    startCountdown();
                    startConnectPolling();
                })
                .catch(error => {
                    pushCheckbox.checked = false;
                    notify(error.message || 'Не удалось начать подключение', 'error');
                });
            return;
        }

        // Галочка была включена и пользователь снял её — отзываем контракт.
        apiRequest('/users/api/v1/push-channel/disconnect/', { method: 'POST' })
            .then(() => notify('Push-уведомления отключены', 'success'))
            .catch(() => {
                pushCheckbox.checked = true;
                notify('Не удалось отключить канал', 'error');
            });
    }

    function bindPushCheckbox() {
        pushCheckbox = profileFormContainer
            ? profileFormContainer.querySelector('[name=fcm_notifications]')
            : null;
        if (pushCheckbox) {
            pushCheckbox.addEventListener('change', handlePushToggle);
        }
    }

    // Загрузка формы профиля при открытии модального окна
    if (profileModal && profileFormContainer) {
        profileModal.addEventListener('show.bs.modal', function() {
            // Возврат из окна подключения: форма ещё в DOM, перезагружать не нужно.
            if (skipProfileReload) {
                skipProfileReload = false;
                return;
            }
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
                    bindPushCheckbox();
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

        profileModal.addEventListener('hide.bs.modal', function() {
            stopPolling();
            stopCountdown();
        });
    }

    // Закрытие окна подключения: подтверждение уже было или подключение отменяется
    if (connectModal) {
        connectModal.addEventListener('hidden.bs.modal', function() {
            stopPolling();
            stopCountdown();
            if (!connectionFinished) {
                cancelConnection('Подключение отменено.');
            }
            if (profileModalInstance) {
                skipProfileReload = true;
                profileModalInstance.show();
            }
        });
    }

    // Копирование ссылки внутри окна подключения
    if (connectArtifacts) {
        connectArtifacts.addEventListener('click', function(e) {
            const copyButton = e.target.closest('[data-push-copy-share]');
            if (!copyButton) {
                return;
            }
            e.preventDefault();
            const input = connectArtifacts.querySelector('#push-share-url');
            if (input && navigator.clipboard) {
                navigator.clipboard.writeText(input.value).then(() => {
                    copyButton.textContent = 'Скопировано';
                }).catch(() => {});
            }
        });
    }

    // Обработка отправки формы профиля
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
