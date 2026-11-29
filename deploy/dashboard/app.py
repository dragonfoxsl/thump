"""Optional read-only dashboard; Thump remains the authority for access and state."""

import os
from base64 import b64encode
from hmac import compare_digest
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

ASSETS = Path(__file__).resolve().parent


def create_dashboard(
    url: str,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    login: tuple[str, str, str] | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost', 'testserver'])
    expected = b''
    upstream_token = ''
    if login is not None:
        username, password, upstream_token = login
        if not username or ':' in username or len(password) < 16 or not upstream_token:
            raise ValueError('Dashboard login requires a username (no colon), password (16+ chars) and admin token')
        expected = b'Basic ' + b64encode(f'{username}:{password}'.encode())
        if len(expected) > 4096:
            raise ValueError('Dashboard login credentials are too long')

    @app.middleware('http')
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'no-store',
            'Content-Security-Policy': (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            ),
            'X-Content-Type-Options': 'nosniff',
        })
        return response

    @app.get('/')
    @app.get('/{asset}')
    async def static(asset: str = 'index.html') -> FileResponse:
        if asset not in {'index.html', 'dashboard.js', 'dashboard.css'}:
            raise HTTPException(404)
        return FileResponse(ASSETS / asset)

    @app.get('/api/auth')
    async def auth() -> dict[str, str]:
        return {'mode': 'password' if expected else 'token'}

    @app.get('/api/checks')
    @app.get('/api/checks/{name}')
    async def checks(name: str = '', authorization: str = Header(default='')) -> Response:
        if not 8 < len(authorization) <= 4096:
            raise HTTPException(401)
        if expected:
            if not compare_digest(authorization.encode(), expected):
                raise HTTPException(401)
            authorization = f'Bearer {upstream_token}'
        elif not authorization.startswith('Bearer '):
            raise HTTPException(401)
        if name in {'.', '..'} or '/' in name or '\\' in name or '%' in name:
            raise HTTPException(404)
        path = '/checks' + ('/' + quote(name, safe='') if name else '')
        try:
            async with httpx.AsyncClient(transport=transport, timeout=4, trust_env=False) as client:
                headers = {'Authorization': authorization}
                async with client.stream('GET', url.rstrip('/') + path, headers=headers) as result:
                    if result.status_code in {401, 403, 404}:
                        raise HTTPException(result.status_code)
                    if result.status_code != 200:
                        raise HTTPException(502)
                    body = bytearray()
                    async for chunk in result.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 4 * 1024 * 1024:
                            raise HTTPException(502)
                    return Response(bytes(body), media_type='application/json')
        except httpx.HTTPError as exc:
            raise HTTPException(502, 'Thump unavailable') from exc

    return app


username = os.environ.get('DASHBOARD_USERNAME', '')
password = os.environ.get('DASHBOARD_PASSWORD', '')
app = create_dashboard(
    os.environ.get('THUMP_URL', 'http://thump:8080'),
    login=(username, password, os.environ.get('THUMP_ADMIN_TOKEN', '')) if username or password else None,
)
