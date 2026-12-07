import json

from flask import Flask

from strategy_tester import flask_app


def test_archived_assessment_keeps_its_original_values(monkeypatch, tmp_path):
    monkeypatch.setenv("ST_RESULT_DB", str(tmp_path / "results.db"))
    app = Flask(__name__)
    flask_app.install(app)
    payload = {"intent": "backtest", "results": [{"metrics": {"trades": 4}}]}
    monkeypatch.setattr(flask_app.service, "detail", lambda req: payload)
    client = app.test_client()
    first = client.post(flask_app.BASE + "/api/backtest", json={}).get_json()
    assert len(first["run"]["engine_sha256"]) == 64
    payload["results"][0]["metrics"]["trades"] = 5
    second = client.post(flask_app.BASE + "/api/backtest", json={}).get_json()
    assert second["run"]["id"] != first["run"]["id"]
    saved = client.get(flask_app.BASE + "/api/runs/" + first["run"]["id"])
    assert saved.status_code == 200
    assert json.loads(saved.data) == first
    assert client.get(flask_app.BASE + "/api/runs/missing").status_code == 404
