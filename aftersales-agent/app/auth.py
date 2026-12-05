"""账号与登录。密码用 PBKDF2-SHA256 加盐哈希存储。"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import Request

from . import db

ITERATIONS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2${ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters)).hex()
        return hmac.compare_digest(calc, digest)
    except (ValueError, AttributeError):
        return False


def create_user(conn, username: str, password: str, display_name: str, role: str) -> int:
    return db.insert(conn, "users", {
        "username": username, "password_hash": hash_password(password),
        "display_name": display_name, "role": role, "active": 1, "created_at": db.now(),
    })


def authenticate(conn, username: str, password: str) -> dict | None:
    user = db.row(conn, "SELECT * FROM users WHERE username = ? AND active = 1", (username,))
    if user and verify_password(password, user["password_hash"]):
        return user
    return None


def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    with db.session() as conn:
        return db.row(conn, "SELECT id, username, display_name, role FROM users WHERE id = ? AND active = 1", (uid,))
