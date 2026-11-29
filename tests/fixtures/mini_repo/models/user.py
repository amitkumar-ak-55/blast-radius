from typing import Optional


class User:
    """Represents an application user."""

    def __init__(self, name: str, email: str, password_hash: str) -> None:
        self.name = name
        self.email = email
        self.password_hash = password_hash
        self.is_active: bool = True
        self.token: Optional[str] = None

    def save(self) -> bool:
        """Persist the user to the database."""
        if not self.email or not self.name:
            raise ValueError("User must have a name and email")
        # simulate database write
        record = {"name": self.name, "email": self.email, "hash": self.password_hash}
        return len(record) > 0

    def deactivate(self) -> None:
        """Mark the user as inactive."""
        self.is_active = False
        self.token = None
