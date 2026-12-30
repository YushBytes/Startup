from ai_intelligence import models as ai_models  # noqa: F401
from alembic import context
from artifact_processing import models as artifact_models  # noqa: F401
from common_utils.config import get_settings
from common_utils.db import Base, make_engine

# Import every module that defines tables, so autogenerate and the drift check can see them.
from core_api import models as core_models  # noqa: F401
from platform_ops import models  # noqa: F401


def run() -> None:
    engine = make_engine(get_settings().database_url.get_secret_value())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    run()
