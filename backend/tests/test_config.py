from app.core.config import DEPLOYED_FRONTEND_ORIGINS, Settings


def test_cors_origins_include_both_deployed_frontends():
    settings = Settings(CORS_ORIGINS="http://localhost:5173")

    assert all(origin in settings.cors_origin_list for origin in DEPLOYED_FRONTEND_ORIGINS)


def test_cors_origins_keep_custom_configured_origins():
    settings = Settings(CORS_ORIGINS="https://internal.example,https://other.example")

    assert "https://internal.example" in settings.cors_origin_list
    assert "https://other.example" in settings.cors_origin_list
