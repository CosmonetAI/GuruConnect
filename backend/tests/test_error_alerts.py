from types import SimpleNamespace

from recorder import error_alerts


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout, **kwargs):
        self.args = (host, port, timeout, kwargs)
        self.calls = []
        self.__class__.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self, **kwargs):
        self.calls.append(("starttls", kwargs))

    def login(self, username, password):
        self.calls.append(("login", username, password))

    def send_message(self, message):
        self.calls.append(("send_message", message))


def settings(port):
    return SimpleNamespace(
        error_alert_emails=["alerts@example.test"],
        smtp_host="smtp.example.test",
        smtp_port=port,
        smtp_from_email="sender@example.test",
        smtp_from_name="GuruConnect",
        smtp_username="smtp-user",
        smtp_password=SimpleNamespace(get_secret_value=lambda: "smtp-password"),
    )


def test_port_465_uses_implicit_tls(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(error_alerts.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(error_alerts.smtplib, "SMTP", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("plain SMTP used")))

    error_alerts.send_error_alert_email(settings(465), "subject", "body")

    client = FakeSMTP.instances[0]
    assert client.args[1] == 465
    assert client.args[3]["context"] is not None
    assert not any(call[0] == "starttls" for call in client.calls)
    assert any(call[0] == "send_message" for call in client.calls)


def test_submission_ports_use_starttls(monkeypatch):
    FakeSMTP.instances = []
    monkeypatch.setattr(error_alerts.smtplib, "SMTP", FakeSMTP)

    error_alerts.send_error_alert_email(settings(2525), "subject", "body")

    client = FakeSMTP.instances[0]
    assert client.args[1] == 2525
    assert any(call[0] == "starttls" for call in client.calls)
    assert any(call[0] == "send_message" for call in client.calls)
