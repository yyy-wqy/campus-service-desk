from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0004_notificationdeliveryattempt"),
    ]

    operations = [
        migrations.DeleteModel(name="NotificationDeliveryAttempt"),
        migrations.DeleteModel(name="NotificationPreference"),
        migrations.DeleteModel(name="NotificationDelivery"),
    ]
