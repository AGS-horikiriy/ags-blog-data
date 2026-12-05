#!/usr/bin/env python3
"""
Blogger word count updater for AGS blog (ketoan.ags-vina.com)
v3 — 公開記事の読み取り専用監視と前回差分
"""

import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
import urllib.request
import urllib.error
import urllib.parse
from html.parser import HTMLParser

# ============================================================
# 設定
# ============================================================
API_KEY = os.environ.get("BLOGGER_API_KEY", "").strip()
BLOG_ID = os.environ.get("BLOGGER_BLOG_ID", "").strip() or "602305327945510887"
MAX_RESULTS = 300  # 1ページあたり (リトライ付きなので300件で高速化)
BASE_URL = f"https://www.googleapis.com/blogger/v3/blogs/{BLOG_ID}/posts"
MAX_RETRIES = 5    # 503等のリトライ回数
RETRY_WAIT = 3     # リトライ初回待機秒
MIN_POSTS_TO_SAVE = 1000  # 取得に失敗したときは公開データを入れ替えない
EXPECTED_HOST = "ketoan.ags-vina.com"

# ============================================================
# HTMLからテキスト抽出
# ============================================================
class HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._text = []
        self._skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self._text.append(data)

    def get_text(self):
        return " ".join(self._text)


def html_to_text(html_content):
    extractor = HTMLTextExtractor()
    try:
        extractor.feed(html_content)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html_content)
    return extractor.get_text()


def count_words(text):
    if not text or not text.strip():
        return 0
    cjk_pattern = re.compile(
        r"[\u3000-\u303f\u3040-\u309f\u30a0-\u30ff"
        r"\u4e00-\u9faf\u3400-\u4dbf\uf900-\ufaff]"
    )
    cjk_chars = len(cjk_pattern.findall(text))
    non_cjk = cjk_pattern.sub(" ", text)
    words = [w for w in non_cjk.split() if len(w) > 0]
    return len(words) + cjk_chars


# ============================================================
# API呼び出し (リトライ付き)
# ============================================================
def api_call_with_retry(request_url, page_num):
    """APIを呼び出し、503/429/500はリトライする"""
    for attempt in range(MAX_RETRIES):
        try:
            req = urllib.request.Request(request_url)
            req.add_header("User-Agent", "AGS-BlogData-WordCounter/2.0")
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)

        except urllib.error.HTTPError as e:
            wait = RETRY_WAIT * (2 ** attempt)

            if e.code in (429, 500, 503):
                print(f"  ⚠ Page {page_num}: HTTP {e.code} (attempt {attempt+1}/{MAX_RETRIES}), {wait}秒待機...")
                time.sleep(wait)
                continue
            else:
                print(f"  ❌ Page {page_num}: HTTP {e.code}")
                return None

        except Exception as e:
            wait = RETRY_WAIT * (2 ** attempt)
            print(f"  ⚠ Page {page_num}: {type(e).__name__} (attempt {attempt+1}/{MAX_RETRIES}), {wait}秒待機...")
            time.sleep(wait)
            continue

    print(f"  ❌ Page {page_num}: {MAX_RETRIES}回リトライ失敗")
    return None


# ============================================================
# 全記事取得
# ============================================================
class VisibleTextExtractor(HTMLParser):
    """Read editorial text independent of the legacy hybrid word-count extractor."""
    skipped = {"script", "style", "template", "noscript", "svg", "blockquote"}
    blocks = {"br", "div", "p", "li", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "tr", "section", "figcaption"}
    def __init__(self):
        super().__init__()
        self.parts = []
        self.muted = []
    def handle_starttag(self, tag, attrs):
        if tag in self.skipped:
            self.muted.append(tag)
        elif not self.muted and tag in self.blocks:
            self.parts.append(" ")
    def handle_endtag(self, tag):
        if self.muted:
            if tag == self.muted[-1]:
                self.muted.pop()
        elif tag in self.blocks:
            self.parts.append(" ")
    def handle_data(self, data):
        if not self.muted:
            self.parts.append(data)


def visible_chars(content):
    # Exclude the standard 'Thông tin khác' related-content block when it is a heading.
    for match in re.finditer(r"<h[2-6]\b[^>]*>(.*?)</h[2-6]\s*>", content, re.I | re.S):
        if re.sub(r"\s+", " ", html_to_text(match[1])).strip().lower() == "thông tin khác":
            content = content[:match.start()]
            break
    reader = VisibleTextExtractor()
    reader.feed(content)
    reader.close()
    text = unicodedata.normalize("NFC", " ".join("".join(reader.parts).split()))
    return {"with_spaces": len(text), "without_spaces": sum(not c.isspace() for c in text)}


def fetch_all_posts():
    words, chars = {}, {}
    page_token, page_num, seen_tokens = None, 0, set()
    while True:
        page_num += 1
        params = {"key": API_KEY, "maxResults": str(MAX_RESULTS), "fields": "nextPageToken,items(url,content)", "status": "live", "fetchBodies": "true"}
        if page_token:
            params["pageToken"] = page_token
        data = api_call_with_retry(f"{BASE_URL}?{urllib.parse.urlencode(params)}", page_num)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not data["items"]:
            raise RuntimeError(f"第{page_num}ページを取得できません。前回版を維持します。")
        for post in data["items"]:
            if not isinstance(post, dict) or not isinstance(post.get("url"), str):
                raise RuntimeError("記事の形式が不正です。前回版を維持します。")
            url = post["url"]
            u = urllib.parse.urlsplit(url)
            if u.scheme not in {"http", "https"} or u.netloc.lower() != EXPECTED_HOST or not re.fullmatch(r"/\d{4}/\d{2}/[^/]+\.html", u.path):
                raise RuntimeError("対象外のURLを検出しました。前回版を維持します。")
            content = post.get("content", "")
            if not isinstance(content, str):
                raise RuntimeError("本文の形式が不正です。前回版を維持します。")
            words[url] = count_words(html_to_text(content))
            chars[url] = visible_chars(content)
        print(f"  Page {page_num}: {len(data['items'])}件（累計 {len(words)}件）")
        page_token = data.get("nextPageToken")
        if not page_token:
            break
        if not isinstance(page_token, str) or page_token in seen_tokens:
            raise RuntimeError("ページ情報が循環しています。前回版を維持します。")
        seen_tokens.add(page_token)
        time.sleep(0.3)
    return words, chars


# ============================================================
# word_counts.js に書き出す
# ============================================================
def write_word_counts_js(url_to_words):
    output_path = Path("word_counts.js")
    sorted_data = dict(sorted(url_to_words.items()))

    js_content = f"// Auto-generated by update_word_counts.py\n"
    js_content += f"// Updated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}\n"
    js_content += f"// Total posts: {len(sorted_data)}\n"
    js_content += f"var AGS_WORD_COUNTS = {json.dumps(sorted_data, ensure_ascii=False, indent=None)};\n"

    atomic_write(output_path, js_content)

    print(f"\n📝 {output_path} に書き出しました ({len(sorted_data):,}件)")


# ============================================================
# サマリー出力
# ============================================================
def print_summary(url_to_words):
    word_list = sorted(url_to_words.values())
    if not word_list:
        return

    print(f"\n📊 統計:")
    print(f"   記事数: {len(word_list):,}")
    print(f"   最大: {max(word_list):,} 語")
    print(f"   最小: {min(word_list):,} 語")
    print(f"   平均: {sum(word_list)/len(word_list):.0f} 語")
    print(f"   中央: {word_list[len(word_list)//2]:,} 語")

    print()
    print("   📊 分布:")
    buckets = [
        ("    0-1200 (要確認候補)",    0, 1201),
        (" 1201-1999 (標準未満)",  1201, 2000),
        (" 2000-4999 (標準)",      2000, 5000),
        (" 5000+    (大作)",       5000, float("inf")),
    ]
    for label, lo, hi in buckets:
        count = sum(1 for w in word_list if lo <= w < hi)
        pct = count / len(word_list) * 100 if word_list else 0
        print(f"      {label:<32s} {count:>5,} 件 ({pct:>4.1f}%)")


# ============================================================
# メイン
# ============================================================
def atomic_write(path, content):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)


def current_word_counts(path=Path("word_counts.js")):
    if not path.exists():
        return {}
    match = re.search(r"(?:var\s+|window\.)AGS_WORD_COUNTS\s*=\s*(\{.*\})\s*;?\s*$", path.read_text(encoding="utf-8"), re.S)
    if not match:
        raise RuntimeError("前回版の形式を確認できません。公開データを変更しません。")
    data = json.loads(match[1])
    if not isinstance(data, dict) or any(not isinstance(value, int) for value in data.values()):
        raise RuntimeError("前回版の語数データが不正です。公開データを変更しません。")
    return data


def monitor_summary(previous, current, previous_chars=None, current_chars=None):
    old, new = set(previous), set(current)
    chars = (previous_chars or {}).keys() & (current_chars or {}).keys()
    return {
        "公開記事": len(current),
        "新たに確認したURL": len(new - old),
        "語数が変わったURL": sum(previous[url] != current[url] for url in old & new),
        "文字数が変わったURL（前回との共通分）": sum(previous_chars[x] != current_chars[x] for x in chars),
        "一覧で確認できなくなったURL": len(old - new),
        "短文の要確認候補（1,200語数相当以下）": sum(count <= 1200 for count in current.values()),
    }


def append_job_summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n\n")


def run():
    if not API_KEY or not re.fullmatch(r"[0-9]{1,32}", BLOG_ID):
        raise RuntimeError("Blogger認証の設定がありません。前回版を維持します。")
    previous = current_word_counts()
    char_path = Path("character_counts.json")
    previous_chars = json.loads(char_path.read_text(encoding="utf-8")) if char_path.exists() else {}
    if not isinstance(previous_chars, dict):
        raise RuntimeError("前回の文字数データが不正です。前回版を維持します。")
    current, chars = fetch_all_posts()
    if len(current) < MIN_POSTS_TO_SAVE:
        raise RuntimeError("取得件数が少なすぎます。前回版を維持します。")
    report = monitor_summary(previous, current, previous_chars, chars)
    if previous and report["一覧で確認できなくなったURL"] > max(20, len(previous) * 0.10):
        raise RuntimeError("前回版からのURL欠落が通常範囲を超えています。前回版を維持します。")
    if previous != current:
        write_word_counts_js(current)
    if chars != previous_chars:
        atomic_write(char_path, json.dumps(chars, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    print_summary(current)
    append_job_summary([
        "### Blogger 公開記事モニタリング", "", "| 指標 | 件数 |", "| --- | ---: |",
        *[f"| {label} | {value:,} |" for label, value in report.items()], "",
        "※ 語数が変わらない編集、アクセス数や検索順位、非公開記事はこの表の判定外。Bloggerは変更しません。",
        "※ 文字数は表示テキスト（空白あり・なし）。従来の語数相当の仕様は変更しません。",
    ])


if __name__ == "__main__":
    try:
        run()
    except (RuntimeError, ValueError, OSError) as error:
        message = str(error) if isinstance(error, RuntimeError) else "入出力またはデータ形式の確認に失敗しました。"
        print(f"❌ {message}", file=sys.stderr)
        append_job_summary(["### Blogger 公開記事モニタリング", "", f"⚠️ {message}"])
        sys.exit(1)
