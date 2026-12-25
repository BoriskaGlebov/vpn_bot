from pydantic import BaseModel


class SMonthlyPnL(BaseModel):
    """P&L за один месяц.

    Attributes
        month: Месяц в формате 'YYYY-MM'.
        revenue: Выручка за месяц в рублях.
        expenses: Расходы за месяц в рублях.
        profit: Прибыль (revenue - expenses).
        margin_pct: Маржинальность (profit / revenue * 100). При нулевой
            выручке и ненулевых расходах — -100.0, а не 0.0: месяц, в котором
            платили и не заработали, убыточен на все сто, а не нейтрален.
        expenses_entered: Есть ли за месяц хоть одна запись расхода категории
            SERVER. False означает «расходы не внесены», а не «расходов нет» —
            по ним нельзя судить о прибыли.

    """

    month: str
    revenue: int
    expenses: int
    profit: int
    margin_pct: float
    expenses_entered: bool


class SYearlySummary(BaseModel):
    """Годовой финансовый итог.

    Attributes
        year: Год.
        total_revenue: Общая выручка в рублях.
        total_expenses: Общие расходы в рублях.
        total_profit: Прибыль в рублях.
        avg_check: Средний чек PAID-транзакций.
        mrr: Месячная регулярная выручка — последние платежи действующих
            абонентов, приведённые к месяцу. В отличие от `total_revenue`
            (кассы) не прыгает от годовых платежей.
        arpu: Выручка на абонента в месяц (`mrr / active_subscriptions`).
            До #467 здесь лежал годовой ARPPU — 920 ₽ против реальных 103 ₽,
            и его визуально сравнивали с месячными расходами.
        arppu_yearly: Сколько в среднем заплатил один платящий за год
            (`total_revenue / paying_users`). Прежнее значение поля `arpu`,
            переименованное под свой настоящий смысл.
        active_subscriptions: Кол-во действующих подписок — знаменатель ARPU.
        active_by_type: Те же подписки в разрезе тарифа — из чего состоит
            знаменатель ARPU и себестоимости абонента: тариф меняет и цену, и
            число устройств, то есть нагрузку на серверы. Подписки без типа
            идут под ключом 'unknown'.
        sold_subscription_months: Сумма проданных абонент-месяцев за год.
        paying_users: Кол-во уникальных плательщиков.
        total_users: Общее кол-во пользователей.
        conversion_pct: paying_users / total_users * 100.

    """

    year: int
    total_revenue: int
    total_expenses: int
    total_profit: int
    avg_check: float
    mrr: int
    arpu: float
    arppu_yearly: float
    active_subscriptions: int
    active_by_type: dict[str, int]
    sold_subscription_months: int
    paying_users: int
    total_users: int
    conversion_pct: float


class SRunRate(BaseModel):
    """Текущая стоимость содержания сервиса в месяц.

    Считается как амортизированный итог последнего месяца, по которому расходы
    внесены, — расходы вводятся вручную, и на 24-е число текущий месяц обычно
    ещё пуст. Среднее по году для этой цели не годится: оно смешивает периоды,
    когда парк серверов был вдвое меньше (#467).

    Attributes
        monthly_expenses: Расходы за опорный месяц в рублях.
        reference_month: Месяц 'YYYY-MM', из которого взята цифра.
        is_current_month: Совпадает ли опорный месяц с текущим. False —
            цифра взята из прошлого месяца, текущий ещё не внесён.
        by_category: Разрез опорного месяца по категориям.

    """

    monthly_expenses: int
    reference_month: str | None
    is_current_month: bool
    by_category: dict[str, int]


class SUnitEconomics(BaseModel):
    """Экономика одного абонента — метрика, по которой назначается цена.

    Сводит в одном месте два числа, сравнение которых и есть ответ на вопрос
    «сходится ли бизнес»: сколько абонент приносит в месяц и во сколько он в
    месяц обходится. До #467 на дашборде не было ни того, ни другого, и чтобы
    увидеть убыток в 26 ₽ на абонента, приходилось писать SQL руками.

    Attributes
        revenue_per_sub_month: Выручка на абонент-месяц — касса за год,
            делённая на проданные абонент-месяцы. Фактически полученное, а не
            обещанное: годовой платёж даёт 12 абонент-месяцев, а не один.
        cost_per_sub: Себестоимость абонента в месяц — run-rate расходов,
            делённый на число действующих подписок.
        margin_per_sub: `revenue_per_sub_month - cost_per_sub`. Отрицательное
            значение — структурный убыток на каждом абоненте.
        active_subscriptions: Действующие подписки — знаменатель себестоимости.
        sold_subscription_months: Проданные абонент-месяцы за год —
            знаменатель выручки.
        monthly_run_rate: Расходы в месяц, от которых считалась себестоимость.
        breakeven_subscriptions: Сколько нужно абонентов при текущей выручке
            на абонента, чтобы покрыть run-rate.

    """

    revenue_per_sub_month: float
    cost_per_sub: float
    margin_per_sub: float
    active_subscriptions: int
    sold_subscription_months: int
    monthly_run_rate: int
    breakeven_subscriptions: int


class SNodeCost(BaseModel):
    """Стоимость одной ноды и нагрузка на неё.

    Разрез, который находит простаивающие серверы: два сервера (NYC и PRG) за
    1 062 ₽/мес держались без единого конфига, и дашборд этого не показывал
    (#467, дефект 6).

    Attributes
        node_name: Ключ ноды в `[vpn.nodes]`, либо `None` для расходов без
            привязки к ноде (домен, AI, реклама).
        location: Подпись с флагом и страной. Для ноды, которой нет в
            конфиге (выведенный из обращения сервер), — сырой ключ: такую
            строку нужно показывать, а не скрывать, иначе простаивающий
            сервер снова исчезнет из виду.
        monthly_cost: Расход на ноду в месяц по run-rate.
        active_configs: Активных конфигов на ноде. Конфиги каскада
            (`node_name = ru_auto`) засчитаны входной ноде каскада — они
            физически живут на ней.
        cost_per_config: `monthly_cost / active_configs`. `None`, если
            конфигов нет: делить на ноль нечем, а 0 ₽ соврал бы в самую
            опасную сторону — «сервер бесплатный».
        is_idle: На ноде есть расход и ноль активных конфигов. Для строки без
            ноды всегда False: домен и AI конфигов не имеют по своей природе,
            и тревога на них приучила бы её игнорировать.

    """

    node_name: str | None
    location: str
    monthly_cost: int
    active_configs: int
    cost_per_config: float | None
    is_idle: bool


class SBreakevenInfo(BaseModel):
    """Точка безубыточности.

    Attributes
        monthly_expenses: Расходы в месяц по run-rate — на них и считается
            безубыточность.
        monthly_avg_historical: Среднемесячные расходы за текущий год
            (годовая сумма / число прошедших месяцев). Оставлено как
            справочная величина: до #467 именно она выдавалась за стоимость
            содержания сервиса и занижала расходы вдвое.
        run_rate: Подробности расчёта run-rate, включая опорный месяц.
        avg_check: Средний чек PAID-платежей (текущий год).
        payments_needed: ceil(monthly_expenses / avg_check) — сколько нужно платежей в месяц.
        breakeven_subscriptions: Сколько нужно абонентов, чтобы покрыть
            расходы. Платежи и абоненты — разные единицы: один платёж за год
            кормит сервис двенадцать месяцев, поэтому «21 платёж» и «79
            абонентов» отвечают на разные вопросы.
        current_monthly_payments: Фактическое кол-во платежей за текущий месяц.
        current_subscriptions: Фактическое кол-во действующих подписок.
        gap: payments_needed - current_monthly_payments (отрицательное = запас).

    """

    monthly_expenses: int
    monthly_avg_historical: int
    run_rate: SRunRate
    avg_check: float
    payments_needed: int
    breakeven_subscriptions: int
    current_monthly_payments: int
    current_subscriptions: int
    gap: int


class SMonthlyTrend(BaseModel):
    """Выручка за один месяц в тренде.

    Attributes
        month: Месяц 'YYYY-MM'.
        revenue: Выручка в рублях.
        mom_pct: Изменение к предыдущему месяцу (%). None для первого месяца.

    """

    month: str
    revenue: int
    mom_pct: float | None
