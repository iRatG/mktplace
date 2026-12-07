import re
from decimal import Decimal

from django import forms
from django.db import models
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string

from apps.business_queries.models import Ticket
from apps.campaigns.models import CONTENT_TYPE_CHOICES, EVIDENCE_CHOICES, SOCIAL_CHOICES, Campaign, DirectOffer
from apps.campaigns.validation import (
    ACTIVITY_REQUIRED_MESSAGE, budget_committed, campaign_param_errors, card_required_errors, deals_in_cap,
    is_self_employed_advertiser, past_date_errors, permit_error, scheduled_publication_dates,
)
from apps.platforms.models import Category, PermitDocument, Platform, SelfEmployedActivity
from apps.profiles.models import AdvertiserProfile, BloggerProfile
from apps.registration.models import IPApplication, LegalEntityApplication
from apps.registration.validators import INN_ERROR, is_valid_inn
from apps.users import consents
from apps.users.models import Consent, DataRequest, User


class SupportMessageForm(forms.Form):
    name = forms.CharField(max_length=150)
    email = forms.EmailField()
    message = forms.CharField(widget=forms.Textarea)


def _strip_spaces(value):
    """«1 500 000» → «1500000»: убрать пробелы и NBSP между разрядами."""
    if isinstance(value, str):
        # \s в str-регэкспе ловит и NBSP (U+00A0, U+202F)
        return re.sub(r"\s", "", value)
    return value


class SpacedDecimalField(forms.DecimalField):
    """DecimalField, принимающий сумму с пробелами между разрядами."""

    def to_python(self, value):
        return super().to_python(_strip_spaces(value))


class SpacedIntegerField(forms.IntegerField):
    """IntegerField, принимающий число с пробелами между разрядами."""

    def to_python(self, value):
        return super().to_python(_strip_spaces(value))


class CampaignForm(forms.ModelForm):
    CONTENT_TYPE_CHOICES = CONTENT_TYPE_CHOICES
    SOCIAL_CHOICES = SOCIAL_CHOICES

    content_types = forms.MultipleChoiceField(
        choices=CONTENT_TYPE_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Форматы контента",
    )
    evidence_required = forms.MultipleChoiceField(
        choices=EVIDENCE_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Доказательства исполнения",
    )
    allowed_socials = forms.MultipleChoiceField(
        choices=SOCIAL_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Площадки",
    )

    class Meta:
        model = Campaign
        fields = [
            "name", "category", "activity", "subject", "description",
            "payment_type", "fixed_price", "budget",
            "cpa_type", "cpa_rate", "cpa_tracking_url",
            "start_date", "end_date", "content_start", "deadline",
            "min_subscribers", "content_types", "allowed_socials",
            "max_bloggers",
            "visibility", "approval_required", "content_lead_days", "review_days",
            "content_units", "key_message", "mandatory_points", "disclosures", "forbidden_phrases",
            "content_restrictions", "visual_requirements", "tags_requirements",
            "acceptance_criteria", "min_retention_days", "evidence_required", "rights_owner", "reuse_allowed",
        ]
        field_classes = {
            "fixed_price": SpacedDecimalField,
            "budget": SpacedDecimalField,
            "cpa_rate": SpacedDecimalField,
            "min_subscribers": SpacedIntegerField,
            "max_bloggers": SpacedIntegerField,
        }
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "content_start": forms.DateInput(attrs={"type": "date"}),
            "deadline": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.all()
        self.fields["category"].required = False
        # Самозанятый выбирает вид деятельности из перечня вместо категории (Б-31.10-5, В20); без рекламодателя
        # (список полей для предложения правок) — оба поля.
        advertiser = self.instance.advertiser if self.instance.advertiser_id else None
        self.self_employed = is_self_employed_advertiser(advertiser)
        current = self.instance.activity_id
        self.fields["activity"].queryset = SelfEmployedActivity.objects.filter(
            models.Q(is_active=True) | models.Q(pk=current)
        )
        self.fields["activity"].required = False
        self.fields["activity"].empty_label = "— выберите вид деятельности —"
        if advertiser is not None:
            del self.fields["category" if self.self_employed else "activity"]
        self.fields["description"].required = False
        self.fields["subject"].required = False
        # Сроки согласования: пусто — значения по умолчанию (5 и 2 рабочих дня).
        self.fields["content_lead_days"].required = False
        self.fields["review_days"].required = False
        self.fields["content_units"].required = False
        self.fields["min_retention_days"].required = False
        self.fields["rights_owner"].required = False
        self.fields["visibility"].required = False
        # Restore saved multi-values from JSON list
        if self.instance.pk:
            self.initial["content_types"] = self.instance.content_types
            self.initial["allowed_socials"] = self.instance.allowed_socials
            self.initial["evidence_required"] = self.instance.evidence_required

    def clean(self):
        cleaned = super().clean()
        payment_type = cleaned.get("payment_type")
        for name in ("content_lead_days", "review_days", "content_units", "min_retention_days", "rights_owner",
                     "visibility"):
            if name in cleaned and cleaned[name] in (None, ""):
                cleaned[name] = Campaign._meta.get_field(name).default

        # Fixed: обязательна fixed_price > 0
        if payment_type == Campaign.PaymentType.FIXED:
            if not cleaned.get("fixed_price"):
                self.add_error("fixed_price", "Укажите фиксированную цену.")
            elif cleaned["fixed_price"] <= 0:
                self.add_error("fixed_price", "Цена должна быть больше нуля.")

        # CPA: cpa_type и cpa_rate обязательны, cpa_rate > 0
        if payment_type == Campaign.PaymentType.CPA:
            if not cleaned.get("cpa_type"):
                self.add_error("cpa_type", "Укажите тип CPA конверсии.")
            if not cleaned.get("cpa_rate"):
                self.add_error("cpa_rate", "Укажите ставку за конверсию.")
            elif cleaned["cpa_rate"] <= 0:
                self.add_error("cpa_rate", "Ставка должна быть больше нуля.")

        # budget > 0
        budget = cleaned.get("budget")
        if budget is not None and budget <= 0:
            self.add_error("budget", "Бюджет должен быть больше нуля.")

        # Даты не в прошлом — только новые или изменённые (одно правило с API).
        for name, message in past_date_errors(cleaned, self.instance).items():
            self.add_error(name, message)

        # Правка на паузе уходит на модерацию — даты кампании обязательны (Р4).
        if self.instance.pk and self.instance.status == Campaign.Status.PAUSED:
            for name in ("start_date", "end_date"):
                if not cleaned.get(name) and name not in self.errors:
                    self.add_error(name, "Укажите дату — без неё правку нельзя отправить на модерацию.")
            for name, message in card_required_errors(cleaned).items():
                if name not in self.errors:
                    self.add_error(name, message)
            from types import SimpleNamespace

            error = permit_error(SimpleNamespace(category=cleaned.get("category"), advertiser=self.instance.advertiser))
            if error and "category" not in self.errors:
                self.add_error("category", error)
            if self.self_employed and not cleaned.get("activity") and "activity" not in self.errors:
                self.add_error("activity", ACTIVITY_REQUIRED_MESSAGE)

        if self.self_employed:
            # Категория у самозанятого не выбирается — и старая не остаётся лазейкой.
            self.instance.category = None

        errors = campaign_param_errors(
            payment_type=payment_type,
            fixed_price=cleaned.get("fixed_price"),
            budget=cleaned.get("budget"),
            start_date=cleaned.get("start_date"),
            end_date=cleaned.get("end_date"),
            deadline=cleaned.get("deadline"),
            content_start=cleaned.get("content_start"),
            max_bloggers=cleaned.get("max_bloggers"),
            taken_slots=deals_in_cap(self.instance),
            committed_budget=budget_committed(self.instance),
            publication_dates=scheduled_publication_dates(self.instance),
        )
        for field, message in errors.items():
            if field not in self.errors:
                self.add_error(field, message)

        return cleaned


class LoginForm(forms.Form):
    # Логин: email или ИНН юрлица (9 цифр) — разбирает login_view.
    email = forms.CharField(max_length=254, widget=forms.TextInput(attrs={"autocomplete": "username"}))
    password = forms.CharField(widget=forms.PasswordInput())


class RegisterForm(forms.Form):
    email = forms.EmailField()
    role = forms.ChoiceField(choices=User.Role.choices)
    password1 = forms.CharField(widget=forms.PasswordInput())
    password2 = forms.CharField(widget=forms.PasswordInput())

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.objects.filter(email=email).exists():
            raise ValidationError("Пользователь с таким email уже зарегистрирован.")
        return email

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get("password1")
        p2 = cleaned.get("password2")
        if p1 and p2 and p1 != p2:
            raise ValidationError("Пароли не совпадают.")
        if p1:
            try:
                validate_password(p1)
            except ValidationError as e:
                raise ValidationError(list(e.messages))
        return cleaned


class PasswordResetRequestForm(forms.Form):
    email = forms.EmailField()


class PasswordResetConfirmForm(forms.Form):
    password1 = forms.CharField(widget=forms.PasswordInput())
    password2 = forms.CharField(widget=forms.PasswordInput())

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get("password1")
        p2 = cleaned.get("password2")
        if p1 and p2 and p1 != p2:
            raise ValidationError("Пароли не совпадают.")
        if p1:
            try:
                validate_password(p1)
            except ValidationError as e:
                raise ValidationError(list(e.messages))
        return cleaned


class BloggerProfileForm(forms.ModelForm):
    class Meta:
        model = BloggerProfile
        fields = ["nickname", "bio", "category"]
        widgets = {
            "bio": forms.Textarea(attrs={"rows": 4}),
        }

    def clean_category(self):
        category = self.cleaned_data["category"]
        confirmation_required = {
            BloggerProfile.Category.IP: (self.instance.is_ip_confirmed, "статус ИП"),
            BloggerProfile.Category.SELF_EMPLOYED: (self.instance.is_self_employed_confirmed, "статус самозанятого"),
            BloggerProfile.Category.LEGAL_ENTITY: (self.instance.is_legal_entity_confirmed, "статус юрлица-исполнителя"),
        }
        if category in confirmation_required:
            confirmed, label = confirmation_required[category]
            if not confirmed:
                raise ValidationError(f"Сначала подтвердите {label} — подайте заявку с документом.")
        return category


class AdvertiserProfileForm(forms.ModelForm):
    class Meta:
        model = AdvertiserProfile
        fields = ["company_name", "industry", "contact_name", "phone", "website", "description"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
        }


class PlatformForm(forms.ModelForm):
    categories = forms.ModelMultipleChoiceField(
        queryset=Category.objects.all(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Тематики",
    )

    class Meta:
        model = Platform
        fields = [
            "social_type", "url", "categories",
            "subscribers", "avg_views", "engagement_rate",
            "price_post", "price_stories", "price_video", "price_review",
        ]


# ── Catalog (Module 10) ───────────────────────────────────────────────────────

class CatalogFilterForm(forms.Form):
    """GET-форма фильтрации каталога блогерских площадок (Модуль 10).

    Все поля необязательны. Применяется в blogger_catalog view.

    Фильтры:
        social_type      — тип соцсети (Platform.SocialType choices)
        category         — тематика площадки (Category FK, pk)
        min_subscribers  — подписчики от
        max_subscribers  — подписчики до
        min_price        — цена за пост от (Platform.price_post)
        max_price        — цена за пост до
        min_er           — ER% от (Platform.engagement_rate)
        max_er           — ER% до
        min_rating       — минимальный рейтинг (BloggerProfile.rating, 0–5)
        sort             — порядок сортировки результатов
                           По умолчанию (пусто): рейтинг блогера по убыванию.
    """

    SORT_CHOICES = [
        ("", "По умолчанию"),
        ("-subscribers", "Подписчики (больше)"),
        ("-engagement_rate", "ER% (больше)"),
        ("price_post", "Цена (меньше)"),
        ("-price_post", "Цена (больше)"),
        ("-created_at", "Новые первые"),
    ]

    social_type = forms.ChoiceField(
        choices=[("", "Все соцсети")] + Platform.SocialType.choices,
        required=False,
        label="Соцсеть",
    )
    category = forms.ModelChoiceField(
        queryset=Category.objects.all(),
        required=False,
        empty_label="Все тематики",
        label="Тематика",
    )
    min_subscribers = forms.IntegerField(
        required=False, min_value=0, label="Подписчиков от",
        widget=forms.NumberInput(attrs={"placeholder": "0"}),
    )
    max_subscribers = forms.IntegerField(
        required=False, min_value=0, label="Подписчиков до",
        widget=forms.NumberInput(attrs={"placeholder": "любое"}),
    )
    min_price = forms.DecimalField(
        required=False, min_value=0, label="Цена от",
        widget=forms.NumberInput(attrs={"placeholder": "0"}),
    )
    max_price = forms.DecimalField(
        required=False, min_value=0, label="Цена до",
        widget=forms.NumberInput(attrs={"placeholder": "любая"}),
    )
    min_er = forms.DecimalField(
        required=False, min_value=0, label="ER% от",
        widget=forms.NumberInput(attrs={"placeholder": "0", "step": "0.1"}),
    )
    max_er = forms.DecimalField(
        required=False, min_value=0, label="ER% до",
        widget=forms.NumberInput(attrs={"placeholder": "любой", "step": "0.1"}),
    )
    min_rating = forms.DecimalField(
        required=False, min_value=0, max_value=5, label="Рейтинг от",
        widget=forms.NumberInput(attrs={"placeholder": "0", "step": "0.1"}),
    )
    sort = forms.ChoiceField(choices=SORT_CHOICES, required=False, label="Сортировка")


class DirectOfferForm(forms.Form):
    """Форма создания прямого предложения от рекламодателя блогеру (Модуль 10).

    Инициализируется с обязательным аргументом advertiser (User):
        form = DirectOfferForm(advertiser=request.user, data=request.POST)

    Поля:
        campaign       — одна из ACTIVE кампаний текущего рекламодателя (ModelChoiceField)
        content_type   — тип контента (post / stories / video / review / reels)
        proposed_price — предлагаемая цена за размещение (необязательно;
                         если пусто — используется campaign.fixed_price)
        message        — произвольное сообщение блогеру (необязательно)

    __init__:
        Ограничивает queryset кампаний: только advertiser=advertiser, status=ACTIVE.
    """

    CONTENT_TYPE_CHOICES = CONTENT_TYPE_CHOICES

    campaign = forms.ModelChoiceField(
        queryset=Campaign.objects.none(),
        label="Кампания",
        empty_label="Выберите кампанию",
    )
    content_type = forms.ChoiceField(choices=CONTENT_TYPE_CHOICES, label="Тип контента")
    proposed_price = forms.DecimalField(
        required=False, min_value=0, label="Предлагаемая цена",
        widget=forms.NumberInput(attrs={"placeholder": "оставьте пустым — цена по кампании"}),
    )
    message = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": "Расскажите блогеру о вашем предложении"}),
        required=False,
        label="Сообщение",
    )
    publication_date = forms.DateField(
        label="Дата публикации", widget=forms.DateInput(attrs={"type": "date"}),
        error_messages={"required": "Укажите дату публикации."},
    )

    def __init__(self, advertiser, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["campaign"].queryset = Campaign.objects.filter(
            advertiser=advertiser, status=Campaign.Status.ACTIVE
        )


# ── Reviews (Module 7) ────────────────────────────────────────────────────────

class ReviewForm(forms.Form):
    """Форма отзыва рекламодателя о блогере после завершения сделки (Модуль 7).

    Используется в deal_detail (POST) и deal_review_submit view.

    Поля:
        rating — оценка от 1 до 5 звёзд
        text   — текстовый комментарий (необязательно, до 1000 символов)

    Окно: 7 дней после COMPLETED. Один отзыв на сделку. Проверяется в view.
    """

    RATING_CHOICES = [
        (1, "1 ★ — Плохо"),
        (2, "2 ★ — Ниже среднего"),
        (3, "3 ★ — Нормально"),
        (4, "4 ★ — Хорошо"),
        (5, "5 ★ — Отлично"),
    ]

    rating = forms.IntegerField(
        min_value=1,
        max_value=5,
        label="Оценка",
        widget=forms.Select(choices=RATING_CHOICES),
    )
    text = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": "Расскажите о сотрудничестве"}),
        required=False,
        max_length=1000,
        label="Комментарий",
    )


# ── Category form (Module 13) ─────────────────────────────────────────────────

class CategoryForm(forms.Form):
    """Форма создания категории платформы в админ-панели (Модуль 13).

    Используется в admin_categories view.

    Поля:
        name — человекочитаемое название категории (unique)
        slug — URL-slug (unique)
    """

    name = forms.CharField(max_length=100, label="Название")
    slug = forms.SlugField(max_length=100, label="Slug")


class ChatMessageForm(forms.Form):
    """Форма отправки сообщения в чате сделки (Модуль 7 / Sprint 6).

    Используется в deal_send_message view.
    Доступна сторонам сделки (блогер, рекламодатель) и is_staff.
    После завершения/отмены сделки чат переходит в режим только чтения.

    Поля:
        text — текст сообщения (необязательно если есть file)
        file — прикреплённый файл до 10 МБ (необязательно если есть text)
    """

    text = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "Напишите сообщение..."}),
        max_length=2000,
        required=False,
        label="",
    )
    file = forms.FileField(
        required=False,
        label="",
        help_text="До 10 МБ",
    )

    def clean(self):
        cleaned_data = super().clean()
        text = cleaned_data.get("text", "").strip()
        file = cleaned_data.get("file")
        if not text and not file:
            raise forms.ValidationError("Введите текст или прикрепите файл.")
        return cleaned_data


# ── Creative submit form (Sprint 7) ───────────────────────────────────────────

class CreativeSubmitForm(forms.Form):
    """Форма отправки креатива на согласование (Sprint 7).

    Используется в deal_submit_creative view (только блогер).
    Переводит сделку из IN_PROGRESS → ON_APPROVAL.

    Поля:
        creative_text  — текст креатива (необязательно если есть creative_media)
        creative_media — медиафайл (необязательно если есть creative_text)
    """

    creative_text = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 5, "placeholder": "Текст рекламного поста..."}),
        max_length=5000,
        required=False,
        label="Текст креатива",
    )
    creative_media = forms.FileField(
        required=False,
        label="Медиафайл",
        help_text="Изображение или видео для публикации",
    )

    def clean(self):
        cleaned_data = super().clean()
        text = cleaned_data.get("creative_text", "").strip()
        media = cleaned_data.get("creative_media")
        if not text and not media:
            raise forms.ValidationError("Укажите текст креатива или прикрепите медиафайл.")
        return cleaned_data


class PermitDocumentForm(forms.ModelForm):
    """Форма загрузки разрешительного документа пользователем (REQ-2).

    Позволяет загрузить лицензию/разрешение/уведомление для регулируемой категории.
    Категория ограничена только регулируемыми (is_regulated=True).
    """

    class Meta:
        model = PermitDocument
        fields = ["category", "doc_type", "doc_number", "issued_by", "issued_date", "expires_at", "file"]
        widgets = {
            "issued_date": forms.DateInput(attrs={"type": "date"}),
            "expires_at": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = Category.objects.filter(is_regulated=True)
        self.fields["category"].label = "Регулируемая категория"
        self.fields["doc_type"].label = "Тип документа"
        self.fields["doc_number"].label = "Номер документа"
        self.fields["issued_by"].label = "Орган, выдавший документ"
        self.fields["issued_date"].label = "Дата выдачи"
        self.fields["expires_at"].label = "Срок действия (оставьте пустым если бессрочный)"
        self.fields["file"].label = "Файл документа (PDF, JPG, PNG)"


class AdminPermitRejectForm(forms.Form):
    """Форма отклонения разрешительного документа администратором (REQ-2)."""

    rejection_reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Укажите причину отклонения..."}),
        label="Причина отклонения",
        max_length=1000,
    )


class TicketForm(forms.ModelForm):
    """Форма создания внутреннего тикета участником ИТ-команды."""

    class Meta:
        model = Ticket
        fields = ["title", "description"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 6}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].label = "Название"
        self.fields["description"].label = "Что нужно сделать"


class TicketStatusForm(forms.Form):
    """Форма смены статуса тикета."""

    status = forms.ChoiceField(choices=Ticket.Status.choices, label="Статус")
    comment = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2}), required=False, label="Комментарий",
    )


class BusinessQueryPasswordForm(forms.Form):
    """Форма входа на страницу опросника для бизнеса — общий пароль без аккаунта."""

    password = forms.CharField(
        widget=forms.PasswordInput(attrs={"class": "input-dark"}), label="Пароль",
    )


class DigitBoxesWidget(forms.Widget):
    """Ввод числа по одной цифре в отдельных окошках (например, ИНН).

    Окошки без `name` — в POST уходит только скрытое поле с собранным значением,
    поэтому серверная валидация видит обычную строку цифр.
    """

    def __init__(self, length, group=3, label="", attrs=None):
        super().__init__(attrs)
        self.length = length
        self.group = group
        self.label = label

    def render(self, name, value, attrs=None, renderer=None):
        value = re.sub(r"\D", "", str(value or ""))[: self.length]
        positions = [
            {
                "digit": value[i] if i < len(value) else "",
                "gap_after": self.group and (i + 1) % self.group == 0 and i + 1 < self.length,
            }
            for i in range(self.length)
        ]
        return render_to_string("widgets/digit_boxes.html", {
            "name": name,
            "value": value,
            "length": self.length,
            "label": self.label,
            "positions": positions,
            "widget_id": (attrs or {}).get("id", ""),
        })


class ConsentForm(forms.Form):
    """Согласия. В шаблоне — `partials/consent_fields.html`, остальные поля формы — `main_fields`."""

    CONSENT_FIELDS = ("accept_terms", "accept_marketing", "show_in_catalog")

    accept_terms = forms.BooleanField(error_messages={"required": "Без согласия с условиями продолжить нельзя."})
    accept_marketing = forms.BooleanField(required=False)

    def main_fields(self):
        return [field for field in self if field.name not in self.CONSENT_FIELDS]


class LegalAcceptForm(ConsentForm):
    """Принятие новой редакции документов; рассылки и каталог показаны с текущими значениями."""

    show_in_catalog = forms.BooleanField(required=False)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["accept_marketing"].initial = consents.is_granted(user, Consent.Kind.MARKETING)
        if user.role == User.Role.BLOGGER:
            self.fields["show_in_catalog"].initial = user.blogger_profile.show_in_catalog
        else:
            del self.fields["show_in_catalog"]


class ContactEmailForm(forms.Form):
    """Адрес для писем в профиле (Р27)."""

    email = forms.EmailField(label="Email для писем", max_length=254)


class ConsentSettingsForm(forms.Form):
    """Рассылки и каталог в профиле."""

    accept_marketing = forms.BooleanField(required=False, label="Получать рекламные рассылки")
    show_in_catalog = forms.BooleanField(required=False, label="Показывать мой профиль рекламодателям в каталоге")

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["accept_marketing"].initial = consents.is_granted(user, Consent.Kind.MARKETING)
        if user.role == User.Role.BLOGGER:
            self.fields["show_in_catalog"].initial = user.blogger_profile.show_in_catalog
        else:
            del self.fields["show_in_catalog"]


class BrandDocumentForm(forms.Form):
    file = forms.FileField(error_messages={"required": "Выберите файл."})

    def clean_file(self):
        file = self.cleaned_data["file"]
        if not file.name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")):
            raise ValidationError("Подойдёт PDF, JPG или PNG.")
        if file.size > settings.BRAND_DOCUMENT_MAX_BYTES:
            raise ValidationError("Файл больше 10 МБ.")
        return file


class InvoiceForm(forms.Form):
    amount = SpacedDecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"), label="Сумма счёта",
                                error_messages={"required": "Укажите сумму счёта."})


class RefundDetailsForm(forms.Form):
    account = forms.CharField(max_length=20, label="Счёт", error_messages={"required": "Укажите счёт."})
    mfo = forms.CharField(max_length=5, label="МФО", error_messages={"required": "Укажите МФО."})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-dark"


class RefundRequestForm(RefundDetailsForm):
    refund_amount = SpacedDecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"), label="Сумма возврата",
                                error_messages={"required": "Укажите сумму возврата."})


class ConfirmPaymentForm(RefundDetailsForm):
    amount = SpacedDecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0.01"), label="Сумма по выписке",
                                error_messages={"required": "Укажите сумму по выписке."})
    received_on = forms.DateField(label="Дата по выписке", error_messages={"required": "Укажите дату по выписке."})


class DataRequestForm(forms.Form):
    """Обращение по персональным данным из раздела «Мои данные»."""

    kind = forms.ChoiceField(choices=DataRequest.Kind.choices, label="Что нужно сделать")
    text = forms.CharField(required=False, max_length=2000, label="Подробности", widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-dark"


class LegalEntityApplicationForm(ConsentForm, forms.ModelForm):
    """Форма подачи заявки на регистрацию юрлица (название + ИНН)."""

    class Meta:
        model = LegalEntityApplication
        fields = ["category", "company_name", "inn"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].label = "Кто регистрируется"
        self.fields["category"].required = False
        self.fields["category"].widget.attrs["class"] = "input-dark"
        self.fields["company_name"].label = "Название компании или ФИО"
        self.fields["inn"].label = "ИНН"
        self.fields["inn"].widget = DigitBoxesWidget(length=9, group=3, label="ИНН")
        self.fields["company_name"].widget.attrs["class"] = "input-dark"

    def clean_category(self):
        return self.cleaned_data["category"] or AdvertiserProfile.Category.LEGAL_ENTITY

    def clean_inn(self):
        inn = self.cleaned_data["inn"].strip()
        if not is_valid_inn(inn):
            raise ValidationError(INN_ERROR)
        return inn


class AdminLegalEntityRejectForm(forms.Form):
    """Форма отклонения заявки юрлица администратором."""

    rejection_reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Укажите причину отклонения..."}),
        label="Причина отклонения",
        max_length=1000,
    )


class BloggerIdentitySubmitForm(ConsentForm):
    """Форма подтверждения личности блогера (OneID/ПИНФЛ) перед регистрацией."""

    full_name = forms.CharField(max_length=255, label="Фамилия Имя")
    phone = forms.CharField(max_length=30, label="Телефон")
    pinfl = forms.CharField(max_length=14, label="ПИНФЛ")
    show_in_catalog = forms.BooleanField(required=False)

    field_order = ["full_name", "phone", "pinfl"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.main_fields():
            field.field.widget.attrs["class"] = "input-dark"


class IPApplicationForm(forms.ModelForm):
    """Форма подачи документа для подтверждения категории исполнителя блогером (ИП, самозанятый, юрлицо)."""

    class Meta:
        model = IPApplication
        fields = ["target_category", "document_type", "document_number", "file"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target_category"].label = "Категория"
        self.fields["document_type"].label = "Тип документа"
        self.fields["document_number"].label = "Номер документа"
        self.fields["file"].label = "Файл (PDF, JPG, PNG)"
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-dark"


class AdminIPApplicationRejectForm(forms.Form):
    """Форма отклонения заявки блогера на статус ИП администратором."""

    rejection_reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Укажите причину отклонения..."}),
        label="Причина отклонения",
        max_length=1000,
    )
