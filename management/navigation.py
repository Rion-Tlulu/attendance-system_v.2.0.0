"""一覧に戻る際の検索条件とページを、画面ごとに保持する。"""

from urllib.parse import urlencode

from django.shortcuts import redirect
from django.urls import reverse


def remember_list_query(request, name, fields):
    query = urlencode(
        {field: request.GET[field][:200] for field in (*fields, "page") if request.GET.get(field)}
    )
    request.session[f"{name}_return_query"] = query
    return query


def page_links(page_obj, filters):
    """前後のページへ移動する URL の条件。検索条件を引き継ぎ、ページがなければ空文字にする。"""

    def query(number):
        return urlencode({**filters, "page": number})

    return {
        "previous_query": query(page_obj.previous_page_number()) if page_obj.has_previous() else "",
        "next_query": query(page_obj.next_page_number()) if page_obj.has_next() else "",
    }


def return_to_list(request, name, view_name):
    query = request.session.get(f"{name}_return_query", "")
    return redirect(reverse(view_name) + (f"?{query}" if query else ""))
