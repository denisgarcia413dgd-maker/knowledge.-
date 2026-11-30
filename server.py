python
from fastapi import FastAPI, APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from cryptography.fernet import Fernet
from bson import ObjectId
import os
import time
import hmac
import hashlib
import logging
from urllib.parse import urlencode
from pathlib import Path
from typing import Annotated, Optional, List, Any
from datetime import datetime, timezone

import httpx
from pydantic import BaseModel, Field, BeforeValidator, ConfigDict

ROOT_DIR = Path(file).parent
load_dotenv(ROOT_DIR / '.env')

client = AsyncIOMotorClient(os.environ['MONGO_URL'])
db = client[os.environ['DB_NAME']]
fernet = Fernet(os.environ['ENCRYPTION_KEY'].encode())
SHOPEE_HOST = os.environ['SHOPEE_HOST']
SHOPEE_AUTH_HOST = os.environ['SHOPEE_AUTH_HOST']

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(name)

app = FastAPI(title="Robô Dropshipping")


@app.get("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}


api = APIRouter(prefix="/api")


def now():
    return datetime.now(timezone.utc)


def enc(v: str) -> str:
    return fernet.encrypt(v.encode()).decode() if v else ""


def dec(v: str) -> str:
    return fernet.decrypt(v.encode()).decode() if v else ""


# ======================= MODELOS =======================
PyObjectId = Annotated[str, BeforeValidator(str)]


class BaseDocument(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: Optional[PyObjectId] = Field(default=None, alias="_id")

    def to_mongo(self) -> dict:
        return self.model_dump(by_alias=True, exclude={"id"})

    @classmethod
    def from_mongo(cls, doc: dict):
        return cls.model_validate(doc)


class Settings(BaseDocument):
    key: str = "main"
    margin: float = 30.0          # % de lucro
    platform_fee: float = 14.0    # % taxa Shopee
    fixed_fee: float = 3.0        # R$ por venda
    auto_apply: bool = False      # robô corrige preços sozinho


class SettingsIn(BaseModel):
    margin: float = Field(ge=0, le=1000)
    platform_fee: float = Field(ge=0, lt=100)
    fixed_fee: float = Field(ge=0)
    auto_apply: bool = False


class Product(BaseDocument):
    name: str
    cost: float = 0.0
    current_price: float = 0.0
    shopee_item_id: Optional[int] = None
    has_variants: bool = False
    source: str = "manual"
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)


class ProductIn(BaseModel):
    name: str = Field(min_length=1)
    cost: float = Field(ge=0)
    current_price: float = Field(ge=0)

class ProductPatch(BaseModel):
    name: Optional[str] = None
    cost: Optional[float] = Field(default=None, ge=0)
    current_price: Optional[float] = Field(default=None, ge=0)


class LogEntry(BaseDocument):
    message: str
    level: str = "info"  # info | success | warning | error
    created_at: datetime = Field(default_factory=now)


class Credentials(BaseDocument):
    key: str = "main"
    olx_user: str = ""
    olx_pass: str = ""      # criptografado
    shopee_user: str = ""
    shopee_pass: str = ""   # criptografado


class CredentialsIn(BaseModel):
    olx_user: Optional[str] = None
    olx_pass: Optional[str] = None
    shopee_user: Optional[str] = None
    shopee_pass: Optional[str] = None


class ShopeeToken(BaseDocument):
    key: str = "main"
    shop_id: int
    access_token: str   # criptografado
    refresh_token: str  # criptografado
    expires_at: float
    connected_at: datetime = Field(default_factory=now)


# ======================= REGRAS DE PREÇO =======================
async def get_settings() -> Settings:
    doc = await db.settings.find_one({"key": "main"})
    if not doc:
        s = Settings()
        await db.settings.insert_one(s.to_mongo())
        return s
    return Settings.from_mongo(doc)


def suggested_price(cost: float, s: Settings) -> float:
    """preço = (custo + custo*margem + taxa_fixa) / (1 - taxa_plataforma)"""
    return round((cost + cost * s.margin / 100 + s.fixed_fee) / (1 - s.platform_fee / 100), 2)


def product_out(p: Product, s: Settings) -> dict:
    d = p.model_dump()
    if p.cost <= 0:
        d.update(suggested_price=None, status="sem_custo", profit=None)
    else:
        sug = suggested_price(p.cost, s)
        profit = round(p.current_price * (1 - s.platform_fee / 100) - s.fixed_fee - p.cost, 2)
        d.update(suggested_price=sug, status="atualizar" if p.current_price < sug else "ok", profit=profit)
    return d


async def add_log(message: str, level: str = "info"):
    logger.info(message)
    await db.logs.insert_one(LogEntry(message=message, level=level).to_mongo())


def fmt(v: float) -> str:
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ======================= CLIENTE SHOPEE (API v2) =======================
def shopee_creds():
    pid = os.environ.get('SHOPEE_PARTNER_ID', '').strip()
    pkey = os.environ.get('SHOPEE_PARTNER_KEY', '').strip()
    if not pid or not pkey:
        return None
    return int(pid), pkey


def require_creds():
    c = shopee_creds()
    if not c:
        raise HTTPException(400, "Partner ID e Partner Key da Shopee não configurados.")
    return c


def sign(path: str, ts: int, access_token: str = None, shop_id: int = None) -> str:
    pid, pkey = require_creds()
    base = f"{pid}{path}{ts}"
    if access_token is not None and shop_id is not None:
        base += f"{access_token}{shop_id}"
    return hmac.new(pkey.encode(), base.encode(), hashlib.sha256).hexdigest()


def public_params(path: str) -> dict:
    pid, _ = require_creds()
    ts = int(time.time())
    return {"partner_id": pid, "timestamp": ts, "sign": sign(path, ts)}


async def shopee_public_post(path: str, body: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(SHOPEE_HOST + path, params=public_params(path), json=body)
    data = r.json()
    if r.status_code >= 400 or data.get("error"):
        raise HTTPException(502, f"Shopee: {data.get('message') or data.get('error') or r.status_code}")
    return data


async def get_token() -> ShopeeToken:
    doc = await db.shopee_tokens.find_one({"key": "main"})
    if not doc:
        raise HTTPException(400, "Loja Shopee não conectada.")
    t = ShopeeToken.from_mongo(doc)
    if t.expires_at < time.time() + 300:  # renova 5 min antes de expirar
