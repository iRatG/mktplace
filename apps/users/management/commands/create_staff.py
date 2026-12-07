"""create_staff — настоящий (не демо) аккаунт сотрудника для панели /panel/.

Пароль случайный и выводится один раз — передать сотруднику защищённым каналом, в файлы не записывать.
Сотрудник всегда в группе «Регистрация юрлиц» (иначе очередь заявок юрлиц некому показывать).

    python manage.py create_staff ivanov@company.uz
    python manage.py create_staff ivanov@company.uz --superuser --it-team    # плюс Django admin и тикеты ИТ
    python manage.py create_staff ivanov@company.uz --reset-password        # новый пароль существующему

Повторный запуск без --reset-password пароль не меняет, только добавляет группы и флаги; --reset-password снимает и
временную блокировку входа после неверных паролей. Рекламодателя или блогера сотрудником не делает (для сотрудника —
отдельный email), заблокированного сотрудника не разблокирует (это решение в /panel/users/).
"""
import secrets

from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.registration.services import REGISTRATION_REVIEWERS_GROUP
from apps.users.models import User

IT_TEAM_GROUP = "IT Team"


class Command(BaseCommand):
    help = "Создать или дополнить аккаунт сотрудника (не демо) со случайным паролем"

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--superuser", action="store_true", help="Доступ к Django admin (/admin/) и журналу ПД")
        parser.add_argument("--it-team", action="store_true", help="Группа «IT Team»: внутренние тикеты /tickets/")
        parser.add_argument("--reset-password", action="store_true", help="Выдать новый пароль существующему сотруднику")

    @transaction.atomic
    def handle(self, *args, **options):
        email = User.objects.normalize_email(options["email"].strip()).lower()
        if "@" not in email:
            raise CommandError(f"Не похоже на email: {email}")

        user = User.objects.filter(email__iexact=email).first()
        password = None
        if user is None:
            password = secrets.token_urlsafe(12)
            user = User.objects.create_user(email=email, password=password, role=User.Role.ADVERTISER)
            created = True
        else:
            if not user.is_staff:
                raise CommandError(
                    f"{email} — аккаунт с ролью «{user.get_role_display()}», не сотрудник. "
                    "Для сотрудника нужен отдельный email."
                )
            if user.status == User.Status.BLOCKED:
                raise CommandError(f"{email} заблокирован — разблокировать можно в панели «Пользователи».")
            created = False
            if options["reset_password"]:
                password = secrets.token_urlsafe(12)
                user.set_password(password)
                user.login_attempts = 0
                user.blocked_until = None

        user.is_staff = True
        user.is_superuser = user.is_superuser or options["superuser"]
        user.is_demo = False
        user.is_email_confirmed = True
        user.is_active = True
        user.status = User.Status.ACTIVE
        user.save()

        groups = [REGISTRATION_REVIEWERS_GROUP] + ([IT_TEAM_GROUP] if options["it_team"] else [])
        for name in groups:
            group, _ = Group.objects.get_or_create(name=name)
            user.groups.add(group)

        self.stdout.write(self.style.SUCCESS(f"{'Создан' if created else 'Обновлён'} сотрудник: {email}"))
        self.stdout.write(f"  Группы: {', '.join(user.groups.order_by('name').values_list('name', flat=True))}")
        self.stdout.write(f"  Суперпользователь: {'да' if user.is_superuser else 'нет'}")
        if password:
            self.stdout.write(self.style.WARNING(f"  Пароль (показан один раз): {password}"))
        else:
            self.stdout.write("  Пароль не менялся (новый — с --reset-password)")
        self.stdout.write("  Вход: /login/ → панель /panel/")
