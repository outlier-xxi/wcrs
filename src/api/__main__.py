"""Local entrypoint for running the FastAPI service with Granian."""

from granian import Granian
from granian.constants import Interfaces

from src.common.settings import Settings


def main() -> None:
    """Start the FastAPI service with a single Granian ASGI worker."""
    settings = Settings()
    Granian(
        "src.api.app:create_app",
        address=settings.api_host,
        port=settings.api_port,
        interface=Interfaces.ASGI,
        workers=1,
        factory=True,
        log_access=False,
    ).serve()


if __name__ == "__main__":
    main()
