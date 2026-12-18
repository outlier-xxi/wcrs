"""Local entrypoint for running the drift monitor service with Granian."""

from granian import Granian
from granian.constants import Interfaces

from src.common.settings import MonitorSettings


def main() -> None:
    """Start the drift monitor service with a single Granian ASGI worker."""
    settings = MonitorSettings()
    Granian(
        "src.monitoring.app:create_monitor_app",
        address=settings.monitor_host,
        port=settings.monitor_port,
        interface=Interfaces.ASGI,
        workers=1,
        factory=True,
        log_access=False,
    ).serve()


if __name__ == "__main__":
    main()
