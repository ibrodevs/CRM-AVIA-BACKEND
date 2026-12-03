from crm.models import Company
from orders.models import Order

ORDER_STATUS_CHOICES = Order.Status.choices
ORDER_PRIORITY_CHOICES = Order.Priority.choices

BUSINESS_STATUS_CHOICES = Company.Status.choices
