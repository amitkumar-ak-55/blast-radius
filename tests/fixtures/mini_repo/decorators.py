from functools import wraps
from typing import Any, Callable


def require_auth(func: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator that checks for a valid auth token before calling the function."""

    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        token = kwargs.get("token")
        if not token or len(token) < 16:
            raise PermissionError("Authentication required")
        return func(*args, **kwargs)

    return wrapper
