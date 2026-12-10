#!/usr/bin/env python3
"""
T-Soft -> Google Merchant Center XML feed üretici.

T-Soft REST1 web servisinden ürünleri çeker, Google'ın RSS 2.0 ürün feed
biçimine çevirir ve tek bir XML dosyasına yazar. Merchant Center bu dosyanın
URL'sini "Planlı getirme" ile her gün kendisi okur.

Yalnızca Python standart kütüphanesini kullanır (Python 3.8+), kurulum gerekmez.

Ayarlar ortam değişkenleriyle verilir:
  TSOFT_URL            Mağaza adresi, ör. https://www.magazaniz.com   (zorunlu)
  TSOFT_USER           Web servis kullanıcı adı                       (zorunlu)
  TSOFT_PASS           Web servis şifresi                             (zorunlu)
  SITE_URL             Ürün linklerinin kökü (varsayılan: TSOFT_URL)
  FEED_OUTPUT          Çıktı dosyası (varsayılan: feed.xml)
  FEED_TITLE           Feed başlığı (varsayılan: mağaza adresi)
  PRICE_INCLUDES_VAT   "1" ise SellingPrice zaten KDV dahil kabul edilir.
                       Boş/0 ise KDV dahil fiyat alanı yoksa Vat ile hesaplanır.
  DEFAULT_BRAND        Markası boş ürünlere yazılacak marka (isteğe bağlı)
  SHIPPING_PRICE       Ör. "0" veya "49.90". Boşsa kargo bloğu yazılmaz
                       (kargoyu Merchant Center'da hesap düzeyinde ayarlayın).
  INCLUDE_OUT_OF_STOCK "0" ise stoksuz ürünler feed'e hiç girmez (varsayılan 1:
                       out_of_stock olarak girer).
  USE_VARIANTS         "0" ise alt ürünler (beden/renk) ayrı satır yapılmaz (varsayılan 1).
  RESPECT_COMPARISON_SITES "1" ise yalnızca "Karşılaştırma sitelerinde görünsün"
                       seçeneği açık ürünler alınır (varsayılan: hepsi alınır).
  DESC_MAX             Açıklama üst sınırı, karakter (varsayılan 1500, en fazla 5000).
  SITE_CURRENCY        Sitenin fiyat gösterdiği para birimi (varsayılan TRY).
  SEND_SALE_PRICE      "0" ise üstü çizili fiyat gönderilmez, yalnızca güncel fiyat gider.
  WEIGHT_UNIT          T-Soft'taki Weight alanının birimi: "kg" (varsayılan) veya "g".
  DEFAULT_WEIGHT_KG    Ağırlığı girilmemiş ürünler için kg (varsayılan 1). Boş bırakılırsa yazılmaz.
  IMAGE_SIZE           T-Soft görsel boyutu son eki: B (büyük, varsayılan), O (orta) veya K (küçük).
                       Google 31.01.2027'den itibaren en az 500x500 piksel istiyor; K (~374x540) yetmiyor.

Fiyat: T-Soft'un SellingPriceVatIncluded alanı, indirimli fiyatın sitede görünen
(KDV dahil, dövizli ürünlerde TL'ye çevrilmiş) karşılığıdır. Güncel fiyat budur;
liste fiyatı (SellingPrice) aynı oranla çevrilir. Böylece feed, sitedeki TL fiyatla birebir aynı olur.

Kullanım:
  python3 tsoft_google_feed.py             # feed.xml üretir
  python3 tsoft_google_feed.py --dump 3    # ilk 3 ürünün ham JSON'unu tsoft_sample.json'a yazar
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

PAGE_SIZE = 500  # product/get için T-Soft üst sınırı
DESC_MAX = min(int(os.environ.get("DESC_MAX") or 1500), 5000)
WEIGHT_DIV = 1000.0 if os.environ.get("WEIGHT_UNIT", "kg").strip().lower() in ("g", "gr", "gram") else 1.0
_dw = os.environ.get("DEFAULT_WEIGHT_KG", "1").strip()
IMAGE_SIZE = (os.environ.get("IMAGE_SIZE") or "B").strip().upper()
IMAGE_SIZE_RE = re.compile(r"-(?:K|O|B)(\.(?:jpe?g|png|webp|gif))$", re.I)
DEFAULT_WEIGHT_KG = float(_dw.replace(",", ".")) if _dw else None
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
VALID_GTIN_LENGTHS = {8, 12, 13, 14}
INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


# ----------------------------------------------------------------- yardımcılar

def env(name, default=""):
    return os.environ.get(name, default).strip()


def first(d, *keys):
    """Sözlükte verilen anahtarlardan ilk dolu olanın değerini döndürür."""
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "evet", "yes", "on")


def parse_num(v):
    """'1.234,56', '1234.56', '1234,56', 1234.5 -> float. Okunamazsa None."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):      # 1.234,56
            s = s.replace(".", "").replace(",", ".")
        else:                                # 1,234.56
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def clean_text(s, limit, strip_html=False):
    """Fazla boşlukları ve XML'de geçersiz karakterleri temizler; istenirse HTML etiketlerini atar."""
    if not s:
        return ""
    s = str(s)
    if strip_html:
        s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", " ", s)
        s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = INVALID_XML_CHARS.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: limit - 1].rsplit(" ", 1)[0] + "…"
    return s


def absolute_url(u, root):
    if not u:
        return ""
    u = str(u).strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith(("http://", "https://")):
        return u
    return root.rstrip("/") + "/" + u.lstrip("/")


def fmt_price(value, currency):
    return f"{value:.2f} {currency}"


def currency_code(c):
    c = (str(c or "").strip().upper())
    return {"": "TRY", "TL": "TRY", "YTL": "TRY", "₺": "TRY"}.get(c, c)


# ----------------------------------------------------------------- T-Soft API

class TSoft:
    def __init__(self, base, user, password):
        self.base = base.rstrip("/")
        self.user = user
        self.password = password
        self.token = None

    def _post(self, path, fields, tries=3):
        url = f"{self.base}/rest1/{path.strip('/')}/"
        body = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "User-Agent": UA,  # User-Agent yoksa Cloudflare 403 (1010) döndürüyor
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        })
        for attempt in range(1, tries + 1):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == tries:
                    raise RuntimeError(f"{path}: HTTP {e.code} {e.read()[:300]!r}")
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == tries:
                    raise RuntimeError(f"{path}: bağlantı hatası: {e}")
            time.sleep(2 * attempt)

    @staticmethod
    def _messages(resp):
        out = []
        for m in resp.get("message") or []:
            t = m.get("text") if isinstance(m, dict) else m
            out.append(" ".join(t) if isinstance(t, list) else str(t))
        return "; ".join(out)

    def login(self):
        resp = self._post(f"auth/login/{urllib.parse.quote(self.user)}", {"pass": self.password})
        data = resp.get("data") or []
        if not resp.get("success") or not data or not data[0].get("token"):
            raise RuntimeError("T-Soft girişi başarısız: " + (self._messages(resp) or json.dumps(resp)[:300]))
        self.token = data[0]["token"]

    def call(self, path, **fields):
        fields["token"] = self.token
        resp = self._post(path, fields)
        if not resp.get("success"):
            raise RuntimeError(f"{path} başarısız: {self._messages(resp)}")
        return resp

    def products(self, with_variants):
        start = 0
        while True:
            params = {
                "start": start, "limit": PAGE_SIZE,
                "FetchImageUrls": "true", "FetchDetails": "true",
                "orderby": "ProductId ASC",
            }
            if with_variants:
                params["FetchSubProducts"] = "true"
            data = self.call("product/get", **params).get("data") or []
            yield from data
            if len(data) < PAGE_SIZE:
                return
            start += PAGE_SIZE

    def google_categories(self):
        """CategoryCode -> (GoogleProductsPath, CategoryName). Hata olursa boş döner."""
        try:
            data = self.call("category/getCategories", limit=5000).get("data") or []
        except RuntimeError as e:
            print(f"Uyarı: kategoriler alınamadı ({e}); google_product_category yazılmayacak.", file=sys.stderr)
            return {}
        return {str(c.get("CategoryCode")): (c.get("GoogleProductsPath") or "", c.get("CategoryName") or "")
                for c in data if c.get("CategoryCode")}


# ----------------------------------------------------------------- eşleme

class Mapper:
    def __init__(self, site_url, categories, price_includes_vat=False,
                 default_brand="", include_oos=True, use_variants=True,
                 site_currency="TRY", send_sale=True):
        self.site_currency = site_currency
        self.send_sale = send_sale
        self.site = site_url
        self.cats = categories
        self.price_includes_vat = price_includes_vat
        self.default_brand = default_brand
        self.include_oos = include_oos
        self.use_variants = use_variants
        self.skipped = {}
        self.weights = []
        self.missing_weight = 0

    def skip(self, reason):
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        return []

    def _pricing(self, p, ratio=None):
        """(liste fiyatı, güncel fiyat, para birimi, oran) döndürür; ikisi de sitede görünen haliyle.

        SellingPriceVatIncluded, indirimli fiyatın sitede görünen karşılığıdır (KDV dahil,
        dövizli üründe site para birimine çevrilmiş). oran = bu değer / ürün para birimindeki fiyat.
        Varyantlar ana ürünün oranını kullanır.
        """
        sell = parse_num(p.get("SellingPrice")) or 0
        disc = parse_num(first(p, "DiscountedSellingPrice", "DiscountedPrice")) or 0
        if sell <= 0 < disc:
            sell = disc
        eff = disc if 0 < disc < sell else sell
        if ratio is None:
            shown = parse_num(p.get("SellingPriceVatIncluded")) or 0
            if shown > 0 and eff > 0:
                ratio = shown / eff
        if ratio:
            return round(sell * ratio, 2), round(eff * ratio, 2), self.site_currency, ratio
        vat = 0 if self.price_includes_vat else (parse_num(p.get("Vat")) or 0)
        m = 1 + vat / 100
        return round(sell * m, 2), round(eff * m, 2), currency_code(p.get("Currency")), None

    def _price_fields(self, list_price, current, currency):
        if self.send_sale and list_price > current + 0.009:
            return fmt_price(list_price, currency), fmt_price(current, currency)
        return fmt_price(current, currency), ""

    def _images(self, p):
        urls = []
        main = first(p, "ImageUrl", "Image", "MainImage")
        if main:
            urls.append(main)
        for key in ("ImageUrls", "Images"):
            lst = p.get(key)
            if isinstance(lst, list):
                for it in lst:
                    u = first(it, "ImageUrl", "Url", "url", "Image") if isinstance(it, dict) else it
                    if u:
                        urls.append(u)
        seen, out = set(), []
        for u in urls:
            u = absolute_url(u, self.site)
            if IMAGE_SIZE in ("K", "O", "B"):
                u = IMAGE_SIZE_RE.sub(lambda m: "-" + IMAGE_SIZE + m.group(1), u)
            if u and u not in seen:
                seen.add(u)
                out.append(u)
        return out

    def _brand(self, p):
        b = p.get("Brand")
        if isinstance(b, dict):
            b = first(b, "Name", "BrandName", "Brand")
        return clean_text(b, 70) or self.default_brand

    def _weight(self, p):
        w = parse_num(p.get("Weight"))
        if w and WEIGHT_DIV == 1.0 and w > 100:
            w = w / 1000.0  # 100 kg üstü gerçekçi değil: gram olarak girilmiş (ör. 5950 -> 5.95 kg)
        if w and w > 0:
            self.weights.append(w / WEIGHT_DIV)
            return f"{round(w / WEIGHT_DIV, 3):g} kg"
        self.missing_weight += 1
        return f"{DEFAULT_WEIGHT_KG:g} kg" if DEFAULT_WEIGHT_KG else ""

    @staticmethod
    def _gtin(v):
        s = re.sub(r"\D", "", str(v or ""))
        return s if len(s) in VALID_GTIN_LENGTHS and set(s) != {"0"} else ""

    def items(self, p):
        """Bir T-Soft ürününden bir veya daha fazla feed satırı üretir."""
        if "IsActive" in p and not truthy(p["IsActive"]):
            return self.skip("pasif ürün")
        if os.environ.get("RESPECT_COMPARISON_SITES") == "1" and "ComparisonSites" in p and str(p["ComparisonSites"]).strip() in ("0", "false", "False"):
            return self.skip("'Karşılaştırma sitelerinde görünsün' kapalı")

        code = str(first(p, "ProductCode", "ProductId") or "").strip()
        title = clean_text(first(p, "ProductName", "Name"), 150)
        if not code or not title:
            return self.skip("kod veya ad yok")

        link = first(p, "Url", "ProductUrl", "Link", "SeoLink")
        link = absolute_url(link, self.site)
        if not link:
            return self.skip("ürün linki yok")

        images = self._images(p)
        if not images:
            return self.skip("görsel yok")

        list_price, current, currency, ratio = self._pricing(p)
        if not current or current <= 0:
            return self.skip("fiyat 0 veya yok")
        price_str, sale_str = self._price_fields(list_price, current, currency)

        desc = clean_text(first(p, "Details", "ShortDescription", "SeoDescription"), DESC_MAX,
                          strip_html=True) or title
        cat_code = str(p.get("DefaultCategoryCode") or "")
        gcat, cat_name = self.cats.get(cat_code, ("", ""))
        gid = str(p.get("GoogleCategoryId") or "").strip()
        if not gcat and gid.isdigit() and gid != "0":
            gcat = gid
        product_type = clean_text(first(p, "DefaultCategoryPath", "CategoryPath") or cat_name, 750)

        base = {
            "id": code,
            "title": title,
            "description": desc,
            "link": link,
            "image_link": images[0],
            "additional_image_link": images[1:11],
            "condition": "new",
            "price": price_str,
            "sale_price": sale_str,
            "brand": self._brand(p),
            "gtin": self._gtin(p.get("Barcode")),
            "mpn": clean_text(first(p, "ManufacturerPartNumber", "SupplierProductCode"), 70),
            "google_product_category": clean_text(gcat, 750),
            "product_type": product_type,
            "stock": parse_num(p.get("Stock")) or 0,
            "shipping_weight": self._weight(p),
        }

        variants = p.get("SubProducts") if self.use_variants else None
        if not isinstance(variants, list) or not variants:
            return self._finish([base])

        rows = []
        for v in variants:
            if "IsActive" in v and not truthy(v["IsActive"]):
                continue
            vcode = str(first(v, "SubProductCode", "SubProductId") or "").strip()
            if not vcode:
                continue
            props = [clean_text(first(v, k), 50) for k in ("Property1", "Property2")]
            props = [x for x in props if x]
            row = dict(base)
            row["id"] = vcode
            row["item_group_id"] = code
            if props:
                row["title"] = clean_text(f"{title} - {' / '.join(props)}", 150)
            vv = dict(v)
            vv.setdefault("Vat", p.get("Vat"))  # KDV oranı ana üründe tutuluyor
            vv.setdefault("Currency", p.get("Currency"))
            vlist, vcur, vcurrency, _ = self._pricing(vv, ratio)
            if vcur > 0:
                row["price"], row["sale_price"] = self._price_fields(vlist, vcur, vcurrency)
            row["gtin"] = self._gtin(v.get("Barcode")) or ""
            row["stock"] = parse_num(v.get("Stock")) or 0
            vimg = absolute_url(first(v, "ImageUrl"), self.site)
            if vimg:
                row["image_link"] = vimg
            row["variant_props"] = props
            rows.append(row)
        return self._finish(rows or [base])

    def _finish(self, rows):
        out = []
        for r in rows:
            r["availability"] = "in_stock" if r.pop("stock") > 0 else "out_of_stock"
            if r["availability"] == "out_of_stock" and not self.include_oos:
                self.skip("stok yok")
                continue
            if not r["gtin"] and not (r["brand"] and r["mpn"]):
                r["identifier_exists"] = "no"
            out.append(r)
        return out


# ----------------------------------------------------------------- XML

def tag(name, value):
    return f"<g:{name}>{escape(INVALID_XML_CHARS.sub('', str(value)))}</g:{name}>"


def render_item(r, shipping_price=None):
    lines = ["<item>"]
    for key in ("id", "item_group_id", "title", "description", "link", "image_link"):
        if r.get(key):
            lines.append(tag(key, r[key]))
    for u in r.get("additional_image_link", []):
        lines.append(tag("additional_image_link", u))
    for key in ("condition", "availability", "price", "sale_price", "brand", "gtin", "mpn",
                "identifier_exists", "google_product_category", "product_type", "shipping_weight"):
        if r.get(key):
            lines.append(tag(key, r[key]))
    if shipping_price is not None:
        cur = r["price"].split()[-1]
        lines.append("<g:shipping>" + tag("country", "TR") + tag("service", "Standart")
                     + tag("price", fmt_price(shipping_price, cur)) + "</g:shipping>")
    lines.append("</item>")
    return "\n".join(lines)


def write_feed(path, title, link, rows, shipping_price=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        f.write('<rss xmlns:g="http://base.google.com/ns/1.0" version="2.0">\n<channel>\n')
        f.write(f"<title>{escape(title)}</title>\n<link>{escape(link)}</link>\n")
        f.write("<description>Google Merchant Center ürün feed'i</description>\n")
        for r in rows:
            f.write(render_item(r, shipping_price) + "\n")
        f.write("</channel>\n</rss>\n")
    os.replace(tmp, path)  # yarım dosya hiçbir zaman yayına çıkmaz


# ----------------------------------------------------------------- ana akış

def describe_fields(p):
    """İlk ürünün alan adlarını ve satış fiyatı alanlarını kayda yazar (alış/maliyet hariç)."""
    print("Örnek ürün alanları:", ", ".join(sorted(p.keys())))
    for k in sorted(p.keys()):
        if re.search(r"(?i)buying|cost|alis|alış|supplier", k):
            continue
        if re.search(r"(?i)price|currency|vat|kur|rate|discount|fiyat", k):
            v = p[k]
            if isinstance(v, (list, dict)):
                v = json.dumps(v, ensure_ascii=False)[:400]
            print(f"  {k} = {v}")


def main(argv):
    base = env("TSOFT_URL")
    user, password = env("TSOFT_USER"), env("TSOFT_PASS")
    if not (base and user and password):
        sys.exit("TSOFT_URL, TSOFT_USER ve TSOFT_PASS ortam değişkenleri gerekli.")
    if not base.startswith("http"):
        base = "https://" + base
    site = env("SITE_URL") or base
    out = env("FEED_OUTPUT", "feed.xml")

    api = TSoft(base, user, password)
    api.login()

    if "--dump" in argv:
        n = int(argv[argv.index("--dump") + 1]) if len(argv) > argv.index("--dump") + 1 else 3
        sample = []
        for p in api.products(with_variants=env("USE_VARIANTS", "1") != "0"):
            sample.append(p)
            if len(sample) >= n:
                break
        with open("tsoft_sample.json", "w", encoding="utf-8") as f:
            json.dump(sample, f, ensure_ascii=False, indent=2)
        print(f"{len(sample)} ürün tsoft_sample.json dosyasına yazıldı.")
        return

    ship = env("SHIPPING_PRICE")
    mapper = Mapper(
        site_url=site,
        categories=api.google_categories(),
        price_includes_vat=env("PRICE_INCLUDES_VAT") == "1",
        default_brand=env("DEFAULT_BRAND"),
        include_oos=env("INCLUDE_OUT_OF_STOCK", "1") != "0",
        use_variants=env("USE_VARIANTS", "1") != "0",
        site_currency=currency_code(env("SITE_CURRENCY", "TRY")),
        send_sale=env("SEND_SALE_PRICE", "1") != "0",
    )

    rows, total, seen = [], 0, set()
    for p in api.products(with_variants=mapper.use_variants):
        total += 1
        if total == 1:
            describe_fields(p)
        for r in mapper.items(p):
            if r["id"] in seen:
                mapper.skip("tekrarlanan id")
                continue
            seen.add(r["id"])
            rows.append(r)

    if not rows:
        sys.exit(f"Hiç ürün yazılmadı ({total} ürün okundu). Eski feed korunuyor. Atlananlar: {mapper.skipped}")

    write_feed(out, env("FEED_TITLE") or site, site, rows,
               parse_num(ship) if ship != "" else None)

    print(f"T-Soft'tan okunan ürün: {total}")
    print(f"Feed'e yazılan satır : {len(rows)}  -> {out}")
    for reason, n in sorted(mapper.skipped.items(), key=lambda x: -x[1]):
        print(f"  atlandı ({reason}): {n}")
    w = sorted(mapper.weights)
    if w:
        q = lambda f: w[min(len(w) - 1, int(len(w) * f))]
        print(f"Ağırlık (kg): {len(w)} üründe var, {mapper.missing_weight} üründe yok. "
              f"en az {w[0]:g}, %50 {q(0.5):g}, %90 {q(0.9):g}, %99 {q(0.99):g}, en çok {w[-1]:g}")
    else:
        print(f"Ağırlık: hiçbir üründe yok ({mapper.missing_weight}).")


if __name__ == "__main__":
    main(sys.argv[1:])
