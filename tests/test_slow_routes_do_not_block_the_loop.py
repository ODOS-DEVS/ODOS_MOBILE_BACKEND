"""INT-009: one slow request must not stall every other request.

The API runs one uvicorn process. `search_endpoint` was the only `async def`
route in the catalogue router and did all its work synchronously, so while a
search ran on the event loop nothing else was served: J1's product page timed
out behind a header search, with every API call in that window taking ~9 s.
"""

from __future__ import annotations

import ast
import asyncio
import pathlib
import time

import httpx

ROUTES = pathlib.Path(__file__).resolve().parents[1] / "app" / "routes"


def test_a_slow_search_does_not_hold_up_another_request(monkeypatch):
    import app.services.enhanced_search_service as search_service
    from app.core.database import get_db
    from app.main import app

    def slow_search(db, query, limit=30, user_id=None):
        time.sleep(1.5)
        return []

    monkeypatch.setattr(search_service, "search_products", slow_search)
    app.dependency_overrides[get_db] = lambda: None

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            finished: dict[str, float] = {}
            start = time.perf_counter()

            async def call(name, url):
                response = await client.get(url)
                finished[name] = time.perf_counter() - start
                return response

            slow = asyncio.create_task(call("search", "/api/catalog/search?q=red+dress+shoes"))
            await asyncio.sleep(0.2)  # the search is now running
            fast = await call("health", "/api/health")
            await slow
            return finished, slow.result(), fast

    try:
        finished, slow_response, fast_response = asyncio.run(scenario())
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert slow_response.status_code == 200, slow_response.text
    assert fast_response.status_code == 200, fast_response.text
    assert finished["health"] < 1.0, finished
    assert finished["health"] < finished["search"], finished


def _async_routes_without_awaits():
    found = []
    for path in sorted(ROUTES.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if any(isinstance(inner, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for inner in ast.walk(node)):
                continue
            # Returning a stream is genuinely async work done after return.
            source = ast.unparse(node)
            if "StreamingResponse" in source or "EventSourceResponse" in source:
                continue
            found.append(f"{path.name}:{node.lineno} {node.name}")
    return found


def test_no_route_is_async_without_awaiting_anything():
    """An `async def` route with nothing to await runs its blocking work on the
    event loop. Make it a plain `def` so FastAPI runs it in the threadpool."""
    assert _async_routes_without_awaits() == []


def test_search_is_a_threadpool_route():
    from app.routes import catalog

    tree = ast.parse(pathlib.Path(catalog.__file__).read_text())
    [node] = [n for n in ast.walk(tree)
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "search_endpoint"]
    assert isinstance(node, ast.FunctionDef)
