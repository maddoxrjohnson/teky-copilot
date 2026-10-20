import asyncio
import contextlib
import hashlib
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from teky.config import Settings

_LOG_TAIL_LINES = 30
_MISSING_GLYPH = re.compile(r"^Missing character: There is no (.+?) \(U\+[0-9A-F]+\)", re.MULTILINE)


class CompileError(Exception):
    def __init__(self, message: str, log_tail: str = "") -> None:
        super().__init__(f"{message}\n{log_tail}" if log_tail else message)
        self.message = message
        self.log_tail = log_tail


def _log_tail(log: Path, stderr: bytes) -> str:
    lines = log.read_text(errors="replace").splitlines() if log.exists() else []
    # TeX marks errors with "!"; the context after the first one is what explains the failure.
    start = next((i for i, line in enumerate(lines) if line.startswith("!")), None)
    if start is None:
        lines = stderr.decode(errors="replace").splitlines()
        start = max(len(lines) - _LOG_TAIL_LINES, 0)
    return "\n".join(lines[start : start + _LOG_TAIL_LINES])


async def compile_tex(tex: str, workdir: Path, *, tectonic_bin: str = "tectonic") -> bytes:
    source = workdir / "resume.tex"
    source.write_text(tex, encoding="utf-8")
    try:
        proc = await asyncio.create_subprocess_exec(
            tectonic_bin,
            "-X",
            "compile",
            "--untrusted",
            "--keep-logs",
            "--outdir",
            str(workdir),
            str(source),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise CompileError(f"can't run tectonic ({tectonic_bin}): {exc.strerror}") from exc

    try:
        _, stderr = await proc.communicate()
    except asyncio.CancelledError:
        # Includes a caller's timeout; don't leave TeX running.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise

    log = workdir / "resume.log"
    if proc.returncode != 0:
        raise CompileError(f"tectonic exited with {proc.returncode}", _log_tail(log, stderr))
    # XeTeX only warns about a glyph the font lacks and leaves a hole where it was.
    lines = _MISSING_GLYPH.findall(log.read_text(errors="replace")) if log.exists() else []
    if lines:
        glyphs = ", ".join(dict.fromkeys(lines))
        raise CompileError(f"the font has no glyph for {glyphs}")
    log.unlink(missing_ok=True)
    return (workdir / "resume.pdf").read_bytes()


@dataclass(frozen=True, slots=True)
class Compiler:
    artifacts_dir: Path
    tectonic_bin: str = "tectonic"
    timeout: float = 180.0

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(settings.artifacts_dir, settings.tectonic_bin, settings.tectonic_timeout)

    def path_for(self, tex: str) -> Path:
        digest = hashlib.sha256(tex.encode()).hexdigest()
        return self.artifacts_dir / "resumes" / f"{digest}.pdf"

    async def __call__(self, tex: str) -> Path:
        target = self.path_for(tex)
        if target.exists():
            return target
        try:
            with tempfile.TemporaryDirectory(prefix="teky-tex-") as workdir:
                async with asyncio.timeout(self.timeout):
                    pdf = await compile_tex(tex, Path(workdir), tectonic_bin=self.tectonic_bin)
        except TimeoutError:
            raise CompileError(f"tectonic timed out after {self.timeout:g}s") from None
        target.parent.mkdir(parents=True, exist_ok=True)
        # Write then rename, so a concurrent reader never sees a half-written cache entry.
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
        partial.write_bytes(pdf)
        partial.replace(target)
        return target
