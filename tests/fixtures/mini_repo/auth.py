from models import User
from utils import hash_password, format_email


def create_user(name: str, email: str, password: str) -> User:
    """Create and save a new user."""
    normalized_email = format_email(email)
    password_hash = hash_password(password)
    user = User(name=name, email=normalized_email, password_hash=password_hash)
    user.save()
    return user


def validate_token(token: str, secret: str) -> bool:
    """Validate an authentication token against a secret."""
    expected = hash_password(secret)
    return token == expected[:32]
