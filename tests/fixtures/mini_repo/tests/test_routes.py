from routes import handle_login, handle_register


def test_handle_login() -> None:
    """Test the login route handler."""
    result = handle_login("admin", "password", token="b" * 32)
    assert "success" in result
    assert "message" in result


def test_handle_register() -> None:
    """Test the register route handler."""
    result = handle_register("Charlie", "charlie@example.com", "strongpass99")
    assert result["success"] is True
    assert result["user_name"] == "Charlie"


def test_handle_login_missing_token() -> None:
    """Test that login fails without a valid token."""
    try:
        handle_login("admin", "password")
        assert False, "Should have raised PermissionError"
    except PermissionError:
        pass
