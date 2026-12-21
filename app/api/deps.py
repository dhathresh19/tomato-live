import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from app.core.security import decode_access_token
from app.models.user import UserRole
from typing import Annotated

bearer_schema = HTTPBearer(auto_error=False)

class TokenUser(BaseModel):
    id: str
    role: UserRole

def get_current_user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_schema)]) -> TokenUser:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
            headers={"X-Error-Code": "UNAUTHORIZED"},
        )
    try:
        payload = decode_access_token(credentials.credentials)
        return TokenUser(id=payload["sub"], role=UserRole(payload["role"]))
    except (jwt.PyJWTError, KeyError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"X-Error-Code": "INVALID_TOKEN"},
        )

def require_roles(*allowed_roles: UserRole):
    def _checker(user: Annotated[TokenUser, Depends(get_current_user)]) -> TokenUser:
        if user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
                headers={"X-Error-Code": "FORBIDDEN"},
            )
        return user
    return _checker