# -*- coding: utf-8 -*-
"""時系列の推移（勝率・トロフィー）と対戦履歴の取得。"""
from src.analysis.decks import card_icon, match_evolutions, representative_cards
from src.analysis.stats import from_row

# APIのバトル日時は "YYYYMMDDThhmmss.000Z" 形式。
# SQLiteの日付関数が扱えないため、部分文字列で日付キーを組み立てる。
DATE_KEY = "substr(m.battle_time, 1, 4) || '-' || substr(m.battle_time, 5, 2)" \
           " || '-' || substr(m.battle_time, 7, 2)"


# 対戦数で区切る単位と、1区切りあたりの対戦数。
COUNT_UNITS = {"n10": 10, "n50": 50}


def win_rate_trend(conn, filters, config, unit="day"):
    """日次・週次、または一定の対戦数ごとの勝率推移を返す。"""
    if unit in COUNT_UNITS:
        return _win_rate_by_count(conn, filters, config, COUNT_UNITS[unit])

    where, params = filters.where()
    # 週次は日付キーからユリウス日を求め、7日単位に丸める。
    if unit == "week":
        bucket = f"date(julianday({DATE_KEY}) - (CAST(strftime('%w', {DATE_KEY}) AS INTEGER)))"
    else:
        bucket = DATE_KEY

    rows = conn.execute(f"""
        SELECT {bucket} AS bucket,
               SUM(CASE WHEN m.result = 'win'  THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN m.result = 'loss' THEN 1 ELSE 0 END) AS losses,
               SUM(CASE WHEN m.result = 'draw' THEN 1 ELSE 0 END) AS draws
        FROM matches m WHERE {where}
        GROUP BY bucket ORDER BY bucket
    """, params).fetchall()

    points = []
    for r in rows:
        # 日次・週次は目盛りが日付そのものなので、見出しも同じ文字列でよい。
        points.append(from_row(r, config, bucket=r["bucket"], title=r["bucket"]))
    return points


def _win_rate_by_count(conn, filters, config, size):
    """size 戦ごとの勝率推移を返す。

    最新の点が「直近 size 戦」になるよう、新しい対戦から順に区切る。
    最も古い端数の区切りは、他の点と母数がそろわず比較できないため除く。
    横軸の目盛り（bucket）は、古い側から数えた対戦数とする。区切りの幅が
    対戦数である以上、日付より対戦数のほうが位置を読み取りやすいため。
    日付は、どの時期かが分かるように、ツールチップの見出し（title）へ回す。
    """
    where, params = filters.where()
    rows = conn.execute(f"""
        SELECT {DATE_KEY} AS day, m.result
        FROM matches m WHERE {where}
        ORDER BY m.battle_time DESC
    """, params).fetchall()

    points = []
    for start in range(0, len(rows) - size + 1, size):
        chunk = rows[start:start + size]
        counts = {"wins": 0, "losses": 0, "draws": 0}
        for r in chunk:
            key = {"win": "wins", "loss": "losses", "draw": "draws"}.get(r["result"])
            if key:
                counts[key] += 1
        # chunk は新しい順のため、先頭がその区切りで最後に行った対戦になる。
        points.append(from_row(counts, config, day=chunk[0]["day"]))
    points.reverse()

    for i, point in enumerate(points):
        last = (i + 1) * size
        point["bucket"] = f"{last}戦"
        point["title"] = f"{last - size + 1}〜{last}戦目（{point['day']} まで）"
    return points


def trophy_trend(conn, filters, unit="day"):
    """トロフィーの推移を返す。トロフィー情報のない対戦は除外する。

    勝率の推移と同じ単位（日次・週次・対戦数ごと）で区切り、各区切りの
    最後の対戦を終えた時点のトロフィーを1点とする。単位をそろえることで、
    2つのグラフを同じ区切りで見比べられるようにする。
    """
    where, params = filters.where()
    week = f"date(julianday({DATE_KEY}) - (CAST(strftime('%w', {DATE_KEY}) AS INTEGER)))"
    rows = conn.execute(f"""
        SELECT {DATE_KEY} AS day, {week} AS week,
               m.starting_trophies, m.trophy_change
        FROM matches m
        WHERE {where} AND m.starting_trophies IS NOT NULL
        ORDER BY m.battle_time
    """, params).fetchall()

    trophies = [r["starting_trophies"] + (r["trophy_change"] or 0) for r in rows]

    if unit in COUNT_UNITS:
        size = COUNT_UNITS[unit]
        # 勝率の推移と同じく、最新の点が直近の対戦になるよう新しい側から区切り、
        # 最も古い端数の区切りは除く。横軸は古い側から数えた対戦数とする。
        offset = len(rows) % size
        points = []
        for end in range(offset + size, len(rows) + 1, size):
            last = end - offset
            points.append({
                "bucket": f"{last}戦",
                "title": f"{last}戦目（{rows[end - 1]['day']}）",
                "trophies": trophies[end - 1],
            })
        return points

    # 日次・週次は、同じ区切りの対戦を後ろの値で上書きして、区切りの最後の値を残す。
    key = "week" if unit == "week" else "day"
    last_by_bucket = {}
    for r, value in zip(rows, trophies):
        last_by_bucket[r[key]] = value
    return [{"bucket": b, "title": b, "trophies": v} for b, v in last_by_bucket.items()]


# 相手のデッキに特定のカードを含む対戦に限る条件。対戦履歴の絞り込みでだけ使う。
OPP_CARD_CLAUSE = ("EXISTS (SELECT 1 FROM match_cards mc WHERE mc.match_id = m.id"
                   " AND mc.side = 'opponent' AND mc.card_id = ?)")


def _history_where(filters, opp_card_id=None):
    """対戦履歴用のWHERE句。共通の絞り込みに、相手カードの条件を足す。"""
    where, params = filters.where()
    if opp_card_id is not None:
        where += " AND " + OPP_CARD_CLAUSE
        params = params + [opp_card_id]
    return where, params


def recent_matches(conn, filters, limit=50, offset=0, opp_card_id=None):
    """対戦履歴の一覧を返す。両者のデッキも併せて取得する。

    opp_card_id を渡すと、相手のデッキにそのカードを含む対戦だけに絞る。
    """
    where, params = _history_where(filters, opp_card_id)
    rows = conn.execute(f"""
        SELECT m.* FROM matches m
        WHERE {where}
        ORDER BY m.battle_time DESC
        LIMIT ? OFFSET ?
    """, params + [limit, offset]).fetchall()

    matches = []
    for r in rows:
        matches.append({
            "id": r["id"],
            "battle_time": r["battle_time"],
            "battle_type": r["battle_type"],
            "game_mode_name": r["game_mode_name"],
            "result": r["result"],
            "crowns": r["crowns"],
            "opponent_crowns": r["opponent_crowns"],
            "trophy_change": r["trophy_change"],
            "opponent_name": r["opponent_name"],
            "level_diff": r["level_diff"],
            "my_cards": representative_cards(
                conn, r["my_deck_hash"], match_evolutions(conn, r["id"], "me")),
            "opp_cards": representative_cards(
                conn, r["opp_deck_hash"], match_evolutions(conn, r["id"], "opponent")),
        })
    return matches


def match_count(conn, filters, opp_card_id=None):
    """絞り込み条件に合致する対戦数を返す。"""
    where, params = _history_where(filters, opp_card_id)
    row = conn.execute(f"SELECT COUNT(*) AS c FROM matches m WHERE {where}", params).fetchone()
    return row["c"] or 0


def opponent_card_choices(conn, filters, recent_limit=None):
    """対戦履歴の絞り込みで選べる相手カードを、対戦した回数の多い順に返す。

    recent_limit を渡すと、直近のその件数の対戦に出てきたカードだけにする。
    静的サイトは直近分しか載せないため、選んでも1件も出ないカードを並べないようにする。
    """
    where, params = filters.where()
    limit_sql = ""
    if recent_limit is not None:
        limit_sql = " LIMIT ?"
        params = params + [recent_limit]
    rows = conn.execute(f"""
        SELECT c.card_id, c.name_en, c.name_ja, c.icon_path, c.evo_icon_path,
               c.hero_icon_path, COUNT(*) AS n
        FROM match_cards mc
        JOIN cards c ON c.card_id = mc.card_id
        WHERE mc.side = 'opponent' AND mc.is_support = 0
          AND mc.match_id IN (
              SELECT m.id FROM matches m WHERE {where}
              ORDER BY m.battle_time DESC{limit_sql})
        GROUP BY c.card_id
        ORDER BY n DESC, c.card_id
    """, params).fetchall()
    return [{
        "card_id": r["card_id"],
        "name": r["name_ja"] or r["name_en"],
        "name_en": r["name_en"],
        "icon_path": card_icon(r, None),
        "count": r["n"],
    } for r in rows]
