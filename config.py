import os
from ipaddress import ip_network
from dotenv import load_dotenv

#develop
# load_dotenv(dotenv_path='.env.local')
# production
load_dotenv(dotenv_path='.env')

def get_env(key: str) -> str:
    val = os.getenv(key)
    if not val:
        raise Exception(f"环境变量 {key} 未配置！")
    return val

ENV_MODE = get_env("ENV_MODE")

if ENV_MODE == "develop":
    print("本地开发环境")
elif ENV_MODE == "production":
    print("线上生产环境")

# 数据库配置
DATABASE_URL: str = get_env('DATABASE_URL')

ADMIN_PRESENCE_API_BASE_URL = os.getenv('ADMIN_PRESENCE_API_BASE_URL', '').strip().rstrip('/')

# Enable only after the Cloudflare Access app for this hostname exists.
CF_ACCESS_REQUIRED = os.getenv('CF_ACCESS_REQUIRED', '0')
if CF_ACCESS_REQUIRED not in ('0', '1'):
    raise ValueError('CF_ACCESS_REQUIRED must be 0 or 1')
CF_ACCESS_REQUIRED = CF_ACCESS_REQUIRED == '1'
ADMIN_PUBLIC_HOST = os.getenv('ADMIN_PUBLIC_HOST', '')
ADMIN_COOKIE_SECURE = ENV_MODE == 'production' or bool(ADMIN_PUBLIC_HOST)
ADMIN_TRUST_FLY = os.getenv('ADMIN_TRUST_FLY') == '1'
ADMIN_CLOUDFLARE_NETWORKS = tuple(
    ip_network(network) for network in os.getenv('ADMIN_CLOUDFLARE_NETWORKS', '').split()
)

# JWT 认证配置
SECRET_KEY: str = get_env('SECRET_KEY')
ALGORITHM: str = 'HS256'
ACCESS_TOKEN_EXPIRE_DAYS: int = 7

# 应用配置
APP_TITLE: str = 'ChatStar管理后台'
APP_HOST: str = os.getenv('APP_HOST', '0.0.0.0')
APP_PORT: int = int(os.getenv('APP_PORT', '8000'))

# Cloudflare R2
R2_ACCESS_KEY = get_env('R2_ACCESS_KEY')
R2_SECRET_KEY = get_env('R2_SECRET_KEY')
R2_ACCOUNT_ID = get_env('R2_ACCOUNT_ID')
R2_BUCKET_NAME = get_env('R2_BUCKET_NAME')
R2_ENDPOINT = get_env('R2_ENDPOINT')
R2_PUBLIC_DOMAIN = get_env('R2_PUBLIC_DOMAIN')
# Separate, bucket-scoped credentials for the local admin.
PRIVATE_UPLOAD_R2_BUCKET = os.getenv('PRIVATE_UPLOAD_R2_BUCKET', 'chatstar-private').strip()
PRIVATE_UPLOAD_R2_ACCESS_KEY = os.getenv('PRIVATE_UPLOAD_R2_ACCESS_KEY', '').strip()
PRIVATE_UPLOAD_R2_SECRET_KEY = os.getenv('PRIVATE_UPLOAD_R2_SECRET_KEY', '').strip()
# Only simulated playback is switched; general R2 uploads keep their existing origin.
MEDIA_PLAYBACK_BASE_URL = os.getenv('MEDIA_PLAYBACK_BASE_URL', '').strip() or R2_PUBLIC_DOMAIN
MEDIA_LEGACY_BASE_URLS = tuple(
    value.strip() for value in os.getenv('MEDIA_LEGACY_BASE_URLS', '').split(',') if value.strip()
)

# Only configure these for an operator environment that targets the schedule preview API.
BOOKING_SCHEDULE_API_BASE_URL = os.getenv('BOOKING_SCHEDULE_API_BASE_URL', '').strip().rstrip('/')
BOOKING_SCHEDULE_ADMIN_TOKEN = os.getenv('BOOKING_SCHEDULE_ADMIN_TOKEN', '')
