import os
import time
import hmac
import json
import base64
import hashlib
import secrets
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, DateTime, Integer, String, create_engine, select, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

APP_NAME = "FirmaFlow Auth API"
API_VERSION = "2.2"
TOKEN_TTL_SECONDS = int(os.getenv("TOKEN_TTL_SECONDS", "43200"))
AUTH_SECRET = os.getenv("AUTH_SECRET", "").strip()
ADMIN_KEY = os.getenv("ADMIN_KEY", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./firmaflow.db").strip()

if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

if not AUTH_SECRET:
    AUTH_SECRET = secrets.token_urlsafe(48)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase):
    pass

class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    notario_url: Mapped[str] = mapped_column(String(500), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

Base.metadata.create_all(engine)

def ensure_schema():
    """Atualiza instalações existentes sem apagar usuários."""
    try:
        inspector = inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("users")}
        if "notario_url" not in columns:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE users "
                        "ADD COLUMN notario_url VARCHAR(500) DEFAULT ''"
                    )
                )
    except Exception as exc:
        print(f"[FirmaFlow] Aviso de migração: {exc}")

ensure_schema()

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

def hash_password(password: str, iterations: int = 260_000) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64e(salt)}${_b64e(digest)}"

def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, digest_b64 = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iters)
        salt = _b64d(salt_b64)
        expected = _b64d(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False

def make_token(user: User) -> tuple[str, int]:
    expires_at = int(time.time()) + TOKEN_TTL_SECONDS
    payload = {
        "sub": user.username,
        "name": user.display_name or user.username,
        "exp": expires_at,
    }
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(AUTH_SECRET.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}", expires_at

def parse_token(token: str) -> dict:
    try:
        body, sig = token.split(".", 1)
        expected = _b64e(hmac.new(
            AUTH_SECRET.encode("utf-8"),
            body.encode("ascii"),
            hashlib.sha256
        ).digest())
        if not hmac.compare_digest(sig, expected):
            raise ValueError("assinatura inválida")
        payload = json.loads(_b64d(body).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("sessão expirada")
        return payload
    except Exception:
        raise HTTPException(status_code=401, detail="Sessão inválida ou expirada.")

def require_admin(x_admin_key: Optional[str]):
    if not ADMIN_KEY:
        raise HTTPException(status_code=503, detail="ADMIN_KEY não configurada no servidor.")
    if not x_admin_key or not hmac.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(status_code=401, detail="Chave administrativa inválida.")

class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)

class PublicRegisterInput(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=6, max_length=200)
    display_name: str = Field(min_length=3, max_length=120)
    notario_url: str = Field(min_length=8, max_length=500)

class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=6, max_length=200)
    display_name: str = Field(default="", max_length=120)
    active: bool = True

class UserStatus(BaseModel):
    active: bool

class NotarioUrlInput(BaseModel):
    notario_url: str = Field(min_length=8, max_length=500)

app = FastAPI(title=APP_NAME)

@app.get("/health")
def health():
    return {"ok": True, "service": APP_NAME, "api_version": API_VERSION}

@app.post("/api/register", status_code=201)
def public_register(payload: PublicRegisterInput):
    username = payload.username.strip().lower()
    display_name = payload.display_name.strip()
    notario_url = payload.notario_url.strip()

    if not (
        notario_url.startswith("https://")
        or notario_url.startswith("http://")
    ):
        raise HTTPException(
            status_code=400,
            detail="Link do Notário inválido.",
        )

    if not username.replace("_", "").replace(".", "").isalnum():
        raise HTTPException(
            status_code=400,
            detail="Use apenas letras, números, ponto ou sublinhado no usuário.",
        )

    with SessionLocal() as db:
        existing = db.scalar(select(User).where(User.username == username))
        if existing:
            raise HTTPException(status_code=409, detail="Esse usuário já está cadastrado.")

        user = User(
            username=username,
            display_name=display_name,
            password_hash=hash_password(payload.password),
            notario_url=notario_url,
            active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        return {
            "ok": True,
            "username": user.username,
            "status": "active",
            "notario_url": user.notario_url or "",
            "message": "Cadastro criado e acesso liberado.",
        }

@app.post("/api/login")
def login(payload: LoginInput):
    username = payload.username.strip().lower()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == username))

        if not user or not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=401, detail="Usuário ou senha inválidos.")

        if not user.active:
            raise HTTPException(
                status_code=403,
                detail="Esta conta está bloqueada pelo administrador.",
            )

        token, expires_at = make_token(user)
        return {
            "token": token,
            "expires_at": expires_at,
            "username": user.username,
            "display_name": user.display_name or user.username,
            "notario_url": user.notario_url or "",
        }

@app.get("/api/session")
def session(authorization: Optional[str] = Header(default=None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Token não informado.")
    token = authorization.split(" ", 1)[1].strip()
    payload = parse_token(token)

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == payload["sub"]))
        if not user or not user.active:
            raise HTTPException(status_code=401, detail="Usuário desativado.")
        return {
            "valid": True,
            "username": user.username,
            "display_name": user.display_name or user.username,
            "notario_url": user.notario_url or "",
            "expires_at": payload["exp"],
        }

@app.patch("/api/profile/notario-url")
@app.post("/api/profile/notario-url")
def update_my_notario_url(
    payload: NotarioUrlInput,
    authorization: Optional[str] = Header(default=None),
):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Token não informado.")

    token_value = authorization.split(" ", 1)[1].strip()
    token_data = parse_token(token_value)
    notario_url = payload.notario_url.strip()

    if not (
        notario_url.startswith("https://")
        or notario_url.startswith("http://")
    ):
        raise HTTPException(status_code=400, detail="Link do Notário inválido.")

    with SessionLocal() as db:
        user = db.scalar(
            select(User).where(User.username == token_data["sub"])
        )
        if not user or not user.active:
            raise HTTPException(status_code=401, detail="Usuário inválido.")

        user.notario_url = notario_url
        db.commit()
        return {
            "ok": True,
            "notario_url": user.notario_url,
        }


@app.get("/api/admin/users")
def list_users(x_admin_key: Optional[str] = Header(default=None)):
    require_admin(x_admin_key)
    with SessionLocal() as db:
        users = db.scalars(select(User).order_by(User.username)).all()
        return [{
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name,
            "notario_url": u.notario_url or "",
            "active": u.active,
            "created_at": u.created_at.isoformat() if u.created_at else None,
        } for u in users]

@app.post("/api/admin/users")
def create_user(payload: UserCreate, x_admin_key: Optional[str] = Header(default=None)):
    require_admin(x_admin_key)
    username = payload.username.strip().lower()

    with SessionLocal() as db:
        existing = db.scalar(select(User).where(User.username == username))
        if existing:
            raise HTTPException(status_code=409, detail="Esse usuário já existe.")
        user = User(
            username=username,
            display_name=payload.display_name.strip(),
            password_hash=hash_password(payload.password),
            active=payload.active,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return {"ok": True, "id": user.id, "username": user.username}

@app.patch("/api/admin/users/{username}")
def set_user_status(
    username: str,
    payload: UserStatus,
    x_admin_key: Optional[str] = Header(default=None)
):
    require_admin(x_admin_key)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == username.strip().lower()))
        if not user:
            raise HTTPException(status_code=404, detail="Usuário não encontrado.")
        user.active = payload.active
        db.commit()
        return {"ok": True, "username": user.username, "active": user.active}

ADMIN_HTML = r"""
<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>FirmaFlow - Administração</title>
<style>
body{font-family:Inter,Segoe UI,Arial,sans-serif;background:#f4f7fb;color:#172033;margin:0}
.wrap{max-width:900px;margin:40px auto;padding:0 18px}
.card{background:#fff;border-radius:18px;padding:24px;box-shadow:0 10px 35px rgba(15,23,42,.08);margin-bottom:18px}
h1{margin:0 0 6px}.muted{color:#6b7280}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
input{width:100%;box-sizing:border-box;padding:12px;border:1px solid #d6dce7;border-radius:10px}
button{padding:12px 16px;border:0;border-radius:10px;background:#172033;color:white;font-weight:700;cursor:pointer}
table{width:100%;border-collapse:collapse}td,th{padding:10px;border-bottom:1px solid #edf0f5;text-align:left}
.ok{color:#08783e}.off{color:#b42318}
@media(max-width:650px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>FirmaFlow</h1>
    <div class="muted">Painel administrativo de usuários</div>
  </div>
  <div class="card">
    <div class="grid">
      <div><label>Chave ADMIN_KEY</label><input id="key" type="password"/></div>
      <div><label>Usuário</label><input id="username"/></div>
      <div><label>Nome de exibição</label><input id="display_name"/></div>
      <div><label>Senha inicial</label><input id="password" type="password"/></div>
    </div>
    <p><button onclick="createUser()">Criar usuário</button> <button onclick="loadUsers()">Atualizar lista</button></p>
    <div id="msg"></div>
  </div>
  <div class="card">
    <table>
      <thead><tr><th>Usuário</th><th>Nome</th><th>Status</th><th>Ação</th></tr></thead>
      <tbody id="users"></tbody>
    </table>
  </div>
</div>
<script>
const key=()=>document.getElementById('key').value;
const msg=(t)=>document.getElementById('msg').textContent=t;
async function createUser(){
  const payload={
    username:document.getElementById('username').value,
    display_name:document.getElementById('display_name').value,
    password:document.getElementById('password').value,
    active:true
  };
  const r=await fetch('/api/admin/users',{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Key':key()},body:JSON.stringify(payload)});
  const j=await r.json(); msg(r.ok?'Usuário criado com sucesso.':(j.detail||'Erro'));
  if(r.ok) loadUsers();
}
async function loadUsers(){
  const r=await fetch('/api/admin/users',{headers:{'X-Admin-Key':key()}});
  const j=await r.json();
  if(!r.ok){msg(j.detail||'Erro');return}
  document.getElementById('users').innerHTML=j.map(u=>`
    <tr>
      <td>${u.username}</td><td>${u.display_name||''}</td>
      <td class="${u.active?'ok':'off'}">${u.active?'ATIVO':'BLOQUEADO'}</td>
      <td><button onclick="toggleUser('${u.username}',${!u.active})">${u.active?'Bloquear':'Ativar'}</button></td>
    </tr>`).join('');
}
async function toggleUser(username,active){
  const r=await fetch('/api/admin/users/'+encodeURIComponent(username),{method:'PATCH',headers:{'Content-Type':'application/json','X-Admin-Key':key()},body:JSON.stringify({active})});
  const j=await r.json(); msg(r.ok?'Status alterado.':(j.detail||'Erro'));
  if(r.ok) loadUsers();
}
</script>
</body>
</html>
"""

@app.get("/admin", response_class=HTMLResponse)
def admin_panel():
    return ADMIN_HTML
