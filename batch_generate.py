"""4시간 주기(00, 04, 08, 12, 16, 20시 KST)로 자동 실행되는 경제 뉴스레터 배치 생성기
- 00시(또는 날짜 변경 시): 'today', 'yesterday', 'week' 전체 갱신
- 그 외 4시간 주기: 'today' 집중 갱신 (+ 기존 yesterday/week 데이터가 오염·누락된 경우 자동 복구)
"""
import html as _html
import json
import os
import re
import sys
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

KST = timezone(timedelta(hours=9))

from pipeline import (
    _dynamic_cluster_keywords,
    build_newsletter_md,
    extract_dual_keywords,
    fetch_domestic_pool,
    fetch_global_pool,
    fetch_news,
    fetch_search_queries,
    generate_manuscripts_batch,
)

# .env 로드
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(ENV_PATH, override=True)

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_data.json")

_WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]

_BAD_MARKERS = (
    "수집된 기사가 없어",
    "데이터가 존재하지 않아",
    "확인 불가",
    "추가적인 데이터 확보",
    "기본 개념과",
    "기준금리의 정의와",
    "시세 확인법과 전자계약",
    "핵심 보도 종합",
    "관련 보도가 잇따르며 시장 참여자들의 관심이 집중되고 있다",
)


def _format_date(d: datetime) -> str:
    return f"{d.year}년 {d.month}월 {d.day}일 ({_WEEKDAYS[d.weekday()]})"


def _is_valid_period_data(period_data: dict) -> bool:
    """해당 기간의 뉴스레터 데이터가 실제 뉴스 기사 기반으로 정상 생성되었는지 품질 검증."""
    if not isinstance(period_data, dict):
        return False
    if period_data.get("generation_mode") != "gemini":
        return False
    md = period_data.get("newsletter_md") or ""
    if not md or any(marker in md for marker in _BAD_MARKERS):
        return False
    news_map = period_data.get("news") or {}
    if not isinstance(news_map, dict):
        return False
    total_articles = sum(len(v) for v in news_map.values() if isinstance(v, list))
    return total_articles >= 6


def _build_article_based_fallback(kw: str, arts: list[dict]) -> dict:
    """Gemini 쿼터 초과 등 호출 실패 시에도 상식 창작이 아닌 실제 수집된 기사 제목들로만 요약 구성."""
    facts = []
    for a in arts[:5]:
        clean_t = re.sub(r"\s+-\s+[^-]+$", "", a.get("title", "")).strip()
        if clean_t:
            facts.append(clean_t)
    if not facts:
        facts = [f"{kw} 관련 주요 시장 지표 변동 및 후속 논의 진행"]

    first_title = re.sub(r"\s+-\s+[^-]+$", "", arts[0]["title"]).strip() if arts else kw
    short_headline = first_title[:24] if len(first_title) <= 24 else f"{kw} 핵심 보도 종합"

    return {
        "headline": short_headline,
        "facts": facts,
        "watch": [
            f"{kw} 관련 후속 보도 및 시장 수급 추이",
            "주요 거시경제 지표 및 당국 정책 발표 여부",
        ],
        "qna": [
            {
                "q": f"이번 '{kw}' 이슈가 시장에서 부각된 핵심 배경은 무엇인가?",
                "a": f"최근 주요 언론에서 '{first_title}' 등 관련 보도가 잇따르며 시장 참여자들의 관심이 집중되고 있다.",
            },
            {
                "q": f"'{kw}' 흐름이 개인 투자자와 가계 경제에 미치는 영향은 무엇인가?",
                "a": "관련 산업군 주가와 환율, 시중 금리 및 체감 경기에 직간접적인 변동 요인으로 작용할 수 있어 면밀한 관찰이 필요하다.",
            },
            {
                "q": "향후 시장 대응에 있어 어떤 점을 중점적으로 확인해야 하는가?",
                "a": "단기적인 뉴스 헤드라인에 일희일비하기보다 실제 발표되는 기업 실적과 공식 경제 지표를 함께 점검하는 신중한 접근이 요구된다.",
            },
        ],
    }


def process_period(
    label_name: str,
    start_dt: datetime,
    end_dt: datetime,
    api_key: str,
    top_n: int = 3,
    country: str = "KR",
):
    print(f"\n==========================================")
    print(f"[{label_name}] 처리 시작: {start_dt:%Y-%m-%d} ~ {end_dt:%Y-%m-%d}")
    print(f"==========================================")

    if start_dt.date() == end_dt.date():
        period_label = _format_date(start_dt)
    else:
        span = (end_dt.date() - start_dt.date()).days + 1
        period_label = f"{_format_date(start_dt)} ~ {_format_date(end_dt)} ({span}일간)"

    # 1~2단계: 실시간 국내/해외 기사 풀 수집 및 이슈 클러스터링 (사전 고정 키워드 없음)
    print("1~2단계: 국내 및 해외 기사 풀 수집 & 실시간 핫이슈 키워드 추출 중...")
    dom_kws, gl_kws, info = extract_dual_keywords(
        n_domestic=top_n,
        n_global=top_n,
        start=start_dt,
        end=end_dt,
        api_key=api_key,
    )

    dom_pool = fetch_domestic_pool(start_dt, end_dt)
    gl_pool = fetch_global_pool(start_dt, end_dt)

    if not dom_kws:
        dom_kws = _dynamic_cluster_keywords([a["title"] for a in dom_pool], topn=top_n)
    if not gl_kws:
        gl_kws = _dynamic_cluster_keywords([a["title"] for a in gl_pool], topn=top_n)

    print(f"-> [국내] 키워드: {dom_kws} (수집 기사 풀: {len(dom_pool)}건)")
    print(f"-> [해외] 키워드: {gl_kws} (수집 기사 풀: {len(gl_pool)}건 / 방식: {info.get('method')})")

    all_kws = dom_kws + gl_kws

    # 3단계: 키워드별 기사 매칭 + 추가 RSS 수집 및 시사 연관 검색어 수집
    print(f"3~4단계: 키워드별 뉴스 기사 및 연관 검색어 수집 중 (총 {len(all_kws)}개)...")
    news = {}
    queries = {}
    entries = []
    for kw in all_kws:
        arts = fetch_news(kw, country, start_dt, end_dt, limit=6)
        # 만약 특정 키워드에 매칭된 기사가 0건이면 해당 섹션 기사 풀 상위 기사로 보완
        if not arts:
            target_pool = dom_pool if kw in dom_kws else gl_pool
            arts = [
                {
                    "title": a["title"],
                    "link": a.get("link", ""),
                    "source": a.get("source", ""),
                    "published": a.get("published", ""),
                    "snippet": a.get("snippet", ""),
                }
                for a in target_pool[:5]
            ]
        news[kw] = arts
        queries[kw] = fetch_search_queries(kw, country, max_items=8) if len(arts) >= 2 else []
        print(f"  - '{kw}': 기사 {len(news[kw])}건, 연관 검색어 {len(queries[kw])}건")
        entries.append({
            "keyword": kw,
            "articles": news[kw],
            "queries": queries[kw],
        })

    # 4~5단계: Gemini 뉴스레터 원고 일괄 생성
    print("5단계: Gemini 뉴스레터 원고 일괄 생성 중...")
    results = {}
    if api_key and entries:
        try:
            results = generate_manuscripts_batch(entries, start_dt, end_dt, api_key)
            print("-> Gemini 뉴스레터 생성 완료")
        except Exception as e:
            print(f"-> Gemini 호출 실패 ({e}). 실제 수집 기사 기반 요약으로 폴백합니다.")
            traceback.print_exc()

    # 결과 검증 및 실제 기사 기반 폴백 보정
    fallback_count = 0
    for kw in all_kws:
        is_bad = False
        if kw not in results or "error" in results[kw]:
            is_bad = True
        else:
            facts = results[kw].get("facts", [])
            facts_text = " ".join(facts)
            headline_text = results[kw].get("headline", "")
            if any(marker in facts_text or marker in headline_text for marker in _BAD_MARKERS):
                is_bad = True

        if is_bad:
            fallback_count += 1
            results[kw] = _build_article_based_fallback(kw, news.get(kw, []))

    dom_items = [(kw, results[kw], news[kw]) for kw in dom_kws]
    gl_items = [(kw, results[kw], news[kw]) for kw in gl_kws]
    newsletter_md = build_newsletter_md(dom_items, gl_items, start_dt, end_dt, datetime.now(KST).replace(tzinfo=None))

    gen_mode = "fallback" if fallback_count > 0 else info.get("mode", "fallback")

    return {
        "period_label": period_label,
        "start_date": f"{start_dt:%Y-%m-%d}",
        "end_date": f"{end_dt:%Y-%m-%d}",
        "domestic": {
            "keywords": dom_kws,
            "results": {kw: results[kw] for kw in dom_kws},
            "news": {kw: news[kw] for kw in dom_kws},
            "queries": {kw: queries[kw] for kw in dom_kws},
        },
        "global": {
            "keywords": gl_kws,
            "results": {kw: results[kw] for kw in gl_kws},
            "news": {kw: news[kw] for kw in gl_kws},
            "queries": {kw: queries[kw] for kw in gl_kws},
        },
        "keywords": all_kws,
        "results": results,
        "news": news,
        "queries": queries,
        "newsletter_md": newsletter_md,
        "generation_mode": gen_mode,
    }


def run_batch(only=None):
    """only: None(스마트 자동 판단) 또는 ['today', 'yesterday', 'week'] 중 일부만 재생성"""
    api_key = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
    now = datetime.now(KST).replace(tzinfo=None)
    today_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_dt = today_dt - timedelta(days=1)
    week_start_dt = yesterday_dt - timedelta(days=6)  # 어제 기준 과거 7일간 (yesterday_dt - 6일 ~ yesterday_dt)

    output = {}
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                output = json.load(f)
        except Exception:
            output = {}

    if only:
        if "all" in only:
            targets = ["today", "yesterday", "week"]
        else:
            targets = only
    else:
        # 스마트 4시간 주기 자동 판단 + 오염 데이터 자동 복구(Self-Healing):
        # 1. 00시대 실행이거나, 날짜가 바뀌어 어제 날짜가 일치하지 않는 경우 -> 전체 갱신
        # 2. 그 외 시간(04, 08, 12, 16, 20시) -> 기본적으로 'today'만 갱신하되,
        #    기존 'yesterday'나 'week' 데이터가 기사 누락/오염 상태라면 자동 감지하여 함께 복구!
        prev_yesterday = output.get("yesterday", {}).get("start_date")
        expected_yesterday = f"{yesterday_dt:%Y-%m-%d}"
        has_all_keys = all(k in output for k in ["today", "yesterday", "week"])
        is_midnight_slot = (now.hour == 0)

        if not has_all_keys or prev_yesterday != expected_yesterday or is_midnight_slot:
            reason = (
                "자정 00시 정기 풀 갱신"
                if is_midnight_slot
                else f"새 날짜/초기 상태 감지(기존: {prev_yesterday} -> 현재: {expected_yesterday})"
            )
            print(f"[스마트 주기] {reason} -> 전체(today, yesterday, week) 갱신")
            targets = ["today", "yesterday", "week"]
        else:
            targets = ["today"]
            if not _is_valid_period_data(output.get("yesterday")):
                print("[자동 복구] 'yesterday' 데이터의 기사 누락/품질 이상 감지 -> 갱신 대상에 추가")
                targets.append("yesterday")
            if not _is_valid_period_data(output.get("week")) or output.get("week", {}).get("end_date") != expected_yesterday:
                print("[자동 복구] 'week' 데이터의 기간 불일치 또는 품질 이상 감지 -> 갱신 대상에 추가")
                targets.append("week")
            print(f"[스마트 주기] 당일 4시간 간격 갱신 (현재 시각: {now.hour}시) -> 대상: {targets}")

    print("=== [경제 뉴스 AI 배치 생성 시작] ===")
    print(f"실행 시각: {now.strftime('%Y-%m-%d %H:%M:%S')} (API Key 유효: {bool(api_key)}) / 대상: {targets}")

    period_configs = {
        "today": ("오늘", today_dt, today_dt),
        "yesterday": ("어제", yesterday_dt, yesterday_dt),
        "week": ("지난 일주일", week_start_dt, yesterday_dt),
    }

    for key in targets:
        if key not in period_configs:
            continue
        label_name, s_dt, e_dt = period_configs[key]
        new_data = process_period(label_name, s_dt, e_dt, api_key)

        # 품질 게이트(Quality Gate): 만약 네트워크 완전 단절로 새 데이터에 기사가 0건인데
        # 기존에 유효한 데이터가 있었다면 덮어쓰지 않고 기존 정상 데이터를 보호
        new_articles_cnt = sum(len(v) for v in new_data.get("news", {}).values())
        if new_articles_cnt == 0 and _is_valid_period_data(output.get(key)):
            print(f"[품질 게이트] '{key}' 신규 수집 기사가 0건이므로 기존 정상 데이터를 유지합니다.")
            continue

        output[key] = new_data

    print("\n6단계: 글로벌 핵심 시장 지표 스냅샷 수집 중...")
    snapshot = _fetch_market_snapshot(now)
    if snapshot.get("items"):
        output["market_snapshot"] = snapshot
        print(f"-> 시장 지표 {len(snapshot['items'])}개 수집 완료")

    cal_updated_date = str(output.get("macro_calendar", {}).get("updatedAt", ""))[:10]
    if now.hour == 0 or not output.get("macro_calendar") or cal_updated_date != f"{now:%Y-%m-%d}":
        print("\n7단계: 과거 7일 + 미래 1개월 핵심 경제 캘린더 갱신 중...")
        cal = _fetch_macro_calendar(now)
        if cal.get("events"):
            output["macro_calendar"] = cal
            print(f"-> 경제 일정 {len(cal['events'])}건 갱신 완료")

    print("\n8단계: Kalshi FOMC 예측 확률 · 거시 보조 지표 · 기간별 투자 전략 점검 중...")
    _update_macro_strategy(output, now, api_key)

    output["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S KST")

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    _sync_static_seo_files(output, now)

    print(f"\n==========================================")
    print(f"[OK] 배치 완료: {DATA_PATH} 저장 성공!")
    print(f"==========================================")


def _fetch_market_snapshot(now: datetime) -> dict:
    """Yahoo Finance 공개 차트 API에서 1년치 일봉 + 현재가 스냅샷 수집(4시간 백업 & 차트용)."""
    specs = [
        ("kospi", "^KS11", "코스피", "", 2),
        ("kosdaq", "^KQ11", "코스닥", "", 2),
        ("nasdaq", "^IXIC", "나스닥", "", 2),
        ("sp500", "^GSPC", "S&P 500", "", 2),
        ("usdkrw", "KRW=X", "원/달러", "원", 1),
        ("us10y", "^TNX", "미 국채 10년", "%", 2),
        ("vix", "^VIX", "VIX 공포지수", "", 2),
        ("btc", "BTC-USD", "비트코인", "$", 0),
    ]
    items = {}
    for key, symbol, label, unit, decimals in specs:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1y&interval=1d"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ZippyMarket/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            result_obj = data["chart"]["result"][0]
            meta = result_obj["meta"]
            price = float(meta["regularMarketPrice"])

            timestamps = result_obj.get("timestamp") or []
            raw_closes = ((result_obj.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            gmtoff = int(meta.get("gmtoffset") or 0)

            def _local_day(sec: int) -> str:
                return datetime.fromtimestamp(sec + gmtoff, tz=timezone.utc).strftime("%Y-%m-%d")

            valid_bars = []
            for i, c in enumerate(raw_closes):
                if isinstance(c, (int, float)) and i < len(timestamps):
                    valid_bars.append((timestamps[i], _local_day(int(timestamps[i])), round(float(c), max(2, decimals))))

            prev = float(meta.get("previousClose") or meta.get("chartPreviousClose") or price)
            if len(valid_bars) >= 2:
                mkt_day = _local_day(int(meta.get("regularMarketTime") or valid_bars[-1][0]))
                last_day = valid_bars[-1][1]
                prev = valid_bars[-2][2] if last_day == mkt_day else valid_bars[-1][2]

            # 날짜별 중복 제거 후 [YY-MM-DD, 종가] 컴팩트 배열 저장
            hist_map = {}
            for _, d_str, c_val in valid_bars:
                hist_map[d_str[2:]] = c_val
            history = [[d, v] for d, v in hist_map.items()]

            chg = price - prev
            chg_pct = (chg / prev * 100.0) if prev > 0 else 0.0
            items[key] = {
                "key": key,
                "label": label,
                "symbol": symbol,
                "unit": unit,
                "decimals": decimals,
                "price": price,
                "prevClose": prev,
                "change": chg,
                "changePct": chg_pct,
                "high52w": meta.get("fiftyTwoWeekHigh"),
                "low52w": meta.get("fiftyTwoWeekLow"),
                "history": history,
            }
        except Exception:
            continue
    return {
        "updatedAt": now.isoformat(),
        "source": "github-4h-snapshot",
        "items": items,
    }


def _fetch_macro_calendar(now: datetime) -> dict:
    """과거 7일 + 미래 31일 핵심 거시경제 일정 수집 (실제 피드 + 공식 확정 일정 병합)."""
    past_start = (now - timedelta(days=7)).date()
    future_end = (now + timedelta(days=31)).date()

    country_map = {
        "USD": "🇺🇸 미국",
        "JPY": "🇯🇵 일본",
        "EUR": "🇪🇺 유로존",
        "CNY": "🇨🇳 중국",
        "GBP": "🇬🇧 영국",
    }

    title_rules = [
        ("Core PCE", "미국 근원 개인소비지출(Core PCE) 물가지수", "연준이 가장 중시하는 물가 지표. 예상 상회 시 금리↑·기술주↓ 주의"),
        ("PCE Price", "미국 개인소비지출(PCE) 물가지수", "소비·물가 흐름 동시 점검. 예상 하회 시 금리안정·증시 우호"),
        ("Non-Farm", "미국 비농업부문 고용자 수 (NFP)", "고용 과열 시 금리인하 지연 우려(나스닥↓), 둔화 시 증시 우호"),
        ("Unemployment Rate", "미국 실업률", "고용시장 냉각 여부를 가늠하는 핵심 지표"),
        ("CPI", "소비자물가지수 (CPI)", "인플레이션 둔화 여부에 따라 채권금리·환율·증시 즉각 변동"),
        ("PPI", "생산자물가지수 (PPI)", "소비자물가 선행 지표. 예상 상회 시 인플레 경계감 확대"),
        ("GDP", "국내총생산 (GDP) 성장률", "경기 침체 vs 연착륙 여부를 판단하는 핵심 성장 지표"),
        ("Federal Funds Rate", "미 연준 FOMC 기준금리 결정", "기준금리 결정 및 점도표·파월 의장 발언이 글로벌 자산시장 분수령"),
        ("FOMC", "미 연준 FOMC 회의록·성명", "연준 위원들의 금리 인하/긴축 스탠스 확인"),
        ("Retail Sales", "미국 소매판매", "미국 내수 소비 탄탄함 측정. 급감 시 경기침체 우려 부각"),
        ("ISM Manufacturing", "미국 ISM 제조업 PMI", "기준선 50 상회 시 제조업 경기 확장, 하회 시 위축 신호"),
        ("ISM Services", "미국 ISM 서비스업 PMI", "미국 경제의 70%를 차지하는 서비스업 경기 체력 지표"),
        ("BOJ", "일본은행(BOJ) 통화정책 결정", "일본 금리 인상 시사 시 엔캐리 청산 경계로 글로벌 변동성 확대"),
        ("ECB", "유럽중앙은행(ECB) 기준금리 결정", "유로존 통화정책 및 달러 인덱스 방향성에 영향"),
    ]

    def _translate_and_guide(raw_title: str) -> tuple[str, str]:
        for key, ko_title, guide in title_rules:
            if key.lower() in raw_title.lower():
                return ko_title, guide
        return raw_title, "주요 거시경제 지표 발표에 따른 금리·환율 단기 변동성 유의"

    events_by_key: dict[tuple[str, str], dict] = {}

    # 1. 무료 공개 경제 캘린더 JSON (이번 주 + 다음 주)
    for feed_url in (
        "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
    ):
        try:
            req = urllib.request.Request(feed_url, headers={"User-Agent": "Mozilla/5.0 (ZippyCalendar/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            if not isinstance(rows, list):
                continue
            for r in rows:
                if r.get("impact") != "High":
                    continue
                ctry = str(r.get("country", "")).upper()
                if ctry not in ("USD", "JPY", "EUR", "CNY"):
                    continue
                raw_dt = str(r.get("date", "")).strip()
                if not raw_dt:
                    continue
                try:
                    dt_kst = datetime.fromisoformat(raw_dt).astimezone(KST)
                except Exception:
                    continue
                ev_date = dt_kst.date()
                if not (past_start <= ev_date <= future_end):
                    continue
                raw_title = str(r.get("title", "")).strip()
                ko_title, guide = _translate_and_guide(raw_title)
                date_str = f"{ev_date:%Y-%m-%d}"
                dedup_key = (date_str, ko_title[:12])
                events_by_key[dedup_key] = {
                    "date": date_str,
                    "timeKst": f"{dt_kst:%H:%M}",
                    "region": country_map.get(ctry, ctry),
                    "title": ko_title,
                    "rawTitle": raw_title,
                    "importance": "최상",
                    "forecast": str(r.get("forecast") or "").strip(),
                    "previous": str(r.get("previous") or "").strip(),
                    "actual": str(r.get("actual") or "").strip(),
                    "guide": guide,
                    "source": "live-feed",
                }
        except Exception:
            continue

    # 1-2. 한국·미국·일본(KR, US, JP) 핵심 거시 지표 자동 수집 (TradingView 공개 경제 캘린더 API — 영구 자동화)
    tv_rules = {
        "KR": [
            ("Interest Rate Decision", "한국은행 금융통화위원회 (기준금리 결정)", "최상", "한은 기준금리 결정. 원/달러 환율 레벨과 내수 경기 부양 간 균형점 확인", False),
            ("GDP Growth", "한국 국내총생산 (GDP) 성장률", "최상", "국내 경기 확장/둔화 확인. 예상 상회 시 코스피·원화 강세 우호", False),
            ("Inflation Rate YoY", "한국 소비자물가지수 (CPI · 전년비)", "최상", "국내 인플레이션 둔화 여부에 따라 한은 금리 인하/동결 기대감 좌우", False),
            ("Exports YoY", "한국 월간 수출 동향 (전년비)", "상", "반도체·자동차 등 주력 수출 경기 체력 가늠자. 코스피 실적 기대와 직결", False),
            ("Unemployment Rate", "한국 실업률", "상", "국내 고용시장 안정 여부 확인", False),
        ],
        "US": [
            ("Interest Rate", "미 연준 FOMC 기준금리 결정", "최상", "연준 기준금리 결정 및 성명서·파월 기자회견이 글로벌 자산시장 분수령", True),
            ("Non Farm Payrolls", "미국 비농업부문 고용자 수 (NFP)", "최상", "고용 과열 시 금리인상/동결 경계(나스닥↓), 둔화 시 금리안정·증시 우호", True),
            ("Inflation Rate YoY", "미국 소비자물가지수 (CPI · 전년비)", "최상", "인플레이션 둔화 여부에 따라 채권금리·환율·증시 즉각 변동", True),
            ("Core PCE Price Index MoM", "미국 근원 PCE 물가지수 (전월비)", "최상", "연준이 가장 중시하는 물가 지표. 예상 상회 시 금리↑·기술주↓ 주의", True),
            ("GDP Growth", "미국 국내총생산 (GDP) 성장률", "최상", "미국 경기 침체 vs 연착륙 여부를 가늠하는 핵심 성장 지표", True),
        ],
        "JP": [
            ("Interest Rate Decision", "일본은행(BOJ) 금융정책결정회의", "상", "일본 금리 인상 시사 시 엔캐리 청산 경계로 글로벌 단기 변동성 확대", True),
        ],
    }
    tv_region_map = {"KR": "🇰🇷 한국", "US": "🇺🇸 미국", "JP": "🇯🇵 일본"}
    try:
        tv_from = f"{past_start:%Y-%m-%d}T00:00:00.000Z"
        tv_to = f"{future_end:%Y-%m-%d}T23:59:59.000Z"
        tv_url = f"https://economic-calendar.tradingview.com/events?from={tv_from}&to={tv_to}&countries=KR,US,JP"
        tv_req = urllib.request.Request(
            tv_url,
            headers={
                "User-Agent": "Mozilla/5.0 (ZippyCalendar/1.0)",
                "Origin": "https://www.tradingview.com",
                "Referer": "https://www.tradingview.com/",
            },
        )
        with urllib.request.urlopen(tv_req, timeout=8) as resp:
            tv_data = json.loads(resp.read().decode("utf-8"))
        for r in (tv_data.get("result") or []):
            ctry = str(r.get("country") or "").upper()
            if ctry not in tv_rules:
                continue
            raw_title = str(r.get("title") or "").strip()
            matched = None
            for pat, ko_title, imp, guide, exact_or_high in tv_rules[ctry]:
                if pat == "Interest Rate":
                    if raw_title == "Interest Rate" and int(r.get("importance") or 0) >= 1:
                        matched = (ko_title, imp, guide)
                        break
                elif pat.lower() in raw_title.lower():
                    if exact_or_high and int(r.get("importance") or 0) < 0:
                        continue
                    matched = (ko_title, imp, guide)
                    break
            if not matched:
                continue
            ko_title, imp, guide = matched
            raw_dt = str(r.get("date") or "").strip()
            if not raw_dt:
                continue
            try:
                dt_kst = datetime.fromisoformat(raw_dt.replace("Z", "+00:00")).astimezone(KST)
            except Exception:
                continue
            ev_date = dt_kst.date()
            if not (past_start <= ev_date <= future_end):
                continue
            date_str = f"{ev_date:%Y-%m-%d}"
            dedup_key = (date_str, ko_title[:12])
            unit_s = str(r.get("unit") or "").strip()
            def _fmt_tv_val(v):
                if v is None or v == "":
                    return ""
                return f"{v}{unit_s}"
            events_by_key[dedup_key] = {
                "date": date_str,
                "timeKst": f"{dt_kst:%H:%M}",
                "region": tv_region_map.get(ctry, ctry),
                "title": ko_title,
                "rawTitle": raw_title,
                "importance": imp,
                "forecast": _fmt_tv_val(r.get("forecast")),
                "previous": _fmt_tv_val(r.get("previous")),
                "actual": _fmt_tv_val(r.get("actual")),
                "guide": guide,
                "source": f"live-feed-{ctry.lower()}",
            }
    except Exception as e:
        print(f"[경고] 글로벌/한국 경제 캘린더 자동 수집 실패: {e}")

    # 2. 공식 확정 일정 (피드 범위 이후 2~4주 뒤까지 빈틈 보완)
    confirmed_schedule = [
        ("2026-12-04", "22:30", "🇺🇸 미국", "미국 11월 비농업고용·실업률 (고용보고서)", "최상", "고용 과열 시 금리인하 지연 우려(나스닥↓), 둔화 시 금리안정·증시 우호"),
        ("2026-12-10", "22:30", "🇺🇸 미국", "미국 11월 소비자물가지수 (CPI)", "최상", "근원 CPI 예상 상회 시 인플레 경계(환율↑), 하회 시 기술주·채권 강세"),
        ("2026-12-17", "04:00", "🇺🇸 미국", "12월 FOMC 기준금리 결정 & 점도표 발표", "최상", "금리 결정 및 2027년 점도표·파월 기자회견이 연말 시장의 분수령"),
        ("2026-12-18", "12:00", "🇯🇵 일본", "일본은행(BOJ) 금융정책결정회의", "상", "일본 금리 인상 시사 시 엔캐리 청산 경계로 글로벌 단기 변동성 확대"),
        ("2026-12-23", "22:30", "🇺🇸 미국", "미국 11월 개인소비지출(PCE) 물가지수", "상", "연준이 가장 선호하는 물가 지표. 연말 소비 및 물가 안정 여부 확인"),
        ("2027-01-08", "22:30", "🇺🇸 미국", "미국 12월 비농업고용·실업률 (고용보고서)", "최상", "새해 첫 고용 지표. 연초 금리 경로 및 경기 펀더멘털 가늠자"),
        ("2027-01-13", "22:30", "🇺🇸 미국", "미국 12월 소비자물가지수 (CPI)", "최상", "연초 물가 둔화 지속 여부에 따라 1월 FOMC 기대감 좌우"),
        ("2027-01-15", "10:00", "🇰🇷 한국", "한국은행 금융통화위원회 (기준금리 결정)", "최상", "원/달러 환율 레벨과 가계부채 추이에 따른 한은 금리 스탠스 결정"),
        ("2027-01-28", "04:00", "🇺🇸 미국", "1월 FOMC 기준금리 결정", "최상", "새해 첫 미 연준 기준금리 결정 및 통화정책 방향성 제시"),
        ("2027-02-25", "10:00", "🇰🇷 한국", "한국은행 금융통화위원회 (기준금리 결정)", "최상", "국내 경기 부양 필요성과 환율·물가 간 균형점 판단"),
        ("2027-03-18", "03:00", "🇺🇸 미국", "3월 FOMC 기준금리 결정 & 경제전망(SEP)", "최상", "분기 경제전망 및 점도표 업데이트 발표"),
    ]
    for d_str, t_str, reg, ttl, imp, gd in confirmed_schedule:
        try:
            ev_d = datetime.strptime(d_str, "%Y-%m-%d").date()
        except Exception:
            continue
        if not (past_start <= ev_d <= future_end):
            continue
        # 같은 날짜에 실데이터 피드로 이미 들어온 유사 항목이 있으면 피드 우선
        already = any(
            k[0] == d_str and (k[1][:6] in ttl or ttl[:6] in k[1])
            for k in events_by_key.keys()
        )
        if not already:
            events_by_key[(d_str, ttl[:12])] = {
                "date": d_str,
                "timeKst": t_str,
                "region": reg,
                "title": ttl,
                "rawTitle": ttl,
                "importance": imp,
                "forecast": "",
                "previous": "",
                "actual": "",
                "guide": gd,
                "source": "confirmed-schedule",
            }

    events = sorted(events_by_key.values(), key=lambda x: (x["date"], x.get("timeKst", "")))
    return {
        "updatedAt": now.isoformat(),
        "range": {"start": f"{past_start:%Y-%m-%d}", "end": f"{future_end:%Y-%m-%d}"},
        "events": events,
    }


def _fetch_kalshi_fomc() -> dict:
    """Kalshi 공개 예측시장 API에서 가장 가까운 FOMC 회의의 금리 결정 확률 Top 3 조회."""
    try:
        url = "https://api.elections.kalshi.com/trade-api/v2/events?series_ticker=KXFEDDECISION&status=open&with_nested_markets=true&limit=20"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ZippyMarket/1.0)"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        events = [e for e in (data.get("events") or []) if e.get("markets")]
        if not events:
            return {}
        events.sort(key=lambda e: min((m.get("close_time") or "9999") for m in e["markets"]))
        nearest = events[0]
        label_map = {
            "Cut >25bps": "50bp+ 인하",
            "Cut 25bps": "25bp 인하",
            "Fed maintains rate": "동결",
            "Hike 25bps": "25bp 인상",
            "Hike >25bps": "50bp+ 인상",
        }
        options = []
        for m in nearest.get("markets") or []:
            sub = m.get("yes_sub_title") or ""
            bid = float(m.get("yes_bid_dollars") or 0)
            ask = float(m.get("yes_ask_dollars") or 0)
            last = float(m.get("last_price_dollars") or 0)
            prob = ((bid + ask) / 2.0) if (bid > 0 or ask > 0) else last
            pct = round(max(0.0, min(100.0, prob * 100.0)), 1)
            options.append({
                "key": m.get("ticker") or sub,
                "label": label_map.get(sub, sub),
                "pct": pct,
            })
        options.sort(key=lambda x: x["pct"], reverse=True)
        top3 = options[:3]
        other_pct = round(max(0.0, 100.0 - sum(o["pct"] for o in top3)), 1)
        close_iso = min((m.get("close_time") or "") for m in (nearest.get("markets") or []) if m.get("close_time")) or ""
        return {
            "event_ticker": nearest.get("event_ticker", ""),
            "meeting_title": nearest.get("title", "다음 FOMC 기준금리 결정"),
            "close_time": close_iso,
            "top3": top3,
            "other_pct": other_pct,
            "source": "Kalshi",
        }
    except Exception as e:
        print(f"[경고] Kalshi FOMC 확률 수집 실패: {e}")
        return {}


def _calc_horizon_deltas(history: list, current_price: float, is_rate: bool = False) -> dict:
    """일봉 history([[YY-MM-DD, close], ...])에서 1주/1개월/3개월/6개월/1년 변화량 계산."""
    if not history or current_price <= 0:
        return {}
    offsets = {"1w": 5, "1m": 22, "3m": 65, "6m": 130, "1y": 250}
    res = {}
    n = len(history)
    for k, back in offsets.items():
        idx = max(0, n - 1 - back)
        base_v = float(history[idx][1] or 0)
        if base_v > 0:
            if is_rate:
                diff = current_price - base_v
                res[k] = f"{diff:+.2f}%p"
            else:
                pct = ((current_price - base_v) / base_v) * 100.0
                res[k] = f"{pct:+.1f}%"
    return res


def _fetch_yahoo_1y_bars(symbol: str, decimals: int, range_str: str = "1y") -> tuple[float | None, list]:
    """query1(range=1y 또는 20y period1/period2) 조회 후 일봉 20개 미만이면 query2로 1회 재조회."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    days_back = 7305 if range_str == "20y" else (3655 if range_str == "10y" else 370)
    p1 = now_ts - days_back * 86400
    date_fmt = "%Y-%m-%d" if range_str in ("20y", "10y") else "%y-%m-%d"
    if range_str == "20y":
        urls = [
            f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?period1={p1}&period2={now_ts}&interval=1d",
            f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?period1={p1}&period2={now_ts}&interval=1d",
        ]
    else:
        urls = [
            f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range={range_str}&interval=1d",
            f"https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?period1={p1}&period2={now_ts}&interval=1d",
        ]
    best_price = None
    best_bars = []
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ZippyMarket/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            res_obj = data["chart"]["result"][0]
            meta = res_obj["meta"]
            price = float(meta["regularMarketPrice"])
            gmtoff = int(meta.get("gmtoffset") or 0)
            ts = res_obj.get("timestamp") or []
            closes = ((res_obj.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
            bars = []
            for i, c in enumerate(closes):
                if isinstance(c, (int, float)) and i < len(ts):
                    d_str = datetime.fromtimestamp(int(ts[i]) + gmtoff, tz=timezone.utc).strftime(date_fmt)
                    bars.append([d_str, round(float(c), max(2, decimals))])
            if best_price is None:
                best_price = price
            if len(bars) > len(best_bars):
                best_price = price
                best_bars = bars
            if len(best_bars) >= 20:
                break
        except Exception:
            continue
    return best_price, best_bars


def _is_within_24h(iso_ts: str | None, now: datetime) -> bool:
    if not iso_ts:
        return False
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00")).replace(tzinfo=None)
        return 0 <= (now - dt).total_seconds() <= 24 * 3600
    except Exception:
        return False


def _fetch_macro_aux(now: datetime, core_items: dict, existing_aux: dict | None = None) -> dict:
    """거시경제 투자 전략용 보조 지표(DXY, WTI 유가, 금, 미 국채 2년물, HYG, 10Y-2Y 금리차) 수집."""
    aux_specs = [
        ("dxy", "DX-Y.NYB", "달러인덱스", "", 2, False),
        ("wti", "CL=F", "WTI 유가", "$", 2, False),
        ("gold", "GC=F", "금 (Gold)", "$", 1, False),
        ("us2y", "2YY=F", "미 국채 2년", "%", 2, True),
        ("hyg", "HYG", "하이일드(HYG)", "$", 2, False),
    ]
    existing_aux = existing_aux or {}
    aux = {}
    us2y_bars_map = {}
    for key, symbol, label, unit, decimals, is_rate in aux_specs:
        price, bars = _fetch_yahoo_1y_bars(symbol, decimals)
        if price is None:
            prev_item = existing_aux.get(key)
            if prev_item and _is_within_24h(prev_item.get("deltas_updated_at"), now):
                aux[key] = prev_item
            continue

        prev_item = existing_aux.get(key) or {}
        if len(bars) >= 20:
            deltas = _calc_horizon_deltas(bars, price, is_rate=is_rate)
            deltas_ts = now.isoformat()
        elif _is_within_24h(prev_item.get("deltas_updated_at"), now) and prev_item.get("deltas"):
            deltas = prev_item["deltas"]
            deltas_ts = prev_item["deltas_updated_at"]
        else:
            deltas = {}
            deltas_ts = ""

        if key == "us2y" and len(bars) >= 20:
            for d_str, c_val in bars:
                us2y_bars_map[d_str] = c_val

        aux[key] = {
            "key": key,
            "label": label,
            "unit": unit,
            "decimals": decimals,
            "price": round(price, decimals),
            "deltas": deltas,
            "deltas_updated_at": deltas_ts,
        }

    us10y_val = (core_items.get("us10y") or {}).get("price")
    us2y_val = (aux.get("us2y") or {}).get("price")
    if isinstance(us10y_val, (int, float)) and isinstance(us2y_val, (int, float)):
        spread = round(float(us10y_val) - float(us2y_val), 2)
        spread_bars = []
        for d_str, v10 in (core_items.get("us10y") or {}).get("history") or []:
            if d_str in us2y_bars_map:
                spread_bars.append([d_str, round(float(v10) - float(us2y_bars_map[d_str]), 2)])
        prev_sp = existing_aux.get("spread_10y2y") or {}
        if len(spread_bars) >= 20:
            spread_deltas = {}
            for k, back in {"1w": 5, "1m": 22, "3m": 65, "6m": 130, "1y": 250}.items():
                idx = max(0, len(spread_bars) - 1 - back)
                diff = spread - float(spread_bars[idx][1])
                spread_deltas[k] = f"{diff:+.2f}%p"
            sp_ts = now.isoformat()
        elif _is_within_24h(prev_sp.get("deltas_updated_at"), now) and prev_sp.get("deltas"):
            spread_deltas = prev_sp["deltas"]
            sp_ts = prev_sp["deltas_updated_at"]
        else:
            spread_deltas = {}
            sp_ts = ""
        aux["spread_10y2y"] = {
            "key": "spread_10y2y",
            "label": "10Y-2Y 금리차",
            "unit": "%p",
            "decimals": 2,
            "price": spread,
            "deltas": spread_deltas,
            "deltas_updated_at": sp_ts,
        }
    return aux


def _enrich_fomc_schedule(fomc_odds: dict, cal_events: list, now: datetime) -> dict:
    """Kalshi FOMC 데이터에 한글 회의명, 정확한 KST 발표 일시, D-Day를 매칭."""
    if not fomc_odds:
        return {}
    out = dict(fomc_odds)
    today_d = now.date()
    today_str = f"{today_d:%Y-%m-%d}"
    weekday_ko = ["월", "화", "수", "목", "금", "토", "일"]

    # 1. 경제 캘린더에서 가장 가까운 미국 FOMC 일정 탐색
    fomc_ev = next(
        (
            ev for ev in cal_events
            if "FOMC" in str(ev.get("title", "")).upper()
            and "미국" in str(ev.get("region", ""))
            and str(ev.get("date", "")) >= today_str
        ),
        None,
    )
    if fomc_ev:
        ev_d = datetime.strptime(fomc_ev["date"], "%Y-%m-%d").date()
        dday = (ev_d - today_d).days
        dday_str = "D-DAY" if dday == 0 else f"D-{dday}"
        wd = weekday_ko[ev_d.weekday()]
        t_kst = fomc_ev.get("timeKst") or "04:00"
        out["meeting_title_ko"] = f"{ev_d.year}년 {ev_d.month}월 FOMC 기준금리 발표"
        out["meeting_datetime_label"] = f"{ev_d.month}월 {ev_d.day}일({wd}) {t_kst} KST"
        out["dday_label"] = dday_str
        return out

    # 2. 캘린더에 없으면 Kalshi close_time(UTC) → KST 변환
    close_iso = str(out.get("close_time") or "").strip()
    if close_iso:
        try:
            dt_kst = datetime.fromisoformat(close_iso.replace("Z", "+00:00")).astimezone(KST)
            dday = (dt_kst.date() - today_d).days
            dday_str = "D-DAY" if dday == 0 else (f"D-{dday}" if dday > 0 else "")
            wd = weekday_ko[dt_kst.weekday()]
            out["meeting_title_ko"] = f"{dt_kst.year}년 {dt_kst.month}월 FOMC 기준금리 발표"
            out["meeting_datetime_label"] = f"{dt_kst.month}월 {dt_kst.day}일({wd}) {dt_kst:%H:%M} KST"
            out["dday_label"] = dday_str
            return out
        except Exception:
            pass

    out["meeting_title_ko"] = "다음 FOMC 기준금리 발표"
    return out


def _fetch_policy_rates(now: datetime) -> dict:
    """TradingView 경제 캘린더에서 미국·한국 최신 공식 기준금리 조회."""
    rates = {}
    try:
        from_dt = (now - timedelta(days=90)).strftime("%Y-%m-%dT00:00:00.000Z")
        to_dt = now.strftime("%Y-%m-%dT23:59:59.000Z")
        url = f"https://economic-calendar.tradingview.com/events?from={from_dt}&to={to_dt}&countries=US,KR"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (ZippyCalendar/1.0)",
                "Origin": "https://www.tradingview.com",
                "Referer": "https://www.tradingview.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        us_vals = []
        kr_vals = []
        for r in (data.get("result") or []):
            act = r.get("actual")
            if act is None:
                continue
            c = str(r.get("country") or "").upper()
            t = str(r.get("title") or "").strip()
            d = str(r.get("date") or "")
            if c == "US" and t == "Interest Rate" and int(r.get("importance") or 0) >= 1:
                us_vals.append((d, float(act)))
            elif c == "KR" and "Interest Rate Decision" in t:
                kr_vals.append((d, float(act)))
        if us_vals:
            us_vals.sort(key=lambda x: x[0])
            upper = us_vals[-1][1]
            lower = max(0.0, upper - 0.25)
            rates["us"] = f"{lower:.2f}~{upper:.2f}%"
        if kr_vals:
            kr_vals.sort(key=lambda x: x[0])
            rates["kr"] = f"{kr_vals[-1][1]:.2f}%"
    except Exception as e:
        print(f"[경고] 한·미 기준금리 조회 실패: {e}")
    return rates


def _build_trend_table(core_items: dict, aux_indicators: dict) -> list[dict]:
    """화면 표(1주·1개월·3개월·6개월) 렌더링용 정돈된 데이터 생성."""
    rows = []
    specs = [
        ("core", "kospi", "코스피", False),
        ("core", "nasdaq", "나스닥", False),
        ("core", "sp500", "S&P 500", False),
        ("core", "us10y", "미 국채 10년", True),
        ("aux", "us2y", "미 국채 2년", True),
        ("aux", "spread_10y2y", "10Y-2Y 금리차", True),
        ("core", "vix", "VIX 공포지수", False),
        ("core", "usdkrw", "원/달러", False),
        ("aux", "dxy", "달러인덱스", False),
        ("aux", "wti", "WTI 유가", False),
        ("aux", "gold", "금 (Gold)", False),
        ("aux", "hyg", "하이일드(HYG)", False),
    ]
    for src, key, label, is_rate in specs:
        it = core_items.get(key) if src == "core" else aux_indicators.get(key)
        if not it:
            continue
        dec = int(it.get("decimals", 2))
        price = float(it.get("price") or 0)
        unit = str(it.get("unit") or "")
        val_str = f"{price:,.{dec}f}"
        price_disp = f"${val_str}" if unit == "$" else f"{val_str}{unit}"
        if src == "core":
            deltas = _calc_horizon_deltas(it.get("history") or [], price, is_rate=is_rate)
        else:
            deltas = it.get("deltas") or {}
        rows.append({
            "key": key,
            "label": label,
            "price": price_disp,
            "d1w": deltas.get("1w", "-"),
            "d1m": deltas.get("1m", "-"),
            "d3m": deltas.get("3m", "-"),
            "d6m": deltas.get("6m", "-"),
        })
    return rows


def _compute_regime_backtest(core_items: dict, now: datetime) -> dict:
    """과거 20년 일봉(^GSPC, ^KS11, ^VIX, ^TNX, DX-Y.NYB)에서 5개 거시 피처 KNN 유사도 Top 30(21일 독립 간격) 통계 산출."""
    try:
        _, sp_bars = _fetch_yahoo_1y_bars("^GSPC", 2, "20y")
        _, kp_bars = _fetch_yahoo_1y_bars("^KS11", 2, "20y")
        _, vix_bars = _fetch_yahoo_1y_bars("^VIX", 2, "20y")
        _, tnx_bars = _fetch_yahoo_1y_bars("^TNX", 2, "20y")
        _, dxy_bars = _fetch_yahoo_1y_bars("DX-Y.NYB", 2, "20y")
        if len(sp_bars) < 500 or len(vix_bars) < 500 or len(tnx_bars) < 500 or len(dxy_bars) < 500:
            return {}

        sp_map = {d: v for d, v in sp_bars}
        kp_map = {d: v for d, v in kp_bars}
        vix_map = {d: v for d, v in vix_bars}
        tnx_map = {d: v for d, v in tnx_bars}
        dxy_map = {d: v for d, v in dxy_bars}

        common_dates = [d for d, _ in sp_bars if d in vix_map and d in tnx_map and d in dxy_map]
        if len(common_dates) < 500:
            return {}

        # S&P 500 200일 이동평균선 계산
        sp_vals = [sp_map[d] for d in common_dates]
        ma200_list = [0.0] * len(common_dates)
        running_sum = sum(sp_vals[:200])
        ma200_list[199] = running_sum / 200.0
        for idx in range(200, len(common_dates)):
            running_sum += sp_vals[idx] - sp_vals[idx - 200]
            ma200_list[idx] = running_sum / 200.0

        # 피처 추출: [VIX, 10Y금리, 10Y 3M변화, S&P 200일선 괴리율(%), DXY 3M변화율(%)]
        features = {}
        for i in range(200, len(common_dates)):
            d = common_dates[i]
            d_63 = common_dates[i - 63]
            ma = ma200_list[i]
            dxy_63 = dxy_map[d_63]
            if ma <= 0 or dxy_63 <= 0:
                continue
            f_vix = vix_map[d]
            f_tnx = tnx_map[d]
            f_tnx_3m = tnx_map[d] - tnx_map[d_63]
            f_sp_ma = ((sp_map[d] - ma) / ma) * 100.0
            f_dxy_3m = ((dxy_map[d] - dxy_63) / dxy_63) * 100.0
            features[i] = [f_vix, f_tnx, f_tnx_3m, f_sp_ma, f_dxy_3m]

        valid_idxs = sorted(features.keys())
        if len(valid_idxs) < 300:
            return {}

        cur_idx = valid_idxs[-1]
        cur_vec = list(features[cur_idx])
        if (core_items.get("vix") or {}).get("price"):
            cur_vec[0] = float(core_items["vix"]["price"])
        if (core_items.get("us10y") or {}).get("price"):
            cur_vec[1] = float(core_items["us10y"]["price"])

        # Z-score 표준화
        dim = 5
        means = [sum(features[i][k] for i in valid_idxs) / len(valid_idxs) for k in range(dim)]
        stds = []
        for k in range(dim):
            var = sum((features[i][k] - means[k]) ** 2 for i in valid_idxs) / len(valid_idxs)
            stds.append(var ** 0.5 or 1.0)

        def _norm(vec: list[float]) -> list[float]:
            return [(vec[k] - means[k]) / stds[k] for k in range(dim)]

        cur_z = _norm(cur_vec)

        # 미래 63거래일 수익률 확인 가능한 과거 후보군에서 유클리드 거리 계산
        candidates = []
        for i in valid_idxs:
            if i >= len(common_dates) - 64:
                continue
            z = _norm(features[i])
            dist = sum((z[k] - cur_z[k]) ** 2 for k in range(dim)) ** 0.5
            candidates.append((dist, i))

        candidates.sort(key=lambda x: x[0])

        # 독립 표본 확보 (서로 최소 21거래일 = 약 1개월 이상 떨어진 시점만 채택)
        selected_idxs = []
        for _, idx in candidates:
            if all(abs(idx - prev) >= 21 for prev in selected_idxs):
                selected_idxs.append(idx)
                if len(selected_idxs) >= 30:
                    break

        if len(selected_idxs) < 10:
            return {}

        def _median(arr: list[float]) -> float:
            s = sorted(arr)
            n = len(s)
            if n == 0:
                return 0.0
            mid = n // 2
            return s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0

        def _calc_forward(price_map: dict) -> dict:
            m1_rets, m3_rets = [], []
            for idx in selected_idxs:
                d0 = common_dates[idx]
                d1 = common_dates[idx + 21]
                d3 = common_dates[idx + 63]
                if d0 in price_map and d1 in price_map and price_map[d0] > 0:
                    m1_rets.append(((price_map[d1] - price_map[d0]) / price_map[d0]) * 100.0)
                if d0 in price_map and d3 in price_map and price_map[d0] > 0:
                    m3_rets.append(((price_map[d3] - price_map[d0]) / price_map[d0]) * 100.0)
            return {
                "m1_med": round(_median(m1_rets), 1) if m1_rets else 0.0,
                "m1_avg": round(sum(m1_rets) / len(m1_rets), 1) if m1_rets else 0.0,
                "m1_win": round(sum(1 for x in m1_rets if x > 0) / len(m1_rets) * 100) if m1_rets else 0,
                "m1_worst": round(min(m1_rets), 1) if m1_rets else 0.0,
                "m3_med": round(_median(m3_rets), 1) if m3_rets else 0.0,
                "m3_avg": round(sum(m3_rets) / len(m3_rets), 1) if m3_rets else 0.0,
                "m3_win": round(sum(1 for x in m3_rets if x > 0) / len(m3_rets) * 100) if m3_rets else 0,
                "m3_worst": round(min(m3_rets), 1) if m3_rets else 0.0,
            }

        span_years = max(1, round(len(common_dates) / 252))
        cond_label = (
            f"VIX {cur_vec[0]:.1f} · 국채10Y {cur_vec[1]:.2f}% · "
            f"S&P 200일선 {cur_vec[3]:+.1f}% · DXY 3M {cur_vec[4]:+.1f}%"
        )

        return {
            "condition_label": cond_label,
            "method": "KNN 5지표 유사도 (21일 독립 간격)",
            "years": span_years,
            "sample_count": len(selected_idxs),
            "updated_date": f"{now:%Y-%m-%d}",
            "sp500": _calc_forward(sp_map),
            "kospi": _calc_forward(kp_map),
        }
    except Exception as e:
        print(f"[경고] 과거 유사 국면 통계 계산 실패: {e}")
        return {}


def _fetch_macro_surprises(now: datetime) -> list[dict]:
    """최근 90일 미국 핵심 물가·고용 발표치의 예상치 대비 서프라이즈 추세 수집."""
    specs = [
        ("Non Farm Payrolls", "미국 비농업 고용", ""),
        ("Inflation Rate YoY", "미국 CPI 물가 (전년비)", "%"),
        ("Core PCE Price Index MoM", "미국 근원 PCE (전월비)", "%"),
    ]
    try:
        from_dt = (now - timedelta(days=95)).strftime("%Y-%m-%dT00:00:00.000Z")
        to_dt = now.strftime("%Y-%m-%dT23:59:59.000Z")
        url = f"https://economic-calendar.tradingview.com/events?from={from_dt}&to={to_dt}&countries=US"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (ZippyCalendar/1.0)",
                "Origin": "https://www.tradingview.com",
                "Referer": "https://www.tradingview.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rows = data.get("result") or []
        out = []
        for pat, ko_name, default_unit in specs:
            matches = []
            for r in rows:
                t = str(r.get("title") or "").strip()
                if pat.lower() not in t.lower():
                    continue
                act, fcst = r.get("actual"), r.get("forecast")
                if act is None or fcst is None:
                    continue
                try:
                    act_v = float(act)
                    fcst_v = float(fcst)
                except Exception:
                    continue
                matches.append({
                    "date": str(r.get("date") or "")[:10],
                    "actual": act_v,
                    "forecast": fcst_v,
                    "unit": str(r.get("unit") or default_unit),
                })
            if not matches:
                continue
            matches.sort(key=lambda x: x["date"])
            recent = matches[-3:]
            beats = sum(1 for m in recent if m["actual"] > m["forecast"])
            misses = sum(1 for m in recent if m["actual"] < m["forecast"])
            latest = recent[-1]
            diff = latest["actual"] - latest["forecast"]
            verdict = "예상 상회" if diff > 0 else ("예상 하회" if diff < 0 else "예상 부합")
            u = latest["unit"]
            out.append({
                "label": ko_name,
                "count": len(recent),
                "beats": beats,
                "misses": misses,
                "latest_date": latest["date"],
                "latest_actual": f"{latest['actual']:g}{u}",
                "latest_forecast": f"{latest['forecast']:g}{u}",
                "verdict": verdict,
            })
        return out
    except Exception as e:
        print(f"[경고] 서프라이즈 추세 수집 실패: {e}")
        return []


def _update_macro_strategy(output: dict, now: datetime, api_key: str):
    """단기(매일)·중기(매주 월요일)·장기(매월 1일) 주기에 맞춰 거시경제 투자 전략 갱신."""
    from pipeline import generate_macro_strategy

    existing = output.get("macro_strategy") or {}
    horizons_existing = existing.get("horizons") or {}

    day_key = f"{now:%Y-%m-%d}"
    monday_dt = now.date() - timedelta(days=now.weekday())
    week_key = f"{monday_dt:%Y-%m-%d}"
    month_key = f"{now:%Y-%m}"

    expected_keys = {"short": day_key, "mid": week_key, "long": month_key}
    targets = []
    for tier, exp_key in expected_keys.items():
        cur = horizons_existing.get(tier) or {}
        if (
            not cur.get("headline")
            or cur.get("period_key") != exp_key
            or cur.get("is_fallback")
            or not (cur.get("stance_summary") or {}).get("bond")
            or not cur.get("cash_do")
        ):
            targets.append(tier)

    cal_events = (output.get("macro_calendar") or {}).get("events") or []
    fomc_raw = _fetch_kalshi_fomc() or existing.get("fomc_odds") or {}
    fomc_odds = _enrich_fomc_schedule(fomc_raw, cal_events, now)
    policy_rates = _fetch_policy_rates(now) or existing.get("policy_rates") or {}
    core_items = (output.get("market_snapshot") or {}).get("items") or {}
    aux_indicators = _fetch_macro_aux(now, core_items, existing.get("aux_indicators")) or existing.get("aux_indicators") or {}
    trend_table = _build_trend_table(core_items, aux_indicators)

    existing_bt = existing.get("backtest") or {}
    if existing_bt.get("updated_date") == day_key and existing_bt.get("sample_count"):
        backtest = existing_bt
    else:
        backtest = _compute_regime_backtest(core_items, now) or existing_bt

    existing_surp = existing.get("surprises") or []
    if existing.get("surprises_date") == day_key and existing_surp:
        surprises = existing_surp
    else:
        surprises = _fetch_macro_surprises(now) or existing_surp

    if not targets:
        print("-> 거시경제 투자 전략: 단기/중기/장기 모두 최신 상태 유지")
        existing["fomc_odds"] = fomc_odds
        existing["policy_rates"] = policy_rates
        existing["aux_indicators"] = aux_indicators
        existing["trend_table"] = trend_table
        existing["backtest"] = backtest
        existing["surprises"] = surprises
        existing["surprises_date"] = day_key
        output["macro_strategy"] = existing
        return

    # 정량 근거 요약 생성 (AI 프롬프트 입력 전용)
    metrics_summary = []
    for row in trend_table:
        metrics_summary.append(
            f"{row['label']}: {row['price']} (1주 {row['d1w']}, 1개월 {row['d1m']}, 3개월 {row['d3m']}, 6개월 {row['d6m']})"
        )
    if "spread_10y2y" in aux_indicators:
        sp = aux_indicators["spread_10y2y"]
        metrics_summary.append(f"장단기 금리차(10Y-2Y): {sp.get('price')}%p")

    today_date_str = f"{now:%Y-%m-%d}"
    upcoming_events = [
        f"{ev.get('date')} {ev.get('region','')} {ev.get('title','')}"
        for ev in cal_events
        if str(ev.get("date", "")) >= today_date_str
    ][:6]

    today_news = ((output.get("today") or {}).get("news") or {})
    news_themes = []
    for reg_list in (today_news.get("domestic") or []) + (today_news.get("global") or []):
        if isinstance(reg_list, dict) and reg_list.get("keyword"):
            news_themes.append(reg_list["keyword"])

    macro_context = {
        "fomc_odds": fomc_odds,
        "metrics_summary": metrics_summary,
        "trend_table": trend_table,
        "core_items": core_items,
        "aux_indicators": aux_indicators,
        "backtest": backtest,
        "surprises": surprises,
        "upcoming_events": upcoming_events,
        "news_themes": news_themes[:6],
    }

    print(f"-> 거시경제 투자 전략 갱신 대상: {targets}")
    generated = generate_macro_strategy(macro_context, targets, api_key)

    new_horizons = dict(horizons_existing)
    for tier in targets:
        if isinstance(generated.get(tier), dict):
            item = dict(generated[tier])
            item["period_key"] = expected_keys[tier]
            item["updated_label"] = f"{now:%m.%d}"
            new_horizons[tier] = item

    output["macro_strategy"] = {
        "updatedAt": now.isoformat(),
        "regime_label": generated.get("regime_label") or existing.get("regime_label") or "거시 지표 점검",
        "regime_summary": generated.get("regime_summary") or existing.get("regime_summary") or "",
        "fomc_odds": fomc_odds,
        "policy_rates": policy_rates,
        "aux_indicators": aux_indicators,
        "trend_table": trend_table,
        "backtest": backtest,
        "surprises": surprises,
        "surprises_date": day_key,
        "horizons": new_horizons,
    }
    print(f"-> 거시경제 투자 전략 저장 완료 (국면: {output['macro_strategy']['regime_label']})")


def _sync_static_seo_files(output: dict, now: datetime):
    """검색엔진(SEO) 및 애드센스 크롤러가 정적 HTML에서도 전체 브리핑 본문과 일자별 아카이브를 읽을 수 있도록 동기화."""
    try:
        from site_builder import sync_all_static_pages
        sync_all_static_pages(output, now)
    except Exception as e:
        print(f"[경고] 정적 SEO/아카이브 파일 동기화 실패: {e}")


if __name__ == "__main__":
    run_batch(sys.argv[1:] or None)
