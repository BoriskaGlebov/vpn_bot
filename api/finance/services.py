import math
from datetime import datetime

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from api.core.config import settings_api
from api.expense.dao import ExpenseDAO, month_key
from api.finance.schemas import (
    SBreakevenInfo,
    SMonthlyPnL,
    SMonthlyTrend,
    SNodeCost,
    SRunRate,
    SUnitEconomics,
    SYearlySummary,
)
from api.payment.dao import PaymentTransactionDAO
from api.subscription.dao import SubscriptionDAO
from api.users.dao import UserDAO
from api.vpn.dao import VPNConfigDAO
from shared.enums.expense_enum import ExpenseCategory
from shared.vpn.locations import (
    REMNAWAVE_LOCATION,
    REMNAWAVE_NODE,
    RU_AUTO_LOCATION,
    RU_AUTO_NODE,
)

# Категория, по которой судят о полноте данных за месяц: серверы — основная и
# самая регулярная статья, и если за месяц нет ни одной записи SERVER, значит
# расходы за него просто ещё не внесены. Домен или реклама могут честно
# отсутствовать в конкретном месяце, поэтому по ним так судить нельзя.
COMPLETENESS_CATEGORY = ExpenseCategory.SERVER.value


def _margin_pct(revenue: int, expenses: int) -> float:
    """Считает маржинальность месяца в процентах.

    Args:
        revenue: Выручка за месяц в рублях.
        expenses: Расходы за месяц в рублях.

    Returns
        float: `profit / revenue * 100`. При нулевой выручке и ненулевых
        расходах — -100.0: месяц, в котором платили и ничего не заработали,
        убыточен полностью, а прежний 0.0 выглядел нейтральным (#467). При
        обоих нулях — 0.0, считать там нечего.

    """
    if revenue:
        return round((revenue - expenses) / revenue * 100, 2)
    return -100.0 if expenses else 0.0


class FinanceService:
    """Сервис финансовой аналитики: P&L, ARPU, безубыточность, тренды."""

    async def get_monthly_pnl(
        self,
        session: AsyncSession,
        year: int,
    ) -> list[SMonthlyPnL]:
        """P&L по месяцам за указанный год.

        Сопоставляет помесячную выручку (PAID-транзакции) с амортизированными
        расходами месяца.

        Ряд обрезается текущим месяцем. Амортизация раскладывает платёж на
        все покрываемые месяцы, в том числе ещё не наступившие: годовой
        платёж, внесённый в январе, иначе дорисовал бы одиннадцать месяцев с
        расходом, нулевой выручкой и маржой -100%. Расход там настоящий
        (деньги уплачены), но месяца ещё не было, и в P&L ему не место.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            list[SMonthlyPnL]: Список P&L по месяцам, отсортированный
            по возрастанию месяца.

        """
        revenue_rows = await PaymentTransactionDAO.get_monthly_revenue(
            session=session,
            year=year,
        )
        expense_rows = await ExpenseDAO.get_monthly_totals(
            session=session,
            year=year,
        )
        entered = await ExpenseDAO.get_entered_category_months(
            session=session,
            year=year,
        )
        revenue_map = dict(revenue_rows)
        expense_map = dict(expense_rows)
        current_month = month_key(datetime.now(tz=settings_api.core.tzinfo).date())
        all_months = sorted(
            month
            for month in set(revenue_map) | set(expense_map)
            if month <= current_month
        )

        result: list[SMonthlyPnL] = []
        for month in all_months:
            rev = revenue_map.get(month, 0)
            exp = expense_map.get(month, 0)
            profit = rev - exp
            result.append(
                SMonthlyPnL(
                    month=month,
                    revenue=rev,
                    expenses=exp,
                    profit=profit,
                    margin_pct=_margin_pct(revenue=rev, expenses=exp),
                    expenses_entered=COMPLETENESS_CATEGORY in entered.get(month, set()),
                )
            )
        logger.info("[FINANCE] P&L за {} год: {} месяцев", year, len(result))
        return result

    async def get_yearly_summary(
        self,
        session: AsyncSession,
        year: int,
    ) -> SYearlySummary:
        """Годовой финансовый итог: доход, расход, MRR, ARPU, конверсия.

        ARPU считается как `MRR / действующие подписки` — рубли с абонента в
        месяц. До #467 этим именем звался годовой ARPPU (`выручка / платящие`),
        который на дашборде стоял рядом с месячными расходами: 920 ₽ против
        8 104 ₽ выглядели как огромный запас, хотя сравнивать их нельзя.
        Годовая величина сохранена под честным именем `arppu_yearly`.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            SYearlySummary: Сводка.

        """
        total_revenue = await PaymentTransactionDAO.get_year_income(
            session=session,
            year=year,
        )
        expense_rows = await ExpenseDAO.get_monthly_totals(
            session=session,
            year=year,
        )
        total_expenses = sum(total for _, total in expense_rows)

        paying_users = await PaymentTransactionDAO.count_paying_users(
            session=session,
            year=year,
        )
        paid_transactions = await PaymentTransactionDAO.count_paid_transactions(
            session=session,
            year=year,
        )

        total_users = await UserDAO.count_all(session)

        mrr = await PaymentTransactionDAO.get_mrr(session=session)
        active_subscriptions = await SubscriptionDAO.count_active(session=session)
        active_by_type = await SubscriptionDAO.count_active_by_type(session=session)
        sold_months = await PaymentTransactionDAO.get_sold_subscription_months(
            session=session,
            year=year,
        )

        avg_check = (
            round(total_revenue / paid_transactions, 2) if paid_transactions else 0.0
        )
        arpu = round(mrr / active_subscriptions, 2) if active_subscriptions else 0.0
        arppu_yearly = round(total_revenue / paying_users, 2) if paying_users else 0.0
        conversion = round(paying_users / total_users * 100, 2) if total_users else 0.0

        summary = SYearlySummary(
            year=year,
            total_revenue=total_revenue,
            total_expenses=total_expenses,
            total_profit=total_revenue - total_expenses,
            avg_check=avg_check,
            mrr=mrr,
            arpu=arpu,
            arppu_yearly=arppu_yearly,
            active_subscriptions=active_subscriptions,
            active_by_type=active_by_type,
            sold_subscription_months=sold_months,
            paying_users=paying_users,
            total_users=total_users,
            conversion_pct=conversion,
        )
        logger.info("[FINANCE] Годовой итог {}: profit={}", year, summary.total_profit)
        return summary

    async def get_run_rate(
        self,
        session: AsyncSession,
        on_date: datetime | None = None,
    ) -> SRunRate:
        """Считает текущую стоимость содержания сервиса в месяц.

        Расходы вводятся вручную по одному платежу на запись, поэтому на
        середину месяца текущий месяц обычно ещё пуст, а его нулевой итог —
        не факт, а отсутствие данных. Опорным берётся последний месяц, в
        который **внесён** хотя бы один платёж категории SERVER, и
        возвращается его амортизированный итог.

        Выбор опорного месяца и его сумма берутся из разных источников
        намеренно. Полнота — по факту ввода (`get_entered_category_months`,
        то есть по `period_start` строк), иначе годовой платёж сделал бы
        «заполненными» двенадцать месяцев вперёд и run-rate упал бы до одной
        своей доли без всякого предупреждения. Сумма — амортизированная
        (`get_monthly_category_totals`), потому что доли более ранних
        квартальных и годовых платежей этот месяц действительно оплачивают.

        Почему именно амортизированный итог месяца, а не «сумма действующих
        строк»: при модели «одна строка = один платёж» строка не несёт
        признака «ещё действует», зато амортизация (#468) уже размазала
        квартальные и годовые платежи помесячно — итог месяца и есть
        стоимость месяца. Отключённый сервер выпадает сам: по нему просто
        перестают появляться новые платежи.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            on_date: Дата, на которую считается run-rate (по умолчанию
                «сейчас» в таймзоне проекта).

        Returns
            SRunRate: Расходы за опорный месяц, сам опорный месяц и признак
            того, что он совпадает с текущим.

        """
        now = on_date or datetime.now(tz=settings_api.core.tzinfo)
        current_month = month_key(now.date())

        # Опорным может оказаться декабрь прошлого года, если январь ещё не
        # внесён, поэтому смотрим два года.
        by_category: dict[str, dict[str, int]] = {}
        entered: dict[str, set[str]] = {}
        for year in (now.year - 1, now.year):
            by_category.update(
                await ExpenseDAO.get_monthly_category_totals(
                    session=session,
                    year=year,
                )
            )
            entered.update(
                await ExpenseDAO.get_entered_category_months(
                    session=session,
                    year=year,
                )
            )

        candidates = sorted(
            month
            for month, cats in entered.items()
            if month <= current_month and COMPLETENESS_CATEGORY in cats
        )
        if not candidates:
            logger.warning(
                "[FINANCE] Run-rate: нет ни одного месяца с внесёнными расходами SERVER"
            )
            return SRunRate(
                monthly_expenses=0,
                reference_month=None,
                is_current_month=False,
                by_category={},
            )

        reference_month = candidates[-1]
        cats = by_category.get(reference_month, {})
        run_rate = SRunRate(
            monthly_expenses=sum(cats.values()),
            reference_month=reference_month,
            is_current_month=reference_month == current_month,
            by_category=cats,
        )
        logger.info(
            "[FINANCE] Run-rate {} ₽ по месяцу {} (текущий: {})",
            run_rate.monthly_expenses,
            reference_month,
            run_rate.is_current_month,
        )
        return run_rate

    async def get_unit_economics(
        self,
        session: AsyncSession,
        year: int | None = None,
        run_rate: SRunRate | None = None,
    ) -> SUnitEconomics:
        """Считает экономику одного абонента: выручку, себестоимость, маржу.

        Сводит два числа, которых на дашборде не было вообще, хотя именно по
        ним назначается цена: 103 ₽ выручки на абонент-месяц против 129 ₽
        себестоимости — структурный убыток 26 ₽ с каждого абонента (#467).

        Два знаменателя намеренно разные. Выручка делится на **проданные
        абонент-месяцы** за год: годовой платёж кормит сервис двенадцать
        месяцев, и делить его на одну продажу значило бы завысить выручку на
        абонента в двенадцать раз. Себестоимость делится на **действующие
        подписки сейчас**: расход этого месяца несут те, кто подписан в этом
        месяце, а не те, кто покупал год назад.

        Окна тоже разные — выручка за календарный год, расход по текущему
        run-rate. Это сознательно: вопрос «сходится ли юнит сейчас» требует
        текущего расхода, а выручку на абонент-месяц надёжнее брать на
        длинном окне, иначе один крупный платёж её перекашивает.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год для выручки (по умолчанию текущий).
            run_rate: Уже посчитанный run-rate. Дашборд считает его один раз
                на страницу и передаёт сюда: четыре независимых расчёта одной
                цифры — это механизм, которым дашборд начинает себе
                противоречить.

        Returns
            SUnitEconomics: Выручка, себестоимость и маржа на абонента.

        """
        tz = settings_api.core.tzinfo
        target_year = year or datetime.now(tz=tz).year

        total_revenue = await PaymentTransactionDAO.get_year_income(
            session=session,
            year=target_year,
        )
        sold_months = await PaymentTransactionDAO.get_sold_subscription_months(
            session=session,
            year=target_year,
        )
        active_subscriptions = await SubscriptionDAO.count_active(session=session)
        if run_rate is None:
            run_rate = await self.get_run_rate(session=session)

        revenue_per_sub_month = (
            round(total_revenue / sold_months, 2) if sold_months else 0.0
        )
        cost_per_sub = (
            round(run_rate.monthly_expenses / active_subscriptions, 2)
            if active_subscriptions
            else 0.0
        )
        breakeven_subscriptions = (
            math.ceil(run_rate.monthly_expenses / revenue_per_sub_month)
            if revenue_per_sub_month
            else 0
        )

        economics = SUnitEconomics(
            revenue_per_sub_month=revenue_per_sub_month,
            cost_per_sub=cost_per_sub,
            margin_per_sub=round(revenue_per_sub_month - cost_per_sub, 2),
            active_subscriptions=active_subscriptions,
            sold_subscription_months=sold_months,
            monthly_run_rate=run_rate.monthly_expenses,
            breakeven_subscriptions=breakeven_subscriptions,
        )
        logger.info(
            "[FINANCE] Юнит-экономика: {} ₽ выручки против {} ₽ себестоимости, "
            "маржа {} ₽ на абонента",
            economics.revenue_per_sub_month,
            economics.cost_per_sub,
            economics.margin_per_sub,
        )
        return economics

    async def get_node_costs(
        self,
        session: AsyncSession,
        on_date: datetime | None = None,
        run_rate: SRunRate | None = None,
    ) -> list[SNodeCost]:
        """Считает расход на ноду и нагрузку на неё в абонентах.

        Опорный месяц берётся тот же, что у `get_run_rate`: иначе сумма строк
        таблицы не сошлась бы с карточкой «Расходы в месяц» на той же
        странице.

        Конфиги режима «RU авто» хранятся с `node_name = RU_AUTO_NODE`, но
        подключаются к входной ноде каскада и нагружают именно её, поэтому
        засчитываются ей (`cascade_entry_node`). Без этого вход каскада
        показывал бы полную стоимость при нуле абонентов и возглавлял список
        простаивающих серверов, а «ru_auto» висел бы бесплатной строкой.

        Подписки Remnawave идут строкой `REMNAWAVE_NODE`: ноды у них нет (одна
        панель на все локации), но нагрузка на железо от них такая же, и
        платежи за серверы панели размечаются тем же именем. Иначе абоненты
        панели попадали в строку «без привязки к ноде» к домену и рекламе, и
        цена за абонента там складывалась из несвязанных чисел.

        Сортировка: сначала ноды с расходом и нулём конфигов — ради них
        разрез и нужен, — затем по убыванию цены за конфиг.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            on_date: Дата расчёта (по умолчанию «сейчас»).
            run_rate: Уже посчитанный run-rate — см. `get_unit_economics`.

        Returns
            list[SNodeCost]: Строки разреза, простаивающие ноды первыми.

        """
        now = on_date or datetime.now(tz=settings_api.core.tzinfo)
        if run_rate is None:
            run_rate = await self.get_run_rate(session=session, on_date=now)
        if run_rate.reference_month is None:
            logger.warning("[FINANCE] Разрез по нодам: расходы не внесены")
            return []

        year = int(run_rate.reference_month[:4])
        by_month = await ExpenseDAO.get_monthly_node_totals(session=session, year=year)
        costs = by_month.get(run_rate.reference_month, {})
        configs = await VPNConfigDAO.count_active_by_node(session=session)

        entry_node = settings_api.cascade_entry_node
        cascade_configs = configs.pop(RU_AUTO_NODE, 0)
        if cascade_configs and entry_node:
            configs[entry_node] = configs.get(entry_node, 0) + cascade_configs
        elif cascade_configs:
            # Каскад выдаёт конфиги, но входная нода в конфиге api не описана
            # ([awgr] отсутствует) — отнести их не к чему. Строка остаётся
            # отдельной, чтобы абоненты не потерялись из разреза совсем.
            configs[RU_AUTO_NODE] = cascade_configs
            logger.warning(
                "[FINANCE] Разрез по нодам: {} каскадных конфигов не отнесены "
                "к ноде — [awgr] entry_node не задан в конфиге api",
                cascade_configs,
            )

        display = settings_api.vpn_node_display
        rows: list[SNodeCost] = []
        for node_name in set(costs) | set(configs):
            monthly_cost = costs.get(node_name, 0)
            active = configs.get(node_name, 0)
            if node_name is None:
                location = "Без привязки к ноде"
            elif node_name == RU_AUTO_NODE:
                location = RU_AUTO_LOCATION
            elif node_name == REMNAWAVE_NODE:
                location = REMNAWAVE_LOCATION
            elif node_name in display:
                location = display[node_name].country_with_flag
            else:
                location = node_name
            rows.append(
                SNodeCost(
                    node_name=node_name,
                    location=location,
                    monthly_cost=monthly_cost,
                    active_configs=active,
                    cost_per_config=(
                        round(monthly_cost / active, 2) if active else None
                    ),
                    # Расходы без ноды (домен, AI, реклама) конфигов не имеют
                    # по своей природе — это не простаивающий сервер, и
                    # красить их в тревогу значит приучить игнорировать её.
                    is_idle=(
                        node_name is not None and bool(monthly_cost) and not active
                    ),
                )
            )

        rows.sort(
            key=lambda row: (
                not row.is_idle,
                -(row.cost_per_config or 0),
                -row.monthly_cost,
            )
        )
        idle = [row.node_name for row in rows if row.is_idle]
        logger.info(
            "[FINANCE] Разрез по нодам за {}: {} строк, простаивают: {}",
            run_rate.reference_month,
            len(rows),
            idle or "нет",
        )
        return rows

    async def get_breakeven(
        self,
        session: AsyncSession,
        economics: SUnitEconomics | None = None,
        run_rate: SRunRate | None = None,
    ) -> SBreakevenInfo:
        """Точка безубыточности: сколько платежей нужно в месяц.

        Расчёт:
        - monthly_expenses = run-rate, расходы за последний внесённый месяц.
        - avg_check = годовой доход / кол-во PAID-транзакций.
        - payments_needed = ceil(monthly_expenses / avg_check).
        - current_monthly_payments = кол-во PAID за текущий месяц.

        До #467 здесь стояло среднее по году (`годовая сумма / число
        прошедших месяцев`). Расходы вносятся вручную и неравномерно, поэтому
        среднее размазывало текущую стоимость сервиса по истории, когда парк
        серверов был вдвое меньше: 4 511 ₽ вместо 8 104 ₽ и 12 платежей до
        безубыточности вместо 21. Среднее осталось в ответе справочной
        величиной (`monthly_avg_historical`), но в расчёт не входит.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            economics: Уже посчитанная юнит-экономика. Дашборд считает её один
                раз на страницу и передаёт сюда — отсюда берутся
                безубыточность в абонентах и их текущее число.
            run_rate: Уже посчитанный run-rate — тот же, из которого считалась
                `economics`, иначе карточки одной страницы разъехались бы по
                опорному месяцу.

        Returns
            SBreakevenInfo: Расчёт безубыточности.

        """
        tz = settings_api.core.tzinfo
        now = datetime.now(tz=tz)
        year = now.year
        month = now.month
        current_month = month_key(now.date())

        if run_rate is None:
            run_rate = await self.get_run_rate(session=session, on_date=now)
        monthly_expenses = run_rate.monthly_expenses

        expense_rows = await ExpenseDAO.get_monthly_totals(
            session=session,
            year=year,
        )
        # Только прошедшие месяцы: амортизация раскладывает платёж и на
        # будущие, и «среднее за прошедшие месяцы» с ними перестало бы быть
        # средним за прошедшие месяцы.
        total_expenses = sum(
            total for period, total in expense_rows if period <= current_month
        )
        monthly_avg_historical = total_expenses // month if month else 0

        total_revenue = await PaymentTransactionDAO.get_year_income(
            session=session,
            year=year,
        )
        paid_transactions = await PaymentTransactionDAO.count_paid_transactions(
            session=session,
            year=year,
        )
        avg_check = (
            round(total_revenue / paid_transactions, 2) if paid_transactions else 0.0
        )

        payments_needed = math.ceil(monthly_expenses / avg_check) if avg_check else 0
        current_payments = await PaymentTransactionDAO.count_monthly_payments(
            session=session,
            year=year,
            month=month,
        )

        # Безубыточность в абонентах считает get_unit_economics — она уже
        # знает и выручку на абонент-месяц, и run-rate; дублировать деление
        # здесь значило бы завести второй источник той же цифры.
        if economics is None:
            economics = await self.get_unit_economics(
                session=session,
                year=year,
                run_rate=run_rate,
            )

        info = SBreakevenInfo(
            monthly_expenses=monthly_expenses,
            monthly_avg_historical=monthly_avg_historical,
            run_rate=run_rate,
            avg_check=avg_check,
            payments_needed=payments_needed,
            breakeven_subscriptions=economics.breakeven_subscriptions,
            current_monthly_payments=current_payments,
            current_subscriptions=economics.active_subscriptions,
            gap=payments_needed - current_payments,
        )
        logger.info(
            "[FINANCE] Безубыточность: need={} current={} gap={}",
            payments_needed,
            current_payments,
            info.gap,
        )
        return info

    async def get_trend(
        self,
        session: AsyncSession,
        months: int = 6,
    ) -> list[SMonthlyTrend]:
        """Тренд выручки за последние N месяцев с MoM-изменением.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            months: Глубина тренда (по умолчанию 6).

        Returns
            list[SMonthlyTrend]: Список месяцев с выручкой и MoM-%.

        """
        tz = settings_api.core.tzinfo
        now = datetime.now(tz=tz)
        current_year = now.year
        current_month = now.month

        all_months: list[str] = []
        years: set[int] = set()
        y, mo = current_year, current_month
        for _ in range(months + 1):
            all_months.append(f"{y:04d}-{mo:02d}")
            years.add(y)
            mo -= 1
            if mo == 0:
                mo = 12
                y -= 1
        all_months.reverse()

        revenue_map: dict[str, int] = {}
        for yr in sorted(years):
            rows = await PaymentTransactionDAO.get_monthly_revenue(
                session=session,
                year=yr,
            )
            for month_str, total in rows:
                revenue_map[month_str] = total

        result: list[SMonthlyTrend] = []
        for i in range(1, len(all_months)):
            month_str = all_months[i]
            rev = revenue_map.get(month_str, 0)
            prev_rev = revenue_map.get(all_months[i - 1], 0)
            mom: float | None = None
            if prev_rev > 0:
                mom = round((rev - prev_rev) / prev_rev * 100, 2)
            result.append(SMonthlyTrend(month=month_str, revenue=rev, mom_pct=mom))

        logger.info("[FINANCE] Тренд: {} месяцев", len(result))
        return result
