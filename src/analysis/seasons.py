# -*- coding: utf-8 -*-
"""シーズンの区切り。

公式APIのシーズン一覧（/locations/global/seasonsV2）を収集時に取得し、
meta テーブルに JSON で保存しておく。集計の絞り込みでは、保存済みの
一覧からシーズンの開始・終了日時を求める。

API が返すのは終了したシーズンの終了日時だけなので、各シーズンの開始は
1つ前のシーズンの終了とし、現在のシーズンは最後の終了日時から始まる
終了未定のシーズンとして補う。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from src.db import repository as repo

META_KEY = "seasons"

# 絞り込みの選択肢に出すシーズンの数（現在のシーズンを含む直近の数）
RECENT_COUNT = 5

API_TIME_FORMAT = "%Y%m%dT%H%M%S.000Z"
JST = timezone(timedelta(hours=9))


def _parse_time(value):
    """APIの日時文字列をdatetimeへ変換する。解釈できなければ None を返す。"""
    if not value:
        return None
    for fmt in (API_TIME_FORMAT, "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def save_from_api(conn, items):
    """APIのシーズン一覧から、終了日時と通し番号だけを保存する。"""
    rows = []
    for item in items:
        end = _parse_time(item.get("endTime"))
        if end is None:
            # API が null を返すことがあるため、終了日時の無いものは捨てる。
            continue
        unique_id = str(item.get("uniqueId") or "")
        rows.append({
            "end": end.strftime(API_TIME_FORMAT),
            # 通し番号は数字のときだけ使う。
            "number": int(unique_id) if unique_id.isdigit() else None,
        })
    rows.sort(key=lambda r: r["end"])
    repo.set_meta(conn, META_KEY, json.dumps(rows))
    conn.commit()
    logging.info("シーズン一覧を更新しました: %d件", len(rows))


def _label(number, start, end):
    """「シーズン〇（MM月DD日～MM月DD日）」の形の表示名を返す。"""
    start_jst = start.astimezone(JST)
    if number is not None:
        name = f"シーズン{number}"
    else:
        # 通し番号が無ければ、期間の大半が含まれる月の名前で呼ぶ。
        # シーズンは月初の数日後に始まるため、開始日の月で足りる。
        name = f"{start_jst.month}月シーズン"
    first = f"{start_jst.month}月{start_jst.day:02d}日"
    if end is None:
        return f"{name}（{first}～）"
    # 終了は区切りの瞬間なので、前日までを期間として見せる。
    last_jst = (end - timedelta(seconds=1)).astimezone(JST)
    return f"{name}（{first}～{last_jst.month}月{last_jst.day:02d}日）"


def load(conn):
    """保存済みの一覧から、シーズンを古い順に返す。

    各要素は key（URL用）、label、since、until（API形式。現在のシーズンの
    until は None）を持つ。開始日時が分からない最初のシーズンは含めない。
    """
    try:
        rows = json.loads(repo.get_meta(conn, META_KEY) or "[]")
    except ValueError:
        rows = []

    seasons = []
    prev_end = None
    prev_number = None
    for row in rows:
        end = _parse_time(row.get("end"))
        if end is None:
            continue
        if prev_end is not None:
            seasons.append(_season(row.get("number"), prev_end, end))
        prev_end = end
        prev_number = row.get("number")

    if prev_end is not None and prev_end <= datetime.now(timezone.utc):
        number = prev_number + 1 if prev_number is not None else None
        seasons.append(_season(number, prev_end, None))
    return seasons


def _season(number, start, end):
    return {
        # 区切り文字の "_" を含まないようにする（静的サイトのディレクトリ名に使うため）。
        "key": "s" + start.astimezone(JST).strftime("%Y%m%d"),
        "label": _label(number, start, end),
        "since": start.strftime(API_TIME_FORMAT),
        "until": end.strftime(API_TIME_FORMAT) if end else None,
    }


def recent(conn, count=RECENT_COUNT):
    """絞り込みの選択肢に出す、直近のシーズンを新しい順に返す。"""
    return list(reversed(load(conn)))[:count]


def bounds(conn):
    """選択肢に出すシーズンの key → (since, until) の辞書を返す。"""
    return {s["key"]: (s["since"], s["until"]) for s in recent(conn)}
