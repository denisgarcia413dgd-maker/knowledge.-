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
