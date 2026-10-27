"""Browser sign-ins kept between runs, like the Google login IBM's careers site accepts.

Google won't let an automated browser sign in by itself, so the person signs in once in a
window (`teky sign-in google`) and its cookies are kept here, encrypted with the key that
encrypts the Gmail token. Adapters load them into a fresh context and save what comes back.
"""

import json
import os
from pathlib import Path
from typing import Any

from playwright._impl._api_structures import SetCookieParam
from playwright.async_api import Cookie

from teky.ingest.tokens import TokenCipher


class SignInStore:
    def __init__(self, directory: Path, cipher: TokenCipher) -> None:
        self.directory = directory
        self.cipher = cipher

    def _path(self, name: str) -> Path:
        return self.directory / f"{name}.enc"

    def load(self, name: str) -> list[SetCookieParam]:
        path = self._path(name)
        if not path.exists():
            return []
        cookies: list[SetCookieParam] = json.loads(self.cipher.decrypt(path.read_bytes()))
        return cookies

    def save(self, name: str, cookies: list[Cookie]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(name)
        blob = self.cipher.encrypt(json.dumps(_kept(cookies)))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(blob)

    def rotate(self) -> int:
        if not self.directory.exists():
            return 0
        paths = sorted(self.directory.glob("*.enc"))
        for path in paths:
            path.write_bytes(self.cipher.rotate(path.read_bytes()))
        return len(paths)


def _kept(cookies: list[Cookie]) -> list[dict[str, Any]]:
    # Cookies that die with the browser would never sign anything in again.
    return [dict(c) for c in cookies if c.get("expires", -1) > 0]
