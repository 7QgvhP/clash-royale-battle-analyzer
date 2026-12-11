# -*- coding: utf-8 -*-
"""対戦履歴の収集。

バトルログは直近の数十戦しか取得できないため、定期的に実行して
ローカルDBへ蓄積していく。タスクスケジューラからの起動を想定する。
"""
import argparse
import json
import logging
import sys

from src.api import cardstats as cardstats_api
from src.api import mastery as mastery_api
from src.api import upgrades as upgrades_api
from src.api.client import ApiError, ClashRoyaleClient
from src.api.models import parse_battle
from src.analysis import seasons as seasons_analysis
from src.config import (CARD_IMAGE_DIR, CARD_NAMES_PATH, CARD_STATS_COLUMNS_PATH,
                        CARD_STATS_MANUAL_PATH, CARD_WEB_DIR, LOG_DIR,
                        MASTERY_NAMES_PATH, get_config)
from src.db import repository as repo


def setup_logging(verbose=False):
    """ログをファイルと標準出力の双方へ出す。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [
        logging.FileHandler(LOG_DIR / "collect.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def load_name_map():
    """カード日本語名の対応表を読み込む。存在しなければ空とする。"""
    if not CARD_NAMES_PATH.exists():
        logging.warning("日本語名の対応表がありません: %s", CARD_NAMES_PATH)
        return {}
    with CARD_NAMES_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def update_cards(conn, client):
    """カードマスタと日本語名を更新する。"""
    items, support_items = client.get_cards()
    unknown = repo.upsert_cards(conn, items, support_items, load_name_map())
    total = len(items) + len(support_items)
    logging.info("カードマスタを更新しました: %d件（うち日本語名 未登録 %d件）", total, len(unknown))
    for card_id, name_en in unknown:
        logging.warning("日本語名が未登録です: %s (%s)", name_en, card_id)
    max_level = repo.game_max_level(conn)
    repo.set_meta(conn, "game_max_level", max_level)
    conn.commit()
    logging.info("ゲーム最大レベル: %s", max_level)
    return unknown


def load_stats_manual():
    """自動取得できなかった性能値の補完ファイルを読み込む。"""
    if not CARD_STATS_MANUAL_PATH.exists():
        return {}
    with CARD_STATS_MANUAL_PATH.open(encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def load_stats_columns():
    """レベル表の列見出しと、性能値の項目との対応表を読み込む。"""
    if not CARD_STATS_COLUMNS_PATH.exists():
        logging.warning("レベル表の列の対応表がありません: %s", CARD_STATS_COLUMNS_PATH)
        return {}
    with CARD_STATS_COLUMNS_PATH.open(encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def update_card_stats(conn):
    """カードの性能値を Clash Royale Wiki から取得して保存する。

    公式APIは性能値を返さないため外部の情報源を使う。取得できなかったカードは
    名前を出すので、`src/data/card_stats_manual.json` に手で書き足す。
    """
    cards = conn.execute(
        "SELECT card_id, name_en, name_ja FROM cards WHERE is_support = 0"
        " ORDER BY name_en").fetchall()
    if not cards:
        logging.error("カードマスタが未取得です。--update-cards を先に実行してください。")
        return []

    names = [c["name_en"] for c in cards]
    logging.info("性能値を取得します: %d枚（%d件ずつ問い合わせ）",
                 len(names), cardstats_api.BATCH_SIZE)
    pages = cardstats_api.fetch_pages(names)
    manual = load_stats_manual()
    columns = load_stats_columns()

    saved, missing = 0, []
    for card in cards:
        name_en = card["name_en"]
        wikitext, revid = pages.get(name_en, (None, None))
        stats = cardstats_api.build_stats(wikitext, name_en, revid,
                                          columns.get(name_en))

        # 補完ファイルの内容を上書きで合成する
        extra = manual.get(name_en)
        if extra:
            stats = stats or {"units": [], "attributes": [], "extras": {},
                              "source": {"name": cardstats_api.SOURCE_NAME,
                                         "license": cardstats_api.LICENSE,
                                         "page": name_en,
                                         "url": cardstats_api.PAGE_URL + name_en.replace(" ", "_"),
                                         "base_level": cardstats_api.BASE_LEVEL}}
            if extra.get("units"):
                stats["units"] = extra["units"]
            if extra.get("attributes"):
                stats["attributes"] = extra["attributes"]

        if stats is None:
            missing.append(card["name_ja"] or name_en)
            continue
        repo.upsert_card_stats(conn, card["card_id"], stats)
        saved += 1
    conn.commit()

    with_units = conn.execute(
        "SELECT COUNT(*) AS c FROM card_stats"
        " WHERE stats_json LIKE '%\"hp\"%' OR stats_json LIKE '%\"dmg\"%'").fetchone()["c"]
    logging.info("性能値を保存しました: %d枚（うちレベル別の数値あり %d枚）", saved, with_units)
    for name in missing:
        logging.warning("性能値を取得できませんでした: %s", name)
    return missing


def update_upgrade_table(conn):
    """レベルアップに必要な枚数・ゴールドの表を取得して保存する。

    公式APIは所持枚数しか返さないため、必要量は Clash Royale Wiki から得る。
    取得できなかった場合は、前回保存した内容をそのまま使う（育成状況の画面は
    必要量が無くても、レベルと所持枚数までは表示できる）。
    """
    table = upgrades_api.fetch_upgrade_table()
    if table is None:
        logging.warning("レベルアップに必要な量を取得できませんでした。前回の内容を使います。")
        return False
    repo.set_meta(conn, "upgrade_table", json.dumps(table, ensure_ascii=False))
    conn.commit()
    logging.info("レベルアップに必要な量を保存しました（出典 %s）", table["source"]["url"])
    return True


def update_mastery_caps(conn):
    """マスタリーの段階の上限（カードごと）を取得して保存する。

    公式APIは一律で 10 を返すが、実際の上限はタスクセットの数で決まる。
    セット数は Liquipedia（CC BY-SA 3.0）が公開しているため、そこから取り込む。
    取得できなかった場合は、前回保存した内容をそのまま使う。
    """
    names = [r["name_en"] for r in
             conn.execute("SELECT name_en FROM cards WHERE is_support = 0 ORDER BY name_en")]
    if not names:
        return False
    try:
        data = mastery_api.fetch_mastery_caps(names)
    except Exception as e:
        logging.warning("マスタリーの上限を取得できませんでした: %s", e)
        return False
    if data is None:
        logging.warning("マスタリーの上限を取得できませんでした。前回の内容を使います。")
        return False
    repo.set_meta(conn, "mastery_caps", json.dumps(data, ensure_ascii=False))
    conn.commit()
    logging.info("マスタリーの上限を保存しました: %d枚（出典 %s）",
                 len(data["caps"]), data["source"]["url"])
    return True


def load_mastery_names():
    """マスタリーのバッジ名→カード英語名の対応表を読み込む。"""
    if not MASTERY_NAMES_PATH.exists():
        return {}
    with MASTERY_NAMES_PATH.open(encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def _mastery_rows(conn, player):
    """プレイヤー情報の badges から、カードマスタリーの行を組み立てる。

    バッジ名はゲーム内部の呼び名で、カードIDを持たない。英語名と機械的に
    一致するものは自動で、一致しないものは対応表で結び付ける。
    """
    cards = {c["name_en"]: c["card_id"] for c in
             conn.execute("SELECT card_id, name_en FROM cards")}
    simplified = {"".join(ch for ch in name.lower() if ch.isalnum()): card_id
                  for name, card_id in cards.items()}
    manual = load_mastery_names()

    rows, unknown = [], []
    for badge in player.get("badges") or []:
        name = badge.get("name") or ""
        if not name.startswith("Mastery"):
            continue
        key = name[len("Mastery"):]
        card_id = cards.get(manual.get(key, ""))
        if card_id is None:
            card_id = simplified.get("".join(ch for ch in key.lower() if ch.isalnum()))
        if card_id is None:
            unknown.append(key)
        rows.append({"badge_name": name, "card_id": card_id, "level": badge.get("level"),
                     "max_level": badge.get("maxLevel"), "progress": badge.get("progress"),
                     "target": badge.get("target")})
    return rows, unknown


def save_player_progress(conn, player_tag, player):
    """プレイヤー情報から、カードの所持状況とマスタリーを保存する。"""
    repo.replace_player_cards(conn, player_tag, player.get("cards") or [])
    rows, unknown = _mastery_rows(conn, player)
    repo.replace_player_mastery(conn, player_tag, rows)
    conn.commit()
    if unknown:
        logging.warning("[%s] カードと結び付かないマスタリー: %s",
                        player_tag, "、".join(unknown))
    logging.info("[%s] 育成状況を保存しました: カード %d枚 / マスタリー %d件",
                 player_tag, len(player.get("cards") or []), len(rows))


def download_images(conn, client, force=False):
    """カード画像をローカルへ保存する。既に存在するものは再取得しない。"""
    CARD_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    saved = 0
    for card in repo.all_cards(conn):
        paths = {"": None, "_evo": None, "_hero": None}
        for url, suffix in ((card["icon_url"], ""), (card["evo_icon_url"], "_evo"),
                            (card["hero_icon_url"], "_hero")):
            if not url:
                continue
            filename = f"{card['card_id']}{suffix}.png"
            dest = CARD_IMAGE_DIR / filename
            if force or not dest.exists():
                try:
                    dest.write_bytes(client.download(url))
                    saved += 1
                except Exception as e:
                    logging.warning("画像の取得に失敗しました: %s (%s)", card["name_en"], e)
                    continue
            paths[suffix] = filename
        repo.set_icon_paths(conn, card["card_id"], paths[""], paths["_evo"], paths["_hero"])
    conn.commit()
    logging.info("カード画像を保存しました: 新規 %d件（保存先 %s）", saved, CARD_IMAGE_DIR)
    return saved


# カードの表示サイズは最大44px。高解像度画面を考慮しても132pxあれば足りる。
CARD_DISPLAY_PX = 132


def optimize_images(conn, force=False):
    """カード画像を表示サイズへ縮小し、WebPへ変換する。

    APIが返す画像は285x420で1枚あたり160KB前後あり、一覧画面では
    80枚以上を並べるため、そのまま配信すると通信量が過大になる。
    """
    from PIL import Image

    CARD_WEB_DIR.mkdir(parents=True, exist_ok=True)
    converted = 0
    for card in repo.all_cards(conn):
        paths = {"": None, "_evo": None, "_hero": None}
        for suffix in paths:
            src = CARD_IMAGE_DIR / f"{card['card_id']}{suffix}.png"
            if not src.exists():
                continue
            name = f"{card['card_id']}{suffix}.webp"
            dest = CARD_WEB_DIR / name
            if force or not dest.exists() or dest.stat().st_mtime < src.stat().st_mtime:
                try:
                    im = Image.open(src).convert("RGBA")
                    im.thumbnail((CARD_DISPLAY_PX, CARD_DISPLAY_PX), Image.LANCZOS)
                    im.save(dest, "WEBP", quality=82, method=6)
                    converted += 1
                except Exception as e:
                    logging.warning("画像の変換に失敗しました: %s (%s)", src.name, e)
                    continue
            paths[suffix] = name
        repo.set_icon_paths(conn, card["card_id"], paths[""], paths["_evo"], paths["_hero"])
    conn.commit()

    total = sum(f.stat().st_size for f in CARD_WEB_DIR.glob("*.webp"))
    logging.info("カード画像を最適化しました: 変換 %d件 / 合計 %.1f MB",
                 converted, total / 1024 / 1024)
    return converted


def collect_player(conn, client, config, player_tag):
    """1人分のバトルログを取得し、未登録の対戦をDBへ追加する。"""
    max_level = repo.game_max_level(conn)
    if not max_level:
        raise RuntimeError("カードマスタが未取得です。--init または --update-cards を先に実行してください。")

    # 初回収集では全件が新規になるため、取りこぼし警告の対象外とする。
    is_first_run = conn.execute(
        "SELECT COUNT(*) AS c FROM matches WHERE player_tag = ?",
        (player_tag,)).fetchone()["c"] == 0

    # ダッシュボードのヘッダ表示用にプロフィールを保存する。
    try:
        player = client.get_player(player_tag)
        repo.update_player_profile(conn, player_tag, player.get("name"),
                                   player.get("trophies"), player.get("bestTrophies"))
        conn.commit()
        # 同じ応答にカードの所持状況とマスタリーが含まれる。育成状況の画面で使う。
        save_player_progress(conn, player_tag, player)
    except Exception as e:
        logging.warning("[%s] プロフィールの取得に失敗しました: %s", player_tag, e)

    battles = client.get_battlelog(player_tag)
    fetched = len(battles)
    new_count = 0
    skipped = 0

    for battle in battles:
        parsed = parse_battle(battle, player_tag, max_level, config)
        if parsed is None:
            skipped += 1
            continue
        match, my_cards, opp_cards = parsed
        if repo.insert_match(conn, match, my_cards, opp_cards):
            new_count += 1
            if match["is_countable"]:
                repo.touch_deck(conn, player_tag, match["my_deck_hash"],
                                [c["card_id"] for c in my_cards if c["is_support"] == 0],
                                match["battle_time"])
    conn.commit()

    warning = None
    # 取得できた全件が新規だった場合、その手前の対戦を取りこぼした可能性がある。
    if fetched > 0 and new_count == fetched and not is_first_run:
        warning = (f"取得した{fetched}件すべてが新規でした。"
                   "収集間隔の間に取りこぼしが発生した可能性があります。")
        logging.warning("[%s] %s", player_tag, warning)

    if skipped:
        logging.warning("[%s] 解析できなかった対戦: %d件", player_tag, skipped)

    logging.info("[%s] 収集完了: 取得 %d件 / 新規 %d件", player_tag, fetched, new_count)
    repo.log_collection(conn, "success", player_tag, fetched, new_count, warning, None)
    return fetched, new_count


def refresh_card_assets(conn, client):
    """カードマスタと画像の、足りない分だけを取り込む。

    収集のたびに呼ぶ。画像は既にあるものを再取得しないので、通常は
    カードマスタの取得（API 1回）だけで終わる。次の2つを拾うために行う。

      - 新しいカードが追加されたとき（マスタに無いと画像のURLも分からない）
      - 公式側に画像が後から置かれたとき（エレクトロウィザードのヒーロー版は、
        対応した時点では404で取得できず、後日取得できるようになった）

    ここでの失敗は収集全体を止めない。画像が無くても、通常の絵柄で表示できる。
    """
    try:
        update_cards(conn, client)
        saved = download_images(conn, client) or 0
        # 最適化は毎回行う。download_images がカードの画像の参照先を元のPNGに
        # 書き戻すため、ここを通さないと、配信用のWebPを指さなくなってしまう。
        optimize_images(conn)
        return saved
    except Exception as e:
        logging.warning("カードマスタ・画像の更新に失敗しました: %s", e)
        return 0


def update_seasons(conn, client):
    """シーズン一覧を更新する。期間の絞り込みの区切りに使う。

    ここでの失敗は収集全体を止めない。前回保存した一覧のまま集計できる。
    """
    try:
        seasons_analysis.save_from_api(conn, client.get_seasons())
    except Exception as e:
        logging.warning("シーズン一覧の更新に失敗しました: %s", e)


def collect_battles(conn, client, config):
    """登録されている全プレイヤーの対戦を収集する。

    1人の失敗が他のプレイヤーの収集を止めないよう、例外は個別に処理する。
    """
    players = repo.list_players(conn)
    if not players:
        # 未登録なら .env のプレイヤーを所有者として登録する。
        repo.add_player(conn, config.player_tag, is_owner=True)
        players = repo.list_players(conn)

    # 新しいカードや、後から公開された画像を取りこぼさないようにする
    refresh_card_assets(conn, client)
    update_seasons(conn, client)

    total_new = 0
    failed = []
    for p in players:
        tag = p["player_tag"]
        try:
            _, new_count = collect_player(conn, client, config, tag)
            total_new += new_count
        except ApiError as e:
            logging.error("[%s] APIエラー: %s", tag, e)
            repo.log_collection(conn, "error", tag, error=str(e))
            failed.append(tag)

    logging.info("収集完了: %d人 / 新規 %d件（失敗 %d人）",
                 len(players), total_new, len(failed))
    if failed:
        raise ApiError("収集に失敗したプレイヤーがあります: " + ", ".join(failed))
    return total_new


def regroup(conn, config):
    """デッキのグループ化をやり直す。集計結果の安定のため毎回実行する。"""
    from src.analysis.decks import regroup_decks
    count = regroup_decks(conn, config.similarity_threshold)
    logging.info("デッキグループを再構築しました: %d グループ", count)


def reload_names(conn):
    """日本語名の対応表だけをDBへ反映する。"""
    name_map = load_name_map()
    updated = 0
    for card in repo.all_cards(conn):
        entry = name_map.get(str(card["card_id"]), {})
        name_ja = (entry.get("ja") or "").strip() or None
        if name_ja != card["name_ja"]:
            conn.execute("UPDATE cards SET name_ja = ? WHERE card_id = ?",
                         (name_ja, card["card_id"]))
            updated += 1
    conn.commit()
    logging.info("日本語名を反映しました: %d件を更新", updated)


# --- コマンドごとの処理 ---------------------------------------------------
#
# main() は「引数の解釈 → 接続 → コマンドの実行 → 後始末」だけを行い、
# 実際の中身はここに1コマンド1関数で並べる。どのコマンドも
# (conn, client, config, args) を受け取り、終了コードを返す。


def cmd_optimize_images(conn, client, config, args):
    """保存済みの画像を、表示用に作り直す。"""
    optimize_images(conn, force=True)
    return 0


def cmd_list_players(conn, client, config, args):
    """追跡しているプレイヤーを一覧で出す。"""
    players = repo.list_players(conn, active_only=False)
    if not players:
        logging.info("登録されているプレイヤーはいません。")
    for p in players:
        mark = "所有者" if p["is_owner"] else "  友人"
        state = "" if p["is_active"] else "（停止中）"
        logging.info("%s  %-12s %-16s %5d戦 %s",
                     mark, p["player_tag"], p["name"] or "-", p["match_count"], state)
    return 0


def cmd_add_player(conn, client, config, args):
    """プレイヤーを追跡対象に加え、その場で初回の収集まで行う。"""
    tag = repo.add_player(conn, args.add_player)
    # タグが実在するか確認し、名前を取得する。
    try:
        player = client.get_player(tag)
    except ApiError as e:
        repo.remove_player(conn, tag)
        logging.error("プレイヤー %s を登録できません: %s", tag, e)
        return 1
    repo.update_player_profile(conn, tag, player.get("name"),
                               player.get("trophies"), player.get("bestTrophies"))
    conn.commit()
    logging.info("プレイヤーを登録しました: %s（%s）", tag, player.get("name"))
    collect_player(conn, client, config, tag)
    repo.recount_decks(conn)
    regroup(conn, config)
    return 0


def cmd_remove_player(conn, client, config, args):
    """プレイヤーを追跡対象から外す。蓄積済みの対戦は消さない。"""
    if repo.remove_player(conn, args.remove_player):
        logging.info("追跡対象から外しました: %s（蓄積済みの対戦は残ります）",
                     args.remove_player)
        return 0
    logging.error("該当するプレイヤーが見つかりません: %s", args.remove_player)
    return 1


def update_card_reference(conn, client, force_images=False):
    """カードに関する資料を一通り更新する。

    カードマスタ（公式API）・性能値と必要枚数（Clash Royale Wiki）・
    マスタリーの上限（Liquipedia）・画像、の順に取り込む。
    """
    update_cards(conn, client)
    update_card_stats(conn)
    update_upgrade_table(conn)
    update_mastery_caps(conn)
    download_images(conn, client, force=force_images)
    optimize_images(conn, force=force_images)


def cmd_init(conn, client, config, args):
    """初回の立ち上げ。資料を揃えてから収集する。"""
    update_card_reference(conn, client)
    collect_battles(conn, client, config)
    repo.recount_decks(conn)
    regroup(conn, config)
    return 0


def cmd_update_cards(conn, client, config, args):
    """カードに関する資料を更新する。"""
    update_card_reference(conn, client, force_images=args.force_images)
    return 0


def cmd_update_card_stats(conn, client, config, args):
    """外部サイトから取り込んでいる資料だけを更新する。"""
    update_card_stats(conn)
    update_upgrade_table(conn)
    update_mastery_caps(conn)
    return 0


def cmd_reload_names(conn, client, config, args):
    """日本語名の対応表を、保存済みのカードへ反映する。"""
    reload_names(conn)
    return 0


def cmd_download_images(conn, client, config, args):
    """カード画像を取得し、表示用に作り直す。"""
    download_images(conn, client, force=args.force_images)
    optimize_images(conn, force=args.force_images)
    return 0


def cmd_collect(conn, client, config, args):
    """既定の動作。対戦を収集し、デッキをまとめ直す。"""
    collect_battles(conn, client, config)
    repo.recount_decks(conn)
    regroup(conn, config)
    return 0


# 引数と処理の対応。上から順に見て、最初に指定されていたものを実行する。
# 指定が無ければ既定の収集を行う。
COMMANDS = (
    ("optimize_images", cmd_optimize_images),
    ("list_players", cmd_list_players),
    ("add_player", cmd_add_player),
    ("remove_player", cmd_remove_player),
    ("init", cmd_init),
    ("update_cards", cmd_update_cards),
    ("update_card_stats", cmd_update_card_stats),
    ("reload_names", cmd_reload_names),
    ("download_images", cmd_download_images),
)


def build_parser():
    """コマンドラインの引数を定義する。"""
    parser = argparse.ArgumentParser(description="クラロワ対戦履歴の収集")
    parser.add_argument("--init", action="store_true",
                        help="DBを初期化し、カードマスタ・画像を取得して初回収集を行う")
    parser.add_argument("--update-cards", action="store_true", help="カードマスタを更新する")
    parser.add_argument("--update-card-stats", action="store_true",
                        help="カードの性能値をClash Royale Wikiから取得する")
    parser.add_argument("--reload-names", action="store_true", help="日本語名の対応表を反映する")
    parser.add_argument("--download-images", action="store_true", help="カード画像を取得する")
    parser.add_argument("--force-images", action="store_true", help="既存の画像も再取得する")
    parser.add_argument("--optimize-images", action="store_true", help="カード画像を最適化し直す")
    parser.add_argument("--add-player", metavar="TAG",
                        help="追跡するプレイヤーを追加する（例: --add-player \"#ABC12345\"）")
    parser.add_argument("--remove-player", metavar="TAG",
                        help="プレイヤーを追跡対象から外す（蓄積済みの対戦は消さない）")
    parser.add_argument("--list-players", action="store_true", help="登録済みプレイヤーを一覧表示する")
    parser.add_argument("--verbose", action="store_true", help="詳細なログを出力する")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    setup_logging(args.verbose)
    config = get_config()

    try:
        config.validate()
    except Exception as e:
        logging.error("設定に問題があります: %s", e)
        return 1

    config.ensure_directories()
    conn = repo.connect()
    repo.init_schema(conn)

    try:
        client = ClashRoyaleClient(config)
        run = next((fn for name, fn in COMMANDS if getattr(args, name)), cmd_collect)
        return run(conn, client, config, args)
    except ApiError as e:
        logging.error("APIエラー: %s", e)
        repo.log_collection(conn, "error", error=str(e))
        return 1
    except Exception as e:
        logging.exception("想定外のエラーが発生しました")
        repo.log_collection(conn, "error", error=str(e))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
