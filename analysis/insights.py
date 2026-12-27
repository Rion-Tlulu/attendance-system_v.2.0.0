"""AI に渡す値と、AI の回答の検証・表示文（要件定義書 28・30章）。

AI は「どの変化に注目し、どこを確認するとよいか」を、ここで用意した ID から選ぶだけにする。
画面の文章は、検証済みの ID の組と Django の数値から作る。AI の生の出力は表示しない。
"""

import json
from dataclasses import dataclass

from .summary import SCOPE_ALL, SCOPE_SELF, Summary, duration_text, incomplete_text

MAX_ITEMS = 3

# 傾向の ID
INCREASE = "increase"
DECREASE = "decrease"
CONTRAST = "contrast"
ATTENTION = "attention"
OVERVIEW = "overview"

# 確認先の ID
CHECK_DAILY = "daily_work"
CHECK_LIST = "attendance_list"


class InvalidAnswer(Exception):
    """AI の回答が、決めた形式・許可した ID・集計の根拠のどれかに合わない。"""


@dataclass(frozen=True)
class Finding:
    """集計から確かめられる事実の1つ。AI はこの中からだけ選べる。"""

    evidence: str
    trend: str
    check: str
    text: str
    # この文で触れた集計項目。同じ内容の文を2回表示しないために使う。
    covers: frozenset
    # 対象人数・勤務日数の変化を先の文で伝えた後に使う、短い文。
    short_text: str = ""


# ----------------------------------------
# 集計から確かめられる事実
# ----------------------------------------


_VERBS = {"up": "増えました", "down": "減りました"}
_TRENDS = {"up": INCREASE, "down": DECREASE}
_AMOUNT_ROWS = {"work": "実働合計", "break": "休憩合計"}


def _amount(row):
    """「2時間増」から増減を除いた「2時間」。"""

    return row.difference.removesuffix("増").removesuffix("減")


def _changes(rows, keys):
    """「対象人数は1人減り、勤務日数は10日減り」のように、変わった前提をつなげる。"""

    return [
        f"{rows[key].label}は{_amount(rows[key])}{'増え' if rows[key].direction == 'up' else '減り'}"
        for key in keys
        if key in rows and rows[key].direction in _VERBS
    ]


def _check_text(scope, check):
    if check == CHECK_LIST:
        return "継続中の勤務が含まれるか確認してください。"
    if scope == SCOPE_SELF:
        return "日別の実働を確認しましょう。"
    if scope == SCOPE_ALL:
        return "勤怠一覧で社員ごとの記録を確認してください。"
    return "月次詳細で日別の実働を確認してください。"


def _average_sentence(rows):
    average = rows["average"]
    if average.direction in _VERBS:
        ending = "増えています" if average.direction == "up" else "減っています"
        return f"1日平均は{_amount(average)}{ending}。"
    return "1日平均は変わっていません。"


def _comparison_findings(summary, rows):
    """前月との増減。対象人数・勤務日数が変わった場合は、同じ文に併記する。"""

    work, days = rows["work"], rows["days"]
    opposite = {work.direction, days.direction} == {"up", "down"}
    if opposite:
        changes = "、".join(_changes(rows, ("people", "days")))
        yield Finding(
            f"work_{work.direction}_days_{days.direction}", CONTRAST, CHECK_DAILY,
            f"{changes}、実働合計は{_amount(work)}{_VERBS[work.direction]}。{_average_sentence(rows)}",
            frozenset({"people", "days", "work", "average"}),
        )

    for key, label in _AMOUNT_ROWS.items():
        row = rows[key]
        if row.direction in _VERBS and not (key == "work" and opposite):
            changes = _changes(rows, ("people", "days"))
            short = f"{label}は{_amount(row)}{_VERBS[row.direction]}。"
            yield Finding(
                f"{key}_{row.direction}", _TRENDS[row.direction], CHECK_DAILY,
                "、".join([*changes, short]), frozenset({key, "people", "days"}), short,
            )

    average = rows["average"]
    if average.direction in _VERBS:
        if average.current == average.previous:
            text = f"1日平均は{_amount(average)}の差で{_VERBS[average.direction]}。"
        else:
            text = (
                f"1日平均が{average.previous}から{average.current}に{_VERBS[average.direction]}。"
            )
        yield Finding(
            f"average_{average.direction}", _TRENDS[average.direction], CHECK_DAILY, text,
            frozenset({"average"}),
        )

    # 勤務日数の変化は実働合計の文に併記するため、単独の候補は実働合計が同じ場合だけにする。
    if days.direction in _VERBS and work.direction not in _VERBS:
        changes = _changes(rows, ("people",))
        text = "、".join([*changes, f"{days.label}は{_amount(days)}{_VERBS[days.direction]}。"])
        yield Finding(
            f"days_{days.direction}", _TRENDS[days.direction], CHECK_DAILY, text,
            frozenset({"people", "days"}),
        )


def _overview(summary):
    """選択月だけの要約。当月（途中経過）や、前月から変化がない月に使う。"""

    totals = summary.current
    is_all = summary.scope == SCOPE_ALL
    opening = f"{totals.label}は"
    if summary.in_progress:
        opening += "途中経過で、"
    if is_all:
        opening += f"対象の{totals.people:,}人が延べ"
    return Finding(
        "month_overview", OVERVIEW, CHECK_DAILY,
        f"{opening}{totals.completed_days:,}日勤務し、"
        f"実働合計は{duration_text(totals.work_seconds)}です。"
        f"1日平均は{duration_text(totals.average_seconds)}です。",
        frozenset({"overview"}),
    )


def available_findings(summary: Summary):
    """この集計で選べる事実を {根拠ID: Finding} で返す。"""

    rows = {row.key: row for row in summary.rows}
    findings = []
    if summary.current.incomplete_count:
        findings.append(Finding(
            "incomplete_present", ATTENTION, CHECK_LIST,
            f"{incomplete_text(summary.current, summary.scope)}。", frozenset({"incomplete"}),
        ))
    comparisons = list(_comparison_findings(summary, rows))
    findings.extend(comparisons or [_overview(summary)])
    return {finding.evidence: finding for finding in findings}


# ----------------------------------------
# AI への入力
# ----------------------------------------

SYSTEM_PROMPT = (
    "あなたは勤怠の月次集計を読む補助役です。"
    "渡された findings の中から、利用者が確認するとよいものを大切な順に最大3つ選んでください。"
    "priority が high のものは必ず選び、先に並べます。"
    "high は、未完了の勤務がある場合と、実働合計と勤務日数の増減が逆の場合です。"
    "trend・evidence・check は findings にある組合せをそのまま使います。"
    "選ぶものがなければ items を空にします。"
    "原因の推測、遅刻・欠勤・健康・勤務態度・法令違反の判断、人の評価はしません。"
    "JSON だけを返してください。"
)


def _totals_payload(totals):
    average = totals.average_seconds
    return {
        "people": totals.people,
        "finalized_people": totals.finalized_people,
        "unfinalized_people": totals.unfinalized_people,
        "work_seconds": totals.work_seconds,
        "break_seconds": totals.break_seconds,
        "completed_days": totals.completed_days,
        "average_work_seconds": None if average is None else int(average),
        "incomplete_count": totals.incomplete_count,
        "incomplete_people": totals.incomplete_people,
    }


def build_payload(summary: Summary, findings):
    """AI に渡す値。氏名・社員番号・内部ID・部署・日別の記録・自由入力は含めない。"""

    previous = summary.previous
    return {
        "month": summary.current.month.strftime("%Y-%m"),
        "previous_month": previous.month.strftime("%Y-%m") if previous else None,
        "in_progress": summary.in_progress,
        "comparable": any(row.direction for row in summary.rows),
        "current": _totals_payload(summary.current),
        "previous": _totals_payload(previous) if previous else None,
        "findings": [
            {
                "priority": "high" if item.trend in (ATTENTION, CONTRAST) else "normal",
                "trend": item.trend, "evidence": item.evidence, "check": item.check,
            }
            for item in findings.values()
        ],
    }


def build_messages(summary: Summary, findings):
    payload = json.dumps(build_payload(summary, findings), ensure_ascii=False)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": payload},
    ]


def answer_schema(findings):
    """回答の JSON 形式。選べる ID を、この集計で確かめられるものだけに絞る。"""

    choices = [
        {
            "type": "object",
            "properties": {
                "trend": {"type": "string", "enum": [item.trend]},
                "evidence": {"type": "string", "enum": [item.evidence]},
                "check": {"type": "string", "enum": [item.check]},
            },
            "required": ["trend", "evidence", "check"],
            "additionalProperties": False,
        }
        for item in findings.values()
    ]
    return {
        "type": "object",
        "properties": {
            "items": {"type": "array", "maxItems": MAX_ITEMS, "items": {"anyOf": choices}},
        },
        "required": ["items"],
        "additionalProperties": False,
    }


# ----------------------------------------
# AI の回答の検証と表示文
# ----------------------------------------


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidAnswer("同じ項目が重複しています。")
    return result


def parse_answer(content, findings):
    """回答を検証し、選ばれた Finding を順番どおりに返す。該当なし（空）も認める。"""

    try:
        answer = json.loads(content, object_pairs_hook=_unique_object)
    except (TypeError, ValueError, RecursionError):
        raise InvalidAnswer("JSON として読めません。") from None
    if not isinstance(answer, dict) or set(answer) != {"items"}:
        raise InvalidAnswer("項目が決めた形式と異なります。")
    items = answer["items"]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise InvalidAnswer("件数が決めた範囲と異なります。")

    selected = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"trend", "evidence", "check"}:
            raise InvalidAnswer("組の項目が決めた形式と異なります。")
        if not all(isinstance(value, str) for value in item.values()):
            raise InvalidAnswer("ID が文字列ではありません。")
        finding = findings.get(item["evidence"])
        if finding is None:
            raise InvalidAnswer("集計で確かめられない根拠です。")
        if item["trend"] != finding.trend or item["check"] != finding.check:
            raise InvalidAnswer("傾向か確認先が根拠と一致しません。")
        if finding not in selected:
            selected.append(finding)
    return selected


NOTHING_SELECTED = "特に確認が必要な変化は挙がりませんでした。気になる点は明細で確認してください。"


def answer_lines(summary: Summary, selected):
    """検証済みの組から、画面に表示する文章を作る。"""

    if not selected:
        return [NOTHING_SELECTED]
    lines = []
    covered = set()
    checks = []
    for finding in selected:
        # すでに触れた内容だけの項目は、言い換えて繰り返さない。
        if finding.covers <= covered:
            continue
        text = finding.text
        if finding.short_text and {"people", "days"} <= covered:
            text = finding.short_text
        covered |= finding.covers
        if finding.check == CHECK_LIST:
            text += _check_text(summary.scope, finding.check)
        elif finding.check not in checks:
            checks.append(finding.check)
        lines.append(text)
    lines.extend(_check_text(summary.scope, check) for check in checks)
    return lines
