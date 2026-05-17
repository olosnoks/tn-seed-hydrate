from dataclasses import dataclass
import os


@dataclass
class TNSeedConfig:
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str

    target_url: str
    warmup_url: str

    cn_start: int
    cn_end: int
    cn_chunk_size: int
    max_sessions: int
    delay_min_ms: int
    delay_max_ms: int

    @classmethod
    def from_env(cls) -> "TNSeedConfig":
        return cls(
            db_host=os.getenv("DB_HOST", "postgres"),
            db_port=int(os.getenv("DB_PORT", "5432")),
            db_name=os.getenv("DB_NAME", "businesses"),
            db_user=os.getenv("DB_USER", "admin"),
            db_password=os.getenv("DB_PASSWORD", "changeme"),
            target_url=os.getenv("TN_TARGET_URL"),
            warmup_url=os.getenv("TN_WARMUP_URL"),
            cn_start=int(os.getenv("TN_CN_START", "1")),
            cn_end=int(os.getenv("TN_CN_END", "999999999")),
            cn_chunk_size=int(os.getenv("TN_CN_CHUNK_SIZE", "1000")),
            max_sessions=int(os.getenv("TN_MAX_SESSIONS", "1")),
            delay_min_ms=int(os.getenv("TN_REQUEST_DELAY_MIN_MS", "500")),
            delay_max_ms=int(os.getenv("TN_REQUEST_DELAY_MAX_MS", "2500")),
        )
