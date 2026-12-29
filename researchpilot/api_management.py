import ctypes
import json
import os
from ctypes import wintypes
from dataclasses import replace
from uuid import uuid4

from pydantic import BaseModel, Field, SecretStr, field_validator
from typing import Literal

from .model import ModelError, ResearchModel
from .schema import now
from .settings import Settings, connection_url
from .storage import Store


class APIConnection(BaseModel):
    provider: str = Field(default="Alibaba Cloud Bailian", min_length=1, max_length=120)
    purpose: Literal["vision", "embedding", "reranker"] = "vision"
    dimensions: int | None = Field(default=None, ge=64, le=4096)
    interface: Literal["openai_compatible"] = "openai_compatible"
    base_url: str
    model: str = Field(min_length=1, max_length=200)
    api_key: SecretStr = SecretStr("")
    enabled: bool = True
    timeout_seconds: int = Field(default=150, ge=10, le=600)

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value):
        return connection_url(value.strip().rstrip("/").removesuffix("/chat/completions").removesuffix("/embeddings").removesuffix("/reranks"))

    @field_validator("provider", "model")
    @classmethod
    def trim_required(cls, value):
        if not value.strip():
            raise ValueError("服务商和模型名不能为空。")
        return value.strip()


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def protect_key(value: bytes, decrypt: bool = False) -> bytes:
    """Use Windows user-scoped DPAPI. Never fall back to plaintext storage."""
    if os.name != "nt":
        raise ValueError("当前密钥存储使用 Windows 用户级 DPAPI，请在本机 Windows 环境配置。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = ctypes.create_string_buffer(value)
    source = DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = DataBlob()
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    description_type = ctypes.POINTER(wintypes.LPWSTR) if decrypt else wintypes.LPCWSTR
    function.argtypes = [ctypes.POINTER(DataBlob), description_type, ctypes.POINTER(DataBlob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise ValueError("密钥加密或解密失败，请使用保存配置时的 Windows 账户重试。")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


class APIManagement:
    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings
        self.runtime_version = 0

    def save_runtime(self, settings: Settings, version: int):
        values = {key: value for key, value in vars(settings).items() if key != "data"}
        protected = protect_key(json.dumps({"settings": values, "version": version}).encode("utf8"))
        with self.store.connect() as db:
            db.execute("INSERT INTO runtime_settings VALUES (1,?) ON CONFLICT(id) DO UPDATE SET secret=excluded.secret", (protected,))

    def restore_runtime(self) -> Settings:
        with self.store.connect() as db:
            row = db.execute("SELECT secret FROM runtime_settings WHERE id=1").fetchone()
        if row is None:
            return self.settings
        saved = json.loads(protect_key(bytes(row["secret"]), decrypt=True))
        values = saved["settings"]
        self.runtime_version = saved["version"]
        return replace(self.settings, **{key: value for key, value in values.items() if key in vars(self.settings) and key != "data"})

    def connections(self) -> list[dict]:
        with self.store.connect() as db:
            rows = db.execute("SELECT payload FROM model_connections ORDER BY rowid").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def reranker_config(self) -> dict | None:
        """Only a separately enabled, successfully tested reranker may send evidence."""
        return next((c for c in reversed(self.connections())
                     if c['purpose'] == 'reranker' and c['enabled'] and c['status'] == 'connected'), None)

    def connection(self, connection_id: str) -> dict:
        with self.store.connect() as db:
            row = db.execute("SELECT payload FROM model_connections WHERE id=?", (connection_id,)).fetchone()
        if row is None:
            raise KeyError(connection_id)
        return json.loads(row["payload"])

    def save(self, payload: APIConnection, connection_id: str | None = None) -> dict:
        secret = payload.api_key.get_secret_value().strip()
        encrypted = protect_key(secret.encode("utf8")) if secret else None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if connection_id:
                row = db.execute("SELECT secret FROM model_connections WHERE id=?", (connection_id,)).fetchone()
                if row is None:
                    raise KeyError(connection_id)
                encrypted = encrypted or bytes(row["secret"])
            if encrypted is None:
                raise ValueError("请在本机填写 API Key。")
            connection_id = connection_id or uuid4().hex[:16]
            config = {**payload.model_dump(exclude={"api_key"}), "id": connection_id,
                      "key_mask": "••••••••", "revision": uuid4().hex, "status": "untested", "last_test": None}
            db.execute("INSERT INTO model_connections VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,secret=excluded.secret",
                       (connection_id, json.dumps(config, ensure_ascii=False), encrypted))
        return config

    def delete(self, connection_id: str):
        with self.store.connect() as db:
            deleted = db.execute("DELETE FROM model_connections WHERE id=?", (connection_id,)).rowcount
        if not deleted:
            raise KeyError(connection_id)

    def toggle(self, connection_id: str, enabled: bool) -> dict:
        config = self.connection(connection_id)
        config.update(enabled=enabled, revision=uuid4().hex)
        with self.store.connect() as db:
            db.execute("UPDATE model_connections SET payload=? WHERE id=?", (json.dumps(config, ensure_ascii=False), connection_id))
        return config

    def record_call(self, config: dict, result: dict):
        with self.store.connect() as db:
            db.execute("INSERT INTO model_calls(connection_id,created,payload) SELECT id,?,? FROM model_connections WHERE id=?",
                       (now(), json.dumps({**result, "provider": config["provider"], "purpose": config["purpose"]}, ensure_ascii=False), config["id"]))

    def calls(self, connection_id: str) -> list[dict]:
        self.connection(connection_id)
        with self.store.connect() as db:
            rows = db.execute("SELECT created,payload FROM model_calls WHERE connection_id=? ORDER BY id DESC LIMIT 50", (connection_id,)).fetchall()
        return [{"at": row["created"], **json.loads(row["payload"])} for row in rows]

    def gateway(self, connection_id: str) -> ResearchModel:
        with self.store.connect() as db:
            row = db.execute("SELECT payload,secret FROM model_connections WHERE id=?", (connection_id,)).fetchone()
        if row is None:
            raise KeyError(connection_id)
        config = json.loads(row["payload"])
        if not config["enabled"]:
            raise ModelError("该模型配置已禁用。")
        key = protect_key(bytes(row["secret"]), decrypt=True).decode("utf8")
        settings = replace(self.settings, model_url=config["base_url"], model=config["model"], api_key=key)
        return ResearchModel(settings, recorder=lambda result: self.record_call(config, result), timeout=config["timeout_seconds"])

    def record_test(self, tested_config: dict, ok: bool, message: str):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM model_connections WHERE id=?", (tested_config["id"],)).fetchone()
            if row is None:
                return
            config = json.loads(row["payload"])
            if config["revision"] != tested_config["revision"]:
                return
            config.update(status="connected" if ok else "error", last_test={"at": now(), "ok": ok, "message": message})
            db.execute("UPDATE model_connections SET payload=? WHERE id=?", (json.dumps(config, ensure_ascii=False), config["id"]))
