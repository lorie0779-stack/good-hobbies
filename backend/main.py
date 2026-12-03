import logging
import os
import time
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

try:
    # 當以 `uvicorn backend.main:app` 從專案根目錄啟動時使用
    from backend import auth, database  # type: ignore
except Exception:
    import auth  # type: ignore
    import database  # type: ignore

logger = logging.getLogger("good-hobbies")

app = FastAPI(title="瑪利歐金幣系統 API")

# Pages 與 Fly 不同網域。session 走 Authorization header，不走 cookie，
# 所以 credentials 必須關閉；origin 用明確名單，不接受 *。
_LOCAL_ORIGIN_REGEX = r"^http://(localhost|127\.0\.0\.1)(:\d+)?$"


def _cors_origins() -> list[str]:
    origins = ["https://lorie0779-stack.github.io", "null"]
    extra = os.getenv("CORS_ORIGINS", "")
    for item in extra.split(","):
        item = item.strip().rstrip("/")
        if not item or item == "*" or item in origins:
            continue
        origins.append(item)
    return origins


class SecurityHeadersMiddleware:
    """Pure ASGI middleware. Do not use BaseHTTPMiddleware here: it buffers the body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                names = {key.lower() for key, _ in headers}
                extras = (
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                )
                for key, value in extras:
                    if key not in names:
                        headers.append((key, value))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_origin_regex=_LOCAL_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["Retry-After"],
    max_age=600,
)
app.add_middleware(SecurityHeadersMiddleware)


@app.on_event("startup")
def _startup() -> None:
    database.init_db()
    database.ensure_users(["kyle", "ryder"])
    database.seed_tasks_if_empty()
    problems = auth.configuration_problems()
    if problems:
        logger.warning("auth configuration: %s", "; ".join(problems))


# 健康檢查：給 Fly health check 用，公開不需登入
@app.get("/api/health")
def health():
    return {"status": "ok"}


def require_session(authorization: Optional[str] = Header(default=None)) -> dict:
    try:
        auth.require_secret()
    except auth.AuthConfigError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=auth.MSG_MISCONFIGURED)
    token = auth.extract_bearer(authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=auth.MSG_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return auth.decode_token(token)
    except auth.TokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=auth.MSG_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
    except auth.AuthConfigError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=auth.MSG_MISCONFIGURED)


def require_admin(claims: dict = Depends(require_session)) -> dict:
    if claims.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=auth.MSG_ADMIN_REQUIRED)
    return claims


class LoginRequest(BaseModel):
    password: str


class LoginResponse(BaseModel):
    token: str
    token_type: str = "bearer"
    role: str
    expires_in: int
    expires_at: int


class MeResponse(BaseModel):
    authenticated: bool
    role: str
    expires_at: int


@app.post("/api/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    if not auth.credentials_available():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=auth.MSG_MISCONFIGURED)
    ip = auth.client_ip(request)
    retry = auth.limiter.retry_after(ip)
    if retry is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=auth.MSG_RATE_LIMIT,
            headers={"Retry-After": str(retry), "Cache-Control": "no-store"},
        )
    try:
        role = auth.authenticate(body.password)
    except auth.AuthConfigError:
        logger.error("rejecting login because credential configuration is invalid")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=auth.MSG_MISCONFIGURED)
    if role is None:
        auth.limiter.record_failure(ip)
        logger.info("login failed")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=auth.MSG_BAD_PASSWORD)
    auth.limiter.record_success(ip)
    try:
        token, exp = auth.issue_token(role)
    except auth.AuthConfigError:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=auth.MSG_MISCONFIGURED)
    logger.info("login succeeded role=%s", role)
    return LoginResponse(
        token=token,
        role=role,
        expires_in=max(0, exp - int(time.time())),
        expires_at=exp,
    )


@app.post("/api/auth/logout")
def logout(response: Response, _: dict = Depends(require_session)):
    # Stateless token: the browser drops it. Rotate AUTH_SECRET or bump
    # AUTH_TOKEN_VERSION to revoke tokens before they expire.
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@app.get("/api/auth/me", response_model=MeResponse)
def me(claims: dict = Depends(require_session)):
    return MeResponse(authenticated=True, role=str(claims["role"]), expires_at=int(claims["exp"]))


class TransactionCreate(BaseModel):
    user_name: str
    delta: int
    reason: str


class TransactionCreatedResponse(BaseModel):
    transaction_id: int
    user_name: str
    delta: int
    reason: str
    created_at: str
    current_coins: int


class UserStatus(BaseModel):
    name: str
    current_coins: int
    completed_task_ids_today: list[str]


class StatusResponse(BaseModel):
    total_coins: int
    users: list[UserStatus]


@app.get("/api/status", response_model=StatusResponse)
def get_status(_: dict = Depends(require_session)):
    users = database.list_users()
    total = sum(u.current_coins for u in users)
    user_status = []
    for u in users:
        completed_today = database.list_completed_task_ids_for_user_today(u.name)
        user_status.append(
            UserStatus(
                name=u.name,
                current_coins=u.current_coins,
                completed_task_ids_today=completed_today,
            )
        )
    return StatusResponse(total_coins=total, users=user_status)


@app.post(
    "/api/transactions",
    response_model=TransactionCreatedResponse,
    dependencies=[Depends(require_session)],
)
def post_transactions(body: TransactionCreate):
    try:
        tx, user = database.create_transaction(
            user_name=body.user_name,
            delta=body.delta,
            reason=body.reason,
        )
    except database.InsufficientCoinsError:
        raise HTTPException(status_code=400, detail="Insufficient coins")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return TransactionCreatedResponse(
        transaction_id=tx.id,
        user_name=user.name,
        delta=tx.delta,
        reason=tx.reason,
        created_at=tx.created_at,
        current_coins=user.current_coins,
    )


# --- 任務清單 API（從 DB 讀取，更新免上版）---

@app.get("/api/tasks")
def get_tasks(_: dict = Depends(require_session)):
    """回傳與 tasks.json 相同結構的任務設定，供前端載入。"""
    return database.get_tasks_config()


@app.put("/api/admin/tasks", dependencies=[Depends(require_admin)])
async def put_admin_tasks(request: Request):
    """管理員覆寫全部任務設定（與 tasks.json 同結構）。"""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not body or not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object with kyle, ryder, common")
    database.replace_tasks_config(body)
    return {"ok": True}


@app.post("/api/admin/tasks/restore-defaults", dependencies=[Depends(require_admin)])
def restore_default_tasks():
    """
    從 repo 內建的 frontend/tasks.json 還原預設任務（Kyle/Ryder/共用）。
    用於誤操作清空後的一鍵回復。
    """
    data = database.load_default_tasks_from_file()
    if not data:
        raise HTTPException(status_code=500, detail="Default tasks.json not found on server")
    database.replace_tasks_config(data)
    return {"ok": True}


@app.get("/api/transactions/{user_name}", dependencies=[Depends(require_session)])
def get_transactions(user_name: str, limit: int = 100):
    if len(user_name) > 64:
        raise HTTPException(status_code=400, detail="invalid user")
    if limit < 1 or limit > 5000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 5000")
    return database.list_transactions(user_name=user_name, limit=limit)
