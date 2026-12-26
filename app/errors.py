"""One error format for the whole API:

    {"error": {"code": "not_found", "message": "Order not found"}}

Validation errors also carry "details", a list of the bad fields.
"""
import logging
from http import HTTPStatus

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)


class AppError(Exception):
    """Raise this anywhere in our code to return a clean error."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def error_response(status, code, message, details=None, headers=None):
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return JSONResponse({"error": error}, status_code=status, headers=headers)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException):
        # Raised by the framework, e.g. unknown URL (404) or wrong method (405).
        code = HTTPStatus(exc.status_code).name.lower()
        return error_response(
            exc.status_code, code, str(exc.detail), headers=exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        details = [
            {"field": ".".join(str(part) for part in e["loc"]), "message": e["msg"]}
            for e in exc.errors()
        ]
        return error_response(422, "validation_error", "Invalid request", details)

    @app.exception_handler(psycopg.DataError)
    async def handle_bad_value(request: Request, exc: psycopg.DataError):
        # A value PostgreSQL cannot store, e.g. text with a zero byte in it.
        return error_response(422, "validation_error", "The request contains an invalid value")

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception):
        # Log the real reason, but never show internals to the caller.
        log.error("Unhandled error on %s", request.url.path, exc_info=exc)
        return error_response(500, "internal_error", "Something went wrong")
