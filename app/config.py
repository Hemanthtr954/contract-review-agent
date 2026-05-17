from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_env: str = "development"
    secret_key: str = "dev-secret-key"

    openai_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.0

    confidence_threshold: float = 0.75
    max_stage_retries: int = 3

    database_url: str = "sqlite+aiosqlite:///./agent_framework.db"

    class Config:
        env_file = ".env"
        case_sensitive = False


settings = Settings()
