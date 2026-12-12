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

// Профиль: подключение push-канала, обратный отсчёт и сохранение изменений
document.addEventListener('DOMContentLoaded', function() {
    const profileModal = document.getElementById('editProfileModal');
    const profileFormContainer = document.getElementById('profile-form-container');
    const profileForm = document.getElementById('edit-profile-form');
    const connectModal = document.getElementById('pushConnectModal');
    const connectArtifacts = document.getElementById('push-connect-artifacts');
    const countdownLabel = document.getElementById('push-countdown');
    const connectStatus = document.getElementById('push-connect-status');
    const restartTimerButton = document.getElementById('push-restart-timer');

    const profileModalInstance = profileModal ? bootstrap.Modal.getOrCreateInstance(profileModal) : null;
    const connectModalInstance = connectModal ? bootstrap.Modal.getOrCreateInstance(connectModal) : null;

    let pollTimer = null;
    let countdownTimer = null;
    let secondsLeft = 60;
    let waitSeconds = 60;
    let skipProfileReload = false;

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

    // Окно подключения живёт 60 секунд; по окончании QR и ссылка остаются,
    // пользователь может продлить отсчёт без ротации канала.
    function startCountdown() {
        stopCountdown();
        secondsLeft = waitSeconds;
        setCountdown(secondsLeft);
        if (restartTimerButton) {
            restartTimerButton.classList.add('d-none');
        }
        if (connectStatus) {
            connectStatus.textContent = 'Отсканируйте QR-код или откройте ссылку в MobileGateway.';
        }
        countdownTimer = setInterval(function() {
            secondsLeft -= 1;
            setCountdown(Math.max(secondsLeft, 0));
            if (secondsLeft <= 0) {
                stopCountdown();
                stopPolling();
                if (connectStatus) {
                    connectStatus.textContent =
                        'Время вышло. Код остаётся действительным — нажмите «Продлить», чтобы обновить отсчёт.';
                }
                if (restartTimerButton) {
                    restartTimerButton.classList.remove('d-none');
                }
            }
        }, 1000);
    }

    // Короткий опрос вместо long polling: sync-воркеры gunicorn не блокируются.
    function startConnectPolling() {
        stopPolling();
        pollTimer = setInterval(function() {
            apiRequest('/users/api/v1/push-channel/status/')
                .then(data => {
                    if (data.status !== 'connected') {
                        return;
                    }
                    stopPolling();
                    stopCountdown();
                    setConnectionBlock(data.html);
                    if (connectModalInstance) {
                        connectModalInstance.hide();
                    }
                    notify('Push-уведомления подключены', 'success');
                })
                .catch(() => {});
        }, 2500);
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

    // Возврат из окна подключения обратно в профиль
    if (connectModal) {
        connectModal.addEventListener('hidden.bs.modal', function() {
            stopPolling();
            stopCountdown();
            if (profileModalInstance) {
                skipProfileReload = true;
                profileModalInstance.show();
            }
        });
    }

    // Кнопки в динамически загружаемой форме профиля
    if (profileFormContainer) {
        profileFormContainer.addEventListener('click', function(e) {
            const connectButton = e.target.closest('[data-push-connect]');
            if (connectButton) {
                e.preventDefault();
                connectButton.disabled = true;
                apiRequest('/users/api/v1/push-channel/connect/', { method: 'POST' })
                    .then(data => {
                        waitSeconds = data.wait_seconds || 60;
                        if (connectArtifacts) {
                            connectArtifacts.innerHTML = data.artifacts_html;
                        }
                        setConnectionBlock(data.html);
                        if (profileModalInstance) {
                            profileModalInstance.hide();
                        }
                        if (connectModalInstance) {
                            connectModalInstance.show();
                        }
                        startCountdown();
                        startConnectPolling();
                    })
                    .catch(() => notify('Не удалось начать подключение', 'error'))
                    .finally(() => { connectButton.disabled = false; });
                return;
            }

            const disconnectButton = e.target.closest('[data-push-disconnect]');
            if (disconnectButton) {
                e.preventDefault();
                apiRequest('/users/api/v1/push-channel/disconnect/', { method: 'POST' })
                    .then(data => {
                        setConnectionBlock(data.html);
                        notify('Push-уведомления отключены', 'success');
                    })
                    .catch(() => notify('Не удалось отключить канал', 'error'));
            }
        });
    }

    // Копирование ссылки и продление отсчёта внутри окна подключения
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

    if (restartTimerButton) {
        restartTimerButton.addEventListener('click', function() {
            startCountdown();
            startConnectPolling();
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
