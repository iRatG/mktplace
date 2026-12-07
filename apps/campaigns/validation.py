"""Согласованность параметров кампании — общая проверка для веб-формы и API."""
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from apps.billing.formatting import format_money
from apps.registration.models import LegalEntityApplication

from .models import Campaign

# Статусы, в которых владелец может редактировать кампанию; PAUSED после правки
# уходит в MODERATION (решение бизнеса 04.10.2026: «пауза → правка → модерация»).
EDITABLE_STATUSES = (Campaign.Status.DRAFT, Campaign.Status.REJECTED, Campaign.Status.PAUSED)

# Сделки, занимающие место в лимите блогеров кампании (max_bloggers): и при
# принятии отклика, и при правке лимита считаются одни и те же.
CAP_DEAL_STATUSES = (
    "in_progress", "on_approval", "waiting_publication", "checking", "completed",
)


def pending_offers(campaign):
    """Оферты кампании, ждущие акцепта, с суммой: занимают место и бюджет кампании.

    Деньги рекламодателя под них не резервируются (с 14.11.2026 — резерв в момент Акцепта), но место и бюджет
    кампании держатся, пока исполнитель не ответил. Оферты до 09.10 суммы не имеют и не считаются.
    """
    from .models import DirectOffer

    return DirectOffer.objects.filter(
        campaign=campaign, status=DirectOffer.Status.PENDING, reserved_amount__isnull=False,
    )


def deals_in_cap(campaign):
    """Число мест в лимите блогеров: сделки в работе и после неё + ожидающие оферты с резервом."""
    from apps.deals.models import Deal

    if not campaign or not campaign.pk:
        return 0
    deals = Deal.objects.filter(campaign=campaign, status__in=CAP_DEAL_STATUSES).count()
    return deals + pending_offers(campaign).count()


# Окно приёма контента заканчивается не позже чем за столько рабочих дней до окончания кампании —
# чтобы рекламодатель успел проверить материалы (решение бизнеса 06.10.2026, рабочие дни — пн–пт).
CONTENT_END_WORKING_DAYS_BEFORE_END = 5


PAST_DATE_MESSAGES = {
    "start_date": "Начало кампании не может быть в прошлом.",
    "end_date": "Окончание кампании не может быть в прошлом.",
    "content_start": "Начало приёма контента не может быть в прошлом.",
    "deadline": "Окончание приёма контента не может быть в прошлом.",
}


def past_date_errors(values, instance=None, today=None):
    """Даты кампании в прошлом — ошибка, но только для новых или изменённых значений.

    У идущей кампании на паузе начало уже прошло, и правка остальных полей не должна из-за этого падать.
    values — {поле: дата} (итоговые значения формы или сериализатора).
    """
    from django.utils import timezone

    today = today or timezone.localdate()
    errors = {}
    for name, message in PAST_DATE_MESSAGES.items():
        value = values.get(name)
        if value and value < today and value != getattr(instance, name, None):
            errors[name] = message
    return errors


def working_days_before(day, count):
    """Дата, отстоящая от day на count рабочих дней назад (рабочие — пн–пт, праздники не учитываются)."""
    from datetime import timedelta

    current = day
    left = count
    while left > 0:
        current -= timedelta(days=1)
        if current.weekday() < 5:
            left -= 1
    return current


def working_days_after(moment, count):
    """Момент через count рабочих дней (пн–пт) после moment, время суток сохраняется; праздники не учитываются."""
    from datetime import timedelta

    current = moment
    left = count
    while left > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            left -= 1
    return current


def publication_date_error(campaign, day):
    """Почему дату публикации нельзя назначить — или None. Не раньше сегодня, в пределах дат кампании (Р9)."""
    from django.utils import timezone

    if not day:
        return "Укажите дату публикации."
    if day < timezone.localdate():
        return "Дата публикации не может быть в прошлом."
    if campaign.start_date and day < campaign.start_date:
        return f"Дата публикации — не раньше начала кампании ({campaign.start_date:%d.%m.%Y})."
    if campaign.end_date and day > campaign.end_date:
        return f"Дата публикации — не позже окончания кампании ({campaign.end_date:%d.%m.%Y})."
    return None


def campaigns_visible_to(blogger):
    """Активные кампании, которые видит исполнитель: открытые и закрытые, куда он приглашён."""
    from django.db.models import Q

    from .models import Campaign

    return Campaign.objects.filter(status=Campaign.Status.ACTIVE).filter(
        Q(visibility=Campaign.Visibility.OPEN) | Q(invitations__blogger=blogger)
    ).distinct()


def earliest_day_with_lead(today, lead_days):
    """Самая ранняя дата публикации, при которой срок сдачи материала (lead_days рабочих дней до даты) ещё не прошёл.

    Считается тем же working_days_before, что и проверка, — иначе в выходные подсказка называла дату, которую проверка
    тут же отклоняла (воскресенье + 5 раб. дн. = пятница, а за 5 раб. дн. до пятницы — прошлая пятница).
    """
    from datetime import timedelta

    day = today
    while working_days_before(day, lead_days) < today:
        day += timedelta(days=1)
    return day


def earliest_offer_date(campaign):
    """Самая ранняя дата публикации, которую можно назначить в оферте: не раньше сегодня и начала кампании, а при
    обязательном согласовании — с запасом на сдачу материала. Для min календаря — те же правила, что у проверки."""
    from django.utils import timezone

    day = timezone.localdate()
    if campaign.approval_required:
        day = earliest_day_with_lead(day, campaign.content_lead_days)
    if campaign.start_date and campaign.start_date > day:
        day = campaign.start_date
    return day


def content_lead_error(campaign, day):
    """При обязательном согласовании срок сдачи материала (N рабочих дней до даты) не должен пройти уже при
    направлении оферты — сообщение или None."""
    from django.utils import timezone

    if not campaign.approval_required or not day:
        return None
    if working_days_before(day, campaign.content_lead_days) < timezone.localdate():
        earliest = earliest_day_with_lead(timezone.localdate(), campaign.content_lead_days)
        return (f"Материал сдаётся на согласование за {campaign.content_lead_days} раб. дн. до даты публикации — "
                f"выберите дату не раньше {earliest:%d.%m.%Y}.")
    return None


def scheduled_publication_dates(campaign):
    """Назначенные даты публикаций кампании: неотменённые сделки и ожидающие оферты."""
    from apps.deals.models import Deal

    from .models import DirectOffer

    if campaign is None or campaign.pk is None:
        return []
    deals = (
        Deal.objects.filter(campaign=campaign, publication_date__isnull=False)
        .exclude(status=Deal.Status.CANCELLED).values_list("publication_date", flat=True)
    )
    offers = DirectOffer.objects.filter(
        campaign=campaign, status=DirectOffer.Status.PENDING, publication_date__isnull=False,
    ).values_list("publication_date", flat=True)
    return list(deals) + list(offers)


def publication_calendar(campaign):
    """[(дата, сколько публикаций назначено)] по возрастанию даты — для выбора даты в оферте."""
    from collections import Counter

    return sorted(Counter(scheduled_publication_dates(campaign)).items())


# Без этих полей карточка кампании неполная и на модерацию не уходит (значения — подписи для сообщения).
CARD_REQUIRED_FOR_MODERATION = {
    "subject": "что рекламируем",
    "description": "описание задания",
    "content_types": "форматы контента",
    "allowed_socials": "площадки",
    "acceptance_criteria": "критерии приёмки",
    "disclosures": "обязательные предупреждения и раскрытия",
    "content_restrictions": "ограничения по тематике и содержанию",
}
CARD_REQUIRED_MESSAGE = "Заполните поле — без него кампанию нельзя отправить на модерацию (если ограничений нет, напишите «нет»)."


def card_required_errors(values):
    """{поле: сообщение} для пустых обязательных полей карточки; values — dict итоговых значений."""
    errors = {}
    for name in CARD_REQUIRED_FOR_MODERATION:
        value = values.get(name)
        if isinstance(value, str):
            value = value.strip()
        if not value:
            errors[name] = CARD_REQUIRED_MESSAGE
    return errors


def permit_error(campaign):
    """Регулируемая категория требует действующего подтверждённого разрешительного документа рекламодателя."""
    from django.utils import timezone

    from apps.platforms.models import PermitDocument

    category = campaign.category
    if category is None or not category.is_regulated:
        return None
    today = timezone.localdate()
    valid = PermitDocument.objects.filter(
        user=campaign.advertiser, category=category, status=PermitDocument.Status.APPROVED,
    ).filter(_not_expired_q(today))
    if valid.exists():
        return None
    hint = f" ({category.regulated_doc_hint})" if category.regulated_doc_hint else ""
    return (f"Категория «{category.name}» требует разрешительного документа{hint}. Загрузите его в разделе "
            f"«Разрешительные документы» и дождитесь подтверждения — без него кампания не публикуется.")


ACTIVITY_REQUIRED_MESSAGE = "Выберите вид деятельности из перечня для самозанятых — без него кампанию нельзя отправить на модерацию."
ACTIVITY_NOT_FOR_YOU_MESSAGE = "Вид деятельности выбирает только самозанятый рекламодатель — укажите категорию."
CATEGORY_NOT_FOR_SELF_EMPLOYED_MESSAGE = "Самозанятый выбирает вид деятельности из перечня, а не категорию."


def is_self_employed_advertiser(user):
    """Рекламодатель-самозанятый: в кампании — вид деятельности из перечня вместо категории (Б-31.10-5, В20)."""
    from apps.profiles.models import AdvertiserProfile

    profile = getattr(user, "advertiser_profile", None) if user is not None else None
    return profile is not None and profile.category == AdvertiserProfile.Category.SELF_EMPLOYED


def activity_error(campaign):
    """Кампания самозанятого без вида деятельности не уходит на модерацию — сообщение или None."""
    if campaign.activity_id is None and is_self_employed_advertiser(campaign.advertiser):
        return ACTIVITY_REQUIRED_MESSAGE
    return None


def _not_expired_q(today):
    from django.db.models import Q

    return Q(expires_at__isnull=True) | Q(expires_at__gte=today)


def moderation_error(campaign):
    """Почему кампанию нельзя отправить на модерацию — сообщение или None (даты, карточка, разрешительный документ)."""
    error = moderation_dates_error(campaign)
    if error:
        return error
    missing = card_required_errors({name: getattr(campaign, name) for name in CARD_REQUIRED_FOR_MODERATION})
    if missing:
        names = ", ".join(CARD_REQUIRED_FOR_MODERATION[name] for name in missing)
        return f"Заполните в карточке кампании: {names} — без них кампанию нельзя отправить на модерацию."
    return (activity_error(campaign) or permit_error(campaign) or min_budget_error(campaign)
            or campaign_limit_error(campaign))


def min_budget_error(campaign):
    """Минимальный бюджет кампании по тарифу рекламодателя (таблица бизнеса 19.11.2026) — сообщение или None.

    Только для кампании, ещё ни разу не одобренной: одобренные раньше правила при повторной модерации не проверяются."""
    from apps.billing.tariffs import tariff_for

    if campaign.approved_snapshot:
        return None
    tariff = tariff_for(campaign.advertiser)
    if tariff.min_campaign_budget and (campaign.budget or 0) < tariff.min_campaign_budget:
        return (f"Минимальный бюджет кампании на тарифе «{tariff.name}» — {_spaced(tariff.min_campaign_budget)}. "
                f"Увеличьте бюджет.")
    return None


def campaigns_submitted_this_month(advertiser, exclude=None, today=None):
    """Кампании, впервые отправленные на модерацию в этом календарном месяце (кроме отклонённых и черновиков)."""
    today = today or timezone.localdate()
    qs = Campaign.objects.filter(
        advertiser=advertiser, submitted_at__date__gte=today.replace(day=1), submitted_at__date__lte=today,
    ).exclude(status__in=[Campaign.Status.DRAFT, Campaign.Status.REJECTED])
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    return qs.count()


def campaign_limit_error(campaign):
    """Лимит кампаний в месяц по тарифу — сообщение или None. Повторная отправка (после отклонения) лимит не тратит;
    демо-аккаунты не ограничены (как и проверка подтверждения аккаунта)."""
    from apps.billing.tariffs import tariff_for

    if campaign.submitted_at or campaign.advertiser.is_demo:
        return None
    tariff = tariff_for(campaign.advertiser)
    limit = tariff.campaigns_per_month
    if limit is not None and campaigns_submitted_this_month(campaign.advertiser, exclude=campaign) >= limit:
        return (f"На тарифе «{tariff.name}» можно отправить на модерацию {limit} {_campaigns_word(limit)} в месяц — "
                f"лимит этого месяца исчерпан. Чтобы сменить тариф, напишите в поддержку.")
    return None


def _campaigns_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return "кампанию"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "кампании"
    return "кампаний"


def moderation_missing(campaign):
    """Всё, чего не хватает для отправки на модерацию, — список подписей (пустой, если всё есть).

    Те же проверки, что в moderation_error, но списком — чтобы показать рекламодателю заранее, а не по одной при отправке.
    """
    missing = []
    if not campaign.start_date or not campaign.end_date:
        missing.append("даты начала и окончания кампании")
    empty = card_required_errors({name: getattr(campaign, name) for name in CARD_REQUIRED_FOR_MODERATION})
    missing += [CARD_REQUIRED_FOR_MODERATION[name] for name in CARD_REQUIRED_FOR_MODERATION if name in empty]
    if activity_error(campaign):
        missing.append("вид деятельности из перечня для самозанятых")
    if permit_error(campaign):
        missing.append(f"подтверждённый разрешительный документ для категории «{campaign.category.name}»")
    if min_budget_error(campaign) or campaign_limit_error(campaign):
        from apps.billing.tariffs import tariff_for

        tariff = tariff_for(campaign.advertiser)
        if min_budget_error(campaign):
            missing.append(f"бюджет не меньше {_spaced(tariff.min_campaign_budget)} (тариф «{tariff.name}»)")
        if campaign_limit_error(campaign):
            missing.append(f"свободное место в лимите тарифа «{tariff.name}» — {tariff.campaigns_per_month} "
                           f"{_campaigns_word(tariff.campaigns_per_month)} в месяц, лимит этого месяца исчерпан")
    return missing


def moderation_dates_error(campaign):
    """Даты кампании обязательны для отправки на модерацию (Р4) — сообщение или None."""
    if not campaign.start_date or not campaign.end_date:
        return "Укажите даты начала и окончания кампании — без них кампанию нельзя отправить на модерацию."
    return None


def advertiser_verification_error(advertiser):
    """Отправить кампанию на модерацию может только подтверждённый рекламодатель — сообщение или None."""
    if advertiser.is_demo:
        return None
    if LegalEntityApplication.objects.filter(
        user=advertiser, status=LegalEntityApplication.Status.APPROVED,
    ).exists():
        return None
    return "Чтобы отправить кампанию на модерацию, подтвердите аккаунт — обратитесь в поддержку."


RESPONSE_DAYS_BEFORE_CONTENT_END = 2  # отклик ждёт ответа до «окончание приёма контента − 2 рабочих дня»


def response_last_day(campaign):
    """Последний день, когда отклик по кампании ждёт ответа и новые отклики принимаются, — или None без даты окончания.

    Окончание приёма контента (или самый поздний допустимый его день) минус 2 рабочих дня (решение 10.10.2026).
    """
    content_end = campaign.deadline or (latest_content_end(campaign.end_date) if campaign.end_date else None)
    if content_end is None:
        return None
    return working_days_before(content_end, RESPONSE_DAYS_BEFORE_CONTENT_END)


def response_deadline_for(campaign):
    """Срок ответа на новый отклик: конец последнего дня приёма заявок; у кампании без дат — прежние 7 дней."""
    from datetime import datetime, time

    from django.utils import timezone

    from .models import response_deadline

    day = response_last_day(campaign)
    if day is None:
        return response_deadline()
    return timezone.make_aware(datetime.combine(day, time(23, 59, 59)))


def responses_closed_error(campaign):
    """Почему отклик по кампании уже не принять — сообщение или None."""
    from django.utils import timezone

    day = response_last_day(campaign)
    if day is not None and day < timezone.localdate():
        return f"Приём заявок по кампании закончился {day:%d.%m.%Y}."
    return None


def refresh_response_deadlines(campaign):
    """Пересчитать срок ожидающих откликов после смены дат кампании или окна приёма контента. Возвращает число строк.

    Если срок сдвинулся позже, напоминание «остались сутки» отправится заново."""
    from .models import Response

    deadline = response_deadline_for(campaign)
    pending = Response.objects.filter(campaign=campaign, status=Response.Status.PENDING).exclude(expires_at=deadline)
    later = pending.filter(expires_at__lt=deadline).update(expires_at=deadline, reminder_sent_at=None)
    return later + pending.update(expires_at=deadline)


def latest_content_end(end_date):
    """Последний допустимый день окна приёма контента для кампании, заканчивающейся end_date."""
    return working_days_before(end_date, CONTENT_END_WORKING_DAYS_BEFORE_END)


def campaign_param_errors(*, payment_type, fixed_price, budget,
                          start_date, end_date, deadline, max_bloggers, taken_slots=0,
                          content_start=None, committed_budget=Decimal("0"), publication_dates=()):
    """Вернуть {поле: сообщение} для несогласованных параметров кампании.

    Принимает итоговые значения полей (после разбора формы/сериализатора).
    Пустые значения не сравниваются — их обязательность проверяется отдельно.
    """
    errors = {}

    if start_date and end_date and end_date < start_date:
        errors["end_date"] = "Дата окончания не может быть раньше даты начала."

    # Окно приёма контента: начало ≤ конец и конец не позже чем за N рабочих дней до окончания кампании.
    # Окно может целиком лежать до старта — это время на подготовку материалов (решение бизнеса 07.10.2026).
    if content_start and deadline and content_start > deadline:
        errors["content_start"] = "Начало приёма контента не может быть позже его окончания."
    if deadline and end_date:
        latest = latest_content_end(end_date)
        if deadline > latest:
            errors["deadline"] = (
                f"Приём контента должен закончиться не позже чем за {CONTENT_END_WORKING_DAYS_BEFORE_END} "
                f"рабочих дней до окончания кампании — не позже {latest:%d.%m.%Y}."
            )

    min_price = settings.CAMPAIGN_MIN_FIXED_PRICE
    if payment_type == Campaign.PaymentType.FIXED and fixed_price and fixed_price < min_price:
        errors["fixed_price"] = f"Минимальная цена за размещение — {_spaced(min_price)}."
    elif payment_type == Campaign.PaymentType.FIXED and fixed_price and budget:
        if fixed_price > budget:
            errors["fixed_price"] = "Цена за размещение не может быть больше бюджета."
        elif max_bloggers and max_bloggers * fixed_price > budget:
            fits = int(budget // fixed_price)
            errors["max_bloggers"] = (
                f"Бюджета хватает на {fits} {_bloggers_word(fits)} "
                f"при цене за размещение {_spaced(fixed_price)}."
            )

    if budget is not None and committed_budget and budget < committed_budget and "budget" not in errors:
        errors["budget"] = (
            f"Сделками по кампании уже занято {_spaced(committed_budget)} — бюджет не может быть меньше."
        )

    # Даты кампании покрывают назначенные даты публикаций (Р10).
    if publication_dates:
        first, last = min(publication_dates), max(publication_dates)
        if start_date and start_date > first and "start_date" not in errors:
            errors["start_date"] = f"Уже назначена публикация на {first:%d.%m.%Y} — начало кампании не может быть позже."
        if end_date and end_date < last and "end_date" not in errors:
            errors["end_date"] = f"Уже назначена публикация на {last:%d.%m.%Y} — окончание кампании не может быть раньше."

    if max_bloggers and taken_slots and max_bloggers < taken_slots and "max_bloggers" not in errors:
        errors["max_bloggers"] = (
            f"По кампании уже занято мест: {taken_slots}. "
            f"Укажите не меньше {taken_slots} или 0 — без лимита."
        )

    return errors


def _bloggers_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return "блогера"
    return "блогеров"


def budget_committed(campaign):
    """Сколько бюджета кампании уже занято: сделки (кроме отменённых) + оплаченные CPA-конверсии.

    Решение бизнеса 06.10.2026, вариант Б: бюджет — лимит всех трат кампании.
    """
    from django.db.models import Sum

    from apps.deals.models import Conversion, Deal

    if campaign is None or campaign.pk is None:
        return Decimal("0")
    from django.db.models.functions import Coalesce

    # Сделка, оплаченная частично по решению претензии, занимает бюджет только оплаченной частью.
    deals = (
        Deal.objects.filter(campaign=campaign)
        .exclude(status=Deal.Status.CANCELLED)
        .aggregate(total=Sum(Coalesce("paid_amount", "amount")))["total"]
    ) or Decimal("0")
    cpa = (
        Conversion.objects.filter(tracking_link__deal__campaign=campaign, credited=True)
        .aggregate(total=Sum("amount"))["total"]
    ) or Decimal("0")
    offers = pending_offers(campaign).aggregate(total=Sum("reserved_amount"))["total"] or Decimal("0")
    return deals + cpa + offers


def budget_usage(campaigns):
    """Разбивка бюджета по кампаниям — {campaign.pk: {budget, offers, deals, paid, remaining}} за три запроса.

    offers — цены в ожидающих офертах (резерв), deals — сделки в работе, paid — завершённые сделки (оплаченная часть)
    и зачтённые CPA-конверсии. offers + deals + paid = budget_committed; remaining = budget_remaining. Суммы — цены
    без комиссии: бюджет ограничивает вознаграждения исполнителям.
    """
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    from apps.deals.models import Conversion, Deal

    from .models import DirectOffer

    campaigns = [c for c in campaigns if c.pk]
    ids = [c.pk for c in campaigns]
    zero = Decimal("0")
    usage = {c.pk: {"budget": c.budget or zero, "offers": zero, "deals": zero, "paid": zero} for c in campaigns}
    for row in (DirectOffer.objects.filter(campaign_id__in=ids, status=DirectOffer.Status.PENDING,
                                           reserved_amount__isnull=False)
                .values("campaign_id").annotate(total=Sum("reserved_amount"))):
        usage[row["campaign_id"]]["offers"] += row["total"] or zero
    for row in (Deal.objects.filter(campaign_id__in=ids).exclude(status=Deal.Status.CANCELLED)
                .values("campaign_id", "status").annotate(total=Sum(Coalesce("paid_amount", "amount")))):
        key = "paid" if row["status"] == Deal.Status.COMPLETED else "deals"
        usage[row["campaign_id"]][key] += row["total"] or zero
    for row in (Conversion.objects.filter(tracking_link__deal__campaign_id__in=ids, credited=True)
                .values("tracking_link__deal__campaign_id").annotate(total=Sum("amount"))):
        usage[row["tracking_link__deal__campaign_id"]]["paid"] += row["total"] or zero
    for item in usage.values():
        item["remaining"] = max(zero, item["budget"] - item["offers"] - item["deals"] - item["paid"])
    return usage


def advertiser_budgets(advertiser):
    """Кошелёк рекламодателя: кампании на модерации / активные / на паузе с разбивкой бюджета, итог и нехватка денег.

    need — сколько нужно свободных денег, чтобы потратить остатки бюджетов (с комиссией по текущей ставке);
    shortage — сколько не хватает (0, если хватает)."""
    from apps.billing.tariffs import commission_amount, commission_percent_for

    from .models import Campaign

    campaigns = list(
        Campaign.objects.filter(
            advertiser=advertiser,
            status__in=(Campaign.Status.MODERATION, Campaign.Status.ACTIVE, Campaign.Status.PAUSED),
        ).order_by("-created_at")
    )
    usage = budget_usage(campaigns)
    rows = [{"campaign": c, **usage[c.pk]} for c in campaigns]
    keys = ("budget", "offers", "deals", "paid", "remaining")
    total = {key: sum((row[key] for row in rows), Decimal("0")) for key in keys}
    percent = commission_percent_for(advertiser)
    need = total["remaining"] + commission_amount(total["remaining"], percent)
    from apps.billing.models import Wallet

    free = Wallet.objects.filter(user=advertiser).values_list("available_balance", flat=True).first() or Decimal("0")
    return {"rows": rows, "total": total, "percent": percent, "need": need, "free": free,
            "shortage": max(Decimal("0"), need - free)}


def budget_remaining(campaign):
    return max(Decimal("0"), (campaign.budget or Decimal("0")) - budget_committed(campaign))


def deal_acceptance_error(campaign, amount):
    """Почему по кампании нельзя создать сделку на amount — или None.

    Одно правило для принятия отклика (сайт и API) и прямого предложения. Вызывать внутри atomic,
    после select_for_update кампании, — тогда два одновременных принятия не превысят ни лимит, ни бюджет.
    """
    from .services import expired_error

    error = expired_error(campaign)
    if error:
        return error
    if campaign.max_bloggers and deals_in_cap(campaign) >= campaign.max_bloggers:
        return f"Достигнут лимит блогеров кампании ({campaign.max_bloggers})."
    remaining = budget_remaining(campaign)
    if amount > remaining:
        return (
            f"Не хватает бюджета кампании: осталось {format_money(remaining)}, а сделка на {format_money(amount)}. "
            f"Увеличьте бюджет (кнопка «Увеличить бюджет» на странице кампании) или отклоните отклик с комментарием."
        )
    return None


def active_response(campaign, blogger):
    """Ожидающий или принятый отклик блогера на кампанию — пока он есть, новый отклик не подать.

    Отклонённый и отозванный отклики не мешают: после отклонения блогер может откликнуться снова
    (решение бизнеса 06.10.2026). Одно правило для сайта и API.
    """
    from .models import Response

    return (
        Response.objects.filter(
            campaign=campaign, blogger=blogger,
            status__in=(Response.Status.PENDING, Response.Status.ACCEPTED),
        )
        .order_by("-created_at")
        .first()
    )


def _spaced(value):
    return format_money(value)
