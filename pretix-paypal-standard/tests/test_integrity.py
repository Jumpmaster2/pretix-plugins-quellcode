from importlib import import_module

import pytest
from django.apps import apps
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.state import ProjectState
from django.utils.translation import override
from pretix.base.logentrytypes import log_entry_types
from pretix.base.models import OrderPayment

from pretix_paypal_standard.models import PayPalTransaction


@pytest.mark.django_db(transaction=True)
def test_initial_migration_executes_and_matches_model():
    migration = import_module('pretix_paypal_standard.migrations.0001_initial').Migration
    before = ProjectState.from_apps(apps)
    expected = before.clone()
    before.remove_model('pretix_paypal_standard', 'paypaltransaction')
    after = before.clone()
    operation, = migration.operations
    operation.state_forwards('pretix_paypal_standard', after)
    assert not MigrationAutodetector(after, expected)._detect_changes()
    # Execute the actual migration operation against the SQLite test schema;
    # the upstream test configuration normally only uses syncdb for models.
    with connection.schema_editor() as editor:
        editor.delete_model(PayPalTransaction)
        operation.database_forwards('pretix_paypal_standard', editor, before, after)
    assert PayPalTransaction._meta.db_table in connection.introspection.table_names()
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, PayPalTransaction._meta.db_table)
    assert any(c['unique'] and c['columns'] == ['txn_id'] for c in constraints.values())


@pytest.mark.django_db
def test_txn_uniqueness_enforced_by_database(shop):
    payment, _, _ = shop.make_payment()
    PayPalTransaction.objects.create(txn_id='UNIQUE-EXAMPLE', payment=shop.payment)
    with pytest.raises(IntegrityError), transaction.atomic():
        PayPalTransaction.objects.create(txn_id='UNIQUE-EXAMPLE', payment=payment)
    assert PayPalTransaction.objects.get(txn_id='UNIQUE-EXAMPLE').payment == shop.payment


@pytest.mark.django_db
def test_transaction_rolls_back_and_retry_succeeds(shop, ipn_data, post_ipn, monkeypatch):
    original_confirm = OrderPayment.confirm

    def database_failure(payment):
        raise OperationalError('simulated database lock')

    monkeypatch.setattr(OrderPayment, 'confirm', database_failure)
    assert post_ipn(ipn_data).status_code == 503
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_PENDING
    assert not PayPalTransaction.objects.exists()
    assert not shop.payment.info_data.get('txn_id')
    monkeypatch.setattr(OrderPayment, 'confirm', original_confirm)
    assert post_ipn(ipn_data).status_code == 200
    assert shop.payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
def test_log_type_display_and_shredding(shop, ipn_data, post_ipn):
    post_ipn(ipn_data)
    entry = shop.payment.order.all_logentries().get(action_type='pretix_paypal_standard.ipn')
    logtype, _meta = log_entry_types.get(action_type=entry.action_type)
    with override('de'):
        assert 'PayPal Standard meldet Completed' in str(logtype.display(entry, entry.parsed_data))
    logtype.shred_pii(entry)
    entry.save(update_fields=['data'])
    entry.refresh_from_db()
    assert entry.data == '{}'
    shop.provider.shred_payment_info(shop.payment)
    assert shop.payment.info_data == {}
