import os


def _bool_env(name, default=False):
    v = os.environ.get(name, "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off", ""):
        return default
    return default


class Config:
    SECRET_KEY = os.environ.get("FLASK_SECRET_KEY")
    WTF_CSRF_TIME_LIMIT = None

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = os.environ.get("SESSION_COOKIE_SAMESITE", "Lax")
    SESSION_COOKIE_SECURE = _bool_env("SESSION_COOKIE_SECURE", default=False)

    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_CONTENT_LENGTH", 2 * 1024 * 1024))

    # Matching: drop pairs if relative budget difference exceeds this (0–1), e.g. 0.45 = 45%
    MATCH_MAX_BUDGET_REL_DIFF = float(os.environ.get("MATCH_MAX_BUDGET_REL_DIFF", "0.55"))
    MATCH_TOP_N = int(os.environ.get("MATCH_TOP_N", "50"))


class ProductionConfig(Config):
    SESSION_COOKIE_SECURE = _bool_env("SESSION_COOKIE_SECURE", default=True)


class DevelopmentConfig(Config):
    SESSION_COOKIE_SECURE = False


def get_config_class():
    env = os.environ.get("NESTLINK_ENV", os.environ.get("FLASK_ENV", "development")).lower()
    if env == "production":
        return ProductionConfig
    return DevelopmentConfig
