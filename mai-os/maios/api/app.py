"""HTTP API entry point."""

from __future__ import annotations

from fastapi import FastAPI

from maios import __version__


def create_app() -> FastAPI:
    app = FastAPI(title="MAI-OS", version=__version__)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app


app = create_app()
