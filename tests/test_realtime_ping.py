"""The rider app's keep-alive gets an answer, so a dead line can be told from a quiet one."""

from fastapi.testclient import TestClient


def test_a_ping_is_answered_and_anything_else_is_not():
    from app.main import app

    with TestClient(app).websocket_connect("/api/ws") as line:
        assert line.receive_json()["type"] == "connection.ready"
        line.send_text("hello")
        line.send_text("ping")
        assert line.receive_json() == {"type": "pong"}
