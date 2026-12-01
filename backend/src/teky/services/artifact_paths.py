from pathlib import Path, PurePath


def local_resume_pdf(artifacts_dir: Path, stored: str) -> Path:
    """The stored resume path, or the same file under this host's artifacts directory.

    Resumes are named by content hash, so a row written on another host (its absolute path
    doesn't exist here) still finds its file by name. Only the base name is used, never a
    path from the row, so this can't reach outside the artifacts directory.
    """
    path = Path(stored)
    if path.is_file():
        return path
    name = PurePath(stored).name
    if ".." in PurePath(stored).parts or "\\" in name or name in ("", ".", ".."):
        return path
    local = artifacts_dir / "resumes" / name
    return local if local.is_file() else path
