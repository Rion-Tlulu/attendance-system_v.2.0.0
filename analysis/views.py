"""社員画面の「勤怠状況のAI分析」。ログインした本人の集計だけを表示する。"""

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .aggregate import analyze
from .forms import read_period
from .presentation import context


@never_cache
@login_required
@require_GET
def my_analysis(request):
    form, start, end = read_period(request.GET)
    return render(request, "employee/analysis.html", {
        "form": form, "start": start, "end": end, **context(analyze(request.user, start, end)),
    }, status=400 if form.errors else 200)
