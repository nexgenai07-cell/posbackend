# Split out of 0003 on purpose: delivery's tables refer to orders, which refer to customers,
# so this link back to delivery must come AFTER delivery.0001 or the migration graph has a
# cycle (customers.0003 -> delivery.0001 -> orders.0019 -> customers.0003).

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('customers', '0003_customeraccount_customeraddress_customermergelog_and_more'),
        ('delivery', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='customeraddress',
            name='area',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='delivery.deliveryarea'),
        ),
    ]
