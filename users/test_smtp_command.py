"""Тесты команды диагностики SMTP без реального сетевого подключения."""

import smtplib
import socket
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

COMMAND_PATH = "users.management.commands.check_smtp"


@override_settings(
    EMAIL_HOST="smtp.example.ru",
    EMAIL_PORT=465,
    EMAIL_USE_SSL=True,
    EMAIL_USE_TLS=False,
    EMAIL_TIMEOUT=5,
    EMAIL_HOST_USER="robot@example.ru",
    EMAIL_HOST_PASSWORD="app-password",  # noqa: S106 — тестовые данные
    DEFAULT_FROM_EMAIL="robot@example.ru",
)
class CheckSmtpCommandTests(SimpleTestCase):
    """Проверяет этапы диагностики и обработку ошибок команды check_smtp."""

    def run_command(self, *args):
        """Запускает команду и возвращает её вывод."""
        output = StringIO()
        call_command("check_smtp", *args, stdout=output)
        return output.getvalue()

    @patch(f"{COMMAND_PATH}.send_mail", return_value=1)
    @patch(f"{COMMAND_PATH}.smtplib.SMTP_SSL")
    @patch(f"{COMMAND_PATH}.socket.create_connection")
    @patch(f"{COMMAND_PATH}.socket.getaddrinfo")
    def test_full_check_sends_email(self, getaddrinfo, create_connection, smtp_ssl, send_mail):
        """При успешных проверках отправляется одно тестовое письмо."""
        getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0)),
        ]

        output = self.run_command("--to", "user@example.ru")

        self.assertIn("DNS OK", output)
        self.assertIn("TCP OK", output)
        self.assertIn("SMTP OK", output)
        self.assertIn("send_mail=1", output)
        smtp_ssl.assert_called_once_with("smtp.example.ru", 465, timeout=5)
        smtp_ssl.return_value.__enter__.return_value.login.assert_called_once_with(
            "robot@example.ru",
            "app-password",
        )
        self.assertEqual(send_mail.call_args.kwargs["recipient_list"], ["user@example.ru"])

    @patch(f"{COMMAND_PATH}.send_mail")
    @patch(f"{COMMAND_PATH}.smtplib.SMTP_SSL")
    @patch(f"{COMMAND_PATH}.socket.create_connection")
    @patch(f"{COMMAND_PATH}.socket.getaddrinfo")
    def test_no_send_skips_email(self, getaddrinfo, create_connection, smtp_ssl, send_mail):
        """Флаг --no-send оставляет соединение проверенным, но письмо не отправляет."""
        getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0)),
        ]

        output = self.run_command("--no-send")

        self.assertIn("пропущена", output)
        send_mail.assert_not_called()

    @patch(f"{COMMAND_PATH}.socket.create_connection")
    @patch(f"{COMMAND_PATH}.socket.getaddrinfo")
    def test_blocked_port_raises_command_error(self, getaddrinfo, create_connection):
        """Недоступный порт даёт понятную ошибку вместо traceback."""
        getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0)),
        ]
        create_connection.side_effect = OSError("[Errno 101] Network is unreachable")

        with self.assertRaisesMessage(CommandError, "TCP smtp.example.ru:465 недоступен"):
            self.run_command()

    @patch(f"{COMMAND_PATH}.smtplib.SMTP_SSL")
    @patch(f"{COMMAND_PATH}.socket.create_connection")
    @patch(f"{COMMAND_PATH}.socket.getaddrinfo")
    def test_bad_credentials_raise_command_error(self, getaddrinfo, create_connection, smtp_ssl):
        """Ошибка авторизации SMTP сообщается отдельно от сетевой ошибки."""
        getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0)),
        ]
        smtp_ssl.return_value.__enter__.return_value.login.side_effect = smtplib.SMTPAuthenticationError(
            535,
            b"Authentication failed",
        )

        with self.assertRaisesMessage(CommandError, "SMTP-авторизация не удалась"):
            self.run_command()
