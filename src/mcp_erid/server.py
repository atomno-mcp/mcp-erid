"""FastMCP entrypoint для atomno-mcp-erid.

verify_erid — только формат токена, не реестр ЕРИР.
lookup_erid — кабинет ОРД клиента (сейчас описан обмен ОРД VK).
Разбор страницы и пакетная проверка ещё не подключены.
Справочно, не юридическое заключение.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import logging
import os
from typing import Annotated, Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .client import EridClient
from .config import DEFAULT_VK_BASE, Settings
from .errors import (
    AuthError,
    BackendError,
    EridError,
    NotFoundInCabinet,
    SourceUnavailable,
)
from .explain import explain_topic
from .formatcheck import format_result
from .ord_vk import OrdVkClient

logger = logging.getLogger("mcp_erid")

_SUPPORTED_TRANSPORTS = ("stdio", "http", "sse", "streamable-http")
_DEFAULT_TRANSPORT = "stdio"
_DEFAULT_HTTP_HOST = "127.0.0.1"
_DEFAULT_HTTP_PORT = 8000
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

DISCLAIMER = (
    "Справочно, не является юридическим заключением. Ответственность за "
    "корректность маркировки рекламы по 38-ФЗ несёт рекламодатель/"
    "рекламораспространитель, а не данный инструмент (роль — «читалка/"
    "валидатор»). Проверка ведётся только по публично доступным данным; полная "
    "база ЕРИР закрыта (доступ у РКН/ФАС) и не проверяется. Не аффилировано с "
    "ЕРИР, ОРД, РКН или ФАС."
)

mcp: FastMCP = FastMCP(
    name="atomno-mcp-erid",
    instructions=(
        "Для проверки формата токена erid или erid из рекламной ссылки используйте verify_erid. "
        "Для поиска креатива по erid в кабинете клиента используйте lookup_erid "
        "с настроенным токеном ОРД VK. Результат ограничен этим кабинетом, "
        "общий ЕРИР недоступен. Для общей справки используйте "
        "explain_marking_requirement. Аудит страницы, чек-лист 38-ФЗ и "
        "пакетный аудит возвращают ready=false и error=not_implemented."
    ),
)

LOCAL_READ = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
CABINET_READ = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)

_client: EridClient | None = None
_client_lock = asyncio.Lock()
_settings = Settings.from_env()


async def _get_client() -> EridClient:
    global _client
    if _client is not None:
        return _client
    async with _client_lock:
        if _client is None:
            _client = EridClient(_settings)
            atexit.register(_close_client_atexit)
    assert _client is not None
    return _client


def _close_client_atexit() -> None:
    if _client is None:
        return
    try:
        asyncio.run(_client.aclose())
    except RuntimeError:
        pass


def _with_disclaimer(payload: dict[str, Any]) -> dict[str, Any]:
    payload.setdefault("disclaimer", DISCLAIMER)
    return payload


def _no_ord_hint() -> dict[str, Any]:
    return _with_disclaimer(
        {
            "ready": False,
            "error": "source_not_configured",
            "found": None,
            "message_ru": (
                "Поиск в кабинете ОРД не настроен. Задайте MCP_ERID_ORD_TOKEN "
                "(ключ из кабинета оператора) и MCP_ERID_ORD_PROVIDER=vk. "
                "Ключ берётся в кабинете ОРД VK: «Ключи доступа к API». "
                "Своего доступа к ЕРИР у нас нет и не будет; на живом ключе "
                "клиента обмен не проверяли. Проверка формата — verify_erid, "
                "без ключа. Наше размещение — отдельная услуга (MCP_ERID_API_KEY)."
            ),
            "source": "ОРД клиента",
        }
    )


def _yandex_spec_closed() -> dict[str, Any]:
    return _with_disclaimer(
        {
            "ready": False,
            "error": "spec_closed",
            "found": None,
            "message_ru": (
                "Для ОРД Яндекса в открытой справке есть подключение и токен, "
                "но устойчивого описания метода «найти креатив по erid» "
                "недостаточно. Запрос не выдумываем. Сейчас по ключу работает "
                "только ОРД VK (GET /v2/creative/by_erid/{erid})."
            ),
            "source": "ОРД Яндекса",
        }
    )


async def _hosted_call(name: str, coro_factory) -> dict[str, Any]:
    if not _settings.has_token:
        return _with_disclaimer(
            {
                "ready": False,
                "error": "source_not_configured",
                "message_ru": (
                    "Пакетная проверка на нашем размещении не настроена "
                    "(MCP_ERID_API_KEY). Разбор страницы сам по себе ещё не подключён."
                ),
                "source": "наше размещение atomno-mcp",
            }
        )
    try:
        result = await coro_factory()
        return _with_disclaimer(result)
    except BackendError as exc:
        if exc.status_code in (401, 403):
            return _with_disclaimer(
                {
                    "ready": False,
                    "error": "invalid_credentials",
                    "message_ru": (
                        "Ключ нашего размещения (MCP_ERID_API_KEY) не принят. "
                        "Это не ответ «размещений не найдено»."
                    ),
                    "source": "наше размещение atomno-mcp",
                }
            )
        logger.warning("%s backend %s: %s", name, exc.status_code, exc.detail)
        return _with_disclaimer(
            {
                "error": "backend_error",
                "status": exc.status_code,
                "message": exc.detail,
            }
        )
    except EridError as exc:
        logger.warning("%s failed: %s", name, exc)
        return _with_disclaimer({"error": "unavailable", "message": str(exc)})


async def _call(fn) -> dict[str, Any]:
    client = await _get_client()
    return await fn(client)


@mcp.tool(annotations=LOCAL_READ)
async def verify_erid(
    erid: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Токен erid, строка «erid: 2Vfnxxxxxx» или ссылка HTTP(S) "
                "с однозначным непустым параметром erid."
            ),
        ),
    ],
) -> dict[str, Any]:
    """Проверить формат erid без ключа, в том числе из рекламной ссылки.

    Возвращает извлечённый токен erid, valid_format и format_hint_ru. Из ссылки
    берёт только параметр erid до знака # и не открывает саму ссылку. Если
    параметр отсутствует, пуст или указан с разными значениями, попросит
    уточнить токен. Поле found остаётся unknown. Для поиска креатива по токену
    в кабинете ОРД VK используйте lookup_erid.
    """
    return _with_disclaimer(format_result(erid))


@mcp.tool(annotations=CABINET_READ)
async def lookup_erid(
    erid: Annotated[
        str,
        Field(min_length=1, description="Точный токен erid для поиска в настроенном кабинете ОРД VK."),
    ],
) -> dict[str, Any]:
    """Найти креатив по точному erid в кабинете ОРД VK клиента.

    Требуется MCP_ERID_ORD_TOKEN. При совпадении creative содержит доступные
    поля креатива. При ready=true и found=false совпадений в этом кабинете нет.
    ready=false и found=null означают проблему доступа или источника, например
    invalid_credentials, source_unavailable или spec_closed для ОРД Яндекса.
    Для проверки написания erid без кабинета используйте verify_erid.
    """
    if not _settings.has_ord:
        return _no_ord_hint()
    provider = _settings.ord_provider or "vk"
    if provider == "yandex":
        return _yandex_spec_closed()
    if provider != "vk":
        return _with_disclaimer(
            {
                "ready": False,
                "error": "source_not_configured",
                "found": None,
                "message_ru": (
                    f"Оператор «{provider}» не реализован. "
                    "Задайте MCP_ERID_ORD_PROVIDER=vk — для него есть "
                    "официальный метод GET /v2/creative/by_erid/{{erid}}."
                ),
                "source": "ОРД клиента",
            }
        )
    client = OrdVkClient(
        token=_settings.ord_token or "",
        base_url=_settings.ord_base_url or DEFAULT_VK_BASE,
        timeout=_settings.timeout,
    )
    try:
        return _with_disclaimer(await client.get_by_erid(erid))
    except AuthError as exc:
        return _with_disclaimer(
            {
                "ready": False,
                "error": "invalid_credentials",
                "found": None,
                "message_ru": str(exc),
                "source": "ОРД VK",
            }
        )
    except NotFoundInCabinet as exc:
        return _with_disclaimer(
            {
                "ready": True,
                "error": None,
                "found": False,
                "erid": erid.strip(),
                "scope": "ord_cabinet",
                "message_ru": str(exc),
                "source": "ОРД VK",
            }
        )
    except SourceUnavailable as exc:
        return _with_disclaimer(
            {
                "ready": False,
                "error": "source_unavailable",
                "found": None,
                "message_ru": str(exc),
                "source": "ОРД VK",
            }
        )
    except EridError as exc:
        return _with_disclaimer(
            {
                "ready": False,
                "error": "upstream_error",
                "found": None,
                "message_ru": str(exc),
                "source": "ОРД VK",
            }
        )
    finally:
        await client.aclose()


@mcp.tool(annotations=LOCAL_READ)
async def audit_ad_page(
    url: Annotated[
        str,
        Field(min_length=1, description="URL одной страницы или рекламного поста для предполагаемого аудита."),
    ],
) -> dict[str, Any]:
    """Запросить аудит маркировки одной страницы или поста по URL.

    Разбор страниц отключён. Инструмент не открывает URL и возвращает ready=false
    с error=not_implemented. Если erid уже известен, отдельно проверьте его
    формат через verify_erid или найдите креатив через lookup_erid.
    """
    del url
    return _with_disclaimer(
        {
            "ready": False,
            "error": "not_implemented",
            "message_ru": (
                "Разбор рекламной страницы не подключён. "
                "Это не ответ «на странице нет маркировки»."
            ),
            "source": "разбор страницы",
        }
    )


@mcp.tool(annotations=LOCAL_READ)
async def check_compliance_38fz(
    has_ad_label: Annotated[
        bool | None,
        Field(default=None, description="Наблюдаемая пометка «Реклама»: true, false или null при неизвестном статусе."),
    ] = None,
    has_advertiser_info: Annotated[
        bool | None,
        Field(default=None, description="Замечены ли наименование или ИНН рекламодателя; null, если неизвестно."),
    ] = None,
    erid: Annotated[
        str | None,
        Field(default=None, description="Токен erid, замеченный на размещении, если известен."),
    ] = None,
    url: Annotated[
        str | None,
        Field(default=None, description="URL одного размещения как необязательный контекст."),
    ] = None,
) -> dict[str, Any]:
    """Запросить оценку признаков маркировки конкретного размещения по 38-ФЗ.

    В этой версии чек-лист отключён: поля с пометкой, сведениями о рекламодателе,
    erid и URL не оцениваются. Результат ready=false с error=not_implemented
    не даёт вердикта о соблюдении требований. Для общей справки используйте
    explain_marking_requirement, для формата известного токена — verify_erid.
    """
    del has_ad_label, has_advertiser_info, erid, url
    return _with_disclaimer(
        {
            "ready": False,
            "error": "not_implemented",
            "message_ru": (
                "Чек-лист 38-ФЗ по живой странице не подключён. "
                "Это не юридическое заключение и не «нарушений нет»."
            ),
            "source": "38-ФЗ чек-лист",
        }
    )


@mcp.tool(annotations=LOCAL_READ)
async def explain_marking_requirement(
    topic: Annotated[
        str,
        Field(min_length=1, description="Ключ темы: erid, ord, erir, responsibility, deadlines или fines."),
    ],
) -> dict[str, Any]:
    """Получить краткую русскоязычную справку о маркировке по одной теме.

    Укажите ключ темы и прочитайте summary_ru. Для неизвестной темы это поле
    перечисляет допустимые ключи. Для формата конкретного erid используйте
    verify_erid, для поиска креатива в кабинете клиента — lookup_erid.
    """
    return _with_disclaimer(explain_topic(topic))


@mcp.tool(annotations=LOCAL_READ)
async def audit_batch(
    urls: Annotated[
        list[str],
        Field(min_length=1, max_length=100, description="Список от 1 до 100 URL страниц или рекламных постов."),
    ],
) -> dict[str, Any]:
    """Запросить аудит маркировки для списка до 100 URL размещений.

    Пакетный аудит отключён. Инструмент не открывает страницы и возвращает один
    статус ready=false с error=not_implemented. Для уже известных токенов erid
    отдельная проверка формата доступна через verify_erid.
    """
    del urls
    return _with_disclaimer(
        {
            "ready": False,
            "error": "not_implemented",
            "message_ru": (
                "Пакетная проверка размещений не подключена. "
                "Это не ответ «нарушений не найдено»."
            ),
            "source": "пакетный аудит",
        }
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atomno-mcp-erid",
        description=(
            "MCP server: erid format check; ORD cabinet lookup on the client key."
        ),
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"atomno-mcp-erid {__version__}",
        help="Show version and exit.",
    )
    parser.add_argument(
        "--transport",
        "-t",
        choices=_SUPPORTED_TRANSPORTS,
        default=_DEFAULT_TRANSPORT,
        help=f"MCP transport (default: {_DEFAULT_TRANSPORT}).",
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_HTTP_HOST,
        help=f"Host for http transports (default: {_DEFAULT_HTTP_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_HTTP_PORT,
        help=f"Port for http transports (default: {_DEFAULT_HTTP_PORT}).",
    )
    parser.add_argument(
        "--log-level",
        "-l",
        choices=_VALID_LOG_LEVELS,
        default=None,
        help="Logging level; overrides MCP_ERID_LOG_LEVEL (default: INFO).",
    )
    return parser


def _resolve_log_level(cli_value: str | None) -> str:
    if cli_value is not None:
        return cli_value
    env_raw = os.environ.get("MCP_ERID_LOG_LEVEL")
    if env_raw is None:
        return "INFO"
    env_norm = env_raw.strip().upper()
    if env_norm in _VALID_LOG_LEVELS:
        return env_norm
    raise ValueError(
        f"MCP_ERID_LOG_LEVEL={env_raw!r} is invalid. "
        f"Allowed: {', '.join(_VALID_LOG_LEVELS)}."
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        log_level = _resolve_log_level(args.log_level)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover

    logging.basicConfig(level=log_level)
    run_kwargs: dict[str, Any] = {"transport": args.transport}
    if args.transport in ("http", "sse", "streamable-http"):
        run_kwargs["host"] = args.host
        run_kwargs["port"] = args.port
    mcp.run(**run_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
