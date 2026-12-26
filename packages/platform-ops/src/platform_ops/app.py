"""Puts the pieces together for the API process and the worker process."""

from common_utils.db import make_engine
from common_utils.logs import setup_logging
from common_utils.tracing import setup_tracing
from common_utils.web import install
from fastapi import FastAPI

from platform_ops import analytics, governance, notifications, search
from platform_ops.api import Context, mount
from platform_ops.ports import CorePlatform, load_core
from platform_ops.settings import PlatformSettings, get_settings
from platform_ops.worker import Consumer


def start_observability(settings: PlatformSettings, service: str) -> None:
    setup_logging(service, settings.log_level)
    setup_tracing(service, settings.app_env, settings.otlp_endpoint)


def pseudonymizer(settings: PlatformSettings) -> analytics.Pseudonymizer:
    return analytics.Pseudonymizer(settings.analytics_pseudonym_key.get_secret_value().encode())


def build_consumers(settings: PlatformSettings, core: CorePlatform) -> dict[str, Consumer]:
    consumers = [
        search.consumer(core),
        notifications.notifier(core),
        analytics.consumer(pseudonymizer(settings)),
        governance.consumer(pseudonymizer(settings)),
    ]
    if settings.smtp_host:
        sender = notifications.SmtpSender(
            settings.smtp_host,
            settings.smtp_port,
            settings.smtp_username,
            settings.smtp_password.get_secret_value() if settings.smtp_password else None,
            settings.smtp_starttls,
        )
        consumers.append(
            notifications.email_sender(core, sender, sent_from=settings.email_from, base_url=settings.public_base_url)
        )
    # The core platform may bring consumers of its own, for example to carry out moderation decisions.
    consumers += getattr(core, "consumers", list)()
    return {c.name: c for c in consumers}


def create_app() -> FastAPI:
    """A standalone API with only this module's routes, for use until Person 1's app mounts them."""
    settings = get_settings()
    start_observability(settings, "platform-ops-api")
    app = FastAPI(title="Startup platform operations", version="1")
    install(app)
    engine = make_engine(settings.database_url.get_secret_value())
    mount(app, Context(engine, load_core(settings.core_adapter), pseudonymizer(settings), settings.search_ranking))
    return app
