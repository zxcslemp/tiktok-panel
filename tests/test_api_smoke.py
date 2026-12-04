import re
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import panel as panel_mod

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    app = panel_mod.create_app(tmp)
    client = TestClient(app, base_url="http://127.0.0.1:8787")
    with client:
        data = client.get("/api/autopilot/status").json()
        assert set(data) >= {"enabled", "busy", "message", "history"}, data
        assert isinstance(data["history"], list)

        r2 = client.post("/api/autopilot", json={"enabled": False})
        assert r2.status_code == 403, "без CSRF-токена должно быть отказано"

        page = client.get("/")
        match = re.search(r'name="panel-token" content="([^"]+)"', page.text)
        assert match, "токен не найден на странице"
        token = {"X-Panel-Token": match.group(1)}

        r3 = client.post("/api/autopilot", json={"enabled": False}, headers=token)
        assert r3.status_code == 200 and "выключен" in r3.json()["message"]

        r4 = client.get("/api/autopilot/status").json()
        assert any("выключен вручную" in h["message"] for h in r4["history"])
        assert r4["parallelism"] == 1
        denied = client.post("/api/autopilot/parallelism", json={"parallelism": 4}, headers=token)
        assert denied.status_code == 422
        updated = client.post("/api/autopilot/parallelism", json={"parallelism": 2}, headers=token)
        assert updated.status_code == 200 and updated.json()["parallelism"] == 2
        assert client.get("/api/autopilot/status").json()["parallelism"] == 2
        print("ENDPOINT OK | history entries:", len(r4["history"]))
    restarted_client = TestClient(panel_mod.create_app(tmp), base_url="http://127.0.0.1:8787")
    assert restarted_client.get("/api/autopilot/status").json()["parallelism"] == 2
