"""Test-Keyring-Backend: liest Werte aus FAKE_KR_<KEY> statt aus dem echten Anmeldeinformationsspeicher.

Aktivierung im Server-Subprozess: PYTHON_KEYRING_BACKEND=fake_keyring.EnvKeyring (+ PYTHONPATH=tests).
"""

import os

from keyring.backend import KeyringBackend


class EnvKeyring(KeyringBackend):
    priority = 1

    def get_password(self, service: str, username: str) -> str | None:
        return os.environ.get(f"FAKE_KR_{username.upper()}")

    def set_password(self, service: str, username: str, password: str) -> None:
        raise NotImplementedError("Test-Backend ist read-only")

    def delete_password(self, service: str, username: str) -> None:
        raise NotImplementedError("Test-Backend ist read-only")
