"""
はてな自動投稿 クラウドサーバー
Railway / Render / Fly.io 対応
- PORT環境変数を自動取得
- 0.0.0.0 でリッスン（外部アクセス可）
- SECRET_TOKEN で不正アクセス防止
"""

import json, base64, datetime, traceback, os
import urllib.request, urllib.error, urllib.parse
import xml.etree.ElementTree as ET
from http.server import HTTPServer, BaseHTTPRequestHandler

# クラウドが指定するポートを使う（なければ8080）
PORT = int(os.environ.get("PORT", 8080))

# 不正アクセス防止トークン（Railway の環境変数に SECRET_TOKEN を設定）
SECRET_TOKEN = os.environ.get("SECRET_TOKEN", "")

# ────────────────────────────────────────────────────────
def log(tag, msg):
    t = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{t}][{tag}] {msg}", flush=True)

# ────────────────────────────────────────────────────────
# 楽天 商品検索
# ────────────────────────────────────────────────────────
def rakuten_search(access_key, aff_id, keyword, hits=5):
    access_key = (access_key or "").strip()
    if not access_key:
        raise ValueError("楽天アクセスキーが空です")

    params = {
        "applicationId": access_key,
        "keyword":       keyword,
        "hits":          str(int(hits)),
        "page":          "1",
        "sort":          "-reviewCount",
        "minPrice":      "300",
        "maxPrice":      "50000",
        "formatVersion": "2",
    }
    if aff_id and aff_id.strip():
        params["affiliateId"] = aff_id.strip()

    url = ("https://app.rakuten.co.jp/services/api/"
           "IchibaItem/Search/20220601?" + urllib.parse.urlencode(params))
    log("楽天", f"keyword={keyword}")

    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 HatenaAutoPoster/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        log("楽天ERR", f"HTTP {e.code}: {body[:300]}")
        raise ValueError(f"楽天API HTTP {e.code}: {body[:250]}")

    raw = data.get("Items", [])
    log("楽天", f"{len(raw)}件取得")
    items = []
    for item in raw:
        i = item.get("Item", item)
        imgs = i.get("mediumImageUrls", [])
        img = ""
        if imgs:
            img = imgs[0].get("imageUrl","") if isinstance(imgs[0], dict) else imgs[0]
        items.append({
            "name":   str(i.get("itemName",  ""))[:60],
            "price":  int(i.get("itemPrice",  0)),
            "url":    i.get("affiliateUrl","") or i.get("itemUrl",""),
            "image":  img,
            "shop":   str(i.get("shopName",  "")),
            "review": float(i.get("reviewAverage", 0)),
            "count":  int(i.get("reviewCount",   0)),
        })
    return items

# ────────────────────────────────────────────────────────
# Claude API
# ────────────────────────────────────────────────────────
def call_claude(api_key, system, user, max_tokens=1000):
    payload = json.dumps({
        "model":      "claude-sonnet-4-20250514",
        "max_tokens": max_tokens,
        "system":     system,
        "messages":   [{"role": "user", "content": user}],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=payload,
        headers={
            "Content-Type":      "application/json",
            "x-api-key":         api_key.strip(),
            "anthropic-version": "2023-06-01",
        }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode("utf-8"))["content"][0]["text"]
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        log("ClaudeERR", f"HTTP {e.code}: {body[:300]}")
        raise ValueError(f"Claude API HTTP {e.code}: {body[:200]}")

# ────────────────────────────────────────────────────────
# 記事生成
# ────────────────────────────────────────────────────────
def generate_article(api_key, products, keyword, tone):
    summary = "\n".join(
        f"{i+1}. {p['name']} ¥{p['price']:,} ⭐{p.get('review',0)}({p.get('count',0)}件) {p.get('shop','')}"
        for i, p in enumerate(products))

    log("Claude", "タイトル生成...")
    title = call_claude(api_key,
        "はてなブログ記事タイトルライター。タイトルのみ1行出力。引用符・説明不要。",
        f"キーワード「{keyword}」の楽天商品紹介記事タイトルを1行で。\n"
        f"条件:20〜35文字・【◯選】形式・SEO重視\n商品:\n{summary}", 150
    ).strip().strip('"').strip("「」")
    log("Claude", f"タイトル: {title}")

    log("Claude", "本文生成...")
    html = call_claude(api_key,
        "はてなブログアフィリエイトライター。HTMLのみ出力(DOCTYPE・html・bodyタグ不要)。",
        f"「{title}」の記事本文HTML。\n"
        f"構成:リード文(<p>100字)+商品×{len(products)}件(h3+価格+評価+紹介120字+楽天ボタン)+まとめ(h2+p)+免責(<small>)\n"
        f"文体:{tone}\n商品:\n{summary}\n各URLを楽天ボタンhrefに。", 3000)
    log("Claude", f"本文 {len(html)}文字")
    return title, html

# ────────────────────────────────────────────────────────
# はてなブログ投稿
# ────────────────────────────────────────────────────────
def hatena_post(hatena_id, blog_id, api_key, title, html, categories, draft):
    ATOM = "http://www.w3.org/2005/Atom"
    APP  = "http://www.w3.org/2007/app"
    now  = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))
    cats = "\n".join(f'  <category xmlns="{ATOM}" term="{_xe(c)}"/>' for c in (categories or []))
    xml  = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<entry xmlns="{ATOM}" xmlns:app="{APP}">\n'
        f'  <title>{_xe(title)}</title>\n'
        f'  <content type="text/html">{_xe(html)}</content>\n'
        f'  <updated>{now.strftime("%Y-%m-%dT%H:%M:%S+09:00")}</updated>\n'
        f'{cats}\n'
        f'  <app:control><app:draft>{"yes" if draft else "no"}</app:draft></app:control>\n'
        f'</entry>')
    endpoint = f"https://blog.hatena.ne.jp/{hatena_id}/{blog_id}/atom/entry"
    auth     = base64.b64encode(f"{hatena_id}:{api_key}".encode()).decode()
    log("はてな", f"POST {endpoint}")
    req = urllib.request.Request(endpoint, data=xml.encode("utf-8"),
        headers={"Content-Type":"application/atom+xml; charset=utf-8",
                 "Authorization":f"Basic {auth}"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            resp = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        log("はてなERR", f"HTTP {e.code}: {body[:300]}")
        msg = {400:"ブログドメイン・はてなID・APIキーを確認",
               401:"はてなIDまたはAPIキーが違います"}.get(e.code, body[:200])
        raise ValueError(f"はてな HTTP {e.code}: {msg}")
    try:
        root = ET.fromstring(resp)
        for link in root.findall(f"{{{ATOM}}}link"):
            if link.get("rel") == "alternate":
                url = link.get("href","")
                log("はてな", f"成功 {url}")
                return url
    except Exception:
        pass
    return ""

def _xe(s):
    return str(s).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace('"',"&quot;")

# ────────────────────────────────────────────────────────
# HTTPハンドラ
# ────────────────────────────────────────────────────────
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "POST,GET,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,X-Token")

    def do_OPTIONS(self):
        self.send_response(204); self._cors(); self.end_headers()

    def _check_token(self):
        """SECRET_TOKEN が設定されている場合のみ認証チェック"""
        if not SECRET_TOKEN:
            return True  # 未設定なら認証なし
        token = self.headers.get("X-Token","")
        return token == SECRET_TOKEN

    def do_GET(self):
        if self.path == "/ping":
            self._res({"ok": True, "version": "5.0"})
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        if not self._check_token():
            self._res({"ok": False, "error": "認証失敗: トークンを確認してください"}); return

        n = int(self.headers.get("Content-Length", 0))
        try:
            b = json.loads(self.rfile.read(n)) if n else {}
        except Exception:
            self._res({"ok": False, "error": "JSON parse error"}); return

        log("POST", self.path)
        try:
            if self.path == "/api/test":
                key = (b.get("rakutenId") or "").strip()
                if not key: raise ValueError("アクセスキーが空です")
                items = rakuten_search(key, b.get("rakutenAff",""), "便利グッズ", 1)
                self._res({"ok": True, "sample": items[0]["name"] if items else "(0件)"})

            elif self.path == "/api/run":
                access_key = (b.get("rakutenId")  or "").strip()
                aff_id     = (b.get("rakutenAff") or "").strip()
                claude_key = (b.get("claudeKey")  or "").strip()
                hatena_id  = (b.get("hatenaId")   or "").strip()
                blog_id    = (b.get("blogId")     or "").strip()
                hatena_key = (b.get("hatenaKey")  or "").strip()
                keyword    = (b.get("keyword")    or "便利グッズ")
                draft      = bool(b.get("draft",   False))
                tone       = b.get("tone", "親しみやすく具体的なメリットを伝える口語体")
                cats       = b.get("categories", ["おすすめ商品","楽天市場","お買い物"])

                missing = [k for k,v in [
                    ("楽天アクセスキー",access_key),("Claude Key",claude_key),
                    ("はてなID",hatena_id),("ブログID",blog_id),("はてなKey",hatena_key)
                ] if not v]
                if missing: raise ValueError(f"未設定: {', '.join(missing)}")

                items = rakuten_search(access_key, aff_id, keyword, 5)
                title, html = generate_article(claude_key, items, keyword, tone)
                url = hatena_post(hatena_id, blog_id, hatena_key, title, html, cats, draft)

                self._res({"ok":True,"title":title,"url":url,
                           "products":[p["name"] for p in items]})
            else:
                self.send_response(404); self.end_headers()

        except Exception as e:
            log("ERROR", traceback.format_exc())
            self._res({"ok": False, "error": str(e)})

    def _res(self, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200); self._cors()
        self.send_header("Content-Type",   "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

# ────────────────────────────────────────────────────────
def main():
    # クラウドでは 0.0.0.0 でリッスン
    host = "0.0.0.0"
    print(f"サーバー起動: {host}:{PORT}", flush=True)
    if SECRET_TOKEN:
        print(f"トークン認証: 有効", flush=True)
    else:
        print("トークン認証: 無効（SECRET_TOKEN未設定）", flush=True)
    HTTPServer((host, PORT), H).serve_forever()

if __name__ == "__main__":
    main()
