"""
Application configuration management using Pydantic settings.
Loads configuration from environment variables with sensible defaults.
"""

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url


class Settings(BaseSettings):
    """
    Application settings loaded from environment variables.
    
    All settings can be overridden via environment variables or .env file.
    """
    
    # Application
    APP_NAME: str = "FaultScope"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"
    
    # API
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: str = ""
    CORS_ALLOW_CREDENTIALS: bool = False
    
    # Database
    DATABASE_URL: str
    DATABASE_PASSWORD: str | None = None
    
    # ML Configuration
    MIN_TRAINING_SAMPLES: int = 100
    MODEL_PATH: str = "models/"
    
    # Rule-Based Detector Thresholds
    RULE_CPU_THRESHOLD: float = 80.0
    RULE_MEMORY_THRESHOLD: float = 85.0
    RULE_ERROR_RATE_THRESHOLD: float = 10.0
    RULE_LATENCY_THRESHOLD: float = 2000.0  # milliseconds
    
    # Isolation Forest Configuration
    ISOLATION_FOREST_CONTAMINATION: float = 0.1
    ISOLATION_FOREST_N_ESTIMATORS: int = 100
    ISOLATION_FOREST_RANDOM_STATE: int = 42
    
    # Incident Severity Thresholds
    SEVERITY_CRITICAL_SCORE: float = 0.9
    SEVERITY_HIGH_SCORE: float = 0.75
    SEVERITY_MEDIUM_SCORE: float = 0.5
    
    @property
    def resolved_database_url(self) -> str:
        """Build a properly escaped database URL when password is separate."""
        url = make_url(self.DATABASE_URL)
        if self.DATABASE_PASSWORD is not None:
            url = url.set(password=self.DATABASE_PASSWORD)
        return url.render_as_string(hide_password=False)

    @property
    def cors_origin_list(self) -> list[str]:
        """Return configured browser origins from a comma-separated setting."""
        return [
            origin.strip()
            for origin in self.CORS_ORIGINS.split(",")
            if origin.strip()
        ]

    @model_validator(mode="after")
    def validate_cors_configuration(self) -> "Settings":
        if "*" in self.cors_origin_list and self.CORS_ALLOW_CREDENTIALS:
            raise ValueError("CORS wildcard origins cannot be used with credentials")
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True
    )


@lru_cache
def get_settings() -> Settings:
    """
    Get cached settings instance.
    
    Using lru_cache ensures settings are loaded only once and reused.
    This is important for performance and consistency.
    
    Returns:
        Settings: Cached settings instance
    """
    return Settings()
