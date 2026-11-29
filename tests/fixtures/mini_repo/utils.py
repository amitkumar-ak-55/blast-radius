import hashlib
import re


def hash_password(password: str) -> str:
    """Hash a plaintext password using SHA-256."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    salt = "blastradius_salt"
    combined = f"{salt}:{password}"
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


def format_email(raw_email: str) -> str:
    """Normalize and validate an email address."""
    cleaned = raw_email.strip().lower()
    pattern = r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$"
    if not re.match(pattern, cleaned):
        raise ValueError(f"Invalid email: {raw_email}")
    return cleaned
