"""修正申請の入力欄と確認画面に表示する値を作る（本人の申請と代理申請で共通）。"""

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .forms import DATETIME_FORMAT
from .services import current_values


def field_initial(value):
    """datetime-local入力欄の初期値を作る。"""

    if value is None:
        return None

    return timezone.localtime(value).strftime(DATETIME_FORMAT)


def operation(current, proposed):
    """修正前後の値から、画面 07 の操作（変更しない／追加／変更／取消）を決める。"""

    if current == proposed:
        return "keep"
    if proposed is None:
        return "cancel"
    if current is None:
        return "add"
    return "change"


def break_initial_with_operations(current_breaks, proposed_breaks):
    """修正前の休憩と修正案の休憩を順番どおりに並べ、各行の操作を付けた初期値を作る。"""

    rows = []
    for index in range(max(len(current_breaks), len(proposed_breaks))):
        current = current_breaks[index] if index < len(current_breaks) else None
        proposed = proposed_breaks[index] if index < len(proposed_breaks) else None
        source = proposed or current
        rows.append(
            {
                "started_at": field_initial(parse_datetime(source["started_at"]))
                if source.get("started_at")
                else None,
                "ended_at": field_initial(parse_datetime(source["ended_at"]))
                if source.get("ended_at")
                else None,
                "op": operation(current, proposed),
            }
        )
    return rows


def attach_break_befores(break_formset, session):
    """休憩の各行に「変更前」の表示用の値を付ける（画面 07）。"""

    befores = display_proposal(current_values(session))["breaks"]
    for index, entry in enumerate(break_formset.forms):
        entry.before = befores[index] if index < len(befores) else None
    return break_formset


def display_datetime(value):
    """申請内容の日時を画面表示用に変換する。"""

    if value is None:
        return "設定なし"

    parsed = parse_datetime(value)

    if parsed is None:
        return "日時を確認できません"

    if timezone.is_naive(parsed):
        return "タイムゾーンを確認できません"

    local = timezone.localtime(parsed)
    # 画面は時・分で表示する（06章）。秒が入力・記録されている場合だけ秒も示す。
    return local.strftime("%Y/%m/%d %H:%M:%S" if local.second else "%Y/%m/%d %H:%M")


def display_proposal(proposal):
    """修正案を確認画面用に整える。"""

    if not isinstance(proposal, dict):
        proposal = {}

    breaks = proposal.get("breaks", [])

    if not isinstance(breaks, list):
        breaks = []

    break_rows = []

    for number, item in enumerate(breaks, start=1):
        if not isinstance(item, dict):
            continue

        break_rows.append(
            {
                "number": number,
                "start": display_datetime(item.get("started_at")),
                "end": display_datetime(item.get("ended_at")),
            }
        )

    return {
        "clock_in": display_datetime(proposal.get("clock_in_at")),
        "clock_out": display_datetime(proposal.get("clock_out_at")),
        "breaks": break_rows,
    }
