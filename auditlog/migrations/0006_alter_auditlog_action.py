from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('auditlog', '0005_alter_auditlog_action'),
    ]

    operations = [
        migrations.AlterField(
            model_name='auditlog',
            name='action',
            field=models.CharField(choices=[('clock', '打刻'), ('correction_submit', '修正申請の提出'), ('correction_withdraw', '修正申請の取下げ'), ('correction_approve', '修正申請の承認'), ('correction_return', '修正申請の差戻し'), ('month_finalize', '月次確定'), ('month_unlock', '月次確定解除'), ('month_reopen', '月次勤怠の確定解除'), ('employee_create', '社員の登録'), ('employee_update', '社員情報変更'), ('employee_disable', '社員利用無効化'), ('role_change', '権限変更'), ('department_create', '部署の登録'), ('department_update', '部署情報変更'), ('id_card_issue', '社員証の発行'), ('id_card_reissue', '社員証の再発行'), ('id_card_revoke', '社員証の失効'), ('id_card_stop', '社員証の利用停止'), ('ai_analysis', 'AI勤怠分析'), ('csv_export', 'CSV出力'), ('auth_failure', '認証失敗')], max_length=40, verbose_name='操作種別'),
        ),
    ]
