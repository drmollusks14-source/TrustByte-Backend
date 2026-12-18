"""Django settings for the TrustByte data VTU backend."""

import datetime
import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse


BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ('1', 'true', 'yes', 'on')


def env_list(name, default=''):
    raw_value = os.environ.get(name, default)
    return [item.strip() for item in raw_value.split(',') if item.strip()]


# ==================== CORE ====================

SECRET_KEY = os.environ.get(
    'DJANGO_SECRET_KEY',
    os.environ.get(
        'SECRET_KEY',
        'django-insecure-trustbyte-local-development-key-change-me',
    ),
)

DEBUG = env_bool('DEBUG', False)

SITE_NAME = os.environ.get('SITE_NAME', 'TrustByte').strip() or 'TrustByte'
MAIN_DOMAIN = os.environ.get('MAIN_DOMAIN', 'trustbyte.com').strip().lower()
SHOP_DOMAIN = os.environ.get('SHOP_DOMAIN', 'trustbyte.store').strip().lower()
DOMAIN_NAME = os.environ.get('DOMAIN_NAME', SHOP_DOMAIN).strip().lower()
FRONTEND_URL = os.environ.get(
    'FRONTEND_URL',
    f'https://{MAIN_DOMAIN}',
).rstrip('/')


# ==================== EMAIL / PASSWORD RESET ====================

EMAIL_BACKEND = os.environ.get(
    'EMAIL_BACKEND',
    'django.core.mail.backends.console.EmailBackend',
)
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = env_bool('EMAIL_USE_TLS', True)
EMAIL_USE_SSL = env_bool('EMAIL_USE_SSL', False)
EMAIL_TIMEOUT = max(1, int(os.environ.get('EMAIL_TIMEOUT', '15')))
DEFAULT_FROM_EMAIL = os.environ.get(
    'DEFAULT_FROM_EMAIL',
    f'{SITE_NAME} <no-reply@{MAIN_DOMAIN}>',
)
SERVER_EMAIL = DEFAULT_FROM_EMAIL

PASSWORD_RESET_TIMEOUT = max(
    300,
    int(os.environ.get('PASSWORD_RESET_TIMEOUT', '3600')),
)
PASSWORD_RESET_FRONTEND_URL = os.environ.get(
    'PASSWORD_RESET_FRONTEND_URL',
    f'{FRONTEND_URL}/reset-password',
)
PASSWORD_RESET_RATE_WINDOW = max(
    60,
    int(os.environ.get('PASSWORD_RESET_RATE_WINDOW', '900')),
)
PASSWORD_RESET_IP_RATE_LIMIT = max(
    1,
    int(os.environ.get('PASSWORD_RESET_IP_RATE_LIMIT', '10')),
)
PASSWORD_RESET_EMAIL_RATE_LIMIT = max(
    1,
    int(os.environ.get('PASSWORD_RESET_EMAIL_RATE_LIMIT', '3')),
)


# ==================== DOMAINS / CORS / CSRF ====================

ALLOWED_SUBDOMAINS = ['www', 'api', 'admin', 'mail', 'dashboard']
SUBDOMAIN_SECRET = os.environ.get(
    'SUBDOMAIN_SECRET',
    'trustbyte-local-subdomain-secret-change-me',
)
SUBDOMAIN_CACHE_TTL = int(os.environ.get('SUBDOMAIN_CACHE_TTL', '300'))

_local_hosts = ['localhost', '127.0.0.1', '::1', 'testserver']
_domain_hosts = [
    MAIN_DOMAIN,
    f'www.{MAIN_DOMAIN}',
    f'api.{MAIN_DOMAIN}',
    f'.{MAIN_DOMAIN}',
    SHOP_DOMAIN,
    f'www.{SHOP_DOMAIN}',
    f'.{SHOP_DOMAIN}',
    '.up.railway.app',
]
ALLOWED_HOSTS = list(dict.fromkeys([
    *_local_hosts,
    *_domain_hosts,
    *env_list('ALLOWED_HOSTS'),
]))

_local_origins = [
    'http://localhost:3000',
    'http://localhost:3001',
    'http://127.0.0.1:3000',
    'http://127.0.0.1:3001',
    'http://lvh.me:3000',
]
_public_domains = list(dict.fromkeys([MAIN_DOMAIN, SHOP_DOMAIN]))
_public_origins = []
for domain in _public_domains:
    _public_origins.extend([
        f'https://{domain}',
        f'https://www.{domain}',
        f'https://api.{domain}',
        f'https://www.api.{domain}',
    ])

CORS_ALLOWED_ORIGINS = list(dict.fromkeys([
    *_local_origins,
    *_public_origins,
    *env_list('CORS_ALLOWED_ORIGINS'),
]))
CORS_ALLOWED_ORIGIN_REGEXES = [
    rf'^https://([a-zA-Z0-9-]+\.)*{re.escape(domain)}$'
    for domain in _public_domains
]
CORS_ALLOW_CREDENTIALS = True
CORS_PREFLIGHT_MAX_AGE = 86400
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    'x-subdomain',
    'x-context-type',
    'x-context-user-id',
    'x-guest-token',
]
CORS_EXPOSE_HEADERS = ['x-subdomain-context']

CSRF_TRUSTED_ORIGINS = list(dict.fromkeys([
    'http://localhost:3000',
    'http://localhost:3001',
    'http://127.0.0.1:3000',
    'http://127.0.0.1:3001',
    'http://lvh.me:8000',
    'http://*.lvh.me:8000',
    *[f'https://{domain}' for domain in _public_domains],
    *[f'https://www.{domain}' for domain in _public_domains],
    *[f'https://api.{domain}' for domain in _public_domains],
    *[f'https://*.{domain}' for domain in _public_domains],
    *env_list('CSRF_TRUSTED_ORIGINS'),
]))

# Keep secure redirects and HSTS opt-in so local/test requests are not
# redirected away from the API. Enable these environment flags in production.
SECURE_SSL_REDIRECT = env_bool('SECURE_SSL_REDIRECT', False)
SESSION_COOKIE_SECURE = env_bool('SESSION_COOKIE_SECURE', False)
CSRF_COOKIE_SECURE = env_bool('CSRF_COOKIE_SECURE', False)
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_HSTS_SECONDS = max(0, int(os.environ.get('SECURE_HSTS_SECONDS', '0')))
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool('SECURE_HSTS_INCLUDE_SUBDOMAINS', False)
SECURE_HSTS_PRELOAD = env_bool('SECURE_HSTS_PRELOAD', False)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_REDIRECT_EXEMPT = [r'^health/$']


# ==================== APPLICATIONS ====================

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'rest_framework.authtoken',
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',

    'account',
    'data',
    'targets',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',

    'trustbyte.middleware.SubdomainMiddleware',
    'trustbyte.middleware.RegistrationFeeMiddleware',
    'trustbyte.middleware.SecurityHeadersMiddleware',
    'trustbyte.middleware.SubdomainRateLimitMiddleware',
]

ROOT_URLCONF = 'trustbyte.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'trustbyte.wsgi.application'
ASGI_APPLICATION = 'trustbyte.asgi.application'
AUTH_USER_MODEL = 'account.User'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# ==================== DATABASE ====================

DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
if DATABASE_URL.startswith(('postgres://', 'postgresql://')):
    _db = urlparse(DATABASE_URL)
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': unquote((_db.path or '/').lstrip('/')),
            'USER': unquote(_db.username or ''),
            'PASSWORD': unquote(_db.password or ''),
            'HOST': _db.hostname or '',
            'PORT': str(_db.port or ''),
            'CONN_MAX_AGE': max(0, int(os.environ.get('DB_CONN_MAX_AGE', '0'))),
            'CONN_HEALTH_CHECKS': env_bool('DB_CONN_HEALTH_CHECKS', False),
            'OPTIONS': {
                'connect_timeout': max(
                    1,
                    int(os.environ.get('DB_CONNECT_TIMEOUT', '10')),
                ),
            },
        }
    }
elif os.environ.get('PGHOST'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.environ.get('PGDATABASE', ''),
            'USER': os.environ.get('PGUSER', ''),
            'PASSWORD': os.environ.get('PGPASSWORD', ''),
            'HOST': os.environ.get('PGHOST', ''),
            'PORT': os.environ.get('PGPORT', ''),
            'CONN_MAX_AGE': max(0, int(os.environ.get('DB_CONN_MAX_AGE', '0'))),
            'CONN_HEALTH_CHECKS': env_bool('DB_CONN_HEALTH_CHECKS', False),
            'OPTIONS': {
                'connect_timeout': max(
                    1,
                    int(os.environ.get('DB_CONNECT_TIMEOUT', '10')),
                ),
            },
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

CACHES = {
    'default': {
        'BACKEND': os.environ.get(
            'CACHE_BACKEND',
            'django.core.cache.backends.locmem.LocMemCache',
        ),
        'LOCATION': os.environ.get('CACHE_LOCATION', 'trustbyte-cache'),
    }
}
SITE_SETTINGS_CACHE_TTL = int(os.environ.get('SITE_SETTINGS_CACHE_TTL', '300'))


# ==================== AUTH / API ====================

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = os.environ.get('TIME_ZONE', 'Africa/Accra')
USE_I18N = True
USE_TZ = True

REST_FRAMEWORK = {
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticatedOrReadOnly',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '10000/day',
        'user': '10000/day',
        'guest_checkout': '120/hour',
        'order_tracking': '60/hour',
        'utility_services': '120/hour',
    },
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        'rest_framework.renderers.BrowsableAPIRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.MultiPartParser',
        'rest_framework.parsers.FormParser',
    ],
    'EXCEPTION_HANDLER': 'rest_framework.views.exception_handler',
    'NON_FIELD_ERRORS_KEY': 'error',
}

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': datetime.timedelta(days=7),
    'REFRESH_TOKEN_LIFETIME': datetime.timedelta(days=30),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,

    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'VERIFYING_KEY': None,
    'AUDIENCE': None,
    'ISSUER': None,

    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',

    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
    'TOKEN_TYPE_CLAIM': 'token_type',
    'JTI_CLAIM': 'jti',
}


# ==================== STATIC / MEDIA ====================

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


# ==================== PAYSTACK ====================

PAYSTACK_SECRET_KEY = os.environ.get('PAYSTACK_SECRET_KEY', '')
PAYSTACK_PUBLIC_KEY = os.environ.get('PAYSTACK_PUBLIC_KEY', '')
PAYSTACK_CALLBACK_URL = os.environ.get(
    'PAYSTACK_CALLBACK_URL',
    f'{FRONTEND_URL}/orders',
)
PAYSTACK_WEBHOOK_URL = os.environ.get(
    'PAYSTACK_WEBHOOK_URL',
    f'https://api.{MAIN_DOMAIN}/data/webhook/paystack/',
)
PAYSTACK_TRANSACTION_FEE_RATE = os.environ.get(
    'PAYSTACK_TRANSACTION_FEE_RATE',
    '0.0195',
)
PAYSTACK_HTTP_TIMEOUT = os.environ.get('PAYSTACK_HTTP_TIMEOUT', '20')


# ==================== LOGGING ====================

APP_LOG_LEVEL = os.environ.get('APP_LOG_LEVEL', 'INFO').upper()

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            'format': '{levelname} {asctime} {name} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': APP_LOG_LEVEL,
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': os.environ.get('DJANGO_LOG_LEVEL', 'INFO').upper(),
            'propagate': False,
        },
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
        'account': {
            'handlers': ['console'],
            'level': APP_LOG_LEVEL,
            'propagate': False,
        },
        'data': {
            'handlers': ['console'],
            'level': APP_LOG_LEVEL,
            'propagate': False,
        },
        'trustbyte': {
            'handlers': ['console'],
            'level': APP_LOG_LEVEL,
            'propagate': False,
        },
    },
}
