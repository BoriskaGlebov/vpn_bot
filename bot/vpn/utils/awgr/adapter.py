import asyncio
import time
from datetime import datetime
from typing import Any

import pyotp
from loguru import logger

from bot.app_error.api_error import APIClientConnectionError, APIClientHTTPError
from bot.core.config import AwgrSettings
from bot.integrations.api_client import APIClient
from bot.vpn.utils.awgr.exceptions import (
    AwgrAuthError,
    AwgrClientNotFoundError,
    AwgrError,
    AwgrExitNotFoundError,
    AwgrRequestError,
)
from bot.vpn.utils.awgr.schemas import AwgrClientConfig, AwgrExit

# Ключ сообщения, которым панель отвечает на обращение к несуществующему
# клиенту. Статусом его не распознать: ошибки движка панель отдаёт как 400 с
# текстом (`user_errors` в её `app/panel.py`), а не как 404, поэтому «клиента
# уже нет» отличается от «панель отказала» только по этому ключу.
PANEL_NOT_FOUND = "err.not_found"

# Ключ сообщения панели о неверном/уже использованном коде TOTP.
PANEL_WRONG_CODE = "err.wrong_code"

# Ключ сообщения панели о том, что вход по коду закрыт целиком: её защита от
# подбора срабатывает на всех сразу, а не на конкретный код (см. `_login`).
PANEL_CODE_LOCKED = "err.code_locked"

# «Как у всех» — клиент идёт по общим правилам и балансировщику панели.
OUTBOUND_INHERIT = "inherit"

# Клиент идёт по своим правилам (`rules_mode`) — так задаётся группа
# балансировки «RU авто» для его тарифа.
RULES_CUSTOM = "custom"

# Сколько адресов в списке «весь интернет» (0.0.0.0/0). Правилу панели список
# обязателен (`err.rule_no_lists`), а «весь трафик клиента» выражается именно
# списком со всеми адресами IPv4 — по их числу он и опознаётся среди списков
# панели: имя администратор может поменять, а содержимое — нет.
ALL_TRAFFIC_ADDRESSES = 2**32

# Имя, под которым список «весь интернет» создаётся, если его ещё нет.
ALL_TRAFFIC_LIST_NAME = "RU авто — весь трафик"

# Куда идёт трафик правила, когда не работает ни один выход его группы.
# "block" — отказ: пропустить его мимо выходов значило бы незаметно выдать
# пользователю российский IP самого входа вместо оплаченной страны.
BALANCE_FALLBACK = "block"

# Поля общего правила панели, которые копируются клиенту «RU авто».
# Намеренно без `quota`/`rate_down`/`rate_up`: это лимиты трафика и скорости
# НА ПРАВИЛО, и копия у каждого клиента размножила бы их по числу клиентов.
# `id` тоже не копируется — панель выдаёт правилу клиента свой.
GENERAL_RULE_FIELDS = ("lists", "outbound", "balance", "balance_fb", "dns", "comment")

# Предел правил на клиента (`MAX_RULES` в `app/config.py` панели). Одно место
# занимает собственное правило «весь трафик», остальные — копии общих.
MAX_CLIENT_RULES = 50


class AwgRouterAdapter:
    """Адаптер панели AWG-Router — каскадная выдача конфигов через РФ-вход.

    Инкапсулирует HTTP-взаимодействие с API панели. В отличие от Remnawave,
    постоянного токена у панели нет: `POST /api/login` отдаёт cookie-сессию
    со сроком жизни 4 часа (`SESSION_TTL` в её `app/api/auth.py`). Cookie
    хранит сам `httpx.AsyncClient` внутри `APIClient`, поэтому адаптеру
    достаточно вовремя логиниться заново.

    Повторный логин делается не по часам, а по факту: первый запрос,
    получивший 401, авторизуется и повторяется один раз. Считать возраст
    сессии самостоятельно было бы гаданием — панель могла перезапуститься и
    обнулить сессии раньше срока.

    Все адреса панели живут под её `PANEL_BASE_PATH` (`settings.prefix`),
    включая сам `/api/login`.

    Attributes
        api_client: HTTP-клиент панели (хранит cookie сессии).
        settings: Секция `[awgr]` целиком — единственный источник знания о
            панели и её выходах. Сервис берёт `client_host`, `entry_node` и
            группы тарифов отсюда же, а не из глобального `settings_bot`,
            иначе «адаптер есть» и «настройки есть» пришлось бы проверять
            по отдельности в каждом методе.

    """

    def __init__(self, api_client: APIClient, settings: AwgrSettings) -> None:
        """Инициализирует адаптер панели AWG-Router.

        Args:
            api_client: HTTP-клиент панели. Должен быть выделенным — его
                cookie-jar хранит сессию панели.
            settings: Секция `[awgr]`. Пароль обязателен при
                `enabled=True` — это проверяет сама `AwgrSettings`.

        """
        self.api_client = api_client
        self.settings = settings
        self._totp = (
            pyotp.TOTP(settings.totp_secret.get_secret_value())
            if settings.totp_secret.get_secret_value()
            else None
        )
        self._login_lock = asyncio.Lock()
        # Ссылка из `cascade_exit` (id, имя или интерфейс) -> id выхода.
        self._exit_ids: dict[str, str] = {}
        # Номер текущей сессии: растёт на каждый успешный логин. Нужен, чтобы
        # параллельные запросы, получившие 401 от одной и той же протухшей
        # сессии, логинились один раз, а не по разу каждый.
        self._session_id = 0

    def _url(self, path: str) -> str:
        """Полный путь запроса с учётом секретного префикса панели."""
        return f"{self.settings.prefix}{path}"

    def _code(self) -> str | None:
        """Текущий код TOTP, либо `None`, если 2FA на панели не настроена."""
        return self._totp.now() if self._totp else None

    def _seconds_to_next_code(self) -> float:
        """Сколько ждать до следующего кода TOTP (с запасом в секунду)."""
        step = self._totp.interval if self._totp else 30
        return step - (time.time() % step) + 1

    async def _post_login(self) -> dict[str, Any]:
        """Отправляет пароль и текущий код, возвращает тело ответа панели."""
        payload: dict[str, Any] = {
            "password": self.settings.password.get_secret_value()
        }
        code = self._code()
        if code is not None:
            payload["code"] = code
        data, _ = await self.api_client.post(self._url("/api/login"), json=payload)
        return data

    async def _login(self, seen_session: int) -> None:
        """Авторизуется в панели, если этого ещё не сделал другой запрос.

        Args:
            seen_session: Номер сессии, с которым вызывающий запрос получил
                401. Если к моменту захвата блокировки номер уже другой —
                значит, сессию обновил кто-то другой, и повторный логин
                только обнулил бы её снова.

        Raises
            AwgrAuthError: Панель отвергла пароль/код либо потребовала код,
                а `totp_secret` не задан.
            AwgrRequestError: Прочая ошибка HTTP или соединения.

        """
        async with self._login_lock:
            if self._session_id != seen_session:
                return

            try:
                data = await self._post_login()
            except APIClientHTTPError as exc:
                if PANEL_CODE_LOCKED in exc.error.message:
                    # Не «неверный код», а глобальная защита панели: после
                    # CODE_MAX неудачных кодов за CODE_WINDOW (10 за 10 минут,
                    # её `app/api/auth.py`) вход по коду закрыт ДЛЯ ВСЕХ до
                    # конца окна, включая владельца, и ему уходит уведомление
                    # «смените пароль панели». Повторять бессмысленно и вредно
                    # — каждая попытка продлевает окно.
                    raise AwgrAuthError(
                        reason=(
                            "панель закрыла вход по коду TOTP примерно на 10 минут "
                            "(слишком много неверных кодов, её защита от подбора) "
                            "— каскад не работает до конца окна"
                        )
                    ) from exc
                if self._totp is None or PANEL_WRONG_CODE not in exc.error.message:
                    raise AwgrAuthError(reason=exc.error.message) from exc
                # Панель принимает каждый код TOTP ровно один раз (запоминает
                # последний использованный 30-секундный интервал, см.
                # `totp.check_and_use`). Если бот уже входил в этом интервале
                # — например, перезапустился дважды подряд при деплое — тот же
                # код отвергается, хотя секрет верный. Ждём следующий код и
                # пробуем один раз: иначе выдача конфигов падала бы «неверной
                # авторизацией» на ровном месте.
                wait = self._seconds_to_next_code()
                logger.warning(
                    "Панель не приняла код TOTP (использован в этом интервале) "
                    "— повтор через {:.0f} с",
                    wait,
                )
                await asyncio.sleep(wait)
                try:
                    data = await self._post_login()
                except APIClientHTTPError as retry_exc:
                    raise AwgrAuthError(reason=retry_exc.error.message) from retry_exc
                except APIClientConnectionError as retry_exc:
                    raise AwgrRequestError(
                        action="POST /api/login",
                        reason=str(retry_exc),
                        status_code=502,
                    ) from retry_exc
            except APIClientConnectionError as exc:
                raise AwgrRequestError(
                    action="POST /api/login", reason=str(exc), status_code=502
                ) from exc

            if data.get("need_code"):
                # Панель просит второй фактор, а секрета у нас нет: это не
                # временный отказ, а незаполненная настройка — повторять
                # запрос бессмысленно.
                raise AwgrAuthError(
                    reason="панель требует код TOTP, а awgr.totp_secret не задан"
                )
            if not data.get("ok"):
                raise AwgrAuthError(reason=str(data))

            self._session_id += 1
            logger.debug("Сессия панели AWG-Router получена (#{})", self._session_id)

    async def _request(
        self,
        method: str,
        path: str,
        identifier: str | None = None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], int]:
        """Выполняет запрос к панели, при необходимости переавторизуясь.

        Args:
            method: HTTP-метод ("GET"/"POST"/"PUT"/"DELETE").
            path: Путь запроса без префикса панели (например, "/api/users").
            identifier: Публичный ключ клиента, если запрос адресован
                конкретному клиенту — попадёт в ошибку 404. Вытащить его из
                `path` нельзя: у панели ключ стоит и последним сегментом
                (`/api/limits/{pk}`), и в середине (`/api/users/{pk}/config`).

        Returns
            tuple[dict[str, Any], int]: Тело ответа и HTTP статус-код.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrClientNotFoundError: Клиент не найден (404).
            AwgrRequestError: Прочая ошибка HTTP или соединения.

        """
        call = getattr(self.api_client, method.lower())
        url = self._url(path)
        action = f"{method} {path}"

        for attempt in (1, 2):
            seen_session = self._session_id
            try:
                return await call(url, **kwargs)
            except APIClientHTTPError as exc:
                if exc.status_code == 401 and attempt == 1:
                    # Сессии нет либо она протухла — логинимся и повторяем.
                    await self._login(seen_session)
                    continue
                raise self._map_http_error(exc, action, identifier) from exc
            except APIClientConnectionError as exc:
                raise AwgrRequestError(
                    action=action, reason=str(exc), status_code=502
                ) from exc

        # Недостижимо: обе итерации заканчиваются либо `return`, либо `raise`.
        # Нужно, чтобы mypy видел возврат по всем путям — `for` он завершённым
        # не считает.
        raise AwgrAuthError(reason="панель не приняла сессию после повторного входа")

    async def fetch_state(self) -> dict[str, Any]:
        """Возвращает состояние панели (`GET /api/state`).

        Из него берутся выходы (`upstreams`) и клиенты — сверка настроенных
        `cascade_exit` с реально существующими выходами и диагностика.
        Отдельного «пинга» у панели нет, поэтому этот же запрос служит
        проверкой того, что адрес, префикс и пароль заданы верно.

        Returns
            dict[str, Any]: Тело ответа панели как есть.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        state, _ = await self._request("GET", "/api/state")
        return state

    async def fetch_exits(self) -> list[AwgrExit]:
        """Возвращает выходы панели (`upstreams` из состояния).

        Returns
            list[AwgrExit]: Выходы в том порядке, в котором их отдала панель.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        state = await self.fetch_state()
        exits = [AwgrExit.model_validate(u) for u in state.get("upstreams") or []]
        self._index_exits(exits)
        return exits

    def _index_exits(self, exits: list[AwgrExit]) -> None:
        """Перестраивает кэш «ссылка из конфига -> id выхода»."""
        self._exit_ids = {
            alias.lower(): exit_.id
            for exit_ in exits
            for alias in (exit_.id, exit_.name, exit_.iface)
            if alias
        }

    async def resolve_exit(self, ref: str) -> str:
        """Превращает ссылку на выход из конфига в его идентификатор.

        В `cascade_exit` допустимы три формы: внутренний id (`u1a2b3c`), имя
        выхода из панели ("GERMANY") и имя его интерфейса ("awgr5"). Имя и
        интерфейс — то, что администратор реально видит в панели: id она
        намеренно не показывает. Соответствие кэшируется, при промахе
        перечитывается — выход могли создать уже после старта бота.

        Args:
            ref: Значение `cascade_exit` ноды.

        Returns
            str: Идентификатор выхода (`u<hex>`) для `outbound = up:<id>`.

        Raises
            AwgrExitNotFoundError: Выхода с такой ссылкой на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        key = ref.strip().lower()
        cached = self._exit_ids.get(key)
        if cached is not None:
            return cached

        exits = await self.fetch_exits()
        resolved = self._exit_ids.get(key)
        if resolved is None:
            raise AwgrExitNotFoundError(
                ref=ref, available=[exit_.name or exit_.iface for exit_ in exits]
            )

        logger.debug("Выход панели '{}' -> {}", ref, resolved)
        return resolved

    async def ensure_all_traffic_list(self, state: dict[str, Any] | None = None) -> str:
        """Возвращает id списка «весь интернет» на панели, создавая при нужде.

        Правилу клиента список обязателен (`err.rule_no_lists` в её
        `app/checks.py`), а «весь трафик» выражается ручным списком
        `0.0.0.0/0`. Одного списка хватает на всех: правила клиентов ссылаются
        на один и тот же id.

        Создать его один раз руками нельзя: панель удаляет список, на который
        перестало ссылаться хоть одно правило (`drop_unused_lists`), — удаление
        последнего клиента «RU авто» уносит список с собой. Поэтому наличие
        проверяется запросом перед каждой выдачей: кэшировать id между
        выдачами нечего — он в любом случае требует подтверждения, а
        состояние панели всё равно читается целиком ради самого списка.

        Опознаётся список по числу адресов, а не по имени: имя администратор
        может поменять, а «весь IPv4» — это всегда `2**32` адресов.

        Args:
            state: Уже прочитанное состояние панели. Передаётся, когда
                вызывающий код читает его и ради других полей (общие правила),
                чтобы не ходить за тяжёлым `/api/state` дважды.

        Returns
            str: Идентификатор списка для поля `lists` правила.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения, либо панель не
                вернула id созданного списка.

        """
        if state is None:
            state = await self.fetch_state()
        for entry in state.get("lists") or []:
            if entry.get("addresses") == ALL_TRAFFIC_ADDRESSES:
                return str(entry["id"])

        created, _ = await self._request(
            "POST",
            "/api/lists",
            json={
                "kind": "manual",
                "source": "0.0.0.0/0",
                "name": ALL_TRAFFIC_LIST_NAME,
            },
        )
        list_id = str(created.get("id") or "")
        if not list_id:
            raise AwgrRequestError(
                action="POST /api/lists",
                reason=f"панель не вернула id списка: {created}",
            )

        logger.info("Создан список «весь интернет» на панели: {}", list_id)
        return list_id

    @staticmethod
    def general_rules(state: dict[str, Any]) -> list[dict[str, Any]]:
        """Общие правила маршрутизации панели в виде правил клиента.

        Свои правила клиента (`rules_mode: custom`) общие правила не
        дополняют, а ПОЛНОСТЬЮ ВЫТЕСНЯЮТ: панель берёт либо одни, либо другие
        (`rules = cp["rules"] if rules_mode == "custom"` в её
        `app/engine/routes.py`). Поэтому клиенту «RU авто», у которого своё
        правило балансировки обязано быть, общие правила нужно скопировать —
        иначе он теряет и «российское остаётся в России», и любое точечное
        правило администратора вроде «эти домены только через Болгарию».

        Копия — снимок на момент выдачи: правка общих правил в панели доедет
        до уже выданных конфигов при следующей пересборке группы (оплата →
        `VPNService.sync_awgr_tier`) или при выдаче нового конфига.

        Выключенные правила пропускаются: на маршрутизацию они не влияют
        (панель их тоже отбрасывает), а место в пределе правил занимали бы.

        Args:
            state: Состояние панели (`GET /api/state`).

        Returns
            list[dict[str, Any]]: Правила в том порядке, в котором их
                проверяет панель — порядок несущий, первое совпадение
                выигрывает.

        """
        rules = (state.get("routing") or {}).get("rules") or []
        return [
            {key: rule[key] for key in GENERAL_RULE_FIELDS if rule.get(key)}
            for rule in rules
            if rule.get("enabled", True) and rule.get("lists")
        ]

    @classmethod
    def local_general_rules(cls, state: dict[str, Any]) -> list[dict[str, Any]]:
        """Общие правила, которые НЕ уводят трафик в конкретную страну.

        Это правила с выходом «Напрямую» (трафик уходит с самого РФ-входа) и
        «блок» — они говорят «сюда ходить мимо выхода» или «сюда не ходить»,
        и к выбору страны отношения не имеют. Такие правила нужны конфигу
        локации: «российское остаётся в России» обязано работать и там.

        Правила с выходом `up:<id>` и группы балансировки, наоборот,
        отбрасываются: они означают «этот адресат ходит через такую-то
        страну», а пользователь кнопкой локации уже выбрал страну сам. Иначе
        взявший Польшу получал бы часть трафика через Болгарию — ровно то,
        ради чего он Польшу и выбирал, уезжало бы мимо.

        Выбрать страну для отдельного адресата — смысл режима «RU авто»: там
        страну и так выбирает панель, и точечные правила администратора
        уместны (см. `general_rules`).

        Args:
            state: Состояние панели (`GET /api/state`).

        Returns
            list[dict[str, Any]]: Правила в исходном порядке панели.

        """
        return [
            rule
            for rule in cls.general_rules(state)
            if not rule.get("balance")
            and not str(rule.get("outbound", "")).startswith("up:")
        ]

    # ------------------------------------------------------------- клиенты
    async def add_new_config(
        self,
        *,
        name: str,
        exit_id: str | None = None,
        balance: list[str] | None = None,
        expires_at: datetime | None = None,
        note: str = "",
        host: str = "",
    ) -> str:
        """Заводит клиента на панели и сразу настраивает его маршрут и срок.

        Три запроса подряд: создание клиента, назначение маршрута и
        проставление срока. Если второй или третий не прошёл, клиент
        удаляется — иначе на панели остался бы «ничей» клиент с доступом
        «как у всех» и без срока, то есть бессрочный доступ в обход тарифа.

        Args:
            name: Имя клиента на панели (видно администратору в её списке).
                Длиннее 60 символов панель обрезает сама.
            exit_id: Идентификатор выхода — фиксированная страна (кнопка
                локации). `None` — «как у всех».
            balance: Группа выходов «RU авто»: панель сама распределяет
                клиента между ними и уводит с выхода, который упал. Задана —
                `exit_id` игнорируется.
            expires_at: Момент окончания доступа. `None` — без срока.
            note: Заметка к клиенту на панели (до 120 символов).
            host: Адрес сервера в конфиге этого клиента (домен РФ-входа).
                Пустой — панель подставит свой адрес. Значение обязано быть
                среди её адресов, иначе создание клиента отклоняется.

        Returns
            str: Публичный ключ клиента — его идентификатор во всех
                остальных запросах к панели.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        payload: dict[str, Any] = {"name": name}
        if host:
            payload["host"] = host
        created, _ = await self._request("POST", "/api/users", json=payload)
        public_key = str(created.get("public_key") or "")
        if not public_key:
            raise AwgrRequestError(
                action="POST /api/users",
                reason=f"панель не вернула public_key: {created}",
            )

        try:
            if balance:
                await self.set_balance_group(public_key, balance, note=note)
            else:
                await self.set_outbound(public_key, exit_id=exit_id, note=note)
            await self.set_expires(public_key, expires_at)
        except AwgrError:
            logger.error(
                "Настройка клиента панели не удалась, откатываю создание pk={}",
                public_key,
            )
            try:
                await self.delete_config(public_key)
            except AwgrError as rollback_exc:
                # Откат не подменяет исходную ошибку: наверх должна уйти
                # причина отказа, а не сбой уборки. Клиент остаётся на панели,
                # и это фиксируется только логом — нужна ручная чистка.
                logger.critical(
                    "Откат клиента панели не удался (остался на панели, "
                    "удалить вручную) pk={}: {}",
                    public_key,
                    rollback_exc,
                )
            raise

        logger.info("Клиент панели создан pk={} exit={}", public_key, exit_id)
        return public_key

    async def fetch_config(self, public_key: str) -> AwgrClientConfig:
        """Возвращает конфиг клиента: текст `.conf` и готовую ссылку `vpn://`.

        Args:
            public_key: Публичный ключ клиента.

        Returns
            AwgrClientConfig: Текст конфига и ссылка для AmneziaVPN.

        Raises
            AwgrClientNotFoundError: Клиента на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        data, _ = await self._request(
            "GET", f"/api/users/{public_key}/config", identifier=public_key
        )
        return AwgrClientConfig.model_validate(data)

    async def _put_policy(
        self,
        public_key: str,
        *,
        outbound: str,
        rules: list[dict[str, Any]],
        note: str,
        rules_mode: str = RULES_CUSTOM,
    ) -> None:
        """Записывает политику маршрутизации клиента целиком.

        Тело запроса всегда полное. Панель собирает политику клиента из
        присланного тела, подставляя «как у всех» вместо пропущенных полей
        (`client_policy` в её `app/checks.py`), поэтому частичный `PUT` не
        дополняет настройки, а молча сбрасывает заметку и личные правила.

        `rules_mode` задаётся явно, а не выводится из того, пуст ли список
        правил: пустой список при `custom` — это «правил нет, весь трафик
        идёт в `outbound`», а при `inherit` тот же пустой список вернул бы
        клиенту ВСЕ общие правила панели, включая те, что уводят трафик в
        чужую страну. Разница принципиальная, и угадывать её по длине списка
        нельзя.

        Args:
            public_key: Публичный ключ клиента.
            outbound: Выход клиента (`up:<id>` либо `inherit`).
            rules: Личные правила клиента.
            note: Заметка к клиенту на панели.
            rules_mode: `custom` — клиент идёт по переданным правилам,
                `inherit` — по общим правилам панели (тогда `rules` пуст).

        Raises
            AwgrClientNotFoundError: Клиента на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        await self._request(
            "PUT",
            f"/api/clients/{public_key}",
            identifier=public_key,
            json={
                "outbound": outbound,
                "rules_mode": rules_mode,
                "rules": rules,
                "note": note,
            },
        )

    async def set_outbound(
        self, public_key: str, exit_id: str | None, note: str = ""
    ) -> None:
        """Уводит трафик клиента на один фиксированный выход («страна»).

        Так работают кнопки локаций: страну выбрал пользователь, и весь его
        зарубежный трафик обязан идти через неё — взявший Польшу не должен
        получать часть трафика через Болгарию только потому, что у
        администратора есть такое общее правило.

        Поэтому клиенту копируются лишь те общие правила панели, которые
        никуда его не уводят — «Напрямую» и «блок» (см.
        `local_general_rules`): так «российское остаётся в России» работает и
        у локаций. Всё, что не попало ни в одно правило, идёт в `outbound`,
        то есть на выход выбранной страны.

        Args:
            public_key: Публичный ключ клиента.
            exit_id: Идентификатор выхода либо `None` — «как у всех»: тогда
                клиент идёт по общим правилам панели целиком, как любой
                заведённый в ней руками. Бот этот режим не использует —
                у его конфигов страна всегда задана.
            note: Заметка к клиенту на панели.

        Raises
            AwgrClientNotFoundError: Клиента на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        if exit_id is None:
            await self._put_policy(
                public_key,
                outbound=OUTBOUND_INHERIT,
                rules=[],
                note=note,
                rules_mode=OUTBOUND_INHERIT,
            )
            return

        await self._put_policy(
            public_key,
            outbound=f"up:{exit_id}",
            rules=self.local_general_rules(await self.fetch_state()),
            note=note,
        )

    async def set_balance_group(
        self, public_key: str, exit_ids: list[str], note: str = ""
    ) -> None:
        """Распределяет трафик клиента между выходами его тарифа («RU авто»).

        Клиенту пишутся копии общих правил панели, а последним — личное
        правило «весь интернет → группа выходов». Порядок несущий: панель
        проверяет правила сверху вниз и останавливается на первом совпавшем
        (`nftgen.py`), поэтому «российское — напрямую» и прочие точечные
        правила администратора обязаны стоять ВЫШЕ правила «весь трафик»,
        иначе оно заберёт себе всё.

        Копировать общие правила приходится потому, что свои правила клиента
        их вытесняют целиком (см. `general_rules`), а без своего правила
        балансировку по тарифу не задать: группа выходов в панели задаётся
        только правилом, у клиента в `outbound` может стоять ровно один выход.

        Страну внутри группы выбирает балансировщик самой панели: он смотрит
        на реальную загрузку выходов, держит уже открытые соединения на
        прежнем выходе (`ct mark`) и уводит клиента с выхода, который упал,
        выключен или исчерпал квоту.

        Маршрутизировать по подсети клиента панель не умеет в принципе —
        условия «от кого» в её правилах нет, только «куда» и «через что»,
        поэтому деление тарифов по подсетям невозможно, а личное правило
        клиента — штатный способ.

        Этой же ручкой группа переписывается при смене тарифа.

        Args:
            public_key: Публичный ключ клиента.
            exit_ids: Идентификаторы выходов группы. Пустой список —
                `AwgrRequestError`: правило без выходов панель не примет, а
                молча оставить клиента «как у всех» значило бы дать доступ
                мимо тарифа.
            note: Заметка к клиенту на панели.

        Raises
            AwgrClientNotFoundError: Клиента на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Группа пуста либо ошибка HTTP или соединения.

        """
        if not exit_ids:
            raise AwgrRequestError(
                action=f"PUT /api/clients/{public_key}",
                reason="пустая группа выходов для балансировки",
            )

        state = await self.fetch_state()
        list_id = await self.ensure_all_traffic_list(state=state)
        inherited = self.general_rules(state)

        all_traffic = {
            "lists": [list_id],
            # Панели до 1.24.0 группы не знают и ведут правило первым
            # выходом — она же сама его сюда и подставляет.
            "outbound": f"up:{exit_ids[0]}",
            "balance": exit_ids,
            "balance_fb": BALANCE_FALLBACK,
            "comment": note,
        }

        if len(inherited) >= MAX_CLIENT_RULES:
            # Правило «весь трафик» обязано доехать: без него клиент уйдёт по
            # `outbound = inherit`, то есть мимо группы своего тарифа.
            logger.warning(
                "Общих правил панели {} при пределе {} — в политику клиента "
                "{} попадут только первые {}",
                len(inherited),
                MAX_CLIENT_RULES,
                public_key,
                MAX_CLIENT_RULES - 1,
            )
            inherited = inherited[: MAX_CLIENT_RULES - 1]

        await self._put_policy(
            public_key,
            # Сам выход клиента остаётся «как у всех»: весь его трафик
            # разбирает правило, а `outbound` сработал бы только для того,
            # что мимо правил не проходит.
            outbound=OUTBOUND_INHERIT,
            rules=[*inherited, all_traffic],
            note=note,
        )

    async def set_expires(
        self, public_key: str, expires_at: datetime | None = None
    ) -> None:
        """Проставляет клиенту срок доступа (панель сама отключит по нему).

        Args:
            public_key: Публичный ключ клиента.
            expires_at: Момент окончания доступа. `None` — снять срок
                (бессрочная подписка).

        Raises
            AwgrClientNotFoundError: Клиента на панели нет.
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        await self._request(
            "PUT",
            f"/api/limits/{public_key}",
            identifier=public_key,
            json={
                "expires": int(expires_at.timestamp()) if expires_at else None,
                # Лимит трафика и его период бот не использует, но прислать их
                # обязан: панель пересобирает лимиты клиента из тела целиком.
                "quota_gb": None,
                "period": "month",
            },
        )

    async def extend_config(
        self, config_ids: list[str], expires_at: datetime
    ) -> list[str]:
        """Продлевает срок доступа клиентов после оплаты.

        Args:
            config_ids: Публичные ключи клиентов панели.
            expires_at: Новый момент окончания доступа.

        Returns
            list[str]: Ключи, которым срок реально проставлен. Клиента, уже
                удалённого с панели, в списке не будет — это не ошибка оплаты,
                откатывать её из-за него нельзя.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        return await self._apply_expires(config_ids, expires_at)

    async def set_unlimited_config(self, config_ids: list[str]) -> list[str]:
        """Снимает срок доступа (бессрочная подписка).

        Args:
            config_ids: Публичные ключи клиентов панели.

        Returns
            list[str]: Ключи, с которых срок реально снят.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения.

        """
        return await self._apply_expires(config_ids, None)

    async def _apply_expires(
        self, config_ids: list[str], expires_at: datetime | None
    ) -> list[str]:
        """Проставляет срок списку клиентов, пропуская уже удалённых.

        Последовательно, без параллельных запросов: конфигов у одного
        пользователя столько, сколько слотов в тарифе (единицы), а панель
        на каждый `PUT` перечитывает и переписывает своё состояние целиком.

        Args:
            config_ids: Публичные ключи клиентов панели.
            expires_at: Новый момент окончания доступа либо `None`.

        Returns
            list[str]: Ключи, которым срок реально проставлен.

        """
        updated: list[str] = []
        for config_id in config_ids:
            try:
                await self.set_expires(config_id, expires_at)
            except AwgrClientNotFoundError:
                logger.warning(
                    "Клиента {} нет на панели — срок проставить нечему", config_id
                )
                continue
            updated.append(config_id)
        return updated

    async def delete_config(self, config_id: str) -> bool:
        """Удаляет клиента с панели.

        Args:
            config_id: Публичный ключ клиента.

        Returns
            bool: `True`, если клиент был найден и удалён; `False`, если его
                на панели уже не было — отзыв доступа всё равно состоялся.

        Raises
            AwgrAuthError: Панель не приняла учётные данные.
            AwgrRequestError: Ошибка HTTP или соединения — удаление НЕ
                подтверждено, запись в БД трогать нельзя.

        """
        try:
            await self._request(
                "DELETE", f"/api/users/{config_id}", identifier=config_id
            )
        except AwgrClientNotFoundError:
            logger.warning("Клиента {} на панели уже нет", config_id)
            return False
        logger.info("Клиент панели удалён pk={}", config_id)
        return True

    @staticmethod
    def _map_http_error(
        exc: APIClientHTTPError, action: str, identifier: str | None
    ) -> AwgrAuthError | AwgrClientNotFoundError | AwgrRequestError:
        """Переводит ошибку HTTP панели в доменную ошибку бота.

        Args:
            exc: Исходная ошибка клиента.
            action: Описание операции для сообщения ("PUT /api/limits/...").
            identifier: Публичный ключ клиента, если запрос был адресован
                конкретному клиенту.

        Returns
            AwgrAuthError | AwgrClientNotFoundError | AwgrRequestError:
                Ошибка, которую следует поднять вызывающему коду.

        """
        if exc.status_code in (401, 403):
            return AwgrAuthError(reason=exc.error.message)
        if identifier is not None and (
            exc.status_code == 404
            or (exc.status_code == 400 and PANEL_NOT_FOUND in exc.error.message)
        ):
            return AwgrClientNotFoundError(public_key=identifier)
        return AwgrRequestError(
            action=action,
            reason=exc.error.message,
            status_code=exc.status_code,
        )

    def __repr__(self) -> str:
        """Представление адаптера без секретов."""
        return (
            f"{self.__class__.__name__}(base_url={self.api_client.base_url!r}, "
            f"prefix={self.settings.prefix!r}, "
            f"totp={'on' if self._totp else 'off'})"
        )
