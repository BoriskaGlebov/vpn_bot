import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from loguru import logger

from bot.app_error.api_error import APIClientConnectionError, APIClientHTTPError
from bot.integrations.api_client import APIClient
from bot.vpn.utils.remnawave.exceptions import (
    RemnawaveAuthError,
    RemnawaveError,
    RemnawaveInvalidExpiryError,
    RemnawaveRequestError,
    RemnawaveUserNotFoundError,
)
from bot.vpn.utils.remnawave.schemas import (
    RemnawaveUserCreate,
    RemnawaveUserEnvelope,
    RemnawaveUserResponse,
    RemnawaveUserUpdate,
)


class RemnawaveAdapter:
    """Адаптер для взаимодействия с панелью Remnawave.

    Инкапсулирует HTTP-взаимодействие с API панели (авторизация по
    постоянному Bearer-токену, без cookie-сессии) и предоставляет
    высокоуровневые операции управления пользователями.

    Пользователь на панели идентифицируется числовым `id` — начиная с
    v3.x панели у пользователей нет поля `uuid` (см. `UsersSchema` в
    `remnawave/backend`), только `id`/`shortUuid`.

    Attributes
        api_client: HTTP-клиент для работы с API панели.
        squads: Наборы squad-идентификаторов панели по ключу уровня подписки.
        tier_map: Соответствие значения подписки (`sub_type`) ключу в `squads`.
        prefix: Базовый префикс API панели (например, "/api").

    """

    UNLIMITED_EXPIRE_AT = datetime(2099, 12, 31, tzinfo=UTC)

    # Сколько PATCH-ов к панели держим одновременно при продлении. Продление
    # линейно по числу конфигов пользователя (капа на них пока нет, см. #426)
    # и идёт в обработчике платёжного вебхука — последовательный цикл там
    # копил задержку. Лимит, а не безлимитный gather: панель за
    # reverse-proxy, заливать её пачкой запросов на каждую оплату незачем.
    EXPIRY_UPDATE_CONCURRENCY = 5

    def __init__(
        self,
        api_client: APIClient,
        token: str,
        squads: dict[str, list[UUID]],
        tier_map: dict[str, str],
        prefix: str = "/api",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        """Инициализирует адаптер Remnawave.

        Args:
            api_client: HTTP-клиент для взаимодействия с API панели.
            token: Bearer-токен для авторизации запросов.
            squads: Наборы squad-идентификаторов панели по ключу уровня
                подписки.
            tier_map: Соответствие значения подписки (`sub_type`) ключу
                в `squads`.
            prefix: Префикс API панели.
            extra_headers: Дополнительные заголовки, добавляемые к каждому
                запросу вместе с `Authorization`. Нужны, когда перед
                панелью стоит forward-auth reverse-proxy (TinyAuth и
                подобные) — такой proxy перехватывает запрос и уводит на
                страницу логина раньше, чем Bearer-токен Remnawave успевает
                сработать, если не передать его собственный байпас-заголовок
                (например, `X-Api-Key`).

        """
        self.api_client = api_client
        self._token = token
        self.squads = squads
        self.tier_map = tier_map
        self.prefix = prefix
        self._extra_headers = extra_headers or {}

    def _squads_for_tier(self, sub_type: str) -> list[UUID]:
        """Возвращает squad-идентификаторы, соответствующие уровню подписки.

        Args:
            sub_type: Значение уровня подписки (ключ в `tier_map`).

        Returns
            list[UUID]: Squad-идентификаторы панели для этого уровня.

        Raises
            RemnawaveError: Если `sub_type` не замаплен в `tier_map`, либо
                `tier_map` ссылается на отсутствующий в `squads` ключ.

        """
        group = self.tier_map.get(sub_type)
        if group is None or group not in self.squads:
            raise RemnawaveError(
                message=f"Неизвестный уровень подписки Remnawave: {sub_type}",
                details={"sub_type": sub_type},
            )
        return self.squads[group]

    async def _request(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], int]:
        """Выполняет запрос к панели с Bearer-авторизацией и обработкой ошибок.

        Args:
            method: HTTP метод ("GET"/"POST"/"PATCH"/"DELETE").
            path: Путь запроса (с учётом `prefix`).

        Returns
            tuple[dict[str, Any], int]: Тело ответа и HTTP статус-код.

        Raises
            RemnawaveAuthError: Панель отклонила Bearer-токен (401/403).
            RemnawaveUserNotFoundError: Пользователь не найден (404).
            RemnawaveRequestError: Прочая ошибка HTTP или соединения.

        """
        headers = {
            **self._extra_headers,
            **kwargs.pop("headers", {}),
            "Authorization": f"Bearer {self._token}",
        }
        call = getattr(self.api_client, method.lower())
        try:
            return await call(path, headers=headers, **kwargs)
        except APIClientHTTPError as exc:
            if exc.status_code in (401, 403):
                raise RemnawaveAuthError(reason=exc.error.message) from exc
            if exc.status_code == 404:
                raise RemnawaveUserNotFoundError(
                    identifier=path.rsplit("/", 1)[-1]
                ) from exc
            raise RemnawaveRequestError(
                action=f"{method} {path}",
                reason=exc.error.message,
                status_code=exc.status_code,
            ) from exc
        except APIClientConnectionError as exc:
            raise RemnawaveRequestError(
                action=f"{method} {path}", reason=str(exc), status_code=502
            ) from exc

    async def _create_user(self, payload: RemnawaveUserCreate) -> RemnawaveUserResponse:
        """Создаёт пользователя на панели.

        Args:
            payload: Тело запроса `POST /users`.

        Returns
            RemnawaveUserResponse: Созданный пользователь.

        """
        data, _ = await self._request(
            "POST",
            f"{self.prefix}/users",
            json=payload.model_dump(mode="json", by_alias=True),
        )
        return RemnawaveUserEnvelope.model_validate(data).response

    async def _patch_user(self, payload: RemnawaveUserUpdate) -> RemnawaveUserResponse:
        """Обновляет пользователя на панели.

        Args:
            payload: Тело запроса `PATCH /users` — поля, равные `None`,
                в запрос не попадают (не трогают текущее значение на панели).

        Returns
            RemnawaveUserResponse: Обновлённый пользователь.

        """
        data, _ = await self._request(
            "PATCH",
            f"{self.prefix}/users",
            json=payload.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
        return RemnawaveUserEnvelope.model_validate(data).response

    async def add_new_config(
        self,
        tg_id: int,
        expires_at: datetime | None,
        sub_type: str,
        device_limit: int,
    ) -> tuple[dict[str, list[str]], str]:
        """Создаёт нового пользователя на панели Remnawave.

        Один клик пользователя по кнопке «VPN Pro» = один новый пользователь
        на панели = одна строка `VPNConfig` в БД = один subscription URL,
        привязанный к `device_limit` устройствам через HWID. Поиск уже
        существующего пользователя по `telegramId` не производится — для
        одного Telegram-пользователя на панели может быть сколько угодно
        записей (по числу его кликов). Количество конфигов слотовым лимитом
        не ограничивается, а устройства капит сама панель (`hwidDeviceLimit`),
        не адаптер.

        Username генерируется уникальным (`u{tg_id}_{uuid4[:8]}`), чтобы
        панель не отклонила повторный `POST` конфликтом по `username`.

        Args:
            tg_id: Telegram ID пользователя.
            expires_at: Момент окончания действия доступа. `None` —
                бессрочный доступ (`UNLIMITED_EXPIRE_AT`).
            sub_type: Уровень подписки — определяет squad'ы (см. `tier_map`).
            device_limit: Лимит устройств (HWID) на эту конкретную выдачу.

        Returns
            tuple: ({"remnawave": [id пользователя]}, ссылка на подписку).

        Raises
            RemnawaveInvalidExpiryError: Если `expires_at` не в будущем.
            RemnawaveError: Если `sub_type` не замаплен в `tier_map`.
            RemnawaveAuthError: Панель отклонила Bearer-токен.
            RemnawaveRequestError: Прочая ошибка панели.

        """
        expire_at = expires_at if expires_at is not None else self.UNLIMITED_EXPIRE_AT
        now = datetime.now(expire_at.tzinfo)
        if expire_at <= now:
            raise RemnawaveInvalidExpiryError(expires_at=expire_at)

        squads = self._squads_for_tier(sub_type)
        username = f"u{tg_id}_{uuid4().hex[:8]}"
        logger.info(
            "Создание пользователя Remnawave tg_id={} username={} до {}",
            tg_id,
            username,
            expire_at,
        )

        user = await self._create_user(
            RemnawaveUserCreate(
                username=username,
                telegram_id=tg_id,
                expire_at=expire_at,
                hwid_device_limit=device_limit,
                active_internal_squads=squads,
                tag=sub_type.upper(),
            )
        )

        logger.info("Доступ Remnawave выдан tg_id={} id={}", tg_id, user.id)
        return {"remnawave": [str(user.id)]}, user.subscription_url

    async def extend_config(
        self,
        config_ids: list[str],
        expires_at: datetime,
    ) -> list[str]:
        """Продлевает срок действия уже существующих конфигураций.

        Args:
            config_ids: Числовые id пользователей панели, которых нужно
                продлить (в виде строк).
            expires_at: Новый момент окончания действия.

        Returns
            list[str]: `config_id`, которые реально были найдены и продлены.

        Raises
            RemnawaveInvalidExpiryError: Если `expires_at` не в будущем.

        """
        now = datetime.now(expires_at.tzinfo)
        if expires_at <= now:
            raise RemnawaveInvalidExpiryError(expires_at=expires_at)

        return await self._set_users_expiry(config_ids, expires_at)

    async def set_unlimited_config(self, config_ids: list[str]) -> list[str]:
        """Снимает срок действия у уже существующих конфигураций.

        Args:
            config_ids: Числовые id пользователей панели (в виде строк).

        Returns
            list[str]: `config_id`, которые реально были найдены и обновлены.

        """
        return await self._set_users_expiry(config_ids, self.UNLIMITED_EXPIRE_AT)

    @staticmethod
    def _panel_id(config_id: str) -> int:
        """Разбирает `config_id` в числовой `id` пользователя панели.

        Args:
            config_id: Значение из `VPNConfig.config_ids`.

        Returns
            int: Идентификатор пользователя на панели.

        Raises
            RemnawaveError: Если значение не число. Без этого нечисловой
                `config_id` в БД давал `ValueError` мимо обработчиков
                панельных ошибок (#431).

        """
        try:
            return int(config_id)
        except (TypeError, ValueError) as exc:
            raise RemnawaveError(
                message=f"Некорректный id пользователя панели: {config_id!r}",
                details={"config_id": config_id},
            ) from exc

    async def _set_users_expiry(
        self, config_ids: list[str], expire_at: datetime
    ) -> list[str]:
        """Проставляет `expireAt` пользователям панели по их `config_id`.

        Общая часть `extend_config` и `set_unlimited_config`, различающихся
        только значением `expireAt`.

        Запрос на конфиг один, а не два: раньше перед `PATCH` шёл `GET`,
        чтобы убедиться в существовании пользователя и взять его `id` — но
        `id` и есть `config_id`, а отсутствие пользователя `PATCH` сообщает
        сам (404 → `RemnawaveUserNotFoundError`), см. #431. Обновления идут
        параллельно с лимитом `EXPIRY_UPDATE_CONCURRENCY`.

        Батч-эндпоинт панели (`POST /api/users/bulk/update`) сознательно не
        используется: он отвечает агрегированно и выполняется в фоне, то есть
        «какие именно конфиги обновились» и «пользователя на панели нет —
        пропускаем» из ответа уже не узнать, а в платёжном пути молчаливое
        «ок» хуже честного пропуска.

        Args:
            config_ids: Числовые id пользователей панели (в виде строк).
            expire_at: Новый момент окончания действия.

        Returns
            list[str]: `config_id`, которые реально были обновлены.

        Raises
            RemnawaveError: Первая ошибка панели, если хотя бы одно
                обновление не удалось (остальные к этому моменту уже
                завершены — частичное обновление было и при
                последовательном цикле).

        """
        semaphore = asyncio.Semaphore(self.EXPIRY_UPDATE_CONCURRENCY)

        async def update_one(config_id: str) -> str | None:
            async with semaphore:
                try:
                    await self._patch_user(
                        RemnawaveUserUpdate(
                            id=self._panel_id(config_id), expire_at=expire_at
                        )
                    )
                except RemnawaveUserNotFoundError:
                    return None
            return config_id

        results = await asyncio.gather(
            *(update_one(config_id) for config_id in config_ids),
            return_exceptions=True,
        )

        updated = [result for result in results if isinstance(result, str)]
        failures = [result for result in results if isinstance(result, BaseException)]

        logger.info(
            "Обновлён expireAt для {} из {} конфигураций Remnawave ({})",
            len(updated),
            len(config_ids),
            updated,
        )

        if failures:
            raise failures[0]
        return updated

    async def set_tier(self, config_id: str, sub_type: str) -> None:
        """Переключает пользователя на squad'ы другого уровня подписки и метку.

        Вместе со squad'ами обновляет `tag` (`sub_type` в верхнем регистре),
        чтобы метка в админке панели не разошлась с реальным уровнем.

        Args:
            config_id: Числовой id пользователя на панели (в виде строки).
            sub_type: Новый уровень подписки (см. `tier_map`).

        Raises
            RemnawaveError: Если `sub_type` не замаплен в `tier_map`.
            RemnawaveUserNotFoundError: Если пользователь не найден на панели.

        """
        squads = self._squads_for_tier(sub_type)
        await self._patch_user(
            RemnawaveUserUpdate(
                id=self._panel_id(config_id),
                active_internal_squads=squads,
                tag=sub_type.upper(),
            )
        )

    async def delete_config(self, config_id: str) -> bool:
        """Удаляет пользователя с панели.

        Args:
            config_id: Числовой id пользователя на панели (в виде строки).

        Returns
            bool: `True`, если пользователь был найден и удалён. `False`,
                если пользователь уже отсутствует на панели.

        """
        try:
            await self._request("DELETE", f"{self.prefix}/users/{config_id}")
        except RemnawaveUserNotFoundError:
            return False
        return True

    def __repr__(self) -> str:
        """Строковое представление экземпляра класса (без токена)."""
        return f"RemnawaveAdapter(prefix={self.prefix}, squads={list(self.squads)})"
