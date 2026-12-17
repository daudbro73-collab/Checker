from datetime import timedelta
from typing import Optional
from time_utils import utcnow

import jwt
from passlib.context import CryptContext

from config import get_settings

settings = get_settings()
SECRET_KEY = settings.SECRET_KEY
ALGORITHM = settings.ALGORITHM
ACCESS_TOKEN_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# bcrypt hashes at most 72 bytes and, since 4.1, raises ValueError instead of
# silently truncating. Both callers used to let that surface as HTTP 500: an
# 80-character password manager value could not register, and a login attempt
# with one answered 500 instead of 401.
BCRYPT_MAX_BYTES = 72


def password_too_long(password: str) -> bool:
    return len((password or "").encode("utf-8")) > BCRYPT_MAX_BYTES


def verify_password(plain_password, hashed_password):
    if password_too_long(plain_password):
        # Nothing stored can match a password bcrypt would have refused to hash.
        return False
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    if password_too_long(password):
        raise ValueError(
            f"Password must be at most {BCRYPT_MAX_BYTES} bytes in UTF-8"
        )
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = utcnow() + expires_delta
    else:
        expire = utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
