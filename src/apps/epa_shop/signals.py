# apps/epa_shop/signals.py
from django.db.models.signals import post_save
from django.dispatch import receiver
from .models import Sale
from .finance_views import update_cogs_from_sale


@receiver(post_save, sender=Sale)
def sale_post_save_handler(sender, instance, created, **kwargs):
    """
    Credit COGS when a Sale transitions to 'paid'.

    `create_sale()` calls `update_cogs_from_sale()` explicitly at the end,
    so this handler mostly catches sales that are marked paid via
    `sale_complete()` / `sale_complete_json()` / `process_sale()`'s
    settle-pending path.
    """
    if instance.payment_status != 'paid':
        return
    if not instance.items.exists():
        return   # Sale created before SaleItems exist — skip; create_sale
                 # will call update_cogs_from_sale itself at the end.
    if instance.cogs_transactions.exists():
        return   # already credited
    update_cogs_from_sale(instance)