"""
OpenModelHub - Authentication REST API Router (Milestone 113 Phase 113C)

Provides owner authentication status inspection, session cookie creation,
global session logout/revocation, and confirmed owner token rotation.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from dependencies import get_auth_service, require_auth, resolve_request_auth
from schemas import (
    AuthLogoutResponse,
    AuthRotateRequest,
    AuthRotateResponse,
    AuthSessionRequest,
    AuthSessionResponse,
    AuthStatusResponse,
)
from services.auth_service import AuthError, InvalidCredentialsError

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


def _apply_no_store_headers(response: Response) -> None:
    for header_name, header_val in _NO_STORE_HEADERS.items():
        response.headers[header_name] = header_val


@router.get(
    "/status",
    response_model=AuthStatusResponse,
    summary="Check whether the current caller holds a valid session or bearer credential",
)
async def get_auth_status(request: Request, response: Response) -> AuthStatusResponse:
    _apply_no_store_headers(response)
    auth_service = get_auth_service(request)
    try:
        method = await resolve_request_auth(request, auth_service)
        return AuthStatusResponse(authenticated=True, auth_method=method)  # type: ignore[arg-type]
    except AuthError:
        return AuthStatusResponse(authenticated=False, auth_method=None)


@router.post(
    "/session",
    response_model=AuthSessionResponse,
    summary="Authenticate with owner token and issue a host-only HttpOnly session cookie",
)
async def create_auth_session(
    payload: AuthSessionRequest,
    request: Request,
    response: Response,
) -> AuthSessionResponse:
    _apply_no_store_headers(response)
    auth_service = get_auth_service(request)
    try:
        session_token, ttl = await auth_service.create_session(payload.token)
    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid owner access token.",
            headers={"WWW-Authenticate": "Bearer", **_NO_STORE_HEADERS},
        ) from exc

    is_https = request.url.scheme.lower() == "https"
    cookie_attrs = auth_service.build_session_cookie_attributes(is_https=is_https)
    response.set_cookie(
        key=str(cookie_attrs["key"]),
        value=session_token,
        max_age=int(cookie_attrs["max_age"]),  # type: ignore[arg-type]
        path=str(cookie_attrs["path"]),
        secure=bool(cookie_attrs["secure"]),
        httponly=bool(cookie_attrs["httponly"]),
        samesite="strict",
    )
    return AuthSessionResponse(authenticated=True, expires_in=ttl)


@router.post(
    "/logout",
    response_model=AuthLogoutResponse,
    dependencies=[Depends(require_auth)],
    summary="Revoke all active browser sessions and clear the session cookie",
)
async def logout_auth_sessions(
    request: Request,
    response: Response,
) -> AuthLogoutResponse:
    _apply_no_store_headers(response)
    auth_service = get_auth_service(request)
    await auth_service.revoke_sessions()

    is_https = request.url.scheme.lower() == "https"
    clear_attrs = auth_service.build_clear_cookie_attributes(is_https=is_https)
    response.set_cookie(
        key=str(clear_attrs["key"]),
        value="",
        max_age=0,
        path=str(clear_attrs["path"]),
        secure=bool(clear_attrs["secure"]),
        httponly=bool(clear_attrs["httponly"]),
        samesite="strict",
    )
    return AuthLogoutResponse(authenticated=False, revoked=True, scope="all_sessions")


@router.post(
    "/rotate",
    response_model=AuthRotateResponse,
    dependencies=[Depends(require_auth)],
    summary="Rotate owner access token after fresh current-token confirmation",
)
async def rotate_owner_token(
    payload: AuthRotateRequest,
    request: Request,
    response: Response,
) -> AuthRotateResponse:
    _apply_no_store_headers(response)
    auth_service = get_auth_service(request)
    try:
        new_token = await auth_service.rotate_token(payload.current_token)
    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current owner token confirmation failed.",
            headers={"WWW-Authenticate": "Bearer", **_NO_STORE_HEADERS},
        ) from exc

    is_https = request.url.scheme.lower() == "https"
    clear_attrs = auth_service.build_clear_cookie_attributes(is_https=is_https)
    response.set_cookie(
        key=str(clear_attrs["key"]),
        value="",
        max_age=0,
        path=str(clear_attrs["path"]),
        secure=bool(clear_attrs["secure"]),
        httponly=bool(clear_attrs["httponly"]),
        samesite="strict",
    )
    return AuthRotateResponse(rotated=True, new_token=new_token, sessions_revoked=True)
