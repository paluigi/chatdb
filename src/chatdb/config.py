"""Settings loaded from environment variables (and an optional .env file).

Three layers, each usable on its own: the metadata tools read the first two
without any LLM configuration, the web app needs all three.
"""

from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsError

_ENV_CONFIG = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


class MetadataDirSettings(BaseSettings):
    """Where the curated metadata files live."""

    metadata_dir: Path = Path("./metadata")

    model_config = _ENV_CONFIG


class DatabaseSettings(MetadataDirSettings):
    """The target database: enough to introspect it or to validate SQL, no LLM needed."""

    database_url: str

    @property
    def dialect(self) -> str:
        """SQLAlchemy URL scheme normalized to the sqlglot dialect name."""
        scheme = self.database_url.split("://", 1)[0].lower()
        if scheme.startswith("postgresql"):
            return "postgres"
        if scheme.startswith("mysql"):
            return "mysql"
        if scheme.startswith("sqlite"):
            return "sqlite"
        raise SettingsError(
            f"Unsupported DATABASE_URL scheme {scheme!r}; "
            "expected postgresql+psycopg://, mysql+pymysql:// or sqlite:///"
        )


class Settings(DatabaseSettings):
    """All runtime configuration, per spec section 3."""

    llm_base_url: str
    llm_api_key: str
    llm_model: str

    send_data_to_llm: bool = False
    max_returned_rows: int = 5000
    preview_rows: int = 25
    max_retries: int = 5
    app_state_dir: Path = Path("./data")

    @model_validator(mode="after")
    def _validate_bounds(self) -> "Settings":
        if self.max_returned_rows < 1:
            raise SettingsError("MAX_RETURNED_ROWS must be >= 1")
        if self.preview_rows < 1:
            raise SettingsError("PREVIEW_ROWS must be >= 1")
        if self.max_retries < 1:
            raise SettingsError("MAX_RETRIES must be >= 1")
        return self
