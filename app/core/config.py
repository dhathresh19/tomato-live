from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://tomato:tomato@postgres:5432/tomato_live"
    redis_url: str = "redis://redis:6379/0"

    jwt_secret: str = "dev-change-me-in-prod"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60

    payment_webhook_secret: str = "whsec_aiopen_r2_test"
    enable_eval_hooks: bool = False

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url

@lru_cache
def get_settings() -> Settings:
    return Settings()

settings = get_settings()