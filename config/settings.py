"""
Django settings for the Jhaytermax backend.

Everything environment-specific comes from environment variables (or a `.env`
file next to manage.py). See env-sample.txt for the full list and DEPLOYMENT.md
for how to set them on Namecheap.

Local development: set DJANGO_DEBUG=true (no other settings needed).
Production: DJANGO_DEBUG=false and at least SECRET_KEY, ALLOWED_HOSTS,
FRONTEND_URL and DATABASE_URL.
"""

import os
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env(name, default=None):
    return os.getenv(name, default)


def env_bool(name, default=False):
    return str(os.getenv(name, str(default))).strip().lower() in ("1", "true", "yes", "on")


def env_list(name, default=""):
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# --- Core ---------------------------------------------------------------------

DEBUG = env_bool("DJANGO_DEBUG", False)

SECRET_KEY = env("SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-insecure-key-do-not-use-in-production"
    else:
        raise ImproperlyConfigured(
            "SECRET_KEY is not set. Add it to the server environment or .env "
            "(generate one with: python -c \"import secrets; print(secrets.token_urlsafe(50))\"). "
            "For local development set DJANGO_DEBUG=true instead."
        )

# Public address of the shop (Next.js frontend), used in emails and payment redirects.
FRONTEND_URL = env("FRONTEND_URL", "http://localhost:3000").rstrip("/")
# Address of Django's built-in admin on the API site (and of the shop's dashboard, /blue).
DJANGO_ADMIN_PATH = env("DJANGO_ADMIN_PATH", "blue/").strip("/") + "/"

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1")
# Needed for Django admin logins over HTTPS on your domain, e.g. https://api.example.com
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party apps
    "rest_framework",
    "rest_framework_simplejwt",
    "corsheaders",
    # Local apps
    "accounts",
    "products",
    "orders",
    "payments",
    "support",
]

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# --- Database -------------------------------------------------------------------
# DATABASE_URL examples:
#   mysql://user:password@localhost:3306/dbname        (Namecheap shared hosting)
#   postgres://user:password@localhost:5432/dbname     (VPS)
# Without it, a local SQLite file is used (fine for development only).

DATABASE_URL = env("DATABASE_URL", "")
if DATABASE_URL:
    import dj_database_url

    if DATABASE_URL.startswith("mysql"):
        # Pure-Python MySQL driver: installs on shared hosting without compilers.
        import pymysql

        pymysql.install_as_MySQLdb()
    DATABASES = {"default": dj_database_url.parse(DATABASE_URL, conn_max_age=60)}
    if DATABASES["default"]["ENGINE"] == "django.db.backends.mysql":
        options = DATABASES["default"].setdefault("OPTIONS", {})
        options["charset"] = "utf8mb4"
        # Strict mode: reject bad data instead of silently truncating it.
        options["init_command"] = "SET sql_mode='STRICT_TRANS_TABLES'"
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": env("SQLITE_PATH", str(BASE_DIR / "db.sqlite3")),
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", "Africa/Lagos")
USE_I18N = True
USE_TZ = True

# --- Files ------------------------------------------------------------------------

STATIC_URL = "/static/"
STATIC_ROOT = Path(env("STATIC_ROOT", str(BASE_DIR / "staticfiles")))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}

# Public uploads (product photos), served at MEDIA_URL.
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT", str(BASE_DIR / "media")))
# Private uploads (bank-transfer receipts). Never served directly; admins fetch
# them through an authenticated API endpoint.
PRIVATE_MEDIA_ROOT = Path(env("PRIVATE_MEDIA_ROOT", str(BASE_DIR / "private_media")))
# Where `manage.py backup_store` writes backups.
BACKUP_DIR = Path(env("BACKUP_DIR", str(BASE_DIR / "backups")))

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATA_UPLOAD_MAX_MEMORY_SIZE = 16 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024

# --- API --------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticatedOrReadOnly"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_FILTER_BACKENDS": ["django_filters.rest_framework.DjangoFilterBackend"],
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=60),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

# Which sites may call the API from a browser: your shop's address(es).
CORS_ALLOWED_ORIGINS = env_list("CORS_ALLOWED_ORIGINS", FRONTEND_URL)
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_ALL_ORIGINS = DEBUG

# --- Shop behaviour ------------------------------------------------------------------

# Unpaid orders older than this are cancelled (stock returned) by
# `manage.py cancel_unpaid_orders`, run from a cron job.
UNPAID_ORDER_HOURS = int(env("UNPAID_ORDER_HOURS", "48"))

# --- Email --------------------------------------------------------------------------
# Order/payment emails to customers, alerts to the shop, password resets, error reports.

EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend" if DEBUG else "django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_HOST = env("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", not EMAIL_USE_SSL)
EMAIL_TIMEOUT = 15
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", f"Jhaytermax <{EMAIL_HOST_USER or 'no-reply@localhost'}>")
SERVER_EMAIL = env("SERVER_EMAIL", DEFAULT_FROM_EMAIL)
# Who gets "new order" / "receipt to check" alerts. Falls back to admin users' emails.
STORE_NOTIFY_EMAILS = env_list("STORE_NOTIFY_EMAILS")
# Shown in every customer email (header logo, help strip, footer).
STORE_SUPPORT_EMAIL = env("STORE_SUPPORT_EMAIL", "support@jhaytermax.com")
STORE_PHONE = env("STORE_PHONE", "+234 814 853 0595")
STORE_WHATSAPP = env("STORE_WHATSAPP", "2348148530595")
STORE_FACEBOOK = env("STORE_FACEBOOK", "https://www.facebook.com/share/19uo8rpMSN/")
STORE_INSTAGRAM = env("STORE_INSTAGRAM", "https://www.instagram.com/jhaytermax")
EMAIL_LOGO_URL = env("EMAIL_LOGO_URL", f"{FRONTEND_URL}/brand/logo-stacked-light.png")

# --- Live chat assistant ------------------------------------------------------------------
# Answers chat messages first and hands over to staff when it can't help.
# "rules": free keyword-based assistant (default). "claude": AI answers via the Anthropic API,
# used automatically when ANTHROPIC_API_KEY is set (paid; create a key at console.anthropic.com).
CHAT_BOT_ENABLED = env_bool("CHAT_BOT_ENABLED", True)
CHAT_BOT_ENGINE = env("CHAT_BOT_ENGINE", "claude" if os.environ.get("ANTHROPIC_API_KEY") else "rules")
CHAT_BOT_MODEL = env("CHAT_BOT_MODEL", "claude-opus-5-5")
CHAT_BOT_EFFORT = env("CHAT_BOT_EFFORT", "low")  # low suits quick chat answers
# Tests run the assistant inline; on the server it replies in a background thread.
CHAT_BOT_SYNC = env_bool("CHAT_BOT_SYNC", False)
# Who gets crash reports when something breaks on the live site.
ADMINS = [(email, email) for email in env_list("ERROR_ALERT_EMAILS")]

# --- Payments -------------------------------------------------------------------------

# Which gateway new online payments use: "paystack" (default) or "flutterwave".
PAYMENT_PROVIDER = env("PAYMENT_PROVIDER", "paystack").lower()

PAYSTACK_SECRET_KEY = env("PAYSTACK_SECRET_KEY", "")
PAYSTACK_PUBLIC_KEY = env("PAYSTACK_PUBLIC_KEY", "")
PAYSTACK_CALLBACK_URL = env("PAYSTACK_CALLBACK_URL", f"{FRONTEND_URL}/payment/callback")
# Customers pay Paystack's fee on top of the order, so the store receives the full total.
PAYSTACK_PASS_FEES_TO_CUSTOMER = env_bool("PAYSTACK_PASS_FEES_TO_CUSTOMER", True)
# Paystack's Nigerian local-card pricing. Update if Paystack changes it.
PAYSTACK_FEE_PERCENT = env("PAYSTACK_FEE_PERCENT", "1.5")
PAYSTACK_FEE_FLAT = env("PAYSTACK_FEE_FLAT", "100")
PAYSTACK_FEE_FLAT_WAIVED_UNDER = env("PAYSTACK_FEE_FLAT_WAIVED_UNDER", "2500")
PAYSTACK_FEE_CAP = env("PAYSTACK_FEE_CAP", "2000")

# Flutterwave (legacy: kept so payments started with it can still be confirmed)
FLUTTERWAVE_PUBLIC_KEY = env("FLUTTERWAVE_PUBLIC_KEY", "")
FLUTTERWAVE_SECRET_KEY = env("FLUTTERWAVE_SECRET_KEY", "")
FLUTTERWAVE_ENCRYPTION_KEY = env("FLUTTERWAVE_ENCRYPTION_KEY", "")
FLUTTERWAVE_SECRET_HASH = env("FLUTTERWAVE_SECRET_HASH", "")
FLUTTERWAVE_SANDBOX = env_bool("FLUTTERWAVE_SANDBOX", True)
FLUTTERWAVE_CURRENCY = "NGN"
FLUTTERWAVE_REDIRECT_URL = env("FLUTTERWAVE_REDIRECT_URL", f"{FRONTEND_URL}/payment/callback")

# --- Security (production) --------------------------------------------------------

if not DEBUG:
    # Behind Namecheap's / nginx's HTTPS proxy, trust its "this was HTTPS" header;
    # without this, Django sees plain HTTP and redirects forever.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    # Start at 0; raise (e.g. 31536000) once HTTPS is confirmed working on the domain.
    SECURE_HSTS_SECONDS = int(env("SECURE_HSTS_SECONDS", "0"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", False)

# --- Logging -------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        # Emails ADMINS (ERROR_ALERT_EMAILS) with the details whenever a request crashes.
        "mail_admins": {
            "class": "django.utils.log.AdminEmailHandler",
            "level": "ERROR",
            "filters": ["require_debug_false"],
        },
    },
    "filters": {"require_debug_false": {"()": "django.utils.log.RequireDebugFalse"}},
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console", "mail_admins"], "level": "ERROR", "propagate": False},
        "jhaytermax": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
