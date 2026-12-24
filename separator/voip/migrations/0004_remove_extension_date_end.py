from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('voip', '0003_encrypt_data'),
        ('waba', '0042_phone_calls_date_end'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='extension',
            name='date_end',
        ),
    ]
