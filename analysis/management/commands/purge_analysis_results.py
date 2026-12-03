"""保存期限（既定180日）を過ぎた AI 要約の本文を消す。1日1回の定期実行を想定。

    python manage.py purge_analysis_results
"""

from django.core.management.base import BaseCommand

from analysis import runs


class Command(BaseCommand):
    help = "保存期限を過ぎた AI 要約の本文を消します（実行の記録は残します）。"

    def handle(self, *args, **options):
        self.stdout.write(f"本文を消した AI 要約: {runs.purge_results()}件")
