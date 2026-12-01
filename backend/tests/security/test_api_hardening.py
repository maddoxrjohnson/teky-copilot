from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from teky.api.files import artifact_file
from teky.api.security import is_extension_route
from teky.config import Settings
from tests.clients import client_with

EXTENSION = "chrome-extension://" + "a" * 32


@pytest.mark.parametrize(
    ("path", "extension"),
    [
        ("/api/copilot/me", True),
        ("/api/copilot/applications/x/answers", True),
        ("/api/copilot/jobs", True),
        ("/api/copilot/pairings", False),
        ("/api/copilot/pairings/x", False),
        ("/api/copilot/waiting/x/submitted", False),
        ("/api/copilot/extension", False),
        ("/api/settings/ats-accounts", False),
        ("/api/jobs", False),
        ("/api/copilotx/me", False),
    ],
)
def test_extension_routes_are_the_copilots_own(path: str, extension: bool) -> None:
    assert is_extension_route(path) is extension


async def test_other_hosts_are_refused(settings: Settings) -> None:
    async with client_with(settings) as c:
        # A DNS-rebinding page reaches the API with its own name in Host.
        resp = await c.get("/health", headers={"Host": "attacker.example"})
    assert resp.status_code == 400


async def test_a_listed_public_hostname_is_let_in(settings: Settings) -> None:
    hosted = settings.model_copy(update={"allowed_hosts": ["teky.example.com"]})
    async with client_with(hosted) as c:
        listed = await c.get("/health", headers={"Host": "teky.example.com"})
        unlisted = await c.get("/health", headers={"Host": "attacker.example"})
        local = await c.get("/health", headers={"Host": "localhost:8000"})
    assert listed.status_code == 200
    assert unlisted.status_code == 400
    assert local.status_code == 200


async def test_cors_lets_the_dashboard_in_and_nobody_else(settings: Settings) -> None:
    preflight = {"Access-Control-Request-Method": "PATCH"}
    async with client_with(settings) as c:
        ours = await c.options(
            "/api/settings", headers={"Origin": settings.web_origin, **preflight}
        )
        theirs = await c.options(
            "/api/settings", headers={"Origin": "https://evil.example", **preflight}
        )
        extension = await c.options("/api/settings", headers={"Origin": EXTENSION, **preflight})
    assert ours.headers["access-control-allow-origin"] == settings.web_origin
    assert "access-control-allow-credentials" not in ours.headers
    assert "access-control-allow-origin" not in theirs.headers
    # The extension gets CORS on its own endpoints only.
    assert "access-control-allow-origin" not in extension.headers


async def test_the_extension_may_send_cloudflare_access_headers_on_its_routes(
    settings: Settings,
) -> None:
    preflight = {
        "Origin": EXTENSION,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": (
            "cf-access-client-id,cf-access-client-secret,authorization,x-teky-copilot-version"
        ),
    }
    async with client_with(settings) as c:
        extension = await c.options("/api/copilot/me", headers=preflight)
        dashboard = await c.options(
            "/api/settings", headers={**preflight, "Origin": settings.web_origin}
        )
    assert extension.status_code == 200
    assert extension.headers["access-control-allow-origin"] == EXTENSION
    allowed = extension.headers["access-control-allow-headers"].lower()
    assert "cf-access-client-id" in allowed
    assert "cf-access-client-secret" in allowed
    assert "x-teky-copilot-version" in allowed
    assert dashboard.status_code == 400


async def test_cors_allows_only_the_headers_clients_send(settings: Settings) -> None:
    async with client_with(settings) as c:
        resp = await c.options(
            "/api/settings",
            headers={
                "Origin": settings.web_origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "x-anything",
            },
        )
    assert resp.status_code == 400


async def test_responses_carry_security_headers(settings: Settings) -> None:
    async with client_with(settings) as c:
        resp = await c.get("/health")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["content-security-policy"] == f"frame-ancestors {settings.web_origin}"


@pytest.fixture
def artifacts(settings: Settings, tmp_path: Path) -> Settings:
    (tmp_path / "artifacts" / "resumes").mkdir(parents=True)
    return settings.model_copy(update={"artifacts_dir": tmp_path / "artifacts"})


async def test_an_artifact_inside_the_directory_is_served(artifacts: Settings) -> None:
    pdf = artifacts.artifacts_dir / "resumes" / "abc.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    assert await artifact_file(artifacts, str(pdf), "missing") == pdf.resolve()


async def test_a_row_from_another_host_is_served_from_this_artifacts_directory(
    artifacts: Settings,
) -> None:
    pdf = artifacts.artifacts_dir / "resumes" / "abc.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    stored = "/elsewhere/var/artifacts/resumes/abc.pdf"
    assert await artifact_file(artifacts, stored, "missing") == pdf.resolve()


@pytest.mark.parametrize(
    "stored",
    [
        "/etc/passwd",
        "{root}/resumes/../../secret.txt",
        "{root}/../secret.txt",
        "{root}/link.pdf",
        "{root}/resumes",
        None,
    ],
)
async def test_nothing_outside_the_artifacts_directory_is_served(
    artifacts: Settings, stored: str | None
) -> None:
    root = artifacts.artifacts_dir
    (root.parent / "secret.txt").write_text("not yours")
    (root / "link.pdf").symlink_to(root.parent / "secret.txt")
    path = stored.format(root=root) if stored else None
    with pytest.raises(HTTPException) as caught:
        await artifact_file(artifacts, path, "missing")
    assert caught.value.status_code == 404


@pytest.mark.db
class TestCrossSiteWrites:
    async def test_a_plain_form_post_is_refused(self, client: httpx.AsyncClient) -> None:
        # What <form method=post action=http://localhost:8000/api/ingest/run> sends.
        resp = await client.post(
            "/api/ingest/run",
            content=b"x=1",
            headers={"Content-Type": "text/plain", "Origin": "https://evil.example"},
        )
        assert resp.status_code == 403
        same = await client.post(
            "/api/ingest/run", content=b"x=1", headers={"Content-Type": "text/plain"}
        )
        assert same.status_code == 415
        assert same.json()["code"] == "unsupported_media_type"

    async def test_another_origin_cannot_write_even_without_a_body(
        self, client: httpx.AsyncClient
    ) -> None:
        resp = await client.post("/api/ingest/run", headers={"Origin": "null"})
        assert resp.status_code == 403
        assert resp.json() == {"detail": "only the Teky dashboard can do this", "code": "forbidden"}

    async def test_the_extension_writes_only_to_its_own_routes(
        self, client: httpx.AsyncClient
    ) -> None:
        resp = await client.post("/api/ingest/run", headers={"Origin": EXTENSION})
        assert resp.status_code == 403

    async def test_the_dashboard_and_the_cli_get_through(
        self, client: httpx.AsyncClient, settings: Settings
    ) -> None:
        ours = await client.post("/api/ingest/run", headers={"Origin": settings.web_origin})
        cli = await client.post("/api/ingest/run")
        assert ours.status_code == cli.status_code == 202


async def test_only_the_resume_upload_takes_a_form(settings: Settings, tmp_path: Path) -> None:
    # A folder of its own, so nothing could land beside the real master resume.
    ours = settings.model_copy(update={"resume_path": tmp_path / "master.yaml", "demo": False})
    files = {"file": ("resume.pdf", b"%PDF-", "application/pdf")}
    async with client_with(ours) as c:
        elsewhere = await c.post("/api/ingest/run", files=files)
        as_json = await c.post("/api/resume/upload", json={"file": "x"})
        # Through to the route, which refuses the file itself.
        upload = await c.post(
            "/api/resume/upload", headers={"Origin": ours.web_origin}, files=files
        )
        cross_site = await c.post(
            "/api/resume/upload", headers={"Origin": "https://evil.example"}, files=files
        )
    assert elsewhere.status_code == 415
    assert as_json.status_code == 415
    assert as_json.json()["detail"] == "send multipart/form-data"
    assert upload.status_code == 422
    assert upload.json()["code"] == "not_pdf"
    assert cross_site.status_code == 403
    assert not (tmp_path / "original.pdf").exists()
