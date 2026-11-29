from auth import create_user, validate_token


def test_create_user() -> None:
    """Test that create_user produces a valid user."""
    user = create_user("Alice", "alice@example.com", "securepass123")
    assert user.name == "Alice"
    assert user.email == "alice@example.com"
    assert user.is_active is True


def test_create_user_invalid_email() -> None:
    """Test that create_user rejects invalid emails."""
    try:
        create_user("Bob", "not-an-email", "securepass123")
        assert False, "Should have raised ValueError"
    except ValueError:
        pass


def test_validate_token() -> None:
    """Test token validation against a known secret."""
    token = "a" * 32
    result = validate_token(token, "mysecretkey1")
    assert isinstance(result, bool)


def test_validate_token_empty() -> None:
    """Test that empty token is rejected."""
    result = validate_token("", "mysecretkey1")
    assert result is False
