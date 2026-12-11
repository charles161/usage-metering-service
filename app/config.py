from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables."""

    admin_database_url: str
    app_database_url: str

    app_pool_min_size: int = 2
    app_pool_max_size: int = 10
    admin_pool_max_size: int = 2

    # Events are accepted for [now - retention_days, now + max_future_skew_seconds]; weekly
    # partitions are kept in place for that window plus partition_lookahead_days.
    retention_days: int = 90
    max_future_skew_seconds: int = 3600
    partition_lookahead_days: int = 14

    partition_check_interval_seconds: float = 3600.0

    compactor_enabled: bool = True
    compactor_interval_seconds: float = 2.0
    compactor_batch_size: int = 10_000

    api_key_cache_ttl_seconds: float = 60.0
    api_key_cache_max_size: int = 10_000

    demo_tenants: int = 0
