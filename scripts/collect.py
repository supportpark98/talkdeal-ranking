"""카카오 톡딜 일간(최근 24시간) 랭킹 수집기 (여러 카테고리).

톡딜 랭킹 페이지가 내부적으로 쓰는 JSON API를 호출해 카테고리별 상위 상품을 저장한다.
외부 패키지 없이 파이썬 표준 라이브러리만 사용한다.

저장 구조 (장기 보관을 위해 압축 형식으로 저장):
- data/monthly/<카테고리>/YYYY-MM.json : 그 달의 수집 시점별 순위표
- data/products/YYYY-MM.json          : 그 달에 등장한 상품 정보 (이름, 브랜드, 링크 등)
- data/product_history/YYYY-MM.json   : 상품 정보 변경 이력 (값이 바뀔 때만 기록)
- data/raw/YYYY-MM-DD.json.gz          : 하루 한 번(23시 수집) 카카오 응답 원본 전체 (gzip, 대시보드는 안 읽음)
- data/index.json                     : 카테고리 목록, 카테고리별 월 목록, 처음/마지막 수집 시각

- data/category_codes.json           : 추가 카테고리의 카카오 categoryType 확인값

사용법: python scripts/collect.py [--size 100] [--out data] [--cat CHILD ...]
"""
import argparse
import gzip
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

API = (
    "https://store.kakao.com/a/f-s/ranking/product-sale-ranking"
    "?page=0&rankingTabType=contProduct&categoryType={cat}"
    "&periodType={period}&size={size}&displayPlaceType=RANKING_TAB"
)
# 대시보드 드롭다운 순서. groupId는 톡딜 랭킹 페이지 주소의 groupId 값.
CATEGORIES = [
    {"key": "ALL", "name": "전체", "groupId": "all"},
    {"key": "CHILD", "name": "출산/유아동", "groupId": "6"},
    {"key": "LIFE", "name": "생활", "groupId": "9"},
    {"key": "BEAUTY", "name": "뷰티", "groupId": "2"},
    # 추가 카테고리 (대시보드에서는 '카테고리 더보기' 패널에 표시). extra=True
    # code: 확인된 카카오 categoryType 값 (고정). code가 없을 때만 candidates로 찾는다
    # key는 저장 폴더 이름. 카카오 API의 categoryType 값은 아직 확인 전이라 candidates를 차례로 시도해서
    # 실제 그 카테고리 상품이 오는 값을 찾으면 data/category_codes.json에 저장해 두고 다음부터 그 값만 쓴다.
    {"key": "FASHION", "name": "패션", "groupId": "10", "extra": True, "code": "FASHION",
     "candidates": ["FASHION", "FASHION_CLOTHES", "CLOTHES", "FASHION_GOODS"]},
    {"key": "FOOD", "name": "식품", "groupId": "3", "extra": True, "code": "FOOD",
     "candidates": ["FOOD", "FRESH_FOOD", "FOODS"]},
    {"key": "SPORTS", "name": "스포츠/레저", "groupId": "8", "extra": True, "code": "SPORT",
     "candidates": ["SPORTS", "SPORTS_LEISURE", "LEISURE", "SPORT"]},
    {"key": "DIGITAL", "name": "디지털/가전", "groupId": "5", "extra": True, "code": "ELECTRONIC",
     # 1차 후보(DIGITAL, DIGITAL_APPLIANCE, ELECTRONICS, APPLIANCE, DIGITAL_ELECTRONICS)는 11/17 첫 수집에서 모두 실패.
     # 다른 카테고리 코드가 단수형(SPORT 등)이라 단수형·가전 계열을 더 시도한다
     "candidates": ["ELECTRONIC", "DIGITAL_ELECTRONIC", "HOME_APPLIANCE", "DIGITAL_HOME_APPLIANCE", "APPLIANCES",
                    "DIGITAL_APPLIANCES", "ELECTRONIC_DIGITAL", "DIGITAL_DEVICE", "IT", "COMPUTER",
                    "DIGITAL", "DIGITAL_APPLIANCE", "ELECTRONICS", "APPLIANCE", "DIGITAL_ELECTRONICS"],
     # 세부 카테고리 이름에 이 단어가 든 상품이 3개 이상이어야 디지털/가전 랭킹으로 인정 (엉뚱한 카테고리 코드를 거름)
     "keywords": ["가전", "디지털", "노트북", "이어폰", "헤드폰", "청소기", "모니터", "휴대폰", "스마트폰", "케이블", "충전",
                  "TV", "냉장고", "세탁기", "카메라", "스피커", "마우스", "키보드", "태블릿", "밥솥", "가습기", "제습기",
                  "드라이기", "선풍기", "히터", "온풍기", "전기", "에어프라이어", "커피머신", "PC", "배터리", "워치"]},
    {"key": "INTERIOR", "name": "인테리어", "groupId": "4", "extra": True, "code": "INTERIOR",
     "candidates": ["INTERIOR", "FURNITURE", "HOME_INTERIOR", "FURNITURE_INTERIOR"]},
]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://store.kakao.com/home/best?tab=contProduct",
}
KST = timezone(timedelta(hours=9))

# monthly 파일 rows의 열 순서
COLS = [
    "rank", "productId", "price", "discountRate", "ordering",
    "originalPrice", "maxBenefitPrice", "totalSaleCount", "reviewCount", "satisfaction", "label",
    "liveStartAt",
    # 톡딜 기간 (YYYYMMDDHHMMSS). 같은 상품이라도 오픈일자가 바뀌면 새 행사로 본다
    "dealStart", "dealEnd",
]


# 실패 시 다시 시도하기 전 기다리는 시간(초). 카카오 서버나 GitHub 실행 서버의 네트워크가 잠깐 끊기는 일이 있어서
# 2·4초처럼 짧게 기다리면 같은 장애 안에서 재시도가 모두 끝나 버린다 (11/24 18:50 수집이 이렇게 실패). 넉넉히 기다린다.
RETRY_WAITS = [5, 15, 30, 60]


def fetch(cat, size, retries=len(RETRY_WAITS) + 1, period="DAILY"):
    last_err = None
    for attempt in range(retries):
        # 재시도마다 주소의 시간값을 새로 붙여서 캐시된 실패 응답을 받지 않게 한다
        url = API.format(cat=cat, size=size, period=period) + f"&_={int(time.time() * 1000)}"
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.load(resp)
            if not body.get("result"):
                raise RuntimeError(f"API returned result=false: {str(body)[:300]}")
            if attempt:
                print(f"{cat}: {attempt + 1}번째 시도에서 성공")
            return body["data"]
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt + 1 < retries:
                wait = RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)]
                print(f"::warning::{cat} 받기 실패({e}). {wait}초 뒤 다시 시도 ({attempt + 2}/{retries})")
                time.sleep(wait)
    raise RuntimeError(f"{cat} 수집 실패 ({retries}번 시도): {last_err}")


# 랭킹 API는 일부 톡딜 상품의 최대혜택가(maxDiscountedPrice)를 빼고 보낸다 (랭킹 집계 뒤에 켜진 혜택 등).
# 상품 페이지가 쓰는 최대혜택가 API로 비어 있는 값만 채운다. 한 번에 20개까지.
MAX_DISCOUNT_API = "https://store.kakao.com/a/discounts/api/max-discount?"


def fetch_max_discount(ids):
    out = {}
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        url = MAX_DISCOUNT_API + "&".join(f"productIds={x}" for x in chunk) + f"&_={int(time.time() * 1000)}"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.load(resp)
        for pr in (body.get("data") or {}).get("prices", []):
            if pr.get("maxDiscountPrice") is not None:
                out[pr.get("productId")] = pr["maxDiscountPrice"]
    return out


def fill_max_benefit(rows, cache):
    """톡딜 상품 중 최대혜택가가 빠진 행을 채운다. 실패해도 수집은 계속한다. cache는 카테고리 사이에서 공유."""
    need = [r["productId"] for r in rows
            if r.get("ordering") is not None and r.get("maxBenefitPrice") is None and r["productId"] not in cache]
    if need:
        try:
            cache.update(fetch_max_discount(need))
        except Exception as e:  # noqa: BLE001
            print(f"::warning::최대혜택가 보충 실패: {e}")
    n = 0
    for r in rows:
        if r.get("ordering") is not None and r.get("maxBenefitPrice") is None and r["productId"] in cache:
            r["maxBenefitPrice"] = cache[r["productId"]]
            n += 1
    return n


def pick(p):
    """화면의 표시값과 같은 필드만 골라 (행, 상품정보)로 나눈다.

    톡딜 진행 중이면 톡딜가 = groupDiscountedPrice, 할인율 = groupDiscountRate,
    주문중 = groupDiscountUserCount. 정상가 = originalPrice, 최대혜택가 = maxDiscountedPrice. 톡딜이 아닌 일반 상품은 주문중 수량이 없다(None).
    """
    on_deal = p.get("groupDiscountStatus") == "ON_SALE"
    rate = p.get("groupDiscountRate") if on_deal else p.get("discountRate")
    row = {
        "rank": p.get("rank"),
        "productId": p.get("productId"),
        "price": p.get("groupDiscountedPrice") if on_deal else p.get("discountedPrice"),
        "discountRate": round(rate) if rate is not None else None,
        "ordering": p.get("groupDiscountUserCount") if on_deal else None,
        "originalPrice": p.get("originalPrice"),
        "maxBenefitPrice": p.get("maxDiscountedPrice"),
        "totalSaleCount": p.get("totalSaleCount"),
        "reviewCount": p.get("reviewCount"),
        "satisfaction": p.get("productPositivePercentage"),
        "label": p.get("label"),
        # 라이브 방송 시작 시각 (YYYYMMDDHHMMSS). 라이브가 없으면 None
        "liveStartAt": p.get("liveStartAt"),
        "dealStart": (p.get("groupDiscountPeriod") or {}).get("from") if on_deal else None,
        "dealEnd": (p.get("groupDiscountPeriod") or {}).get("to") if on_deal else None,
    }
    meta = {
        "name": p.get("productName"),
        "brand": p.get("storeName"),
        "category": p.get("categoryName"),
        "url": "https://store.kakao.com" + p["linkPath"].split("?")[0] if p.get("linkPath") else None,
        "image": p.get("productImage"),
        "brandStore": bool(p.get("isBrandTalkStore")),
        "freeDelivery": bool(p.get("freeDelivery")),
        # 톡딜 기간 (YYYYMMDDHHMMSS)
        "dealStart": (p.get("groupDiscountPeriod") or {}).get("from") if on_deal else None,
        "dealEnd": (p.get("groupDiscountPeriod") or {}).get("to") if on_deal else None,
    }
    return row, meta


def read_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def write_json(path, obj):
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def save_snapshot(out, cat, t_iso, agg, rows, metas, anomaly=False):
    """한 카테고리의 한 시점을 월별 파일에 덧붙이고 상품 정보를 갱신한다.
    anomaly=True: 재시도해도 카카오 집계가 이상한 수집분. 받은 그대로 저장하고 표시만 해 두면,
    다음 정상 수집 때 fill_anomalies가 빠진 상품을 앞뒤 수집의 시간 비율로 채운다."""
    month = t_iso[:7]
    mpath = os.path.join(out, "monthly", cat, f"{month}.json")
    monthly = read_json(mpath, {"cols": COLS, "snaps": []})
    if monthly.get("cols") != COLS:
        raise RuntimeError(f"{mpath}의 열 구성이 다릅니다")
    monthly["snaps"] = [s for s in monthly["snaps"] if s["t"] != t_iso]
    snap = {"t": t_iso, "agg": agg, "rows": [[r.get(c) for c in COLS] for r in rows]}
    if anomaly:
        snap["anomaly"] = True
    monthly["snaps"].append(snap)
    monthly["snaps"].sort(key=lambda s: s["t"])
    if not anomaly:
        for line in fill_anomalies(monthly):
            print(f"{cat}: {line}")
    write_json(mpath, monthly)

    ppath = os.path.join(out, "products", f"{month}.json")
    products = read_json(ppath, {})
    products.update(metas)
    write_json(ppath, products)
    record_history(out, month, metas, t_iso)


# 상품 정보 변경 이력: data/product_history/YYYY-MM.json = {상품코드: [{"t": 바뀐 수집 시각, ...그때 값}, ...]}
# 아래 값 중 하나라도 직전 기록과 달라질 때만 한 줄 덧붙인다.
# 대시보드는 이 중 실제로 한 번 이상 바뀐 상품만 모은 data/product_changes/YYYY-MM.json(작음)을 읽어서
# 과거 기간을 볼 때 그 시점 상품명·이미지 등을 보여 준다.
HIST_KEYS = ("name", "brand", "category", "url", "image", "brandStore", "freeDelivery")


def record_history(out, month, metas, t_iso):
    hpath = os.path.join(out, "product_history", f"{month}.json")
    hist = read_json(hpath, {})
    changed = False
    for pid, meta in metas.items():
        cur = {k: meta.get(k) for k in HIST_KEYS}
        h = hist.setdefault(str(pid), [])
        if not h or {k: h[-1].get(k) for k in HIST_KEYS} != cur:
            h.append({"t": t_iso, **cur})
            changed = True
    if changed:
        write_json(hpath, hist)
        write_json(os.path.join(out, "product_changes", f"{month}.json"), {k: v for k, v in hist.items() if len(v) > 1})


def fill_anomalies(monthly):
    """집계 이상 수집분(anomaly, 아직 안 채운 것)마다, 바로 앞·뒤 정상 수집에 둘 다 있고 이상 수집분에만 빠진 상품을 채운다.
    - 받은 상품 값은 그대로 두고 빠진 상품만 추가한다.
    - 그 시각에 딜이 이미 끝났거나(dealEnd 지남) 앞뒤 딜이 서로 다른 딜(dealStart 다름)이면 채우지 않는다 (끝난 딜을 살리지 않음).
    - 주문수·누적판매수·순위는 앞뒤 값을 시간 비율로, 나머지 값은 시간상 가까운 쪽 값으로 넣는다.
    - 순위는 채운 상품을 끼워 넣은 뒤 1위부터 다시 매긴다."""
    cols = monthly["cols"]
    ix = {c: i for i, c in enumerate(cols)}
    snaps = monthly["snaps"]
    ts = lambda s: datetime.fromisoformat(s["t"]).timestamp()
    done = []
    for k, sn in enumerate(snaps):
        if not sn.get("anomaly") or "filled" in sn:
            continue
        prev = next((s for s in reversed(snaps[:k]) if not s.get("anomaly")), None)
        nxt = next((s for s in snaps[k + 1:] if not s.get("anomaly")), None)
        if not prev or not nxt:
            continue
        frac = (ts(sn) - ts(prev)) / (ts(nxt) - ts(prev))
        now_key = datetime.fromisoformat(sn["t"]).strftime("%Y%m%d%H%M%S")
        have = {r[ix["productId"]] for r in sn["rows"]}
        after = {r[ix["productId"]]: r for r in nxt["rows"]}
        add = []
        for a in prev["rows"]:
            pid = a[ix["productId"]]
            b = after.get(pid)
            if pid in have or b is None:
                continue
            end = b[ix["dealEnd"]] or a[ix["dealEnd"]]
            if not end or end <= now_key or a[ix["dealStart"]] != b[ix["dealStart"]]:
                continue
            row = list(a if frac < 0.5 else b)
            for c in ("ordering", "totalSaleCount", "rank"):
                if a[ix[c]] is not None and b[ix[c]] is not None:
                    row[ix[c]] = round(a[ix[c]] + (b[ix[c]] - a[ix[c]]) * frac, 1 if c == "rank" else 0)
                    if c != "rank":
                        row[ix[c]] = int(row[ix[c]])
            add.append(row)
        # 받은 상품은 받은 순위, 채운 상품은 보간 순위로 줄 세운 뒤(같으면 받은 상품 먼저) 1위부터 다시 매긴다
        merged = sorted([(r[ix["rank"]], 0, r) for r in sn["rows"]] + [(r[ix["rank"]], 1, r) for r in add],
                        key=lambda x: (x[0] if x[0] is not None else 1e9, x[1]))
        sn["rows"] = []
        for n, (_, _, r) in enumerate(merged, 1):
            r[ix["rank"]] = n
            sn["rows"].append(r)
        sn["filled"] = [r[ix["productId"]] for r in add]
        sn["fillFrom"] = [prev["t"], nxt["t"]]
        done.append(f"{sn['t'][:16]} 집계 이상분에 빠진 상품 {len(add)}개를 {prev['t'][11:16]}~{nxt['t'][11:16]} 시간 비율로 채움")
    return done


def rebuild_index(out):
    cats = []
    first = last = None
    count = 0
    times = []
    for c in CATEGORIES:
        d = os.path.join(out, "monthly", c["key"])
        months = sorted(n[:-5] for n in os.listdir(d) if n.endswith(".json")) if os.path.isdir(d) else []
        if not months:
            continue
        cats.append({**{k: v for k, v in c.items() if k not in ("candidates", "keywords", "code")}, "months": months})
        f_snaps = read_json(os.path.join(d, months[0] + ".json"), {})["snaps"]
        l_snaps = read_json(os.path.join(d, months[-1] + ".json"), {})["snaps"]
        if f_snaps and (first is None or f_snaps[0]["t"] < first):
            first = f_snaps[0]["t"]
        if l_snaps and (last is None or l_snaps[-1]["t"] > last):
            last = l_snaps[-1]["t"]
        if c["key"] == CATEGORIES[0]["key"]:
            # 대시보드 기간 선택지에 실제로 있는 수집 시점만 보여주기 위한 목록
            times = [s["t"] for m in months for s in read_json(os.path.join(d, m + ".json"), {})["snaps"]]
            count = len(times)
    pdir = os.path.join(out, "products")
    pmonths = sorted(n[:-5] for n in os.listdir(pdir) if n.endswith(".json")) if os.path.isdir(pdir) else []
    write_json(os.path.join(out, "index.json"),
               {"categories": cats,
                # 추가 카테고리 전체 목록 (아직 데이터가 없어도 대시보드 '카테고리 더보기'에 '수집 대기'로 보이게)
                "extras": [{"key": c["key"], "name": c["name"]} for c in CATEGORIES if c.get("extra")],
                "productMonths": pmonths, "first": first, "last": last, "count": count, "times": times})


# 정해진 수집 시각(9·16·18·23시 50분, 백업은 20분 뒤). 각 시각의 40분 ~ 다음 시 40분 사이 실행만 그 슬롯으로 저장한다.
# GitHub 예약 실행이 몇 시간씩 늦게 도는 경우가 있어서, 창 밖에서 돈 실행은 저장하지 않는다.
SLOT_HOURS = (9, 16, 18, 23)
# 정기·백업 수집이 둘 다 실패했을 때 30분마다 다시 시도하는 마감 시각 (그 슬롯 날짜 0시 기준 시).
# 대시보드의 같은 수집 시간 칸(index.html SLOTS)을 넘지 않게 잡는다. 16시는 18시 칸과 겹쳐서 재시도 없음.
# collect.yml의 재시도 예약(시마다 20·50분)과 check_health.py의 같은 값도 함께 고칠 것.
CATCHUP_UNTIL = {9: 13, 18: 21, 23: 30}


def slot_window(day, h):
    """(시작, 정기·백업 끝, 재시도 끝). day는 슬롯 날짜 0시(KST)."""
    start = day + timedelta(hours=h, minutes=40)
    end = start + timedelta(hours=1)
    return start, end, max(end, day + timedelta(hours=CATCHUP_UNTIL.get(h, 0)))


def slot_of(dt):
    """KST 시각 -> (날짜 'YYYY-MM-DD', 슬롯 시) 또는 None. 새벽 실행은 전날 23시로 친다. 재시도 구간 포함."""
    dt = dt.astimezone(KST)
    for back in (0, 1):
        day = (dt - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        for h in SLOT_HOURS:
            start, _, until = slot_window(day, h)
            if start <= dt < until:
                return (day.strftime("%Y-%m-%d"), h)
    return None


def is_catchup(dt, slot):
    """정기·백업 시간이 지난 뒤의 재시도 실행인지."""
    day = datetime.strptime(slot[0], "%Y-%m-%d").replace(tzinfo=KST)
    return dt.astimezone(KST) >= slot_window(day, slot[1])[1]


def save_raw(out, t_iso, raw, force=False):
    """하루 한 번(23시 슬롯) 카카오 응답 원본 전체를 gzip으로 보관한다. 같은 날 파일이 있으면 덮어쓴다."""
    slot = slot_of(datetime.fromisoformat(t_iso))
    if not raw or not (force or (slot and slot[1] == 23)):
        return
    day = slot[0] if slot else t_iso[:10]
    path = os.path.join(out, "raw", f"{day}.json.gz")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    body = json.dumps({"t": t_iso, "responses": raw}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.GzipFile(path, "wb", mtime=0) as f:   # mtime=0: 내용이 같으면 파일도 같게
        f.write(body)
    print(f"응답 원본 저장: {path} ({os.path.getsize(path) // 1024}KB)")


def looks_broken(out, cat, rows, now_key):
    """직전 수집의 상위 20개 중 아직 딜이 진행 중인(종료 전) 상품이 5개 이상 이번 100위 안에서 통째로 사라졌으면
    카카오 집계 이상으로 본다. (11/10 16시 집계에서 4개 카테고리 모두 상위 딜이 한꺼번에 빠졌다가 다음 수집에 돌아온 적이 있음)"""
    d = os.path.join(out, "monthly", cat)
    months = sorted(n for n in os.listdir(d) if n.endswith(".json")) if os.path.isdir(d) else []
    if not months:
        return False
    m = read_json(os.path.join(d, months[-1]), {})
    if not m.get("snaps") or "dealEnd" not in m.get("cols", []):
        return False
    cols = m["cols"]; pi = cols.index("productId"); ei = cols.index("dealEnd")
    now_ids = {r["productId"] for r in rows}
    gone = [r[pi] for r in m["snaps"][-1]["rows"][:20] if r[ei] and r[ei] > now_key and r[pi] not in now_ids]
    return len(gone) >= 5


# 집계 이상이면 5분, 10분, 15분 뒤에 다시 받는다 (그래도 이상하면 받은 그대로 저장하고 다음 정상 수집 때 채움)
RETRY_MIN = (5, 10, 15)


CODES_FILE = "category_codes.json"   # data/category_codes.json = {카테고리 key: 확인된 categoryType}


RANK_PAGE = "https://store.kakao.com/home/best?tab=contProduct&groupId={gid}&period=DAILY"


def page_codes(gid):
    """후보가 다 틀렸을 때: 톡딜 랭킹 페이지와 그 자바스크립트에서 카테고리 코드처럼 생긴 영문 대문자 값을 모은다.
    이미 아는 코드(BEAUTY, SPORT 등) 근처에 나오는 값을 앞에 둔다."""
    import re
    known = ("BEAUTY", "CHILD", "LIFE", "FASHION", "FOOD", "SPORT", "INTERIOR")

    def get(url):
        req = urllib.request.Request(url, headers={**HEADERS, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    html = get(RANK_PAGE.format(gid=gid))
    texts = [html]
    for src in re.findall(r'<script[^>]+src="([^"]+)"', html)[:40]:
        url = src if src.startswith("http") else "https://store.kakao.com" + (src if src.startswith("/") else "/" + src)
        try:
            texts.append(get(url))
        except Exception:  # noqa: BLE001
            pass
    near, other = [], []
    for t in texts:
        for m in re.finditer(r'["\']([A-Z][A-Z0-9_]{1,29})["\']', t):
            code = m.group(1)
            window = t[max(0, m.start() - 300):m.end() + 300]
            (near if sum(k in window for k in known) >= 2 else other).append(code)
    seen, out = set(known), []
    for code in near + other:
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out


def resolve_code(out, c, ref_ids, bad=None):
    """추가 카테고리의 카카오 categoryType 값을 찾는다. 저장된 값이 있으면 그대로 쓴다.
    없으면 candidates를 차례로 1번씩만 시도해서, 상품이 오고 그 목록이 다른 카테고리(전체 등)와 똑같지 않은 첫 값을 고른다.
    (모르는 값이면 카카오가 오류를 주거나 전체 랭킹을 그대로 돌려줄 수 있어서 둘 다 거른다)
    후보가 모두 틀리면 랭킹 페이지의 자바스크립트에서 코드처럼 생긴 값을 모아 이어서 시도한다.
    keywords가 있으면 세부 카테고리 이름에 그 단어가 든 상품이 3개 이상일 때만 인정한다."""
    # bad: 방금 실패한 코드. 주어지면 고정값·저장값을 건너뛰고 다시 찾는다 (카카오가 코드를 바꿨을 때 대비)
    if c.get("code") and not bad:   # 11/17 수집으로 확인한 값은 고정 (디지털/가전 ELECTRONIC은 브라우저 요청으로도 확인)
        return c["code"]
    if "candidates" not in c:
        return c["key"]
    path = os.path.join(out, CODES_FILE)
    codes = read_json(path, {})
    if codes.get(c["key"]) and codes[c["key"]] != bad:
        return codes[c["key"]]
    codes.pop(c["key"], None)
    used = {x["key"] for x in CATEGORIES if "candidates" not in x} | set(codes.values())
    used |= {x["code"] for x in CATEGORIES if x.get("code") and x["key"] != c["key"]}
    tried = {bad} if bad else set()

    def attempt(code):
        if code in tried or code in used:
            return False
        tried.add(code)
        try:
            d = fetch(code, 20, retries=1)
        except Exception:  # noqa: BLE001
            return False
        ps = d.get("products", [])
        ids = tuple(p.get("productId") for p in ps)
        if not ids or ids in ref_ids:
            print(f"{c['name']}: categoryType={code} 은 상품이 없거나 다른 카테고리와 같아서 제외")
            return False
        names = sorted({p.get("categoryName") for p in ps if p.get("categoryName")})
        if c.get("keywords"):
            hit = sum(1 for p in ps if any(k in (p.get("categoryName") or "") for k in c["keywords"]))
            if hit < 3:
                print(f"{c['name']}: categoryType={code} 은 {c['name']} 상품이 아니라서 제외 (예: {', '.join(names[:6])})")
                return False
        print(f"{c['name']}: categoryType={code} 확인 (세부 카테고리 예: {', '.join(names[:8])})")
        codes[c["key"]] = code
        write_json(path, codes)
        return True

    for code in c["candidates"] + [c["groupId"]]:
        if attempt(code):
            return code
    try:
        extra = page_codes(c["groupId"])
    except Exception as e:  # noqa: BLE001
        extra = []
        print(f"::warning::{c['name']}: 랭킹 페이지에서 코드 후보를 못 가져옴: {e}")
    print(f"{c['name']}: 후보가 모두 틀려서 랭킹 페이지에서 찾은 값 {len(extra)}개를 시도 (앞쪽: {', '.join(extra[:15])})")
    for code in extra[:80]:
        if attempt(code):
            return code
    raise RuntimeError(f"categoryType 값을 찾지 못함 (후보 {len(c['candidates'])}개 + 페이지에서 찾은 값 {min(len(extra), 80)}개 시도)")


# 이번 실행에서 카테고리별로 받기 실패한 이유 (수집 이상 메일에 그대로 넣음)
FETCH_ERRORS = {}


def fetch_all(targets, size, out="data"):
    raw = {}
    FETCH_ERRORS.clear()
    # 추가 카테고리 코드 확인용: 이미 받은 카테고리들의 상위 20개 목록 (같으면 엉뚱한 값으로 판단)
    ref_ids = set()
    for c in targets:
        try:
            code = resolve_code(out, c, ref_ids)
            try:
                raw[c["key"]] = fetch(code, size)
                if not raw[c["key"]].get("products") and "candidates" in c:
                    raise RuntimeError("상품 0개")
            except Exception as e:  # noqa: BLE001
                if "candidates" not in c:
                    raise
                # 고정 코드가 안 되면 자동 탐색으로 다시 찾는다 (찾으면 category_codes.json에 저장되어 다음부터 그 값 사용)
                print(f"::warning::{c['name']}: categoryType={code} 실패({e}). 코드를 다시 찾습니다")
                code = resolve_code(out, c, ref_ids, bad=code)
                raw[c["key"]] = fetch(code, size)
            ref_ids.add(tuple(p.get("productId") for p in raw[c["key"]].get("products", [])[:20]))
        except Exception as e:  # noqa: BLE001
            FETCH_ERRORS[c["key"]] = str(e)
            print(f"::warning::{c['name']} 받기 실패: {e}")
            # 처음 두 카테고리가 재시도까지 모두 실패하면 카카오 서버에 닿지 않는 상태로 보고 나머지는 시도하지 않는다
            # (카테고리마다 몇 분씩 재시도하다 실행 제한 시간 50분을 넘기지 않도록)
            if not raw and len(FETCH_ERRORS) >= 2:
                for rest in targets:
                    FETCH_ERRORS.setdefault(rest["key"], f"카카오 서버 응답 없음으로 건너뜀 (앞 카테고리 오류: {e})")
                print("::warning::카카오 서버에 연결되지 않아 나머지 카테고리는 건너뜀")
                break
    return raw


def broken_cats(out, targets, raw):
    now_key = datetime.now(KST).strftime("%Y%m%d%H%M%S")
    return [c["name"] for c in targets if c["key"] in raw and
            looks_broken(out, c["key"], [pick(p)[0] for p in raw[c["key"]].get("products", [])], now_key)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--size", type=int, default=100)
    ap.add_argument("--out", default="data")
    ap.add_argument("--cat", action="append", help="특정 카테고리만 (예: CHILD)")
    # 임시: 갱신 시점 테스트용으로 실시간(HOURLY) 전체 랭킹도 data/test_hourly/에 따로 저장 (대시보드에는 안 나옴)
    ap.add_argument("--hourly-test", action="store_true")
    # 정기 수집용: 수집 시각 창 밖이거나, 그 슬롯이 이미 저장돼 있으면(본 수집이 끝난 뒤의 백업 등) 저장하지 않는다
    ap.add_argument("--skip-if-saved", action="store_true")
    # 23시 수집이 아니어도 응답 원본을 저장 (수동 테스트용)
    ap.add_argument("--raw", action="store_true")
    # 수집 결과 요약(카테고리별 상품 수, 빈 값 수, 실패 이유)을 이 파일에 저장 -> scripts/check_health.py가 읽어서 이상하면 메일 발송
    ap.add_argument("--report")
    args = ap.parse_args()
    report = {"saved": False, "categories": {}}

    def write_report(**kw):
        if args.report:
            report.update(kw)
            write_json(args.report, report)

    targets = [c for c in CATEGORIES if not args.cat or c["key"] in args.cat]
    if args.skip_if_saved:
        now = datetime.now(KST)
        slot = slot_of(now)
        if not slot:
            print(f"{now:%m/%d %H:%M}은 정해진 수집 시각이 아니라 건너뜀 (늦게 시작된 예약 실행)")
            write_report(skipped="수집 시각 아님")
            return
        d = os.path.join(args.out, "monthly", targets[0]["key"])
        months = sorted(n for n in os.listdir(d) if n.endswith(".json")) if os.path.isdir(d) else []
        snaps = read_json(os.path.join(d, months[-1]), {}).get("snaps", []) if months else []
        if any(slot_of(datetime.fromisoformat(x["t"])) == slot for x in snaps[-3:]):
            print(f"{slot[0]} {slot[1]}시 수집은 이미 저장되어 있어 건너뜀")
            write_report(skipped="이미 저장됨")
            return
        # 카카오가 아직 그 시각 집계를 반영하기 전이면(예: 9시 슬롯인데 집계가 8시) 저장하지 않고 다음 실행(백업)에 맡긴다
        want = slot[0].replace("-", "") + f"{slot[1]:02d}"
        # 재시도 실행은 그 시각보다 늦은 집계도 받는다 (놓친 수집을 조금 늦은 집계로라도 채운다)
        catchup = is_catchup(now, slot)
        if catchup:
            print(f"{slot[0]} {slot[1]}시 수집이 아직 저장되지 않아 다시 시도합니다 (재시도 수집)")

        # 그 시간의 마지막 시도(재시도 마감 20분 전 이후: 16시 17:20, 9시 12:50, 18시 20:50, 23시 05:50)인데도
        # 카카오 집계가 아직 이전 시각이면, 비워 두지 않고 그 이전 시각 집계로 저장한다 (12/10 16시가 이렇게 빔)
        day = datetime.strptime(slot[0], "%Y-%m-%d").replace(tzinfo=KST)
        last_try = now >= slot_window(day, slot[1])[2] - timedelta(minutes=20)

        def agg_ok(a):
            if last_try and a:
                return True
            return a[:10] >= want if catchup else a.startswith(want)
        try:
            agg = str(fetch(targets[0]["key"], 1).get("aggregatedAt") or "")
        except Exception as e:  # noqa: BLE001
            # 집계 시각 확인 요청 하나가 실패해도 멈추지 않는다. 전체를 받아 본 뒤 받은 데이터의 집계 시각으로 확인한다
            print(f"::warning::집계 시각 확인 실패({e}). 전체를 받아 보고 확인합니다")
            agg = None
        if agg is not None and not agg_ok(agg):
            print(f"집계 {agg}가 {slot[0]} {slot[1]}시 기준이 아니라 건너뜀")
            write_report(skipped="카카오 집계 반영 전")
            return
    failed = []
    mx_cache = {}
    # 먼저 전부 받아 두고, 카카오 집계가 이상해 보이면(진행 중인 상위 딜이 대거 사라짐) 5·10·15분 뒤에 다시 받는다
    raw = fetch_all(targets, args.size, args.out)
    if args.skip_if_saved and agg is None:
        got = next((raw[c["key"]] for c in targets if c["key"] in raw), None)
        if got is None:
            write_report(error="카카오 서버 응답 없음")
            sys.exit("카카오 서버에 연결하지 못해 이번 수집은 저장하지 못함 (모든 카테고리 받기 실패). "
                     "다음 예약 수집(백업 포함)에서 다시 시도합니다")
        agg = str(got.get("aggregatedAt") or "")
        if not agg_ok(agg):
            print(f"집계 {agg}가 {slot[0]} {slot[1]}시 기준이 아니라 건너뜀")
            write_report(skipped="카카오 집계 반영 전")
            return
    anomaly = False
    if args.skip_if_saved:
        broken = broken_cats(args.out, targets, raw)
        for wait in RETRY_MIN:
            if not broken:
                break
            print(f"::warning::{', '.join(broken)}: 진행 중인 상위 딜이 5개 이상 랭킹에서 사라짐. {wait}분 뒤 다시 받음")
            time.sleep(wait * 60)
            raw = fetch_all(targets, args.size, args.out)
            broken = broken_cats(args.out, targets, raw)
        if broken:
            anomaly = True
            print(f"::warning::{', '.join(broken)}: 다시 받아도 집계 이상. 받은 그대로 저장하고 다음 정상 수집 때 빠진 상품을 채움")
    t_iso = datetime.now(KST).isoformat(timespec="seconds")
    for c in targets:
        info = report["categories"][c["key"]] = {"name": c["name"], "count": 0}
        try:
            if c["key"] not in raw:
                raise RuntimeError(FETCH_ERRORS.get(c["key"]) or "응답 없음")
            data = raw[c["key"]]
            picked = [pick(p) for p in data.get("products", [])]
            if not picked:
                raise RuntimeError("상품이 0개 (API 응답 형식이 바뀌었을 수 있음)")
            rows = [r for r, _ in picked]
            metas = {str(r["productId"]): m for r, m in picked}
            info["count"] = len(rows)
            # 핵심 값(상품명, 가격, 순위)이 빈 상품 수
            info["missing"] = {"name": sum(1 for _, m in picked if not m.get("name")),
                               "price": sum(1 for r in rows if r.get("price") is None),
                               "rank": sum(1 for r in rows if r.get("rank") is None)}
            filled = fill_max_benefit(rows, mx_cache)
            save_snapshot(args.out, c["key"], t_iso, data.get("aggregatedAt"), rows, metas, anomaly)
            # 최대혜택가가 끝내 비면 대시보드는 그 행의 추정매출을 톡딜가로 계산하고 * 표시를 한다 (수집은 계속)
            no_mx = sum(1 for r in rows if r.get("ordering") is not None and r.get("maxBenefitPrice") is None)
            print(f"{c['name']}: {len(rows)}개 (집계 {data.get('aggregatedAt')}, 최대혜택가 보충 {filled}개"
                  + (f", 최대혜택가 없음 {no_mx}개(추정매출은 톡딜가로)" if no_mx else "") + ")")
        except Exception as e:  # noqa: BLE001
            failed.append(c["key"])
            info["error"] = str(e)
            print(f"::warning::{c['name']} 실패: {e}")
    late = None
    if args.skip_if_saved and agg and agg[:10] < want:
        late = agg
        print(f"::warning::{slot[1]}시 집계가 마지막 시도까지 반영되지 않아 카카오 {agg[8:10]}시 집계로 저장함")
    write_report(saved=True, t=t_iso, anomaly=anomaly, agg_late=late)
    rebuild_index(args.out)
    save_raw(args.out, t_iso, raw, args.raw)
    if args.hourly_test:
        try:
            data = fetch("ALL", args.size, period="HOURLY")
            picked = [pick(p) for p in data.get("products", [])]
            save_snapshot(os.path.join(args.out, "test_hourly"), "ALL", t_iso, data.get("aggregatedAt"),
                          [r for r, _ in picked], {str(r["productId"]): m for r, m in picked})
            print(f"실시간 전체(테스트): {len(picked)}개 (집계 {data.get('aggregatedAt')})")
        except Exception as e:  # noqa: BLE001
            print(f"::warning::실시간 전체(테스트) 실패: {e}")
    if len(failed) == len(targets):
        sys.exit("모든 카테고리 수집 실패")


if __name__ == "__main__":
    main()
