# -*- coding: utf-8 -*-
"""Интеграционный смоук: открытая сессия по умолчанию идёт через Playwright-профиль."""
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient  # noqa: E402

import panel as panel_mod  # noqa: E402

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    app = panel_mod.create_app(tmp)
    client = TestClient(app, base_url="http://127.0.0.1:8787")
    with client:
        page = client.get("/")
        match = re.search(r'name="panel-token" content="([^"]+)"', page.text)
        headers = {"X-Panel-Token": match.group(1)}
        created = client.post("/api/accounts", headers=headers)
        assert created.status_code == 201, created.text
        response = client.post("/api/accounts/1/open", json={}, headers=headers)
        print("open status:", response.status_code, "|", response.json().get("message", "")[:90])

        con = sqlite3.connect(os.path.join(tmp, "panel.sqlite3"))
        con.row_factory = sqlite3.Row
        row = dict(con.execute("SELECT profile_id, session_status FROM accounts").fetchone())
        marker = (Path(tmp) / "profiles" / row["profile_id"] / ".panel-browser")
        assert row["profile_id"], "профиль должен быть назначен"
        assert not marker.exists(), "дефолт не должен ставить маркер native-chrome"
        assert Path(tmp, "profiles", row["profile_id"]).is_dir()
        con.close()
        print("DEFAULT PLAYWRIGHT PROFILE OK:", row)
