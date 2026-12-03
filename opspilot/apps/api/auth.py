"""Shared password for OpsPilot's investigation routes."""

from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

API_PASSWORD = "temp1230"
bearer = HTTPBearer(auto_error=False)


def require_password(
    authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if authorization is not None and authorization.credentials == API_PASSWORD:
        return "operator"
    raise HTTPException(401, "Invalid password", headers={"WWW-Authenticate": "Bearer"})
