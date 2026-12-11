from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables."""

    admin_database_url: str
    app_database_url: str

    app_pool_min_size: int = 2
    app_pool_max_size: int = 10
    admin_pool_max_size: int = 2

    demo_tenants: int = 0
