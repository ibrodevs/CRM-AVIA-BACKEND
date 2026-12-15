from django.apps import AppConfig


class CalendarAppConfig(AppConfig):
    name = 'calendar_app'

    def ready(self):
        from calendar_app import signals  # noqa: F401
