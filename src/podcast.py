#!/usr/bin/env python3
"""投資系YouTubeの新着動画 → 2人の掛け合いポッドキャスト（MP3 + RSS）を毎日つくる。

流れ:
  1. 各チャンネルのRSSから新着動画を集める
  2. Gemini に動画URLを渡して1本ずつ要約
  3. 要約をもとに掛け合い台本（JSON）を作る
  4. 音声合成 → MP3
  5. ポッドキャスト用 feed.xml を更新

使い方:
  python src/podcast.py            # 本番
  python src/podcast.py --dry-run  # 新着動画の一覧を表示するだけ（APIキー不要）
"""
from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path
from xml.sax.saxutils import escape

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.yaml"
STATE = ROOT / "state" / "state.json"
CACHE = ROOT / "state" / "summaries"  # 要約の途中保存（実行が止まっても次回はここから再開）
DOCS = ROOT / "docs"
OUT = ROOT / "out"

JST = dt.timezone(dt.timedelta(hours=9))
SAMPLE_RATE = 24000  # Gemini TTS の出力（16bit / mono / 24kHz）
NS = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
      "media": "http://search.yahoo.com/mrss/"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
      "Accept-Language": "ja,en;q=0.8"}


_LOG_LOCK = __import__("threading").Lock()


def log(*a):
    with _LOG_LOCK:
        print(*a, flush=True)


def is_not_found(e: Exception) -> bool:
    return "NOT_FOUND" in str(e) or "404" in str(e)[:20]


def is_bad_request(e: Exception) -> bool:
    """400: そのモデルが今の呼び出し方に対応していない。"""
    return "INVALID_ARGUMENT" in str(e)[:40]


def is_daily_limit(e: Exception) -> bool:
    """無料枠の1日の上限に達した。そのモデルは翌日（日本時間17時ごろ）まで使えない。"""
    t = str(e)
    return "RESOURCE_EXHAUSTED" in t and ("PerDay" in t or "per day" in t)


EXHAUSTED: set[str] = set()  # この実行中、1日の上限に達したモデル


def is_timeout(e: Exception) -> bool:
    """応答が返ってこない（時間切れ）。"""
    t = f"{type(e).__name__} {str(e)[:80]}".lower()
    return "timeout" in t or "timed out" in t or "504" in t or "deadline" in t


def is_busy(e: Exception) -> bool:
    """混雑(503)・回数制限(429)・応答なし。別のモデルに切り替えると通ることが多い。"""
    t = str(e)[:40]
    return is_timeout(e) or any(k in t for k in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))


def with_retry(fn, what: str, tries: int = 4, base: int = 30):
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            if i == tries - 1 or is_not_found(e) or is_bad_request(e) or is_daily_limit(e) or is_timeout(e):
                raise
            wait = base * (2 ** i)
            log(f"  {what} 失敗: {e} → {wait}秒後に再試行")
            time.sleep(wait)


def model_list(v) -> list[str]:
    return [v] if isinstance(v, str) else list(v)


def with_models(models, fn, what: str):
    """候補のモデルを順に試す。使えない・混雑しているときは次の候補へ。
    全候補が混雑していたら、少し待ってからもう一巡する。"""
    names = model_list(models)
    last = None
    for rnd in range(3):
        for i, m in enumerate(names):
            if m in EXHAUSTED:
                continue
            try:
                return with_retry(lambda: fn(m), f"{what}（{m}）", tries=2, base=15)
            except Exception as e:  # noqa: BLE001
                if not (is_not_found(e) or is_busy(e) or is_bad_request(e)):
                    raise
                last = e
                if is_daily_limit(e):
                    EXHAUSTED.add(m)
                    why = "今日の無料枠を使い切りました"
                else:
                    why = "応答がありません" if is_timeout(e) else "混雑中" if is_busy(e) else "使えません"
                nxt = next((n for n in names[i + 1:] if n not in EXHAUSTED), None)
                if nxt:
                    log(f"  {m} は{why} → {nxt} を試します")
        if last is None:
            raise RuntimeError(f"{what}: 使えるモデルがありません（すべて今日の無料枠を使い切り）")
        if all(n in EXHAUSTED for n in names):
            raise RuntimeError(f"{what}: すべてのモデルが今日の無料枠を使い切りました。日本時間17時ごろに回復します")
        if not is_busy(last) or rnd == 2:
            raise last
        log("  すべてのモデルが混雑中 → 2分待って再挑戦")
        time.sleep(120)


# ---------------------------------------------------------------- state
def load_state() -> dict:
    s = json.loads(STATE.read_text("utf-8")) if STATE.exists() else {}
    s.setdefault("channel_ids", {})
    s.setdefault("processed", {})
    s.setdefault("episodes", [])
    return s


def save_state(s: dict):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2) + "\n", "utf-8")


# ---------------------------------------------------------------- 1. 新着動画
def fetch_feed(channel_id: str) -> str | None:
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    for i in range(3):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            if r.status_code == 200 and "<feed" in r.text:
                return r.text
            log(f"  RSS取得 {channel_id}: HTTP {r.status_code}")
        except requests.RequestException as e:
            log(f"  RSS取得 {channel_id}: {e}")
        time.sleep(3 * (i + 1))
    return None


def resolve_channel_id(url: str) -> str | None:
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    if m:
        return m.group(1)
    try:
        html = requests.get(url, headers=UA, cookies={"CONSENT": "YES+1"}, timeout=30).text
    except requests.RequestException:
        return None
    for pat in (r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"',
                r'"externalId":"(UC[\w-]{22})"',
                r"channel_id=(UC[\w-]{22})"):
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None


def collect_window(cfg: dict, state: dict, now: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """対象期間: 前回の変換（動画集め）の時刻から今まで。
    前回の記録がないときや間が空きすぎたときは、最大 max_lookback_hours 時間前まで。"""
    max_h = cfg["collect"].get("max_lookback_hours", 48)
    oldest = now - dt.timedelta(hours=max_h)
    last = state.get("last_collect_at")
    start = dt.datetime.fromisoformat(last) if last else now - dt.timedelta(hours=24)
    return max(start, oldest), now


def collect_videos(cfg: dict, state: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
    """start〜end の間に配信された動画を集める。"""
    c = cfg["collect"]
    videos = []
    for ch in cfg["channels"]:
        name = ch["name"]
        cid = state["channel_ids"].get(name) or ch.get("id")
        xml = fetch_feed(cid) if cid else None
        if xml is None and ch.get("url"):
            new = resolve_channel_id(ch["url"])
            if new and new != cid:
                log(f"  {name}: チャンネルIDを {new} に更新")
                cid, xml = new, fetch_feed(new)
        if xml is None:
            log(f"⚠ {name}: RSSを取得できませんでした（スキップ）")
            continue
        state["channel_ids"][name] = cid
        for e in ET.fromstring(xml).findall("atom:entry", NS):
            vid = e.findtext("yt:videoId", namespaces=NS)
            published = dt.datetime.fromisoformat(e.findtext("atom:published", namespaces=NS))
            link_el = e.find("atom:link", NS)
            link = link_el.get("href", "") if link_el is not None else ""
            if not vid or vid in state["processed"] or not (start <= published < end):
                continue
            if c.get("skip_shorts", True) and "/shorts/" in link:
                continue
            desc = e.findtext("media:group/media:description", namespaces=NS) or ""
            videos.append({
                "id": vid,
                "title": e.findtext("atom:title", namespaces=NS) or "",
                "desc": desc[:300],
                "channel": name,
                "published": published.isoformat(),
                "url": f"https://www.youtube.com/watch?v={vid}",
            })
    videos.sort(key=lambda v: v["published"])
    return videos


# ---------------------------------------------------------------- 1.5 投資に関係する動画だけに絞る
FILTER_PROMPT = """以下は投資系YouTubeチャンネルの新着動画の一覧です。個人投資家向けの「投資の番組」に入れる動画かどうかを判定してください。

# 入れる（keep: true）
{keep}

# 入れない（keep: false）
{drop}

迷ったら、タイトルと概要の中心が上の「入れる」に当てはまるかで判断してください。

# 出力形式（JSONのみ）
{{"results": [{{"id": "動画ID", "keep": true, "reason": "10文字程度の理由"}}]}}

# 動画一覧
{items}
"""


def filter_videos(client, cfg: dict, videos: list[dict]) -> tuple[list[dict], list[dict]]:
    """投資に関係ない動画・不動産の動画を除く。(残す動画, 除いた動画) を返す。"""
    from google.genai import types
    f = cfg.get("filter", {})
    if not videos or not f.get("enabled", True):
        return videos, []
    items = "\n".join(f"- id: {v['id']}\n  チャンネル: {v['channel']}\n  タイトル: {v['title']}\n"
                      f"  概要: {v.get('desc', '').replace(chr(10), ' ')[:200]}" for v in videos)
    prompt = FILTER_PROMPT.format(keep="\n".join(f"- {t}" for t in f["keep"]),
                                  drop="\n".join(f"- {t}" for t in f["drop"]), items=items)

    def call(model):
        r = client.models.generate_content(
            model=model, contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        return {x["id"]: x for x in json.loads(r.text)["results"]}

    try:
        res = with_models(cfg["models"].get("filter", cfg["models"]["summary"]), call, "動画の選別")
    except Exception as e:  # noqa: BLE001
        log(f"  ⚠ AIでの選別に失敗したため、キーワードで選別します: {e}")
        words = f.get("drop_keywords", [])
        res = {v["id"]: {"keep": not any(w in v["title"] for w in words), "reason": "キーワード判定"} for v in videos}
    keep, drop = [], []
    for v in videos:
        r = res.get(v["id"], {"keep": True})
        (keep if r.get("keep", True) else drop).append(v)
        if not r.get("keep", True):
            log(f"  除外（{r.get('reason', '')}）: [{v['channel']}] {v['title'][:50]}")
    return keep, drop


# ---------------------------------------------------------------- 2. 要約
SUMMARY_PROMPT = """あなたは投資系YouTube動画の内容を正確に記録するアシスタントです。
この動画（チャンネル: {channel} / タイトル: {title}）の内容を、あとでポッドキャスト台本を作るための詳細メモとして日本語でまとめてください。

# 出力する項目
1. 動画のテーマ（1〜2文）
2. 主な主張・結論（発言者の意見として、箇条書き）
3. 登場した銘柄・セクター・指数・経済指標と、それぞれについて言われていたこと
4. 主張の根拠として示されたデータや数字（動画内で言われた値のみ）
5. リスクや注意点として話されていたこと
6. 視聴者への具体的な提案（あれば）

# ルール
- 動画で実際に話されている内容だけを書き、推測や一般論で補わない
- 数字・銘柄名・日付は聞き取れた通り正確に。不確かなものは「（聞き取り不確か）」と付ける
- 宣伝や告知（メンバーシップ、セミナー、書籍など）は省く
"""


def summarize(client, models, v: dict, fps: float | None = 0.2) -> str:
    """fps: 映像を何秒に1コマ見るか（0.2 = 5秒に1コマ）。投資動画は話が中心なので少なくて十分で、速く安くなる。"""
    from google.genai import types
    opt = {"fps": fps}

    def call(model):
        meta = types.VideoMetadata(fps=opt["fps"]) if opt["fps"] else None
        try:
            r = client.models.generate_content(
                model=model,
                contents=types.Content(parts=[
                    types.Part(file_data=types.FileData(file_uri=v["url"]), video_metadata=meta),
                    types.Part(text=SUMMARY_PROMPT.format(**v)),
                ]),
                config=types.GenerateContentConfig(media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW),
            )
        except Exception as e:  # noqa: BLE001
            if opt["fps"] and "INVALID_ARGUMENT" in str(e):
                log("  コマ数の指定が使えないため、通常設定でやり直します")
                opt["fps"] = None
                return call(model)
            raise
        if not r.text:
            raise RuntimeError("空の応答")
        return r.text

    return with_models(models, call, f"要約 {v['id']}")


def summarize_all(client, cfg: dict, videos: list[dict]) -> tuple[list[dict], list[str]]:
    """複数の動画を同時並行で要約。終わったものから state/summaries/ に保存する。"""
    CACHE.mkdir(parents=True, exist_ok=True)
    ids = {v["id"] for v in videos}
    for f in CACHE.glob("*.md"):  # 対象外になった古い途中保存は削除
        if f.stem not in ids:
            f.unlink()
    c = cfg["collect"]

    def work(v):
        f = CACHE / f"{v['id']}.md"
        if f.exists():
            log(f"要約（保存済みを使用）: {v['title'][:40]}")
            return f.read_text("utf-8")
        log(f"要約開始: {v['title'][:40]}")
        t0 = time.time()
        s = summarize(client, cfg["models"]["summary"], v, c.get("video_fps", 0.2))
        f.write_text(s, "utf-8")
        log(f"  ✓ 要約完了（{(time.time() - t0) / 60:.1f}分）: {v['title'][:40]}")
        return s

    results = {}
    limit_min = c.get("summary_minutes", 45)
    ex = ThreadPoolExecutor(max_workers=c.get("parallel", 3))
    futs = {ex.submit(work, v): v for v in videos}
    try:
        for fu in as_completed(futs, timeout=limit_min * 60):
            v = futs[fu]
            try:
                results[v["id"]] = fu.result()
            except Exception as e:  # noqa: BLE001
                log(f"  ⚠ 要約できませんでした（次回再試行）: {v['title'][:40]}: {e}")
    except FuturesTimeout:
        left = [futs[f]["title"][:40] for f in futs if not f.done()]
        log(f"⚠ 要約の制限時間（{limit_min}分）を過ぎたため、終わった分だけで番組を作ります。次回に回す動画:")
        for t in left:
            log(f"  - {t}")
        global STRAGGLERS
        STRAGGLERS = True
    ex.shutdown(wait=False, cancel_futures=True)
    done = [v for v in videos if v["id"] in results]
    notes = [f"## {v['channel']}「{v['title']}」\n{results[v['id']]}" for v in done]
    return done, notes


STRAGGLERS = False  # 要約が終わらないまま残っている処理があるか


# ---------------------------------------------------------------- 3. 台本
RULES = """# 共通ルール
- 聞き手はジムで運動しながら聞く個人投資家。耳だけで理解できるよう短めの文で話し、数字は聞き取りやすく言う（例:「3.5%」→「3.5パーセント」）
- 要約メモにない事実・数字を足さない。主張は「〇〇さんは〜と見ている」のように、誰の意見か分かる形で伝える
- 番組として特定銘柄の売買を勧めない
- セリフにト書き・記号・URLを入れない。英語の略語は読み方が分かるように（例: FRB→エフアールビー）
- 1つのセリフは長くても200文字程度まで
"""

CAST = """# 登場人物
- {a}: {a_role}
- {b}: {b_role}
"""

CORNER_PROMPT = """あなたは投資情報ポッドキャスト「{title}」の構成作家です。
{a}と{b}の2人による掛け合い台本のうち、動画1本を扱うコーナー（{k}本目／全{n}本）を書いてください。

{cast}
# このコーナーで扱う動画
- チャンネル: {channel}
- タイトル: {vtitle}

# 書き方
- 冒頭は「{k}本目は」のようにつなぎ、チャンネル名と動画の主題を紹介する
- 主な主張、その根拠のデータや数字、リスクや注意点を、聞き役の質問を交えながら順に深掘りする
- 最後にこのコーナーの要点をひと言でまとめる
- 番組全体のあいさつや締めくくりは書かない（別パートで書く）
- **長さは約{chars}文字（読み上げ約{minutes}分）**。要約メモの内容をできるだけ漏らさず取り上げて、この長さに届かせる

{rules}
# 出力形式（JSONのみ）
{{"lines": [{{"speaker": "{a}", "text": "..."}}, {{"speaker": "{b}", "text": "..."}}]}}

# この動画の要約メモ
{notes}
"""

FRAME_PROMPT = """あなたは投資情報ポッドキャスト「{title}」の構成作家です。今回は{date}に配信された{n}本の動画を1本ずつ紹介します（放送は翌朝に聞かれます）。
番組の「オープニング」と「エンディング」の掛け合い台本、エピソードのタイトルと概要を書いてください（各動画のコーナーは別に書くので不要）。

{cast}
# オープニング（約{open_chars}文字）
日付、今日扱う動画の本数、全体の雰囲気や大きなテーマをひと言で

# エンディング（約{close_chars}文字）
- 複数の動画に共通していた見方と、意見が分かれていた点を整理する
- 今日のポイントを3つ程度で振り返る
- 最後に「最終的な判断はご自身で」と添えて締める

{rules}
# 出力形式（JSONのみ）
{{"title": "エピソードのタイトル（30文字程度）", "description": "エピソードの概要（100〜200文字）",
  "opening": [{{"speaker": "{a}", "text": "..."}}], "closing": [{{"speaker": "{b}", "text": "..."}}]}}

# 今日の動画の要約メモ
{notes}
"""

MORE = "\n\n# 注意\n前回の案は約{got}文字で短すぎました。必ず{chars}文字以上になるよう、要約メモの論点をもっと具体的に掛け合いで掘り下げてください。"


def clean_lines(raw, names) -> list[dict]:
    return [{"speaker": l["speaker"], "text": l["text"].strip()}
            for l in raw or [] if isinstance(l, dict) and l.get("speaker") in names and str(l.get("text", "")).strip()]


def n_chars(lines) -> int:
    return sum(len(l["text"]) for l in lines)


def make_script(client, cfg: dict, done: list[dict], notes: list[str], today: dt.date) -> dict:
    """台本を「オープニング＋エンディング」と「動画ごとのコーナー」に分けて書かせる。
    1回でまとめて書かせると短くなりがちなので、コーナーごとに長さを指定する。"""
    from google.genai import types
    s = cfg["script"]
    a, b = s["hosts"][0], s["hosts"][1]
    names = {a["name"], b["name"]}
    cast = CAST.format(a=a["name"], b=b["name"], a_role=a["role"], b_role=b["role"])
    base = dict(a=a["name"], b=b["name"], title=cfg["podcast"]["title"], cast=cast, rules=RULES)
    models = cfg["models"]["script"]
    cpm = s.get("chars_per_minute", 320)
    total = s["target_minutes"] * cpm
    open_chars, close_chars = 500, 1200
    per = max(600, (total - open_chars - close_chars) // max(1, len(done)))

    def ask(prompt):
        def call(model):
            r = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", max_output_tokens=60000))
            return json.loads(r.text)
        return with_models(models, call, "台本作成")

    log("台本作成中: オープニング・エンディング")
    frame = ask(FRAME_PROMPT.format(**base, date=f"{today.year}年{today.month}月{today.day}日", n=len(done),
                                    open_chars=open_chars, close_chars=close_chars, notes="\n\n".join(notes)))

    lines = clean_lines(frame.get("opening"), names)
    for k, (v, note) in enumerate(zip(done, notes), 1):
        prompt = CORNER_PROMPT.format(**base, k=k, n=len(done), channel=v["channel"], vtitle=v["title"],
                                      chars=per, minutes=round(per / cpm, 1), notes=note)
        corner = clean_lines(ask(prompt).get("lines"), names)
        if n_chars(corner) < per * 0.6:  # 短すぎたら1回だけ書き直させ、長い方を使う
            log(f"  コーナー{k}: {n_chars(corner)}文字で短いため書き直し")
            retry = clean_lines(ask(prompt + MORE.format(got=n_chars(corner), chars=per)).get("lines"), names)
            if n_chars(retry) > n_chars(corner):
                corner = retry
        log(f"  コーナー{k}/{len(done)}: {n_chars(corner)}文字（目標{per}）")
        lines += corner
    lines += clean_lines(frame.get("closing"), names)
    if len(lines) < 10:
        raise RuntimeError(f"台本が短すぎます（{len(lines)}行）")
    return {"title": frame.get("title", "今日の投資YouTubeまとめ"),
            "description": frame.get("description", ""), "lines": lines}


# ---------------------------------------------------------------- 4. 音声
def silence(sec: float) -> bytes:
    return b"\x00\x00" * int(SAMPLE_RATE * sec)


def clean_tts_audio(data: bytes) -> bytes:
    """Gemini TTSが音声の末尾に付ける「ジジッ」という雑音を取り除き、つなぎ目を短くフェードさせる。
    雑音の特徴: 末尾1.5秒以内に現れる「大きくて（RMS>0.3）ザラついた（ゼロ交差率>0.2）」音。
    通常の声はこの2つを同時に満たさない（実際の放送回1時間分で確認済み）ので、
    これに当たる部分から後ろを切り落とす。"""
    import numpy as np
    a = np.frombuffer(data, dtype="<i2").astype(np.float32)
    fl = int(0.02 * SAMPLE_RATE)
    n = len(a) // fl
    if n >= 50:
        f = a[: n * fl].reshape(n, fl) / 32768
        r = np.sqrt((f ** 2).mean(1))
        z = (np.abs(np.diff(np.sign(f), axis=1)) > 0).mean(1)
        hit = np.where((r > 0.3) & (z > 0.2))[0]
        hit = hit[hit >= n - int(1.5 / 0.02)]
        if len(hit) >= 2:
            cut = max(0, int(hit[0]) - 2) * fl  # 雑音の立ち上がり分も含めて切る
            log(f"    末尾の雑音を除去（{(len(a) - cut) / SAMPLE_RATE:.2f}秒）")
            a = a[:cut]
    k = min(len(a) // 2, int(0.015 * SAMPLE_RATE))
    if k:
        ramp = np.linspace(0, 1, k, dtype=np.float32)
        a[:k] *= ramp
        a[-k:] *= ramp[::-1]
    return np.clip(a, -32768, 32767).astype("<i2").tobytes()


def chunk_lines(lines: list[dict], max_chars: int) -> list[list[dict]]:
    chunks, cur, n = [], [], 0
    for ln in lines:
        if cur and n + len(ln["text"]) > max_chars:
            chunks.append(cur)
            cur, n = [], 0
        cur.append(ln)
        n += len(ln["text"])
    if cur:
        chunks.append(cur)
    return chunks


TTS_PREFIX = ("以下は日本語の投資ニュース番組での{a}と{b}の会話です。"
              "落ち着いた聞き取りやすいテンポで、自然な掛け合いとして読み上げてください。\n\n")


def tts_gemini(client, cfg: dict, lines: list[dict]) -> bytes:
    from google.genai import types
    hosts = cfg["script"]["hosts"]
    t = cfg["tts"]
    speech = types.SpeechConfig(multi_speaker_voice_config=types.MultiSpeakerVoiceConfig(
        speaker_voice_configs=[
            types.SpeakerVoiceConfig(speaker=h["name"], voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=h["voice"])))
            for h in hosts]))
    prefix = TTS_PREFIX.format(a=hosts[0]["name"], b=hosts[1]["name"])
    chunks = chunk_lines(lines, t["chunk_chars"])
    tts_models = model_list(cfg["models"]["tts"])
    pcm = bytearray()
    style = "落ち着いた聞き取りやすいテンポで、投資ニュース番組の自然な掛け合いとして話す"
    fmt = {}  # モデルごとに、通った書き方を覚えておく

    for i, ch in enumerate(chunks, 1):
        text = prefix + "\n".join(f"{l['speaker']}: {l['text']}" for l in ch)
        # 新しいモデル（3.8〜）: セリフごとに話者を指定する書き方
        variants = {
            "parts": types.Content(role="user", parts=[
                types.Part(text=l["text"], speech_metadata=types.SpeechMetadata(speaker=l["speaker"], style=style))
                for l in ch]),
            "parts_plain": types.Content(role="user", parts=[
                types.Part(text=l["text"], speech_metadata=types.SpeechMetadata(speaker=l["speaker"]))
                for l in ch]),
            "text": text,  # 旧モデル（3.1以前）の書き方
        }
        n_chars = sum(len(l["text"]) for l in ch)

        def gen(model, contents):
            return client.models.generate_content(
                model=model, contents=contents,
                config=types.GenerateContentConfig(response_modalities=["AUDIO"], speech_config=speech))

        def call(model):
            order = [fmt[model]] if model in fmt else list(variants)
            for k, f in enumerate(order):
                try:
                    r = gen(model, variants[f])
                    fmt[model] = f
                    break
                except Exception as e:  # noqa: BLE001
                    if is_bad_request(e) and k < len(order) - 1:
                        log(f"  {model}: 別の書き方で再送します")
                        continue
                    raise
            part = r.candidates[0].content.parts[0].inline_data
            data = part.data
            m = re.search(r"rate=(\d+)", part.mime_type or "")
            if m and int(m.group(1)) != SAMPLE_RATE:
                raise RuntimeError(f"想定外のサンプルレート {part.mime_type}")
            secs = len(data) / (2 * SAMPLE_RATE)
            if secs < n_chars / 15:  # 途中で切れた音声を検出（通常は1秒あたり5〜7文字）
                raise RuntimeError(f"音声が短すぎます（{secs:.0f}秒 / {n_chars}文字）")
            return data

        log(f"  音声合成 {i}/{len(chunks)}（{n_chars}文字）")
        pcm += clean_tts_audio(with_models(tts_models, call, f"音声合成 {i}")) + silence(0.4)
        if i < len(chunks):
            time.sleep(t["wait_seconds"])
    return bytes(pcm)


def mp3_to_pcm(path: Path) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le",
                           "-ar", str(SAMPLE_RATE), "-ac", "1", "-"],
                          capture_output=True, check=True).stdout


def tts_edge(cfg: dict, lines: list[dict]) -> bytes:
    import edge_tts
    voices = {h["name"]: h["edge_voice"] for h in cfg["script"]["hosts"]}

    async def run() -> bytes:
        out = bytearray()
        with tempfile.TemporaryDirectory() as d:
            for i, l in enumerate(lines):
                p = Path(d) / f"{i}.mp3"
                for k in range(3):
                    try:
                        await edge_tts.Communicate(l["text"], voices[l["speaker"]], rate="+5%").save(str(p))
                        break
                    except Exception:  # noqa: BLE001
                        if k == 2:
                            raise
                        await asyncio.sleep(5)
                out += mp3_to_pcm(p) + silence(0.25)
        return bytes(out)

    log(f"  音声合成（edge）: {len(lines)}行")
    return asyncio.run(run())


def pcm_to_mp3(pcm: bytes, path: Path, title: str):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
                    "-i", "-", "-codec:a", "libmp3lame", "-b:a", "64k",
                    "-metadata", f"title={title}", str(path)], input=pcm, check=True)


# ---------------------------------------------------------------- 5. フィード
def attr(s: str) -> str:
    return escape(str(s), {'"': "&quot;"})


def build_feed(cfg: dict, episodes: list[dict], site_url: str) -> str:
    p = cfg["podcast"]
    items = "\n".join(f"""    <item>
      <title>{escape(ep['title'])}</title>
      <description>{escape(ep['description'])}</description>
      <pubDate>{ep['pub_date']}</pubDate>
      <guid isPermaLink="false">{escape(ep['guid'])}</guid>
      <enclosure url="{attr(ep['url'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <itunes:duration>{ep['duration']}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
    </item>""" for ep in episodes)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{escape(p['title'])}</title>
    <link>{escape(site_url)}</link>
    <atom:link href="{attr(site_url)}feed.xml" rel="self" type="application/rss+xml"/>
    <description>{escape(p['description'])}</description>
    <language>ja</language>
    <itunes:author>{escape(p['author'])}</itunes:author>
    <itunes:block>Yes</itunes:block>
    <itunes:explicit>false</itunes:explicit>
    <itunes:category text="Business"><itunes:category text="Investing"/></itunes:category>
{items}
  </channel>
</rss>
"""


def gh_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- main
def main():
    cfg = yaml.safe_load(CONFIG.read_text("utf-8"))
    state = load_state()
    repo = os.environ.get("GITHUB_REPOSITORY", "owner/repo")
    owner, name = repo.split("/")
    site_url = f"https://{owner.lower()}.github.io/{name}/"
    OUT.mkdir(exist_ok=True)
    DOCS.mkdir(exist_ok=True)

    now_jst = dt.datetime.now(JST)
    # 深夜（日本時間1時ごろ）に前日分の動画をまとめるため、正午より前の実行は前日の回として扱う
    day = now_jst.date() - dt.timedelta(days=1) if now_jst.hour < 12 else now_jst.date()

    # GitHubの定時実行（予備）は大幅に遅れて翌朝に動くことがある。
    # 直近12時間以内に動画を集めていれば、何もせず終わる（その後の動画は翌日深夜の回に入れるため）。
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and state.get("last_collect_at"):
        since = now_jst - dt.datetime.fromisoformat(state["last_collect_at"])
        if since < dt.timedelta(hours=12):
            log(f"前回の変換から{since.total_seconds() / 3600:.1f}時間しか経っていないため、予備の定時実行はスキップします。")
            gh_output(has_episode="false")
            return

    win_start, win_end = collect_window(cfg, state, now_jst)
    log(f"対象期間: {win_start:%m/%d %H:%M} 〜 {win_end:%m/%d %H:%M}（日本時間）に配信された動画")
    videos = collect_videos(cfg, state, win_start, win_end)
    log(f"新着動画: {len(videos)}本")
    for v in videos:
        log(f"  - [{v['channel']}] {v['title']}")
    if "--dry-run" in sys.argv:
        return

    def finish_without_episode(reason: str):
        log(reason)
        state["last_collect_at"] = now_jst.isoformat()
        (DOCS / "feed.xml").write_text(build_feed(cfg, state["episodes"], site_url), "utf-8")
        save_state(state)
        gh_output(has_episode="false")

    # 予備の時刻の定期実行で、同じ日のエピソードを二重に作らない（手動実行はいつでも作る）
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and any(
            e.get("day") == day.isoformat() or e.get("title", "").startswith(f"{day.month}/{day.day} ")
            for e in state["episodes"]):
        return finish_without_episode(f"{day:%m/%d}のエピソードは作成済みのため、この実行は何もしません。")

    if not videos:
        return finish_without_episode("新着がないため今日はお休みです。")

    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                          http_options=types.HttpOptions(
                              api_version="v1beta",
                              timeout=cfg.get("request_timeout_minutes", 10) * 60 * 1000))

    videos, dropped = filter_videos(client, cfg, videos)
    for v in dropped:  # 除外した動画は二度と判定しない
        state["processed"][v["id"]] = day.isoformat()
    max_v = cfg["collect"]["max_videos"]
    if len(videos) > max_v:
        log(f"対象が{len(videos)}本あるため、新しい順に{max_v}本に絞ります")
        videos = videos[-max_v:]
    if not videos:
        return finish_without_episode("投資に関係する新着がないため今日はお休みです。")

    done, notes = summarize_all(client, cfg, videos)
    if not done:
        return finish_without_episode("要約できた動画がないため今日はお休みです。")

    now = dt.datetime.now(JST)
    script_cache = CACHE / "_script.json"
    ids = sorted(v["id"] for v in done)
    cached = json.loads(script_cache.read_text("utf-8")) if script_cache.exists() else {}
    if cached.get("ids") == ids:
        log("台本（保存済みを使用）")
        script = cached["script"]
    else:
        log("台本作成中…")
        script = make_script(client, cfg, done, notes, day)
        script_cache.write_text(json.dumps({"ids": ids, "script": script}, ensure_ascii=False), "utf-8")
    log(f"  台本: {len(script['lines'])}行 / {sum(len(l['text']) for l in script['lines'])}文字")

    log("音声合成中…")
    if cfg["tts"]["backend"] == "edge":
        pcm = tts_edge(cfg, script["lines"])
    else:
        pcm = tts_gemini(client, cfg, script["lines"])

    tag = f"ep-{now:%Y%m%d-%H%M}"
    title = f"{day.month}/{day.day} {script['title']}"
    mp3 = OUT / f"{tag}.mp3"
    pcm_to_mp3(pcm, mp3, title)
    secs = len(pcm) // (2 * SAMPLE_RATE)
    log(f"  完成: {mp3.name}（{secs // 60}分{secs % 60}秒）")

    sources = "\n".join(f"・{v['channel']}「{v['title']}」 {v['url']}" for v in done)
    ep = {
        "tag": tag, "guid": tag, "title": title, "day": day.isoformat(),
        "description": f"{script['description']}\n\n取り上げた動画:\n{sources}",
        "pub_date": email.utils.format_datetime(now),
        "url": f"https://github.com/{repo}/releases/download/{tag}/{mp3.name}",
        "bytes": mp3.stat().st_size,
        "duration": f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}",
    }
    keep = cfg["podcast"].get("keep_episodes", 14)
    state["episodes"].insert(0, ep)
    old = state["episodes"][keep:]
    state["episodes"] = state["episodes"][:keep]

    for v in done:
        state["processed"][v["id"]] = now.date().isoformat()
        (CACHE / f"{v['id']}.md").unlink(missing_ok=True)
    script_cache.unlink(missing_ok=True)
    limit = (now.date() - dt.timedelta(days=30)).isoformat()
    state["processed"] = {k: d for k, d in state["processed"].items() if d >= limit}

    transcript = "\n".join(f"**{l['speaker']}**: {l['text']}" for l in script["lines"])
    (OUT / "release_notes.md").write_text(f"### 取り上げた動画\n{sources}\n\n### 台本\n{transcript}\n", "utf-8")
    (OUT / "delete_tags.txt").write_text("".join(e["tag"] + "\n" for e in old), "utf-8")
    state["last_collect_at"] = now_jst.isoformat()
    (DOCS / "feed.xml").write_text(build_feed(cfg, state["episodes"], site_url), "utf-8")
    save_state(state)
    gh_output(has_episode="true", tag=tag, mp3=str(mp3), title=title)


if __name__ == "__main__":
    import traceback
    code = 0
    try:
        main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        code = 1
    if STRAGGLERS:  # 応答待ちのまま残った処理は待たずに終了する
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
    sys.exit(code)
