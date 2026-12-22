from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase

from maxx.config import settings

# Migrations and the readiness check only; everything else uses BlocStore's pool. Two
# connections are enough, and free hosted databases allow few in all.
if settings.database_url.startswith("durable:"):  # on Cloudflare, the object's own SQLite
    from maxx.durable_sqlite import durable_engine

    engine = durable_engine()
else:
    engine = create_engine(
        settings.database_url,
        pool_size=1,
        max_overflow=1,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 3},
    )


class Base(DeclarativeBase):
    pass
