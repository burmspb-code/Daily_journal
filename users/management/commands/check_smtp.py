"""Диагностика исходящей почты: DNS, TCP, SSL, авторизация и тестовое письмо."""

import smtplib
import socket

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    """Проверяет SMTP-подключение и отправляет тестовое письмо через Django."""

    help = "Проверить SMTP (DNS, TCP, SSL, логин) и отправить тестовое письмо"

    def add_arguments(self, parser):
        """Регистрирует адрес получателя и режим проверки без отправки."""
        parser.add_argument(
            "--to",
            dest="recipient",
            help="Получатель тестового письма (по умолчанию EMAIL_HOST_USER)",
        )
        parser.add_argument(
            "--no-send",
            action="store_true",
            help="Только проверить соединение и авторизацию",
        )

    def handle(self, *args, **options):
        """Выполняет проверки по этапам и выводит результат каждого из них."""
        host = settings.EMAIL_HOST
        port = settings.EMAIL_PORT
        timeout = settings.EMAIL_TIMEOUT
        recipient = options["recipient"] or settings.EMAIL_HOST_USER

        self._show_settings(host, port, timeout, recipient)
        self._check_dns(host)
        self._check_tcp(host, port, timeout)
        self._check_login(host, port, timeout)

        if options["no_send"]:
            self.stdout.write(self.style.WARNING("Отправка письма пропущена (--no-send)."))
            return

        self._send_test_email(recipient)

    def _show_settings(self, host, port, timeout, recipient):
        """Выводит действующие настройки почты, не раскрывая пароль."""
        self.stdout.write("=== Настройки почты ===")
        self.stdout.write(f"backend: {settings.EMAIL_BACKEND}")
        self.stdout.write(f"сервер: {host}:{port} (SSL={settings.EMAIL_USE_SSL}, TLS={settings.EMAIL_USE_TLS})")
        self.stdout.write(f"таймаут: {timeout} с")
        self.stdout.write(f"отправитель: {settings.DEFAULT_FROM_EMAIL}")
        self.stdout.write(f"логин: {settings.EMAIL_HOST_USER}")
        self.stdout.write(f"получатель: {recipient}")
        self.stdout.write(f"пароль приложения: {'задан' if settings.EMAIL_HOST_PASSWORD else 'НЕ ЗАДАН'}")

    def _check_dns(self, host):
        """Проверяет разрешение имени SMTP-сервера в IP-адреса."""
        try:
            addresses = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise CommandError(f"DNS не разрешает {host}: {exc}") from exc
        ips = sorted({info[4][0] for info in addresses})
        self.stdout.write(self.style.SUCCESS(f"DNS OK: {host} -> {', '.join(ips)}"))

    def _check_tcp(self, host, port, timeout):
        """Проверяет доступность TCP-порта с этого сервера."""
        try:
            with socket.create_connection((host, port), timeout=timeout):
                pass
        except OSError as exc:
            raise CommandError(
                f"TCP {host}:{port} недоступен ({exc}). "
                "Возможно, хостинг всё ещё блокирует исходящий SMTP-порт."
            ) from exc
        self.stdout.write(self.style.SUCCESS(f"TCP OK: {host}:{port}"))

    def _check_login(self, host, port, timeout):
        """Проверяет SSL/TLS-сессию и авторизацию на SMTP-сервере."""
        login = settings.EMAIL_HOST_USER
        password = settings.EMAIL_HOST_PASSWORD
        if not login or not password:
            raise CommandError("В .env не заданы EMAIL_HOST_USER и/или EMAIL_HOST_PASSWORD")

        try:
            with self._open_smtp(host, port, timeout) as smtp:
                smtp.login(login, password)
        except (smtplib.SMTPException, OSError) as exc:
            raise CommandError(f"SMTP-авторизация не удалась: {exc}") from exc
        self.stdout.write(self.style.SUCCESS("SMTP OK: шифрование и авторизация прошли"))

    def _open_smtp(self, host, port, timeout):
        """Открывает SMTP-сессию с шифрованием согласно настройкам Django."""
        if settings.EMAIL_USE_SSL:
            return smtplib.SMTP_SSL(host, port, timeout=timeout)
        smtp = smtplib.SMTP(host, port, timeout=timeout)
        if settings.EMAIL_USE_TLS:
            smtp.starttls()
        return smtp

    def _send_test_email(self, recipient):
        """Отправляет тестовое письмо через настроенный Django email-backend."""
        try:
            sent = send_mail(
                subject="Проверка SMTP — Daily Journal",
                message="Если вы получили это письмо, исходящая почта на VPS работает.",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[recipient],
                fail_silently=False,
            )
        except Exception as exc:
            raise CommandError(f"send_mail завершился ошибкой: {exc}") from exc
        if sent != 1:
            raise CommandError(f"send_mail вернул {sent} вместо 1")
        self.stdout.write(self.style.SUCCESS(f"Письмо отправлено на {recipient} (send_mail={sent})"))
