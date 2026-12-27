from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = [('pretixbase', '0311_fix_unshredded_invoices')]
    operations = [
        migrations.CreateModel(
            name='PayPalTransaction',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('txn_id', models.CharField(max_length=255, unique=True)),
                ('processed_statuses', models.JSONField(default=list)),
                ('payment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                            related_name='paypal_standard_transactions', to='pretixbase.orderpayment')),
            ],
        ),
    ]
