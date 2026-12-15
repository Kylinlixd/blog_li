from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('user', '0003_tokenblacklist'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='totp_secret',
            field=models.CharField(blank=True, default='', max_length=64, verbose_name='TOTP密钥'),
        ),
        migrations.AddField(
            model_name='user',
            name='totp_enabled',
            field=models.BooleanField(default=False, verbose_name='两步验证已启用'),
        ),
        migrations.AddField(
            model_name='user',
            name='totp_recovery_codes',
            field=models.JSONField(blank=True, default=list, verbose_name='两步验证恢复码'),
        ),
    ]
