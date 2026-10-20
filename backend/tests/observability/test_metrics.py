import uuid

import httpx
import pytest
from prometheus_client import REGISTRY

from teky.http import BlockedHostError, create_http_client


def requests_seen(route: str, status: str) -> float:
    labels = {"method": "GET", "route": route, "status": status}
    return REGISTRY.get_sample_value("teky_http_requests_total", labels) or 0.0


@pytest.mark.db
async def test_requests_are_counted_by_route_template(client: httpx.AsyncClient) -> None:
    route = "/api/applications/{application_id}"
    before = requests_seen(route, "404")
    for _ in range(2):
        await client.get(f"/api/applications/{uuid.uuid4()}")
    await client.get("/nowhere")

    resp = await client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert f'route="{route}",status="404"' in resp.text
    assert requests_seen(route, "404") == before + 2
    assert requests_seen("unmatched", "404") >= 1


async def test_blocked_hosts_are_counted() -> None:
    def labels() -> float:
        value = REGISTRY.get_sample_value("teky_blocked_host_refusals_total", {"layer": "http"})
        return value or 0.0

    before = labels()
    async with create_http_client() as http:
        with pytest.raises(BlockedHostError):
            await http.get("https://www.linkedin.com/jobs/view/1")
    assert labels() == before + 1
