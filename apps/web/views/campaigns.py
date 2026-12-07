from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from django.utils import timezone
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.billing.formatting import format_money
from apps.campaigns.models import Campaign, CampaignBrandDocument, CampaignEditProposal, DirectOffer
from apps.campaigns.services import AcceptError, accept_response, expired_error, increase_budget
from apps.campaigns.models import Response as CampaignResponse
from apps.campaigns.validation import (
    EDITABLE_STATUSES, active_response, budget_committed, budget_remaining, publication_calendar,
    refresh_response_deadlines,
)
from apps.notifications.service import NotificationService
from apps.platforms.models import Platform
from apps.users.models import User

from ..campaign_proposals import describe_changes, mark_approved, proposal_form, save_campaign_form
from ..forms import BrandDocumentForm, CampaignForm, _strip_spaces
from .pages import _redirect_dashboard

BRAND_DOCUMENT_STATUSES = (
    Campaign.Status.DRAFT, Campaign.Status.MODERATION, Campaign.Status.REJECTED, Campaign.Status.ACTIVE,
    Campaign.Status.PAUSED,
)


def _responses_with_blogger_data(campaign):
    """Отклики с данными блогера и площадки — без N+1 (ник, рейтинг, метрики, категории)."""
    return (
        campaign.responses
        .select_related("blogger__blogger_profile", "platform", "offer")
        .prefetch_related("platform__categories")
        .order_by("-created_at")
    )


def _with_offer_amounts(campaign, responses):
    """Сколько встанет в резерв при акцепте, если по отклику направить оферту: цена (как в send_offer) + комиссия."""
    from apps.billing.tariffs import commission_amount, commission_percent_for

    percent = commission_percent_for(campaign.advertiser)
    responses = list(responses)
    for resp in responses:
        resp.offer_price = resp.proposed_price or campaign.fixed_price
        if resp.offer_price:
            resp.offer_commission = commission_amount(resp.offer_price, percent)
            resp.offer_reserve = resp.offer_price + resp.offer_commission
    return responses


def _pending_direct_offers(campaign):
    """Прямые предложения (без отклика), ждущие Акцепта, — у владельца их можно отозвать (Р17)."""
    return list(
        DirectOffer.objects.filter(campaign=campaign, status=DirectOffer.Status.PENDING, response__isnull=True)
        .select_related("blogger", "platform").order_by("-created_at")
    )


def _budget_context(campaign):
    """Бюджет / занято сделками / осталось — для владельца кампании (решение бизнеса 06.10.2026, вариант Б)."""
    from apps.campaigns.validation import budget_usage

    return {
        "budget_committed": budget_committed(campaign),
        "budget_remaining": budget_remaining(campaign),
        "budget_usage": budget_usage([campaign])[campaign.pk],
    }


def _pending_proposal_context(campaign):
    proposal = campaign.edit_proposals.filter(status=CampaignEditProposal.Status.PENDING).first()
    return {"proposal": proposal, "proposal_rows": describe_changes(proposal) if proposal else []}


def _parse_date(raw):
    """Дата из поля <input type=date> (ГГГГ-ММ-ДД) или None."""
    from datetime import date

    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def _parse_price(raw):
    """«150 000» → Decimal("150000"); пусто → None; некорректное или отрицательное → ValueError."""
    from decimal import Decimal, InvalidOperation

    cleaned = _strip_spaces(raw or "").replace(",", ".")
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        raise ValueError(raw)
    if value < 0 or not value.is_finite():
        raise ValueError(raw)
    return value


@login_required
def campaign_list(request):
    from django.core.paginator import Paginator
    user = request.user
    if user.is_staff:
        qs = Campaign.objects.all().select_related("category", "activity").order_by("-created_at")
    elif user.role == User.Role.ADVERTISER:
        qs = Campaign.objects.filter(advertiser=user).select_related("category", "activity").order_by("-created_at")
    else:
        # Метка «вы откликались» в каталоге (QA camp_test_3, шаг 7.1): статус последнего отклика блогера.
        from django.db.models import OuterRef, Subquery

        last_response = CampaignResponse.objects.filter(campaign=OuterRef("pk"), blogger=user).order_by("-created_at")
        from apps.campaigns.validation import campaigns_visible_to

        qs = (
            campaigns_visible_to(user).select_related("category", "activity")
            .annotate(my_response_status=Subquery(last_response.values("status")[:1]))
            .order_by("-created_at")
        )
    page_obj = Paginator(qs, 20).get_page(request.GET.get("page", 1))
    return render(request, "campaigns/list.html", {"campaigns": page_obj, "page_obj": page_obj})


@login_required
@require_POST
def campaign_brand_document_upload(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    if campaign.status not in BRAND_DOCUMENT_STATUSES:
        messages.error(request, "Эта кампания завершена, документы к ней не добавляются.")
        return redirect("web:campaign_detail", pk=pk)
    form = BrandDocumentForm(request.POST, request.FILES)
    if form.is_valid():
        file = form.cleaned_data["file"]
        CampaignBrandDocument.objects.create(campaign=campaign, file=file, title=file.name[:255])
        messages.success(request, "Документ загружен.")
    else:
        messages.error(request, form.errors["file"][0])
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_brand_document_delete(request, pk, document_pk):
    document = get_object_or_404(CampaignBrandDocument, pk=document_pk, campaign_id=pk, campaign__advertiser=request.user)
    file = document.file
    document.delete()
    file.delete(save=False)
    messages.success(request, "Документ удалён.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
def campaign_detail(request, pk):
    from apps.campaigns.validation import advertiser_verification_error

    user = request.user
    if user.is_staff:
        campaign = get_object_or_404(Campaign, pk=pk)
        responses = _responses_with_blogger_data(campaign)
        context = {
            "campaign": campaign,
            "is_owner": True,
            "responses": responses,
            "advertiser_verification_error": advertiser_verification_error(campaign.advertiser),
            "pending_direct_offers": _pending_direct_offers(campaign),
            **_pending_proposal_context(campaign),
            **_budget_context(campaign),
            "publication_calendar": publication_calendar(campaign),
        }
    elif user.role == User.Role.ADVERTISER:
        campaign = get_object_or_404(Campaign, pk=pk, advertiser=user)
        responses = _responses_with_blogger_data(campaign)
        context = {
            "campaign": campaign,
            "is_owner": True,
            "responses": responses,
            "advertiser_verification_error": advertiser_verification_error(campaign.advertiser),
            "pending_direct_offers": _pending_direct_offers(campaign),
            **_pending_proposal_context(campaign),
            **_budget_context(campaign),
            "publication_calendar": publication_calendar(campaign),
        }
    else:
        from apps.campaigns.validation import campaigns_visible_to, response_last_day, responses_closed_error
        from apps.profiles.admission import is_admitted

        campaign = get_object_or_404(campaigns_visible_to(user), pk=pk)
        already_responded = active_response(campaign, user) is not None
        last_rejected = (
            CampaignResponse.objects.filter(
                campaign=campaign, blogger=user, status=CampaignResponse.Status.REJECTED,
            ).order_by("-updated_at").first()
            if not already_responded else None
        )
        my_platforms = Platform.objects.filter(blogger=user, status=Platform.Status.APPROVED)
        context = {
            "campaign": campaign,
            "is_owner": False,
            "already_responded": already_responded,
            "last_rejected": last_rejected,
            "my_platforms": my_platforms,
            "responses_until": response_last_day(campaign),
            "responses_closed": responses_closed_error(campaign),
            "status_not_admitted": user.role == User.Role.BLOGGER and not is_admitted(user),
        }
    from apps.web.campaign_proposals import CARD_TERMS_FIELDS, campaign_snapshot, describe_terms

    context["card_terms_rows"] = describe_terms(campaign_snapshot(campaign), CARD_TERMS_FIELDS)
    if context.get("is_owner"):
        context["brand_documents"] = campaign.brand_documents.all()
        context["can_upload_brand_document"] = user == campaign.advertiser and campaign.status in BRAND_DOCUMENT_STATUSES
        from apps.billing.tariffs import commission_description
        from apps.platforms.models import Category, Platform as PlatformModel

        context["commission_label"] = commission_description(campaign.advertiser)
        context["responses"] = _with_offer_amounts(campaign, context["responses"])
        from apps.campaigns.validation import earliest_offer_date

        context["offer_min_date"] = earliest_offer_date(campaign)
        if campaign.status in (Campaign.Status.DRAFT, Campaign.Status.REJECTED):
            from apps.campaigns.validation import moderation_missing

            context["moderation_missing"] = moderation_missing(campaign)
        if campaign.visibility == Campaign.Visibility.CLOSED:
            context["invitations"] = campaign.invitations.select_related("blogger__blogger_profile")
            context["invite_socials"] = PlatformModel.SocialType.choices
            context["invite_categories"] = Category.objects.all()
    return render(request, "campaigns/detail.html", context)


@login_required
def campaign_create(request):
    if request.user.role != User.Role.ADVERTISER:
        messages.error(request, "Только рекламодатели могут создавать кампании.")
        return _redirect_dashboard(request.user)

    # Форма знает рекламодателя: самозанятому — вид деятельности вместо категории.
    form = CampaignForm(request.POST or None, instance=Campaign(advertiser=request.user))
    if request.method == "POST" and form.is_valid():
        campaign = form.save(commit=False)
        campaign.advertiser = request.user
        campaign.content_types = form.cleaned_data.get("content_types", [])
        campaign.allowed_socials = form.cleaned_data.get("allowed_socials", [])
        campaign.evidence_required = form.cleaned_data.get("evidence_required", [])
        campaign.save()
        messages.success(request, f"Кампания «{campaign.name}» создана.")
        return redirect("web:campaign_detail", pk=campaign.pk)

    return render(request, "campaigns/create.html", {"form": form})


@login_required
def campaign_edit(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    if campaign.status not in EDITABLE_STATUSES:
        messages.error(request, "Редактировать можно черновики, отклонённые и приостановленные кампании.")
        return redirect("web:campaign_detail", pk=pk)

    was_paused = campaign.status == Campaign.Status.PAUSED
    form = CampaignForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        campaign = form.save(commit=False)
        campaign.content_types = form.cleaned_data.get("content_types", [])
        campaign.allowed_socials = form.cleaned_data.get("allowed_socials", [])
        campaign.evidence_required = form.cleaned_data.get("evidence_required", [])
        if was_paused:
            # Решение бизнеса 04.10.2026: идущую кампанию меняют только через повторную модерацию.
            campaign.status = Campaign.Status.MODERATION
        campaign.save()
        refresh_response_deadlines(campaign)
        if was_paused:
            NotificationService.notify_campaign_moderation_requested(
                campaign, NotificationService.MODERATION_AFTER_PAUSE_EDIT
            )
            messages.success(request, "Изменения сохранены и отправлены на модерацию.")
            return redirect("web:campaign_detail", pk=campaign.pk)
        messages.success(request, "Кампания обновлена.")
        return redirect("web:campaign_detail", pk=campaign.pk)

    return render(request, "campaigns/create.html", {"form": form, "campaign": campaign})


@login_required
@require_POST
def campaign_submit(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    # Отклонённую кампанию после правок отправляют повторно; причину очищает одобрение.
    from apps.campaigns.validation import advertiser_verification_error, moderation_error

    if campaign.status not in (Campaign.Status.DRAFT, Campaign.Status.REJECTED):
        messages.error(request, "На модерацию можно отправить только черновик или отклонённую кампанию.")
    elif moderation_error(campaign):
        messages.error(request, moderation_error(campaign))
    elif advertiser_verification_error(request.user):
        messages.error(request, advertiser_verification_error(request.user))
    else:
        source = (
            NotificationService.MODERATION_AFTER_REJECTION
            if campaign.status == Campaign.Status.REJECTED
            else NotificationService.MODERATION_FIRST
        )
        campaign.status = Campaign.Status.MODERATION
        campaign.submitted_at = campaign.submitted_at or timezone.now()  # лимит тарифа — по первой отправке
        campaign.save(update_fields=["status", "submitted_at"])
        NotificationService.notify_campaign_moderation_requested(campaign, source)
        messages.success(request, "Кампания отправлена на модерацию.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_pause(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    if campaign.status != Campaign.Status.ACTIVE:
        messages.error(request, "Можно приостановить только активную кампанию.")
    else:
        campaign.status = Campaign.Status.PAUSED
        campaign.save(update_fields=["status"])
        messages.success(request, "Кампания приостановлена.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_finish(request, pk):
    """«Завершить кампанию» досрочно — те же последствия, что по сроку (apps/campaigns/services.complete_campaign)."""
    from apps.campaigns.services import complete_campaign

    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    try:
        complete_campaign(campaign.pk, actor=request.user)
    except AcceptError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, "Кампания завершена. Начатые сделки продолжаются до конца и оплаты.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_resume(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    if campaign.status != Campaign.Status.PAUSED:
        messages.error(request, "Можно возобновить только приостановленную кампанию.")
    elif expired_error(campaign):
        messages.error(request, f"{expired_error(campaign)} Отредактируйте кампанию — она уйдёт на модерацию.")
    else:
        campaign.status = Campaign.Status.ACTIVE
        campaign.save(update_fields=["status"])
        messages.success(request, "Кампания возобновлена.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_increase_budget(request, pk):
    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    try:
        new_budget = _parse_price(request.POST.get("budget"))
    except ValueError:
        new_budget = None
    if new_budget is None:
        messages.error(request, "Укажите число больше текущего бюджета.")
        return redirect("web:campaign_detail", pk=pk)
    try:
        increase_budget(campaign.pk, new_budget, request.user)
    except AcceptError as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"Бюджет кампании увеличен до {format_money(new_budget)}.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_respond(request, pk):
    if request.user.role != User.Role.BLOGGER:
        messages.error(request, "Только блогеры могут откликаться.")
        return redirect("web:campaign_detail", pk=pk)

    from apps.campaigns.validation import campaigns_visible_to

    campaign = get_object_or_404(campaigns_visible_to(request.user), pk=pk)

    from apps.profiles.admission import NOT_ADMITTED_MESSAGE, is_admitted

    if not is_admitted(request.user):
        messages.error(request, NOT_ADMITTED_MESSAGE)
        return redirect("web:campaign_detail", pk=pk)

    if active_response(campaign, request.user) is not None:
        messages.error(request, "Вы уже откликнулись на эту кампанию — дождитесь решения рекламодателя.")
        return redirect("web:campaign_detail", pk=pk)
    from apps.campaigns.validation import response_deadline_for, responses_closed_error

    closed = responses_closed_error(campaign)
    if closed:
        messages.error(request, closed)
        return redirect("web:campaign_detail", pk=pk)

    platform_id = request.POST.get("platform")
    content_type = request.POST.get("content_type", "")
    try:
        proposed_price = _parse_price(request.POST.get("proposed_price"))
    except ValueError:
        messages.error(request, "Укажите цену числом, например 150 000, или оставьте поле пустым.")
        return redirect("web:campaign_detail", pk=pk)
    message = request.POST.get("message", "")

    platform = get_object_or_404(Platform, pk=platform_id, blogger=request.user, status=Platform.Status.APPROVED)

    CampaignResponse.objects.create(
        blogger=request.user,
        campaign=campaign,
        platform=platform,
        content_type=content_type,
        proposed_price=proposed_price,
        message=message,
        expires_at=response_deadline_for(campaign),
    )
    NotificationService.notify_new_response(campaign.advertiser, campaign, request.user)
    messages.success(request, "Отклик успешно отправлен!")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def response_accept(request, pk):
    """Рекламодатель принимает отклик — логика в apps/campaigns/services.accept_response (общая с API)."""
    resp = get_object_or_404(CampaignResponse, pk=pk, campaign__advertiser=request.user)
    try:
        from apps.users.security import client_ip

        offer = accept_response(resp.pk, request.user, _parse_date(request.POST.get("publication_date")),
                                confirmed_ip=client_ip(request))
    except AcceptError as e:
        messages.error(request, str(e))
        return redirect("web:campaign_detail", pk=resp.campaign_id)
    messages.success(
        request,
        f"Поручение {offer.mandate.number} подтверждено: Оператор направил блогеру оферту с публикацией "
        f"{offer.publication_date:%d.%m.%Y}. Сделка будет заключена, когда блогер примет оферту.",
    )
    return redirect("web:campaign_detail", pk=resp.campaign_id)


@login_required
@require_POST
def response_reject(request, pk):
    resp = get_object_or_404(CampaignResponse, pk=pk, campaign__advertiser=request.user)
    if resp.status == CampaignResponse.Status.PENDING:
        resp.status = CampaignResponse.Status.REJECTED
        resp.rejection_reason = request.POST.get("reason", "").strip()
        resp.save(update_fields=["status", "rejection_reason", "updated_at"])
        NotificationService.notify_response_rejected(resp.blogger, resp.campaign, resp.rejection_reason)
        messages.success(request, "Отклик отклонён. Блогер может откликнуться снова — например, с другой ценой.")
    return redirect("web:campaign_detail", pk=resp.campaign_id)


@login_required
def my_responses(request):
    """«Мои отклики» блогера: все его отклики, новые сверху."""
    from django.core.paginator import Paginator

    if request.user.is_staff or request.user.role != User.Role.BLOGGER:
        return _redirect_dashboard(request.user)
    qs = (
        CampaignResponse.objects.filter(blogger=request.user)
        .select_related("campaign", "platform", "offer")
        .order_by("-created_at")
    )
    page_obj = Paginator(qs, 20).get_page(request.GET.get("page", 1))
    return render(request, "campaigns/my_responses.html", {"responses": page_obj, "page_obj": page_obj})


def _answer_proposal(request, pk, accept):
    """Владелец принимает или отклоняет правки модератора (atomic + select_for_update)."""
    from django.db import transaction as db_transaction
    from django.utils import timezone

    campaign = get_object_or_404(Campaign, pk=pk, advertiser=request.user)
    with db_transaction.atomic():
        proposal = (
            CampaignEditProposal.objects.select_for_update()
            .filter(campaign=campaign, status=CampaignEditProposal.Status.PENDING).first()
        )
        if proposal is None or campaign.status != Campaign.Status.MODERATION:
            messages.error(request, "Нет предложений модератора, ожидающих ответа.")
            return redirect("web:campaign_detail", pk=pk)

        if accept:
            form = proposal_form(proposal)
            if not form.is_valid():
                problems = "; ".join(str(e) for errs in form.errors.values() for e in errs)
                messages.error(request, f"Правки нельзя применить — условия кампании изменились: {problems}")
                return redirect("web:campaign_detail", pk=pk)
            if expired_error(form.instance):
                messages.error(request, f"Правки нельзя применить: {expired_error(form.instance)} Отклоните правки и исправьте даты.")
                return redirect("web:campaign_detail", pk=pk)
            campaign = save_campaign_form(form)
            campaign.status = Campaign.Status.ACTIVE
            campaign.rejection_reason = ""
            mark_approved(campaign)
            campaign.save(update_fields=["status", "rejection_reason", "approved_snapshot", "updated_at"])
            proposal.status = CampaignEditProposal.Status.ACCEPTED
        else:
            campaign.status = Campaign.Status.REJECTED
            campaign.rejection_reason = proposal.comment
            campaign.save(update_fields=["status", "rejection_reason", "updated_at"])
            proposal.status = CampaignEditProposal.Status.DECLINED
        proposal.responded_at = timezone.now()
        proposal.save(update_fields=["status", "responded_at"])

    NotificationService.notify_campaign_changes_answered(proposal.author, campaign, accepted=accept)
    if accept:
        messages.success(request, "Правки приняты — кампания активна и видна блогерам.")
    else:
        messages.success(request, "Правки отклонены. Исправьте кампанию сами и отправьте на модерацию.")
    return redirect("web:campaign_detail", pk=pk)


@login_required
@require_POST
def campaign_proposal_accept(request, pk):
    return _answer_proposal(request, pk, accept=True)


@login_required
@require_POST
def campaign_proposal_decline(request, pk):
    return _answer_proposal(request, pk, accept=False)


@login_required
@require_POST
def campaign_invite(request, pk):
    """Пригласить исполнителей в закрытую кампанию: по критериям (со страницы кампании) или одного (из каталога)."""
    from apps.campaigns.services import AcceptError, invite_bloggers, invite_by_criteria
    from apps.platforms.models import Category

    back = request.POST.get("next") or reverse("web:campaign_detail", kwargs={"pk": pk})
    try:
        if request.POST.get("blogger"):
            blogger = get_object_or_404(User, pk=request.POST["blogger"], role=User.Role.BLOGGER)
            count = invite_bloggers(pk, request.user, [blogger])
        else:
            try:
                min_subs = int((request.POST.get("min_subscribers") or "0").replace(" ", ""))
            except ValueError:
                min_subs = 0
            category = Category.objects.filter(pk=request.POST.get("category") or None).first()
            count = invite_by_criteria(pk, request.user, social_type=request.POST.get("social_type", ""),
                                       min_subscribers=min_subs, category=category)
    except AcceptError as e:
        messages.error(request, str(e))
        return redirect(back)
    messages.success(request, f"Приглашено исполнителей: {count}." if count else "Новых исполнителей для приглашения нет.")
    return redirect(back)


@login_required
@require_POST
def campaign_invite_from_catalog(request):
    """Пригласить одного исполнителя из каталога: кампания выбирается в списке рядом с кнопкой."""
    campaign_pk = request.POST.get("campaign", "")
    if not campaign_pk.isdigit():
        messages.error(request, "Выберите закрытую кампанию, в которую пригласить исполнителя.")
        return redirect(request.POST.get("next") or "web:blogger_catalog")
    return campaign_invite(request, int(campaign_pk))
