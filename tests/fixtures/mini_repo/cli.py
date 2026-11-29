import sys
from typing import List

from routes import handle_login, handle_register


def main(argv: List[str] | None = None) -> int:
    """CLI entry point for the application."""
    args = argv or sys.argv[1:]
    if not args:
        print("Usage: cli.py [login|register]")
        return 1

    command = args[0]
    if command == "login":
        result = handle_login("admin", "secret", token="a" * 32)
        print(result["message"])
    elif command == "register":
        result = handle_register("New User", "new@example.com", "password123")
        print(f"Registered: {result['user_name']}")
    else:
        print(f"Unknown command: {command}")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
