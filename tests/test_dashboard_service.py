from pathlib import Path
from runpy import run_path

import httpx
from fastapi.testclient import TestClient


def test_dashboard_only_forwards_authenticated_check_reads():
    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.method == 'GET'
        assert str(request.url) == 'http://thump:8080/checks/test'
        assert request.headers['Authorization'] == 'Bearer test-token'
        return httpx.Response(200, json={'name': 'test', 'events': []})

    path = Path(__file__).resolve().parents[1] / 'deploy/dashboard/app.py'
    namespace = run_path(str(path))
    app = namespace['create_dashboard']('http://thump:8080', httpx.MockTransport(upstream))
    with TestClient(app) as client:
        assert client.get('/api/checks/test').status_code == 401
        assert client.post('/api/checks/test').status_code == 405
        assert client.get('/api/ping/test').status_code == 404
        response = client.get('/api/checks/test', headers={'Authorization': 'Bearer test-token'})
        assert response.json() == {'name': 'test', 'events': []}
        assert response.headers['Cache-Control'] == 'no-store'


def test_dashboard_login_keeps_upstream_token_server_side():
    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.headers['Authorization'] == 'Bearer upstream-token'
        return httpx.Response(200, json=[])

    path = Path(__file__).resolve().parents[1] / 'deploy/dashboard/app.py'
    app = run_path(str(path))['create_dashboard'](
        'http://thump:8080', httpx.MockTransport(upstream),
        login=('operator', 'a-long-login-password', 'upstream-token'),
    )
    with TestClient(app) as client:
        assert client.get('/api/auth').json() == {'mode': 'password'}
        assert client.get('/api/checks', headers={'Authorization': 'Bearer upstream-token'}).status_code == 401
        assert client.get('/api/checks', auth=('operator', 'wrong')).status_code == 401
        assert client.get('/api/checks', auth=('operator', 'a-long-login-password')).json() == []
