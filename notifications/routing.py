from accounts.models import UserPreference
from notifications.models import NotificationDelivery

EXTERNAL_CHANNELS = ("email", "telegram", "max")


def queue_deliveries(notification, *, category=None, rule_channels=()):
    preference = UserPreference.objects.filter(user=notification.user).first()
    categories = preference.notification_categories if preference else {}
    channels = preference.notification_channels if preference else {}
    # The CRM record is always available regardless of external configuration.
    selected = {"desktop"}
    for channel in set(rule_channels) | set(EXTERNAL_CHANNELS):
        key = f"route:{category}:{channel}"
        enabled = categories.get(key, channels.get(channel, channel in rule_channels))
        if enabled and channel != "incrm":
            selected.add(channel)
    for channel in sorted(selected):
        NotificationDelivery.objects.get_or_create(notification=notification, channel=channel)


def create_routed_notification(**fields):
    """Mandatory system notices use the same channel preferences as rule notices."""
    from notifications.models import Notification

    notification = Notification.objects.create(**fields)
    category = "overdue" if fields.get("event_type") == "draft.reminder" else "other"
    queue_deliveries(notification, category=category)
    return notification
