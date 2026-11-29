from auth import create_user
from models import User


def send_welcome_email(name: str, email: str, password: str) -> bool:
    """Create a user and send them a welcome email."""
    user: User = create_user(name, email, password)
    subject = f"Welcome, {user.name}!"
    body = f"Your account ({user.email}) has been created."
    # simulate sending email
    sent = len(subject) > 0 and len(body) > 0
    return sent
