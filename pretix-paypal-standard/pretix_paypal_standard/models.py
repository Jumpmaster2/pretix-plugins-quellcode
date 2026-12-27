from django.db import models


class PayPalTransaction(models.Model):
    """Global transaction ownership and durable, per-status IPN deduplication."""

    txn_id = models.CharField(max_length=255, unique=True)
    payment = models.ForeignKey('pretixbase.OrderPayment', on_delete=models.CASCADE,
                                related_name='paypal_standard_transactions')
    processed_statuses = models.JSONField(default=list)
