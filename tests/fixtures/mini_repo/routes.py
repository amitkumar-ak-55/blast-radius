from typing import Any, Dict

from auth import create_user, validate_token
from decorators import require_auth


@require_auth
def handle_login(username: str, password: str, **kwargs: Any) -> Dict[str, Any]:
    """Handle a user login request."""
    is_valid = validate_token(kwargs.get("token", ""), password)
    return {
        "success": is_valid,
        "username": username,
        "message": "Login successful" if is_valid else "Invalid credentials",
    }


def handle_register(name: str, email: str, password: str) -> Dict[str, Any]:
    """Handle a new user registration request."""
    user = create_user(name, email, password)
    return {
        "success": True,
        "user_name": user.name,
        "user_email": user.email,
    }
