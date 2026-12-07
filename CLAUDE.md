# CLAUDE.md — Шпаргалка по проекту Mktplace

Это короткая шпаргалка для быстрого старта сессии. Подробные бизнес-правила
и сценарии по каждому модулю — в `openspec/specs/<app>/spec.md` (источник
истины после этой шпаргалки). История решений — в `openspec/changes/archive/`.

Старшинство правил: законодательство Республики Узбекистан → действующая редакция документов
бизнеса (локально, `task/docs/14-11-2026/`) → реестр решений → прежние решения. Документ против
закона — делаем по закону и спрашиваем юристов.

## Стек
Django 5.0 + DRF + PostgreSQL + Redis + Celery + Tailwind CSS (CDN)

## Запуск локально
```bash
docker compose up                        # запустить
docker compose run --rm web python manage.py test apps --noinput   # тесты
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py create_demo_users --reset
docker compose run --rm web python manage.py seed_demo_data
```

## Роли пользователей
- `ADVERTISER` — рекламодатель (создаёт кампании)
- `BLOGGER` — блогер (площадки, отклики)
- `is_staff=True` — администратор (видит всё, `/panel/`)
- Группа Django `"IT Team"` (поверх `is_staff`) — доступ к внутренним тикетам `/tickets/`

## Демо-аккаунты
| Роль | Email | Пароль |
|---|---|---|
| Advertiser | advertiser@demo.com | Demo1234! |
| Blogger | blogger@demo.com | Demo1234! |
| Admin | admin@demo.com | Demo1234! |

## Критические паттерны

### Staff в views — ВСЕГДА ПЕРВЫМ
```python
if user.is_staff:
    obj = get_object_or_404(Model, pk=pk)   # видит всё
elif user.role == User.Role.ADVERTISER:
    obj = get_object_or_404(Model, pk=pk, owner=user)
```

### Статус сделки — только через `apps/deals/services.py`
Сайт, API, таймеры Celery и панель не меняют `deal.status` сами, а вызывают переходы из `apps/deals/services.py`
(`submit_creative`, `approve_creative`, `reject_creative`, `submit_publication`, `complete`, `open_dispute`,
`resolve_dispute`, `cancel`, таймеры `auto_*`). Внутри каждого перехода: `atomic` + `select_for_update`, проверка стороны и
статуса (`TransitionError` с текстом для пользователя), `DealStatusLog.log()` ДО смены статуса (помощник `_move`),
деньги через `BillingService`, системное сообщение в чат, уведомления. Сделка создаётся только `create_deal` —
при акцепте оферты исполнителем (`apps/campaigns/services.accept_direct_offer`); `accept_response` и прямое предложение
лишь направляют оферту (`send_offer`; резерв — при Акцепте). Вызов `send_offer` — подтверждение рекламодателем
Поручения (ПЭТ 6.2): в той же транзакции пишется `Mandate` (условия, комиссия, IP, способ, редакция), оферта идёт от имени
Оператора (`operator_name` / `operator_inn` в контексте шаблонов); сделка — между Оператором и исполнителем. Новый переход — новая функция там же.

### Кампания: срок и деньги
Срок кампании — `apps/campaigns/services.py` (`expired_error`, таймер `auto_complete_expired_campaigns` раз в час:
ACTIVE/PAUSED после `end_date` → COMPLETED, ожидающие отклики и предложения → EXPIRED). Лимит блогеров, бюджет и срок
при создании сделки — одна функция `deal_acceptance_error`. Деньги двигаются только через `BillingService` (строго,
без `max(0)`; выплата вывода — `complete_withdrawal`, тип PAYOUT); в Django admin денежные и статусные поля — только чтение.

### Креатив сделки — одобрение ведёт в WAITING_PUBLICATION, повторной отправки нет
Одобрение креатива (веб `deal_approve_creative`, DRF `approve-creative`, Celery `auto_approve_creative`)
переводит сделку ON_APPROVAL → WAITING_PUBLICATION. Признак «креатив одобрен» — поле
`creative_approved_at`, а не статус: при заполненном поле отправка креатива отклоняется (так закрыты и
старые сделки, одобренные в IN_PROGRESS). Публикация принимается из IN_PROGRESS (креатив пропущен) и
WAITING_PUBLICATION; рекламодатель отменяет сделку из WAITING_PAYMENT / IN_PROGRESS / WAITING_PUBLICATION,
блогер — только из WAITING_PAYMENT.
Порядок согласования — условие оферты (#34): `Campaign.approval_required` (по умолчанию да),
`content_lead_days` (5) и `review_days` (2) рабочих дней копируются в сделку из снимка оферты (`approval_terms`;
сделки и оферты до правила — без обязательного согласования). При `deal.approval_required` публикация — только после
согласования, автоодобрения нет (`auto_approve_creative` берёт только сделки без него), истёкший срок рассмотрения —
уведомление обеим сторонам (`notify_overdue_reviews`). Тестам с датой в оферте — `apps.campaigns.testing.publication_day`
(учитывает срок сдачи); самая ранняя дата при сроке сдачи — `earliest_day_with_lead` (не `working_days_after` от
сегодня: в выходные они расходятся). Дата публикации меняется только переносом по согласию сторон (`propose/accept/
decline_publication_date`, #33); просрочка — `Deal.overdue_days`, без автоотмены.

### Денежные итоги — только через `apps/billing/metrics.py`
`BillingService` пишет списания (`PAYMENT`, `RESERVE`, `WITHDRAWAL`) с минусом, зачисления — с плюсом; отдельной
транзакции «комиссия» нет (комиссия = |PAYMENT| − EARNING). Доход платформы, оборот, траты, заработок и топы считаются
функциями `metrics` (сумма по модулю), а не своим `Sum("amount")` во view — так 06.10.2026 доход админа показывал
−1.85 × оборот. В тестах деньги проводить через `BillingService`, а не создавать `Transaction` вручную со своим знаком.

### Кампания для блогера — только ACTIVE
```python
campaign = get_object_or_404(Campaign, pk=pk, status=Campaign.Status.ACTIVE)
```

### Round-robin по Django-группе — всегда с запасным вариантом в очереди
Если что-то назначается автоматически по членству в группе (`assign_reviewer`
и т.п.), пустая группа — не гипотетический случай, а то, что реально
случилось на проде 19.09.2026: `assign_reviewer()` вернул `None`, заявки
остались с `assigned_to=NULL` и не показывались никому и никогда (см.
openspec/changes/archive/2026-09-20-fix-registration-reviewer-and-deploy-gaps).
Очередь для такой сущности обязана иметь запасной вариант — показывать
неназначенные записи участникам той же группы, а не только `assigned_to=user`
без альтернативы (пример: `_legal_entity_queue` в
`apps/web/views/registration.py`). Плюс — заводить Django system check
(`django.core.checks`, см. `apps/registration/checks.py`), который
предупреждает `manage.py check`/`migrate`, если группа пуста, а не полагаться
на то, что кто-то заметит пустую очередь вручную.

### web/celery/celery-beat — один и тот же образ, проверяй после каждого деплоя
Все три сервиса в `docker-compose*.yml` держат общий тег `image:
mktplace-app:latest` — без него `docker compose build web` тегирует только
web, а celery/celery-beat тихо остаются на старом образе. Один раз это уже
стоило продакшну потерянной Celery-задачи (`send_blogger_sms_credentials`,
19.09.2026, см. тот же openspec change) — новые задачи на старом образе
регистрируются брокером как unregistered и отбрасываются без единой видимой
ошибки. После любого деплоя — проверять, что у web, celery и celery-beat один и тот же
образ: `docker inspect -f '{{.Image}}' mktplace-web-1 mktplace-celery-1 mktplace-celery-beat-1`
(три одинаковых id) и `docker exec mktplace-celery-1 celery -A config inspect registered`
(новые задачи в списке) — см. `docs/DEPLOY.md`, раздел «Проверка работоспособности».
`migrate` и `collectstatic` выполняет только web: у celery/celery-beat в `docker-compose.vps.yml`
задан `SKIP_MIGRATIONS=1` (иначе при выпуске с новой миграцией они гоняются с web и один
падает с `DuplicateTable`).

### Защита публичных форм и API — IP клиента только через `client_ip()`
IP для лимитов и блокировок берётся функцией `apps.users.security.client_ip(request)`
(заголовок `X-Real-IP`, который nginx каждый раз перезаписывает), а не первым элементом
`X-Forwarded-For`: тот клиент подделывает одним заголовком и обходит лимит
(`apps/web/views/cpa.py` пока берёт именно `X-Forwarded-For`). Доверять `X-Real-IP` можно,
только пока порт приложения не открыт наружу — в `docker-compose.vps.yml` он привязан к
`127.0.0.1`. Публичная форма проверяется через `security.check_public_form()` (лимит по IP →
honeypot `hp_note` → капча Turnstile, если заданы `TURNSTILE_*`) и подключает
`templates/partials/bot_protection.html`; лимиты и блокировки полностью отключаются
`RATELIMIT_ENABLED=False` (в тестах выключены по умолчанию). Блокировка IP — модель
`BlockedIP` + `BlockedIPMiddleware`; автоблок включается `AUTOBLOCK_ENABLED=True`. Детали и
состояние на сервере — `docs/DEPLOY.md`, раздел «Защита от ботов и перегрузки».

### Сделка по условиям оферты: выплата, претензия, выход, комиссия (#35–#38, #42, #43)
Условия оферты — снимок кампании в `DirectOffer.terms` (поля карточки #42: задание, критерии приёмки, мин. срок
сохранения, доказательства, права); показывать через `apps.web.campaign_proposals.describe_terms`. В сделку из снимка:
`approval_terms`, `placement_terms` и комиссия из оферты (`create_deal`). Признак «сделка по новым условиям» —
`Deal.on_package_terms` (есть `min_retention_days`); старые сделки живут по прежним правилам (72 ч, отмена, 15% из суммы).
- Выплата — `Deal.payout_due` (поздний из: 3 рабочих дня на претензию, если не «принята», и конец срока сохранения);
  «Принять публикацию» — `confirm_publication` без оплаты; таймер `auto_complete_overdue`.
- Претензия — `open_claim` / `add_claim_materials` / `resolve_claim` (5 решений, раздел — `BillingService.split_deal_payment`);
  старых `open_dispute`/`resolve_dispute` нет. Бюджет кампании — по `paid_amount`, если он есть.
- Одностороннего отказа по новым условиям нет — `propose/accept/decline_termination`, полный возврат без комиссии (ПР 7.7).
- Две платы (ПР 7, с 14.11.2026): комиссия рекламодателя — по тарифу (`apps/billing/tariffs.py`: `Tariff` / `TariffAssignment`,
  по умолчанию «Бесплатно» 10%; особая — `SpecialTariff`), сверх цены, резерв = цена + комиссия (`reserved_total`); плата
  исполнителя — `contractor_fee_percent_for` (`ContractorFeeRate` или `CONTRACTOR_FEE_PERCENT`, 10%), внутри цены, удерживается
  зачётом при оплате (`Deal.contractor_fee_withheld`), `blogger_earning` = цена − плата. Обе фиксируются при оферте и копируются
  в сделку (`Deal.two_fees`); раздел по претензии — обе от принятой части; компенсация — без комиссии рекламодателя (ПР 7.5), с
  платой исполнителя. Доход платформы — |PAYMENT| − EARNING (обе платы), комиссия рекламодателя по сделке —
  `metrics.deal_commission` (без платы исполнителя). Ставку в тексте — `formatting.format_percent`, не `Decimal.normalize()`.
- Бюджет кампании — стоимость услуг исполнителей, комиссия сверх него (ПР 7.1, 7.3). Тариф задаёт минимальный бюджет и лимит
  кампаний в месяц — `min_budget_error`, `campaign_limit_error` в `moderation_error` (лимит — по `Campaign.submitted_at`, первой
  отправке; отклонённые не считаются, демо не ограничены). Тариф назначает сотрудник в `/panel/users/`.
- Закрытая кампания — `Campaign.visibility`; что видит исполнитель — только `campaigns_visible_to(blogger)` (веб и API).
- На модерацию — `moderation_error` (даты, обязательные поля карточки, разрешительный документ — `permit_error`, тариф).
- Тестам: `apps.campaigns.testing` — `CARD_FIELDS`, `CLAIM_FIELDS`, `publication_day`, `deal_from_response`.

### Загруженные файлы — только через проверку прав, доступ сотрудника к ПД — в журнал
`/media/<path>` отдаёт `apps/web/views/media.py` во всех окружениях (nginx каталог media не раздаёт): файл должен быть
записан в своей модели, права — по каталогу (`RULES`: материалы сделки — сторонам, документы статуса и разрешения —
владельцу, тикеты — «IT Team», аватары/логотипы/картинки кампаний — вошедшим; сотрудник — всё), иначе 404; в браузере
открываются только картинки, PDF и видео, остальное — скачиванием. Новый `FileField` — новый каталог в `RULES`, иначе
файл не откроется никому. Сотрудник открыл чужой документ, карточку или реестр юрлиц, очередь документов или реквизитов —
`apps.users.pd_access.log_access` (журнал `PersonalDataAccess`, Django admin, только чтение, суперпользователю).

### Выплаты по сделкам, ЭСФ и выгрузка для бухгалтерии (13.10.2026, #59–#61)
Платёжного партнёра и карт нет — деньги ходят только через банковский счёт оператора. Блогер заявку на вывод не
подаёт: при каждой оплате сделки (`complete`, платящие ветки `resolve_claim`) `BillingService` после EARNING сразу
создаёт выплату по сделке — `WithdrawalRequest(kind=DEAL, deal=…)` — и переводит сумму в `on_withdrawal`
(`_open_deal_payout`); «Доступно» у исполнителя всегда 0, остаток до перехода ставит в реестр сотрудник. Реестр выплат —
`/panel/withdrawals/` (демо скрыты по умолчанию, `?demo=1`): «Проведено» = `complete_withdrawal` (PAYOUT, отказ при
`blocked_reasons`: «нет подтверждённых реквизитов», «ждёт ЭСФ исполнителя»), «Отклонить» — причина обязательна, REFUND
на баланс, «Выплатить повторно» — `reissue_deal_payout`; одна не отклонённая выплата на сделку (constraint). ЭСФ —
модель `EInvoice` и `apps/billing/esf.py` (без денег): `open_for_deal` в `deals.services._after_payout` (WAITING для
категорий `ESF_REQUIRED_CATEGORIES`, иначе NOT_REQUIRED), статус ставит сотрудник через `esf.set_status` (отклонение/
расхождение → уведомление сотрудникам), ЭСФ платформы на комиссию заводится при проведении выплаты; оператор ЭДО —
новый класс `EsfProvider` (#63), вызывающие не меняются. Номер договора — `Deal.contract_number` («UB-<id>»). Итоги и
выгрузка для бухгалтерии — `/panel/finance/` (`metrics.period_totals` / `daily_totals`, `apps/billing/exports.py`,
журнал ПД). Удержание НДФЛ (#47) добавится полем `tax_amount` выплаты и типом транзакции TAX — не хардкодить
«PAYOUT = сумма выплаты». API `POST /api/v1/billing/withdrawals/` убран.

### Отчёт комиссионера рекламодателю (ПР 8.9, с 15.11.2026)
Ежедневная задача `apps.billing.tasks.commission_reports` в первый день месяца формирует `CommissionReport` за прошлый месяц
каждому рекламодателю с движениями денег (`apps/billing/commission_reports.py`, суммы — `metrics.advertiser_month_report`:
стоимость услуг = выплата + зачёт платы исполнителя, комиссия, возвраты, резерв, остатки) и принимает отчёты без возражений
через 10 рабочих дней. Рекламодатель — `/wallet/reports/` (Excel, «Направить возражение»), сотрудник — `/panel/commission-reports/`.

### Согласия, обращения по ПД, закрытие аккаунта
Согласия — журнал `Consent` (только дополняется, `apps/users/consents.py`): условия и ПД обязательны в форме заявки рекламодателя,
форме блогера и API, рассылки и показ в каталоге отдельно. Каталог показывает только `BloggerProfile.show_in_catalog`. Окно принятия новой
редакции — `LegalAcceptanceMiddleware`, включается настройкой `LEGAL_EDITION`, пока она пуста, окна нет. Обращения — `DataRequest`
(`apps/users/data_requests.py`): срок 10 дней на сведения, 3 дня на остальное, очередь `/panel/data-requests/`. Закрытие аккаунта —
только `close_account`: удаляет профиль, файлы документов статуса, реквизиты, данные OneID; сделки, расчёты и журналы остаются; мешают
незавершённые сделки, претензии, кампании, неоплаченные счета и деньги на балансе.

### Пополнение по счёту и возврат остатка
Пополнение — только счётом `PaymentInvoice` (`apps/billing/topups.py`): снимок реквизитов оператора, печатная форма, очередь `/panel/invoices/`,
зачисление суммы из выписки (`BillingService.credit_invoice`), счёт плательщика хранится. Форма скрыта, пока не заданы `OPERATOR_BANK_NAME`,
`OPERATOR_ACCOUNT`, `OPERATOR_MFO`; рекламодателю нужен ИНН, демо-аккаунту нет. Неоплаченные счета истекают задачей
`expire_payment_invoices`, поздний перевод сотрудник всё равно зачисляет. Возврат — `BalanceRefund`: при заявке сумма уходит с доступной на
`on_withdrawal`, потом «Передано в банк» → «Проведено» (PAYOUT) или отказ с возвратом на баланс (`/panel/refunds/`).

### Выплаты: чек самозанятого и срок
Самозанятому ЭСФ не нужна: `Deal.self_employed_receipt` вносит блогер на странице сделки, `receipt_confirmed_at` ставит сотрудник в реестре
(`esf.confirm_receipt`), до этого в `blocked_reasons` — «ждёт чек самозанятого». Срок выплаты (ПР 8.2, с 14.11.2026) — 5 рабочих
дней после готовности: `apps/billing/payout_terms.py`, `WithdrawalRequest.deadline_from_basis` / `ready_since` / `pay_by`, `is_late`;
пока есть `blocked_reasons`, срока нет, исполнителю — `notify_payout_missing`. `payout_terms.refresh` вызывать везде, где меняется
причина блокировки (открытие выплаты, реквизиты, статус ЭСФ, чек). Выплаты до правила — `payment_deadline` (`PAYOUT_DAY` следующего
месяца). Проводить раньше срока можно.

### Исполнитель — только с подтверждённым статусом (ПС 5.2, редакция 07.11)
Откликаться (сайт и API), получать оферту (по отклику и прямую), принимать её, попадать в каталог и приглашения может только
блогер с подтверждённой категорией ИП, самозанятый или юрлицо — одна проверка `apps.profiles.admission` (`is_admitted`,
`admitted_q` для запросов). Физлицо видит кампании, вместо формы отклика — `partials/status_required.html`; реквизиты физлицо
подаёт, только если у него уже есть сделка (заключённые до правила доживают). В тестах блогер по умолчанию — подтверждённый
самозанятый (`config.test_runner.Runner` → `apps.profiles.testing`); физлицо — `make_individual(user)`, старая сделка физлица —
`with contracted_before_rule(user): ...`. Демо-блогеры — подтверждённые самозанятые.

### Регистрация рекламодателя и дубли
Рекламодатель только с ИНН: заявка с категорией (`AdvertiserProfile.Category`: юрлицо, ИП, самозанятый), API рекламодателя не создаёт. Занятый
ПИНФЛ с другим телефоном и заблокированный аккаунт не проходят (`blogger_registration_error`, `inn_blocked`); повтор с тем же телефоном работает.
Повторная регистрация и выдача доступа заблокированного не разблокируют. Заявка с занятым ИНН — `has_duplicate`, пометка сотруднику.

### Вид деятельности самозанятого и аккаунт сотрудника (07.12.2026, В20)
Самозанятый-рекламодатель (`validation.is_self_employed_advertiser`) в кампании выбирает вид деятельности из перечня
`platforms.SelfEmployedActivity` (72 вида бизнеса, порядок — `position`, правка и «Действует» — Django admin, не удаляются) вместо
категории: в `CampaignForm` у него нет `category` (и она обнуляется), у остальных нет `activity`; форму создания строить с
`instance=Campaign(advertiser=...)`. Без вида — нет модерации (`activity_error` в `moderation_error` / `moderation_missing`, правка на
паузе — форма и API). Список полей формы зависит от рекламодателя — код, перебирающий `CampaignForm.Meta.fields` по форме с
рекламодателем, пропускает отсутствующие. Сотрудник на боевом сервере — только `manage.py create_staff <email>` (не демо, случайный
пароль один раз, группа «Регистрация юрлиц»; `--superuser`, `--it-team`, `--reset-password`), см. `docs/DEPLOY.md`.

### Документы на бренд и лимит оборота
`CampaignBrandDocument`: отдельный блок на странице кампании, файл видят владелец и сотрудник; при `brand_document_missing` одобрить нельзя.
Пометка у комиссии — `VAT_NOTE`, контекст `vat_note`. Лимит налога с оборота — `metrics.turnover_limit` (`TURNOVER_LIMIT_BRV`, `BRV_AMOUNT`,
`TURNOVER_WARNING_PERCENT`), оборот года без демо-аккаунтов.

### Письма — только через `apps/notifications/emails.py`
Один фирменный шаблон (`templates/base_email.html` + `templates/emails/letter.html`), одна функция на письмо; новое письмо —
функция там же и вызов `emails.send(адрес, emails.<письмо>, ...)` из `NotificationService` или сервиса события, не своя
`send_mail` во view. Письмо собирается в момент события и уходит задачей `send_rendered_email` после фиксации транзакции
(`on_commit`): откат не рассылает, сбой очереди или шаблона не ломает действие. Адрес — только `emails.send_to(user, …)` /
`address_for(user)`: подтверждённый «Email для писем» (`User.contact_email`, `apps/users/contact_email.py`, Р27), иначе логин, если
это настоящий ящик (не `@sms.internal` / `@ddocs.internal`, не демо); логины юрлиц и блогеров служебные. Reply-To — `SUPPORT_EMAIL`, адрес претензий в подвале — `CLAIM_EMAIL`. Ответ формы
поддержки — только вошедшему пользователю на адрес учётной записи. Тестам — `SentMail` из `apps/notifications/tests_emails.py`.

## Структура приложений
```
apps/users/         — Auth, роли, is_demo; security.py / throttling.py / blocklist.py /
                       middleware.py — защита от ботов и блок по IP (BlockedIP),
                       welcome-письмо после подтверждения email (tasks.py)
apps/profiles/      — BloggerProfile, AdvertiserProfile
apps/platforms/     — Platform, Category, PermitDocument
apps/campaigns/     — Campaign, Response, DirectOffer
apps/deals/         — Deal, DealStatusLog, Review, ChatMessage
apps/billing/       — Wallet, Transaction, WithdrawalRequest, TestBalanceGrant
apps/notifications/ — Notification, NotificationService
apps/feedback/      — PlatformReview (отзывы о платформе, /reviews/, проверка сотрудником)
apps/analytics/     — (views в apps/web)
apps/business_queries/ — Ticket (внутр. тикеты ИТ), BusinessQuery/Question/Submission
                          (опросники A/B для бизнеса без аккаунта, /bq/<token>/)
apps/registration/  — LegalEntityApplication, IdentityVerification (OneID),
                       IPApplication — регистрация юрлиц + подтверждение
                       статуса ИП блогера. Ддокс/OneID/SMS — заглушки
                       (apps/registration/services.py), реальных интеграций нет.
apps/web/           — Django Templates frontend
  views/auth.py, campaigns.py, deals.py, platforms.py,
  profiles.py, billing.py, catalog.py, admin_panel.py,
  notifications.py, analytics.py, cpa.py, pages.py, permits.py,
  business_queries.py, registration.py
```

## URL namespace: `web:`
Все URL в шаблонах: `{% url 'web:landing' %}` (НЕ `web:home`)

## Что реализовано (Sprint 11 — последний)
- Auth, профили, площадки, кампании, отклики, сделки
- Биллинг (эскроу, вывод, test balance grant)
- Каталог блогеров + DirectOffer
- In-app уведомления
- Отзывы + аналитика + чат + согласование креатива
- CPA-модель (TrackingLink, ClickLog, Conversion)
- Quality: Celery VPS, rate limiting, пагинация, views refactor
- Legal: PermitDocument (ЗРУ-701), retention fields, terms/oferta страницы
- Smoke-тесты по ролям (520 тестов)
- Защита от ботов: лимиты входа/сброса пароля/публичных форм/API, honeypot, Turnstile (по ключам),
  блок IP вручную и автоматически, лимиты nginx, fail2ban, ufw (см. `docs/DEPLOY.md`)
- business_queries: внутренние тикеты ИТ + опросники A/B для бизнеса без аккаунта
- registration: регистрация юрлиц (ИНН, закрепление за сотрудником, ручной Ддокс,
  одноразовая выдача пароля) + подтверждение личности блогера через OneID и статуса
  ИП по документу. Внешние сервисы (Ддокс/OneID/MyID/SMS) — заглушки до реальных
  доступов; известный открытый пробел — нет способа пополнить кошелёк реальными
  деньгами для не-демо пользователей (см. openspec/changes/archive/2026-09-18-*)
- Реестр юрлиц для админа `/panel/legal-entities/all/` (все заявки, фильтры, выгрузка
  в Excel `?export=xlsx`, карточка `/panel/legal-entities/<pk>/`); личная очередь
  `/panel/legal-entities/` осталась отдельно. Excel — через `openpyxl`, поэтому после
  деплоя образ надо пересобирать; строки в ячейки пишутся как текст (защита от формул
  из публичной формы). См. openspec/changes/archive/2026-09-20-add-legal-entity-registry
- Уведомления кликабельны: у `Notification` есть поле `url`, `NotificationService.notify(..., url=...)`
  сохраняет цель (заявка юрлица → `/panel/legal-entities/<pk>/`, кампания, кошелёк и т.д.),
  свойство `target_url` даёт запасной адрес для старых записей. Новый тип уведомления —
  передавать `url` через `reverse("web:...")`. Гасить уведомление во view не нужно: `NotificationResolveMiddleware`
  отмечает прочитанными уведомления пользователя, когда он открыл их страницу. Цели: `url`, страница сделки
  (`related_deal`) и страница кампании (`related_campaign`, параметр `campaign=` в `notify`). Отметка ставится до
  отрисовки, чтобы значок на этой же странице был верным, и откатывается, если ответ не 200. Переход, сделанный
  через API, обязан уведомлять так же, как тот же переход на сайте.
- Форма кампании и модерация: параметры кампании (даты, цена ≤ бюджета, макс. блогеров × цена ≤ бюджета)
  проверяет одна функция `apps/campaigns/validation.py` — и в веб-форме, и в API; суммы вводятся с
  пробелами по разрядам (`SpacedDecimalField`, `static/js/number-input.js`, кнопки −/+ в `partials/number_input.html`),
  выводятся фильтром `money` (`{% load money %}`), в Python-текстах — `apps.billing.formatting.format_money`; не
  `floatformat` и не `:,.0f` (тест-страж `tests_display_consistency`). Форма кампании — `novalidate`, ошибки даёт сервер;
  у дат `min` = сегодня (только календарь), шаг бюджета — 100 000; чего не хватает для модерации — списком
  `moderation_missing` (блок на странице черновика), отправку проверяет `moderation_error`. Карточка кампании для модератора `/panel/campaigns/<pk>/`, причина отклонения
  обязательна, отклонённую кампанию рекламодатель отправляет повторно. CPA-кампания создаётся через веб.
- Вход юрлица по ИНН: поле «Логин» принимает email или ИНН (9 цифр, пробелы игнорируются). Формат ИНН —
  `apps.registration.validators.validate_inn` (на поле модели, в публичной форме, при выдаче доступа). Аккаунт юрлица
  по-прежнему хранится под служебным email `legal.<ИНН>@ddocs.internal` (формат — только через
  `apps.registration.services.legal_entity_login`), старый логин тоже работает; сотруднику логин показывается
  как ИНН (`User.login_display`) — при выдаче доступа, в очереди, карточке, реестре и Excel.
- Решения бизнеса по кампаниям (04.10.2026): кампанию на паузе можно редактировать — сохранение отправляет её
  на повторную модерацию (`EDITABLE_STATUSES` в `apps/campaigns/validation.py`, веб и API); минимальная цена
  за размещение — `CAMPAIGN_MIN_FIXED_PRICE` (10 000); «Макс. блогеров» не ниже числа занятых мест
  (`deals_in_cap()` — одна функция и для принятия отклика, и для правки); 17 категорий загружены миграцией
  `platforms.0004_business_categories` (общий список для кампаний и площадок).
- Дашборды ведут к действию: плашки — ссылки, блок «Требует действия» у блогера и рекламодателя, строки сделок
  кликабельны целиком, `deal_list?status=active|<статус>`; «Мои отклики» блогера `/my/responses/`
  (`web:my_responses`); в откликах у рекламодателя — данные блогера (ник, соцсеть, подписчики, ER, рейтинг,
  `deals_count`) без N+1; цена отклика вводится с разрядами и разбирается на сервере. Русская подпись статуса
  сделки — `templates/deals/_status_label.html`. Подсветка при наведении — только у `a.card-dark`. У блогера в
  «Требует действия» первыми — оферты; у обеих сторон — перенос даты от второй стороны (`date_changes_to_answer`,
  ссылка на `#date-change`); пометки в строке сделки (свой перенос «ждём ответа», «Публикация принята — оплата») —
  `deals/_row_notes.html` с `with_own_date_change`.
- Правки модератора: в карточке кампании на модерации — «Предложить правки» (`/panel/campaigns/<pk>/propose/`,
  форма кампании в режиме `proposal_mode`). Предложение — `CampaignEditProposal` (одно PENDING на кампанию),
  значения хранятся «сырыми» данными `CampaignForm` и при принятии проходят ту же форму и проверку
  (`apps/web/campaign_proposals.py`). Пока ждём ответа — кампания в MODERATION, одобрить/отклонить нельзя.
  Рекламодатель принял → ACTIVE; отклонил → REJECTED с комментарием модератора как причиной.
- Светлая тема и логотип (04.10.2026): весь сайт светлый в тонах эмблемы (оранжевый `#F97316`, серый текст,
  белые карточки), главная свёрстана по макету из `task/logo/`. Логотип — только через `templates/partials/logo.html`
  (эмблема `static/img/logo.svg` + «UBlogers!», `on_orange=True` для оранжевого фона). Имена классов `card-dark` /
  `input-dark` оставлены, но теперь это светлые стили из `base.html`; в новых шаблонах — `text-gray-*`, а не
  `text-white`/`text-slate-*` (белый текст только на цветных кнопках). Шаблоны сохранять без BOM — он рисует
  пустую полосу над навбаром.
- Увеличение бюджета без модерации (BZ-2, решение бизнеса 07.10.2026): владелец кампании `ACTIVE`/`PAUSED` с
  неистёкшим сроком увеличивает бюджет одной функцией `apps.campaigns.services.increase_budget` (веб и API —
  `POST /campaigns/<pk>/increase-budget/` и `POST /api/v1/campaigns/<pk>/increase-budget/`); статус и
  модерация не меняются, баланс не проверяется (бюджет не замораживается). Снимок `approved_snapshot`
  обновляется тем же бюджетом (`campaign_proposals.mark_approved`), чтобы следующая ре-модерация не показала
  увеличение как непроверенную правку. Уменьшение бюджета — по-прежнему только через обычную правку (пауза →
  правка → модерация, не ниже занятого).
- Бюджеты кампаний в кошельке (#53): разбивка «в офертах / в сделках / выплачено / осталось» — `budget_usage`
  (сгруппированные запросы, сумма = `budget_committed`), кошелёк рекламодателя — `advertiser_budgets` (итог и нехватка
  свободных денег с комиссией по текущей ставке); бюджет не замораживается, резерв — только при оферте.
- Окно приёма контента (BZ-1, решение бизнеса 07.10.2026) может целиком лежать до старта кампании — это время на
  подготовку материалов. Правила — `campaign_param_errors` (веб и API): «с» ≤ «до», «до» не позже чем за 5 рабочих
  дней (пн–пт) до конца кампании, даты не в прошлом. Правила «до ≥ начало кампании» больше нет.
- Срок ответа на отклик (#51, решение 10.10.2026): до конца дня «окончание приёма контента − 2 рабочих дня» (без окна
  — от самого позднего допустимого, без дат кампании — 7 дней): `response_deadline_for` при создании (веб и API), после
  этого дня отклики не принимаются (`responses_closed_error`), правка дат пересчитывает ожидающие
  (`refresh_response_deadlines` — веб, API, принятые правки модератора). Оферта — 3 рабочих дня. Часовая задача
  `auto_expire_responses_and_offers` (beat): за сутки — одно напоминание тому, кто отвечает (`reminder_sent_at`), после
  срока — EXPIRED и уведомления обеим сторонам. Просроченное нельзя принять даже до срабатывания задачи (`is_overdue` в
  `accept_response` / `accept_direct_offer`).
- «Завершить кампанию» досрочно (BZ-4): одна `apps.campaigns.services.complete_campaign` для таймера и владельца
  (`actor=`), последствия одинаковые — отклики и предложения EXPIRED, сделки идут, блогерам со сделками «ваша сделка
  продолжается». Досрочно — из ACTIVE, PAUSED и MODERATION с `approved_snapshot` (`Campaign.can_finish_early`),
  отметка `completed_early_at`, ожидающее предложение правок → CLOSED. API: `complete`; `cancel` делает то же,
  статус CANCELLED больше не ставится.
- Сделка — акцептом индивидуальной оферты (#33): оферта = `DirectOffer` (прямое предложение или по
  отклику, поле `response`), сумма и комиссия фиксируются при направлении, а резервируются в момент Акцепта (ПР 5.4, с 14.11.2026:
  `DirectOffer.reserve_on_accept`, `BillingService.reserve_on_acceptance` — две записи RESERVE: стоимость и комиссия);
  направление проверяет только доступный баланс, не хватает денег при Акцепте — сделки нет, рекламодателю
  `notify_direct_offer_needs_funds`. Оферты, зарезервированные при направлении (09.10–14.11, `reserved_at` при PENDING),
  при отклонении/истечении возвращают резерв `release_offer`. Резерв раздельно в кошельке — `metrics.advertiser_reserves`.
  Ожидающие оферты занимают бюджет и места (`pending_offers` в `validation.py`). Срок акцепта — 3 рабочих дня (`working_days_after`).
  Дата публикации — в оферте и сделке (`publication_date_error`, `publication_calendar`), публикация раньше даты
  отклоняется. Даты кампании обязательны для модерации (`moderation_dates_error`), правка не сужает сроки под
  назначенные публикации. Тестам, которым нужна сделка по отклику, — `apps/campaigns/testing.py`.
- Живой прогон демо 11.10: сумма исполнителю — только `Deal.blogger_earning` (и выплата, и «Будущие выплаты» в кошельке
  блогера); окно оферты показывает точный резерв (`_with_offer_amounts`, цена как в `send_offer`); после входа —
  безопасный `?next=`. `create_demo_users --reset` демо-сотрудника не удаляет (журнал ПД — PROTECT), обновляет на месте.
  Сессии в кэше (Redis), тесты делают `cache.clear()` — не гонять тесты во время проверки в браузере (выкидывает из входа).
- Категория исполнителя и подтверждённые реквизиты выплаты (#39): у блогера —
  `BloggerProfile.category` (физлицо / самозанятый / ИП / юрлицо-исполнитель), по умолчанию физлицо;
  «ИП» доступна только при подтверждённой `IPApplication`. Реквизиты выплаты — `apps.billing.models.PayoutRequisites`
  (карта Uzcard/Humo для физлица и самозанятого, расчётный счёт для ИП и юрлица; кошельков по номеру телефона нет),
  подтверждает сотрудник в очереди `/panel/payout-requisites/`, как и заявки на ИП. Форма вывода (`/wallet/`)
  принимает только сумму — реквизиты берутся из подтверждённой заявки, без неё форма недоступна; `WithdrawalRequest`
  хранит снимок реквизитов на момент создания, смена подтверждённых данных не трогает старые заявки.
- Подтверждение категорий «самозанятый» и «юрлицо-исполнитель» документами (#48): тот же механизм, что уже
  был для ИП — заявка `IPApplication` (поле `target_category`: ip/self_employed/legal_entity, новые типы
  документов `self_employed_cert`/`legal_entity_extract`), общая очередь `/panel/ip-applications/` для всех
  трёх категорий. `BloggerProfile.is_self_employed_confirmed`/`is_legal_entity_confirmed` — как
  `is_ip_confirmed`; `BloggerProfileForm.clean_category` отклоняет выбор любой из трёх категорий без
  подтверждённой заявки. Подтверждение поднимает категорию блогера, только если она ещё «физлицо» (не
  перезаписывает осознанный выбор другой категории). Модель/URL/вьюхи оставлены под именем `IPApplication`/
  `ip_application_*` — расширены, не переименованы (дешевле и без риска, чем заводить три отдельных набора).

## VPS
IP, пароли, логины и всё остальное про текущий сервер — **только** в `key_param.txt`
(в репозиторий не попадает, см. `.gitignore`). Это правило без исключений: ни IP, ни
пароли, ни логины не должны попадать ни в один файл, который коммитится в git — включая
CLAUDE.md, `docs/DEPLOY.md` и любые другие доки. В `docs/DEPLOY.md` — только сама процедура
деплоя (шаги, команды, известные проблемы), с плейсхолдерами вида `SERVER_IP` вместо
реальных значений.

## Деплой (обновление текущего сервера)
Процедура — в `docs/DEPLOY.md` (раздел «Деплой обновлений»); реальные IP и пароль — из
`key_param.txt`, подставлять только локально при запуске команды, не в файлы репозитория.
