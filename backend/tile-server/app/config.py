"""
Application configuration via environment variables.
"""
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # Server
    app_name: str = "cuDicom Tile Server"
    app_version: str = "0.1.0"
    debug: bool = False
    log_level: str = "info"

    # Database
    database_url: str = "postgresql+asyncpg://cudicom:cudicom_pass@localhost:5432/cudicom"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # DICOM data directory (mounted volume)
    dicom_data_dir: str = "/data/dicom"

    # Tile cache settings
    tile_cache_max_mb: int = 2048          # Max in-memory tile cache size (MB)
    tile_cache_redis_ttl: int = 3600       # Redis tile TTL in seconds (1 hour)
    tile_cache_redis_max_size_mb: int = 512  # Max per-tile size to store in Redis

    # Tile serving
    tile_output_format: str = "JPEG"       # JPEG or PNG
    tile_jpeg_quality: int = 85            # JPEG output quality
    max_tile_size: int = 512               # Max tile dimension in pixels

    # CORS (for development)
    cors_origins: list[str] = ["*"]

    # Worker settings
    decode_workers: int = 4


@lru_cache()
def get_settings() -> Settings:
    return Settings()