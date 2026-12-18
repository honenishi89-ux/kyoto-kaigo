#!/usr/bin/env python3
"""介護施設さがし(京都市・向日市・長岡京市): データ更新スクリプト

厚生労働省「介護サービス情報公表システム」オープンデータの最新CSVを
全サービス分ダウンロードし、京都府の行のうち市区町村名が「京都市」で始まる行と
「向日市」「長岡京市」の行だけを取り出して
data.json に書き出します。種類ごとの件数の照合表も作ります。

使い方(リポジトリの一番上のフォルダで):
    python3 tools/update_data.py

出力:
    data.json               … アプリが読むデータ
    tools/counts.md         … 種類ごとの件数の照合表
    tools/cache/*.csv       … ダウンロードしたCSV(Gitには入れない)

新しいデータが出ていない時は、何もせずに終わります(--force で取り直し)。
ダウンロード済みのCSVで作り直すだけなら:
    python3 tools/update_data.py --offline
"""
import argparse
import csv
import datetime
import html
import io
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

PAGE = "https://www.mhlw.go.jp/stf/kaigo-kouhyou_opendata.html"
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data.json"
REPORT = ROOT / "tools" / "counts.md"
CACHE = ROOT / "tools" / "cache"
WARDS = ["北区", "上京区", "左京区", "中京区", "東山区", "山科区", "下京区", "南区", "右京区", "西京区", "伏見区"]
CITIES = ["向日市", "長岡京市"]  # 京都市以外で対象にする市(区はないので市名をそのまま地域名にする)
AREAS = WARDS + CITIES


def area_of(pref, city):
    """対象地域なら地域名(京都市は区名、それ以外は市名)を返す。対象外なら None。"""
    if pref and pref != "京都府":
        return None
    if city.startswith("京都市"):
        return city[3:].strip()
    return city if city in CITIES else None
UA = "Mozilla/5.0 (compatible; kaigo-data-updater)"


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:  # ネットワークの一時的な失敗はやり直す
            if i == tries - 1:
                raise
            print(f"  再試行します({e})", file=sys.stderr)
            time.sleep(2 ** (i + 1))


def decode(b):
    for enc in ("utf-8-sig", "cp932"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode("utf-8", "replace")


def page_text(page_html):
    import unicodedata
    t = re.sub(r"<[^>]+>", " ", page_html)
    return unicodedata.normalize("NFKC", re.sub(r"\s+", "", html.unescape(t)))


def find_links(page_html):
    """いちばん新しい時点の見出しの下にある、サービスごとのCSV(またはZIP)のリンクと名前を集める。
    ファイル名は時点によって jigyosho_110_… だったり 001528432.csv だったりするので、
    サービスのコードはリンクの文字(例:「110_訪問介護［15.4MB］」)から読む。
    次の時点の見出しが出てきたところで止める(古い時点のファイルを混ぜないため)。"""
    start = page_html.find("公表データ")
    tokens = re.findall(
        r'(\d{4}年\s*[0-9０-９]+月末時点)|<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        page_html[max(start, 0):], re.S)
    links, seen_heading = {}, False
    for heading, href, label in tokens:
        if heading:
            if seen_heading:
                break
            seen_heading = True
            continue
        if not seen_heading or not re.search(r"\.(csv|zip)$", href, re.I):
            continue
        m = re.match(r"(\d{3})_(.*)", page_text(label))
        if m and m.group(1) not in links:
            name = re.sub(r"［.*$|\[.*$", "", m.group(2))
            links[m.group(1)] = (urllib.parse.urljoin(PAGE, html.unescape(href)), name)
    return links


def find_asof(page_html):
    """「公表データ」の直後にある、いちばん新しい時点(例: 2026年6月末時点)を読む。"""
    text = page_text(page_html)
    i = text.find("公表データ")
    m = re.search(r"(\d{4}年\d+月末時点)(?:※出力日:(\d{4}年\d+月\d+日))?", text[max(i, 0):])
    return (m.group(1), m.group(2) or "") if m else ("", "")


def csv_text(data, name):
    if name.lower().endswith(".zip") or data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            inner = [n for n in z.namelist() if n.lower().endswith(".csv")]
            return decode(z.read(inner[0]))
    return decode(data)


def col(header, *names):
    clean = [re.sub(r"[\s　]", "", h) for h in header]
    for n in names:
        if n in clean:
            return clean.index(n)
    for n in names:  # 部分一致(例:「方書（ビル名等）」)
        for i, h in enumerate(clean):
            if h.startswith(n):
                return i
    return -1


def norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\s+", " ", s.replace("(改行)", " ")).strip()


def num(s):
    try:
        v = float(s)
        return round(v, 6) if v else None
    except (TypeError, ValueError):
        return None


def extract(code, text):
    rows = list(csv.reader(io.StringIO(text)))
    h = rows[0]
    C = {
        "pref": col(h, "都道府県名"),
        "city": col(h, "市区町村名"),
        "name": col(h, "事業所名", "事業所名称", "介護サービス事業所名称"),
        "svc": col(h, "サービスの種類"),
        "addr": col(h, "住所"),
        "bldg": col(h, "方書"),
        "lat": col(h, "緯度"),
        "lng": col(h, "経度"),
        "tel": col(h, "電話番号"),
        "no": col(h, "事業所番号"),
        "cap": col(h, "定員"),
    }
    for k in ("city", "name", "addr"):
        if C[k] < 0:
            raise ValueError(f"{code}: 列「{k}」が見つかりません。見出し={h}")
    g = lambda r, k: (r[C[k]] if 0 <= C[k] < len(r) else "")
    total, svc_name, out, kyoto_raw = 0, "", [], 0
    for r in rows[1:]:
        if not any(x.strip() for x in r):
            continue
        total += 1
        if not svc_name and C["svc"] >= 0:
            svc_name = norm(g(r, "svc"))
        city = norm(g(r, "city"))
        ward = area_of(norm(g(r, "pref")), city)
        if ward is None:
            continue
        kyoto_raw += 1
        if ward not in AREAS:
            print(f"  注意: 区が読めない行 {code} {city} {g(r, 'name')}", file=sys.stderr)
        a = norm(g(r, "addr"))
        for p in ("京都府", "京都市", ward):
            if a.startswith(p):
                a = a[len(p):].strip()
        b = norm(g(r, "bldg"))
        if b and b not in a:
            a += " " + b
        cap = norm(g(r, "cap"))
        out.append([
            code, ward, norm(g(r, "name")), a, norm(g(r, "tel")),
            num(g(r, "lat")), num(g(r, "lng")),
            cap if cap not in ("", "0") else "", norm(g(r, "no")),
        ])
    return total, kyoto_raw, svc_name, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="ダウンロード済みのCSVだけで作る")
    ap.add_argument("--force", action="store_true", help="データ時点が同じでもダウンロードし直す")
    args = ap.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    meta_file = CACHE / "meta.json"

    if args.offline:
        meta = json.loads(meta_file.read_text("utf-8"))
    else:
        print("厚生労働省のページを読んでいます…")
        page = decode(get(PAGE))
        links = find_links(page)
        if not links:
            sys.exit("CSVのリンクが見つかりませんでした。ページの作りが変わった可能性があります。")
        asof, output_day = find_asof(page)
        try:
            old = json.loads(OUT.read_text("utf-8"))
        except (OSError, ValueError):
            old = {}
        if not args.force and asof and old.get("asof") == asof and old.get("output_day") == output_day:
            print(f"新しいデータはまだ出ていません(今のデータ: {asof})。何もせずに終わります。")
            return
        meta = {"asof": asof, "output_day": output_day, "fetched": datetime.date.today().isoformat(), "files": {}, "names": {}}
        print(f"  最新のデータ: {asof}(出力日 {output_day})")
        for code, (url, name) in sorted(links.items()):
            print(f"  {code} をダウンロード中… {url}")
            data = get(url)
            (CACHE / f"jigyosho_{code}.csv").write_text(csv_text(data, url), "utf-8")
            meta["files"][code] = url
            meta["names"][code] = name
        meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=1), "utf-8")

    rows, report, svc_names = [], [], {}
    for code in sorted(meta["files"]):
        text = (CACHE / f"jigyosho_{code}.csv").read_text("utf-8")
        total, kyoto_raw, name, out = extract(code, text)
        svc_names[code] = meta.get("names", {}).get(code) or name
        rows += out
        report.append((code, svc_names[code], total, kyoto_raw, Counter(r[1] for r in out)))

    rows.sort(key=lambda r: (AREAS.index(r[1]) if r[1] in AREAS else 99, r[2]))
    data = {
        "source": "厚生労働省「介護サービス情報公表システム」オープンデータ",
        "source_url": PAGE,
        "license": "CC BY 4.0",
        "asof": meta.get("asof", ""),
        "output_day": meta.get("output_day", ""),
        "fetched": meta.get("fetched", ""),
        "files": meta["files"],
        "svc": svc_names,
        "areas": AREAS,
        "cols": ["code", "ward", "name", "addr", "tel", "lat", "lng", "cap", "no"],
        "rows": rows,
    }
    try:
        old = json.loads(OUT.read_text("utf-8"))
    except (OSError, ValueError):
        old = {}
    if old.get("rows") == rows and old.get("asof") == data["asof"] and old.get("svc") == data["svc"]:
        print("中身は今のデータと同じでした。ファイルは書き換えません。")
        return
    # 前回のデータと比べて、新しく載った事業所を記録する(アプリで「新規」の印とお知らせに使う)
    rid = lambda r: f"{r[0]}:{r[8]}"
    if old.get("rows") and old.get("asof") != data["asof"]:
        before = {rid(r) for r in old["rows"]}
        data["prev_asof"] = old.get("asof", "")
        data["new_ids"] = sorted(rid(r) for r in rows if rid(r) not in before)
        data["gone"] = len(before - {rid(r) for r in rows})
    else:  # 同じ時点の作り直しなら、前回の比較結果をそのまま引き継ぐ
        for k in ("prev_asof", "new_ids", "gone"):
            if k in old:
                data[k] = old[k]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")

    # 照合: data.json を読み直して、CSVの対象地域の行数と種類ごとに一致するか確かめる
    check = Counter(r[0] for r in json.loads(OUT.read_text("utf-8"))["rows"])
    lines = [
        f"# 種類ごとの件数の照合(データ時点: {data['asof'] or '不明'} / 取得日: {data['fetched']})",
        "",
        "| コード | サービスの種類 | 全国の行数 | CSVの対象地域の行数 | アプリの件数 | 一致 |",
        "|---|---|--:|--:|--:|:-:|",
    ]
    ok_all = True
    for code, name, total, kyoto_raw, _ in report:
        ok = kyoto_raw == check.get(code, 0)
        ok_all &= ok
        lines.append(f"| {code} | {name} | {total:,} | {kyoto_raw:,} | {check.get(code, 0):,} | {'○' if ok else '×'} |")
    lines.append(f"| | **合計** | {sum(r[2] for r in report):,} | {sum(r[3] for r in report):,} | {sum(check.values()):,} | {'○' if ok_all else '×'} |")
    by_city = Counter("京都市" if r[1] in WARDS else r[1] for r in rows)
    lines += ["", "| 市 | 件数 |", "|---|--:|"] + [f"| {c} | {by_city.get(c, 0):,} |" for c in ["京都市"] + CITIES]
    if data.get("prev_asof"):
        lines += ["", f"前回({data['prev_asof']})から: 新しく載った事業所 {len(data['new_ids'])}件 / 載らなくなった事業所 {data['gone']}件"]
    no_geo = sum(1 for r in rows if r[5] is None or r[6] is None)
    lines += ["", f"緯度経度がない施設: {no_geo}件(近い順の並べ替えでは最後に並びます)"]
    REPORT.write_text("\n".join(lines) + "\n", "utf-8")
    print("\n".join(lines))
    print(f"\n{OUT.relative_to(ROOT)} に {len(rows)} 件を書き出しました。")
    if not ok_all:
        sys.exit("件数が一致しない種類があります。")


if __name__ == "__main__":
    main()
