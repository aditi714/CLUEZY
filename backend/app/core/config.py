"""Application settings and configuration management."""

import json
from typing import List, Union
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # Application
    APP_ENV: str = Field(default="development", description="Environment: development, staging, production")
    DEBUG: bool = Field(default=True, description="Debug mode flag")
    PROJECT_NAME: str = Field(default="CLUEZY Backend API", description="Project Name")
    API_V1_PREFIX: str = Field(default="/api/v1", description="API V1 route prefix")

    # CORS
    CORS_ORIGINS: Union[List[str], str] = Field(
        default=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"],
        description="Allowed CORS origins",
    )

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.strip().startswith("[") and v.strip().endswith("]"):
                try:
                    return json.loads(v)
                except Exception:
                    pass
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

    # Database Settings (Supabase PostgreSQL / Local Fallback)
    DATABASE_URL: str = Field(
        default="sqlite+aiosqlite:///./cluezy.db",
        description="Async database connection URL (PostgreSQL + asyncpg or SQLite for tests)",
    )
    DATABASE_URL_SYNC: str = Field(
        default="",
        description="Sync database connection URL for Alembic migrations",
    )
    DB_POOL_SIZE: int = Field(default=10, description="Database connection pool size")
    DB_MAX_OVERFLOW: int = Field(default=20, description="Max overflow connections")
    DB_POOL_TIMEOUT: int = Field(default=30, description="Pool checkout timeout in seconds")

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def assemble_async_db_url(cls, v: str) -> str:
        if not v or not v.strip():
            return "sqlite+aiosqlite:///./cluezy.db"
        v = v.strip()
        # Convert standard postgresql / postgres URLs to postgresql+asyncpg
        if v.startswith("postgres://"):
            v = "postgresql+asyncpg://" + v[len("postgres://"):]
        elif v.startswith("postgresql://") and not v.startswith("postgresql+"):
            v = "postgresql+asyncpg://" + v[len("postgresql://"):]
        return v

    # Groq AI Model Configuration
    # Primary model required: openai/gpt-oss-120b
    GROQ_API_KEY: str = Field(default="", description="Groq API key")
    GROQ_MODEL: str = Field(default="openai/gpt-oss-120b", description="Default primary Groq model")
    GROQ_VISION_MODEL: str = Field(
        default="qwen/qwen3.8-27b",
        description="Vision-capable Groq model for on-demand screenshot analysis",
    )
    GROQ_TIMEOUT_SECONDS: float = Field(default=30.0, description="Groq API client timeout in seconds")
    GROQ_MAX_RETRIES: int = Field(default=2, description="Max retries for transient Groq errors")

    # Gemini API Configuration (Server-side only: Live Screen Assist ephemeral tokens & optional vision)
    GEMINI_API_KEY: str = Field(default="", description="Server-side Gemini API key (never sent to browser)")
    GEMINI_VISION_MODEL: str = Field(
        default="gemini-2.5-flash",
        description="Optional Gemini model for screenshot analysis if configured",
    )
    GEMINI_LIVE_MODEL: str = Field(
        default="models/gemini-2.5-flash-native-audio-preview-12-2025",
        description="Gemini Live API native-audio multimodal model for Live Screen Assist",
    )
    GEMINI_LIVE_FRAME_RATE_HZ: float = Field(
        default=1.0,
        description="Target screen sampling frame rate (FPS) for Gemini Live Screen Assist",
    )
    GEMINI_LIVE_TOKEN_TTL_SECONDS: int = Field(
        default=1800,
        description="Ephemeral token lifetime in seconds (default 30 minutes)",
    )
    GEMINI_LIVE_NEW_SESSION_TTL_SECONDS: int = Field(
        default=60,
        description="Window in seconds for the browser to establish the new Live session",
    )

    # Anonymous Session Configuration
    ANONYMOUS_SESSION_TTL_HOURS: int = Field(default=720, description="Session lifespan in hours (default 30 days)")
    DAILY_TOKEN_LIMIT: int = Field(default=200000, description="Daily anonymous token allowance")

    # Supabase Auth Configuration
    SUPABASE_URL: str = Field(
        default="https://vxaupjnubimtqcuittbv.supabase.co",
        description="Supabase project base URL",
    )
    SUPABASE_JWT_SECRET: str = Field(
        default="",
        description="Supabase JWT secret for HMAC validation if HS256 is configured",
    )
    SUPABASE_JWT_ALGORITHM: str = Field(
        default="ES256",
        description="Expected Supabase JWT signing algorithm (ES256, RS256, or HS256)",
    )
    SUPABASE_JWKS_URL: str = Field(
        default="",
        description="Optional explicit JWKS URL override (default: {SUPABASE_URL}/auth/v1/.well-known/jwks.json)",
    )


settings = Settings()

