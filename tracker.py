"""로또 번호 추천 — 역대 당첨 빈도 기반 분석 + Slack 발송."""

import json
import os
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ── 경로 / 환경변수 ─────────────────────────────────────────────────────
ROOT = Path(__file__).parent
STATE_PATH = ROOT / "states" / "lotto_state.json"

SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_CHANNEL = os.environ.get("SLACK_CHANNEL", "C0AK0SZ2KK5")

KST = timezone(timedelta(hours=9))

# 추천 게임 수
NUM_GAMES = 3   # 빈도 기반 3 + 내 스타일 7 = 매주 10게임


# ── 공통 헬퍼 ────────────────────────────────────────────────────────────
def load_state():
    if STATE_PATH.exists():
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    STATE_PATH.parent.mkdir(exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def api_get(url, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"  API 오류: {e}")
        return None


def slack_api(method, payload, http="POST"):
    if http == "GET":
        req = urllib.request.Request(
            f"https://slack.com/api/{method}?" + urllib.parse.urlencode(payload),
            headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"},
        )
    else:
        req = urllib.request.Request(
            f"https://slack.com/api/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {SLACK_BOT_TOKEN}",
            },
        )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        print(f"  Slack 오류: {e.code} {e.reason}")
        return None
    if not body.get("ok"):
        print(f"  Slack API 오류({method}): {body.get('error')} {body.get('needed', '')}")
        return None
    return body


def find_thread_reply(thread_ts, title):
    """보낸 스레드에서 제목이 들어간 답글을 찾아 (ts, [(전략명, 번호)]) 을 돌려준다"""
    q = {"channel": SLACK_CHANNEL, "ts": thread_ts, "limit": 50}
    body = slack_api("conversations.replies", q, http="GET")
    if not body:
        # 글쓰기만 하던 봇이라 채널 기록을 못 읽으면 채널에 들어간 뒤 다시 읽음
        if slack_api("conversations.join", {"channel": SLACK_CHANNEL}):
            body = slack_api("conversations.replies", q, http="GET")
    if not body:
        return None, []
    for m in body.get("messages", []):
        if m.get("ts") == thread_ts or title not in json.dumps(m.get("blocks", []), ensure_ascii=False):
            continue
        games, name = [], ""
        for b in m.get("blocks", []):
            if b.get("type") == "context":
                text = b["elements"][0].get("text", "")
            else:
                text = b.get("text", {}).get("text", "")
            if b.get("type") == "header":
                nums = [int(x) for x in re.findall(r"\d+", text)]
            else:
                nums = [int(x) for x in re.findall(r"`(\d+)`", text)]
                # 전략명 줄: "*4.  이름*" (지금) / "*4.*  이름" (예전, 번호가 같은 블록에 있음)
                first = text.split("\n")[0]
                if re.match(r"\*?\d+\.", first):
                    name = re.sub(r"^\*?\d+\.\*?\s*", "", first).strip().rstrip("*").strip()
            if len(nums) == 6:
                games.append((name, nums))
        return m["ts"], games
    return None, []


def slack_post(blocks, thread_ts=None):
    payload = {
        "channel": SLACK_CHANNEL,
        "blocks": blocks,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    if thread_ts:
        payload["thread_ts"] = thread_ts

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {SLACK_BOT_TOKEN}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode())
            if not body.get("ok"):
                print(f"  Slack API 오류: {body.get('error')}")
                return None
            return body.get("ts")
    except urllib.error.HTTPError as e:
        print(f"  Slack 오류: {e.code} {e.reason}")
        return None


# ── 로또 당첨 데이터 수집 ─────────────────────────────────────────────────
# smok95/lotto GitHub Pages — 빠르고 안정적인 로또 데이터 소스
LOTTO_ALL_URL = "https://smok95.github.io/lotto/results/all.json"
LOTTO_LATEST_URL = "https://smok95.github.io/lotto/results/latest.json"


def fetch_lotto_history(state):
    """역대 당첨 번호 수집 (GitHub Pages → 전체 데이터 한 번에)"""
    cached = state.get("history", {})

    # all.json으로 전체 데이터 한 번에 가져오기
    print("  smok95/lotto 데이터 조회...")
    all_data = api_get(LOTTO_ALL_URL, timeout=30)

    if all_data and isinstance(all_data, list):
        for item in all_data:
            rnd = item.get("draw_no")
            nums = item.get("numbers")
            bonus = item.get("bonus_no")
            date_str = item.get("date", "")
            if rnd and nums:
                cached[str(rnd)] = {
                    "numbers": sorted(nums),
                    "bonus": bonus,
                    "date": date_str[:10] if date_str else "",
                }
        print(f"  전체 {len(cached)}회차 로드 완료")
    else:
        # fallback: latest만 가져오기
        print("  all.json 실패, latest.json 시도...")
        latest = api_get(LOTTO_LATEST_URL, timeout=30)
        if latest:
            rnd = latest.get("draw_no")
            nums = latest.get("numbers")
            cached[str(rnd)] = {
                "numbers": sorted(nums),
                "bonus": latest.get("bonus_no"),
                "date": latest.get("date", "")[:10],
            }
        if not cached:
            print("  데이터 수집 실패!")

    # 최근 100회차만 유지
    if len(cached) > 100:
        sorted_keys = sorted(cached.keys(), key=int)
        for k in sorted_keys[:-100]:
            del cached[k]

    print(f"  분석 대상: {len(cached)}회차")
    return cached


# ── 분석 & 추천 ───────────────────────────────────────────────────────────
def analyze_frequency(history):
    """번호별 출현 빈도 분석"""
    counter = Counter()
    pair_counter = Counter()

    for rnd_data in history.values():
        nums = rnd_data["numbers"]
        for n in nums:
            counter[n] += 1
        # 번호 쌍 빈도
        for i in range(len(nums)):
            for j in range(i + 1, len(nums)):
                pair_counter[(nums[i], nums[j])] += 1

    return counter, pair_counter


# 다양성 제약 — 매주 같은 번호만 반복되지 않게
MAX_GAMES_PER_NUMBER = 2   # 한 주 5게임 안에서 한 번호가 들어갈 수 있는 게임 수
MAX_OVERLAP_IN_WEEK = 2    # 같은 주 게임끼리 겹쳐도 되는 번호 수
MAX_OVERLAP_RECENT = 3     # 최근 추천 조합과 겹쳐도 되는 번호 수 (4개 이상 겹치면 다시 뽑음)
RECENT_WEEKS = 4           # 최근 몇 주 추천을 기억할지
HOT_POOL_SIZE = 20         # 핫넘버 풀 (20위와 동률까지 포함)


def _weighted_sample(population, weights, k):
    """가중치 비복원 추출"""
    pop, w = list(population), list(weights)
    picked = []
    for _ in range(min(k, len(pop))):
        i = random.choices(range(len(pop)), weights=w, k=1)[0]
        picked.append(pop.pop(i))
        w.pop(i)
    return picked


def _is_diverse(nums, games, usage, recent, strict=True):
    """주간 다양성·최근 반복 제약 확인"""
    if any(usage[n] >= MAX_GAMES_PER_NUMBER for n in nums):
        return False
    if any(len(set(nums) & set(g)) > MAX_OVERLAP_IN_WEEK for g in games):
        return False
    if strict and any(len(set(nums) & set(r)) > MAX_OVERLAP_RECENT for r in recent):
        return False
    return True


def generate_recommendations(counter, pair_counter, num_games=5, recent=None):
    """빈도 기반 가중치 추천 번호 생성 (주간 다양성 + 최근 반복 회피)"""
    recent = recent or []
    games = []
    usage = Counter()
    all_numbers = list(range(1, 46))

    # 빈도를 가중치로 변환
    weights = [counter.get(n, 0) + 1 for n in all_numbers]

    # 핫넘버: 상위 HOT_POOL_SIZE 위와 동률까지 포함 (순위 경계가 동률이라 고정 15개는 의미 없음)
    ranked = counter.most_common()
    cut = ranked[min(HOT_POOL_SIZE, len(ranked)) - 1][1]
    hot_numbers = [n for n, c in ranked if c >= cut]
    hot_weights = [counter[n] for n in hot_numbers]
    # 콜드넘버: 하위 10개
    cold_numbers = [n for n, _ in ranked[-10:]]
    cold_weights = [1 / (counter[n] + 1) for n in cold_numbers]
    # 상위 쌍 30개 (빈도 비례로 뽑음)
    top_pairs = pair_counter.most_common(30)

    def draw(game_idx):
        if game_idx == 0:
            # 게임 1: 핫넘버 중심 (빈도 비례)
            return _weighted_sample(hot_numbers, hot_weights, 6)
        if game_idx == 1:
            # 게임 2: 핫 4개 + 콜드 2개
            hot_pick = _weighted_sample(hot_numbers, hot_weights, 4)
            cold = [n for n in cold_numbers if n not in hot_pick]
            cold_pick = _weighted_sample(cold, [cold_weights[cold_numbers.index(n)] for n in cold], 2)
            return hot_pick + cold_pick
        if game_idx == 2:
            # 게임 3: 자주 같이 나온 쌍 3개를 빈도 비례로 뽑아 조합
            picked = []
            pairs = [p for p, _ in top_pairs]
            pw = [c for _, c in top_pairs]
            for a, b in _weighted_sample(pairs, pw, len(pairs)):
                if len(picked) >= 6:
                    break
                if a not in picked and b not in picked and len(picked) <= 4:
                    picked += [a, b]
            while len(picked) < 6:
                n = random.choices(hot_numbers, weights=hot_weights, k=1)[0]
                if n not in picked:
                    picked.append(n)
            return picked
        # 게임 4, 5: 전체 번호 빈도 가중치 랜덤
        return _weighted_sample(all_numbers, weights, 6)

    for game_idx in range(num_games):
        nums = None
        # 엄격 조건으로 먼저 시도, 안 되면 최근 반복 조건만 풀고, 그래도 안 되면 그냥 뽑음
        for strict in (True, False):
            for _ in range(500):
                cand = sorted(draw(game_idx))
                if len(set(cand)) == 6 and _is_diverse(cand, games, usage, recent, strict):
                    nums = cand
                    break
            if nums:
                break
        if not nums:
            nums = sorted(draw(game_idx))
        usage.update(nums)
        games.append(nums)

    return games


def get_strategy_name(idx):
    """추천 전략명"""
    names = [
        "최다 출현 번호 조합",
        "다빈도 + 저빈도 혼합",
        "자주 함께 당첨된 번호 조합",
        "가중치 랜덤 A",
        "가중치 랜덤 B",
    ]
    return names[idx] if idx < len(names) else f"추천 {idx + 1}"


# ── 메시지 빌드 ───────────────────────────────────────────────────────────
def format_numbers(nums):
    """번호를 포맷"""
    return " \u2003".join(f"`{n}`" for n in nums)


# 내 번호 성향 — 사주 + 좋아하는 번호 + 과감한 선택
FAVORITE_NUMS = [2, 5]       # 좋아하는 번호 (게임마다 하나 이상)
BOLD_MIN = 32                # 과감한 성향: 남들이 덜 고르는 큰 번호(생일 밖) 하나 이상
SAJU_CORE = [2, 5, 7, 10]         # 본명 오행 (화+토 계열)
SAJU_WEALTH = [4, 9, 14, 19]      # 재물운 (금 계열)
SAJU_CAREER = [3, 8, 13, 18]      # 관운/성취운 (목 계열)
BIRTH_NUMS = [2, 5, 7, 8, 15, 25, 35, 42]  # 생년월일 숫자 조합 (78, 5, 2)
HOBBY_NUMS = [8, 18, 28, 38]      # 역마(이동·여행·차)


def _has_run(nums):
    s = sorted(nums)
    return any(b - a == 1 for a, b in zip(s, s[1:]))


def _fits_style(nums, need_run=False):
    """좋아하는 번호 1~2개, 큰 번호 하나 이상, 필요하면 연속번호"""
    fav = len(set(nums) & set(FAVORITE_NUMS))
    if not 1 <= fav <= 2:
        return False
    if not any(n >= BOLD_MIN for n in nums):
        return False
    if need_run and not _has_run(nums):
        return False
    return True


def generate_ai_picks(counter, history, keep=None):
    """사주팔자 + 오늘의 운세 + 내 번호 성향 기반 추천 7게임 (1978년 음력 5월 2일생 남성, 戊午年)

    keep: {전략명: 번호} 이미 보낸 게임 - 그대로 두고 나머지만 새로 뽑는다 (보낸 메시지를 고칠 때)
    """
    keep = keep or {}
    all_numbers = list(range(1, 46))
    base = [counter.get(n, 0) + 1 for n in all_numbers]
    today = datetime.now(KST)

    # 오늘의 운세 시드: 날짜 기반 행운 오프셋
    day_seed = today.year * 10000 + today.month * 100 + today.day
    daily_offset = day_seed % 45 + 1
    daily_nums = [(daily_offset + d - 1) % 45 + 1 for d in (0, 7, 14, 21, 28, 35)]

    sums = [sum(d["numbers"]) for d in history.values()]
    avg_sum = sum(sums) / len(sums)
    # 큰 번호를 더 넣으므로 합계 허용 범위를 위쪽으로 넓힘
    min_sum, max_sum = int(avg_sum - 30), int(avg_sum + 45)

    def weights(boosts, start=None):
        w = list(start or base)
        for nums, mult in boosts:
            for n in nums:
                w[n - 1] *= mult
        # 과감한 성향: 큰 번호 전반을 살짝 올림
        for n in range(BOLD_MIN, 46):
            w[n - 1] *= 1.5
        return w

    rounds = sorted(history, key=int)
    last = history[rounds[-1]]["numbers"]

    def fix_parts(parts, n_keep):
        """분해한 부품 중 n_keep 개는 그대로, 나머지는 이웃 번호(±1)로 고쳐 끼움"""
        out = list(parts[:n_keep])
        out += [n + random.choice((-1, 1)) for n in parts[n_keep:]]
        return [n for n in out if 1 <= n <= 45]

    # 수리공 번호: 고장 난 걸 분해해 고치는 성향
    def repair_last():
        return fix_parts(random.sample(last, 4), 2)

    saju_ohaeng = [n for n in all_numbers if n % 10 in (2, 5, 7, 0)]
    big = list(range(BOLD_MIN, 46))
    # (이름, 가중치, 먼저 넣을 번호 함수, 연속번호 필요, 합계 확인, 큰 번호 최소 개수)
    plans = [
        ("사주팔자 (戊午년 토+화 오행 조합)",
         weights([(saju_ohaeng, 4), (BIRTH_NUMS, 3)]), None, False, False, 1),
        ("재물운 (금 오행 + 생년월일 행운수)",
         weights([(SAJU_WEALTH, 5), (BIRTH_NUMS, 3)]), None, False, False, 1),
        ("역마운 (이동·여행·차 기운 반영)",
         weights([(HOBBY_NUMS, 5), (SAJU_CORE, 3)]), None, False, False, 1),
        # 직감 번호: 통계 무시, 오늘 기운과 내 번호에 크게 기울이고 연속번호 하나
        ("직감 번호 (오늘 기운 + 좋아하는 번호, 통계 무시)",
         weights([(daily_nums, 8), (BIRTH_NUMS, 3)], start=[1] * 45), None, True, False, 1),
        ("수리공 번호 (지난 회차를 분해해 고쳐 씀)",
         weights([(BIRTH_NUMS, 2)]), repair_last, False, False, 1),
        ("과감한 한 방 (큰 번호 3개 + 연속번호)",
         weights([(big, 2), (BIRTH_NUMS, 2)]), None, True, False, 3),
        ("운 좋은 날 (2·5 둘 다 + 오늘 행운수)",
         weights([(daily_nums, 5)]), lambda: list(FAVORITE_NUMS), False, False, 1),
    ]

    games, strategies = [], []
    for idx, (name, w, seed, need_run, check_sum, min_big) in enumerate(plans):
        strategies.append(name)
        if name in keep:
            games.append(keep[name])
            continue
        nums = cand = None
        for _ in range(3000):
            parts = seed() if seed else []
            if not any(n in FAVORITE_NUMS for n in parts):
                parts.append(random.choice(FAVORITE_NUMS))
            parts = list(dict.fromkeys(parts))[:6]
            rest = [n for n in all_numbers if n not in parts]
            cand = sorted(parts + _weighted_sample(rest, [w[n - 1] for n in rest], 6 - len(parts)))
            if not _fits_style(cand, need_run):
                continue
            if sum(1 for n in cand if n >= BOLD_MIN) < min_big:
                continue
            if check_sum and not (min_sum <= sum(cand) <= max_sum):
                continue
            if any(len(set(cand) & set(g)) > MAX_OVERLAP_IN_WEEK for g in games):
                continue
            nums = cand
            break
        games.append(nums or cand)

    return games, strategies


def build_header(counter, history, next_round):
    _w = ["월", "화", "수", "목", "금", "토", "일"]
    _t = datetime.now(KST)
    _d = f"{_t.strftime('%m-%d')} ({_w[_t.weekday()]})"

    # 최근 당첨 번호
    latest_rnd = max(history.keys(), key=int)
    latest_data = history[latest_rnd]
    latest_nums = latest_data["numbers"]
    latest_date = latest_data["date"]

    # 상위 10 핫넘버
    top10 = counter.most_common(10)
    hot_str = "   ".join(f"{ball(n)} *{n}* ({c}회)" for n, c in top10)

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"로또 번호 추천 (제{next_round}회) | {_d}"}},
        {"type": "divider"},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*최근 당첨번호* (제{latest_rnd}회, {latest_date})"}},
        {"type": "header", "text": {"type": "plain_text", "emoji": True, "text": (
            "    ".join(f"{ball(n)} {n}" for n in latest_nums)
            + f"    +  {ball(latest_data['bonus'])} {latest_data['bonus']}")}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*최다 출현 TOP 10* ({len(history)}회차 분석)\n{hot_str}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "상세 추천은 스레드를 확인해주세요"}]},
    ]
    return blocks


def ball(n):
    """로또 공 색 (1~10 노랑, 11~20 파랑, 21~30 빨강, 31~40 회색, 41~45 초록)"""
    return "🟡🔵🔴⚪🟢"[min((n - 1) // 10, 4)]


def build_games_thread(title, games, strategies, start=1):
    """추천 게임 스레드 블록 — 게임마다 전략명 한 줄 + 번호는 큰 글씨(헤더)로"""
    blocks = []
    if title:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*"}})
    for i, nums in enumerate(games):
        name = strategies[i] if i < len(strategies) and strategies[i] else ""
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{start + i}.  {name}*"}})
        blocks.append({"type": "header", "text": {"type": "plain_text", "emoji": True,
                                                  "text": "    ".join(f"{ball(n)} {n}" for n in nums)}})
    return blocks


# ── 메인 ─────────────────────────────────────────────────────────────────
def main():
    now_kst = datetime.now(KST)

    if not SLACK_BOT_TOKEN:
        print("SLACK_BOT_TOKEN 미설정.")
        sys.exit(1)

    print(f"로또 번호 추천 시작 ({now_kst.strftime('%Y-%m-%d %H:%M')} KST)...")

    # 상태 로드
    state = load_state()

    # 당첨 데이터 수집
    print("\n[당첨 데이터 수집]")
    history = fetch_lotto_history(state)

    if len(history) < 10:
        print("충분한 데이터 없음. 종료.")
        return

    # 빈도 분석
    print("\n[빈도 분석]")
    counter, pair_counter = analyze_frequency(history)

    # 다음 회차 (데이터에서 최신 회차 + 1)
    next_round = max(int(k) for k in history.keys()) + 1

    # 보낸 메시지의 두 답글을 지금 구성(빈도 3 + 내 스타일 7)으로 고친다 - 이미 보낸 같은 전략 게임은 그대로
    update_ts = os.environ.get("UPDATE_THREAD_TS", "").strip()
    if update_ts:
        freq_ts, freq_sent = find_thread_reply(update_ts, "빈도 기반 추천")
        ai_ts, ai_sent = find_thread_reply(update_ts, "오늘 추천 번호")
        if not freq_ts or not ai_ts:
            print("추천 답글을 찾지 못함. 종료.")
            sys.exit(1)
        freq_strategies = [get_strategy_name(i) for i in range(NUM_GAMES)]
        sent = dict(freq_sent)
        freq_games = [sent.get(n) for n in freq_strategies]
        if None in freq_games:
            freq_games = generate_recommendations(counter, pair_counter, NUM_GAMES, [])
        ai_games, ai_strategies = generate_ai_picks(counter, history, keep=dict(ai_sent))
        for name, nums in list(zip(freq_strategies, freq_games)) + list(zip(ai_strategies, ai_games)):
            print(f"  {name}: {nums}")
        ok = slack_api("chat.update", {"channel": SLACK_CHANNEL, "ts": freq_ts,
                                       "blocks": build_games_thread("빈도 기반 추천 (통계 분석)", freq_games, freq_strategies)})
        ok = ok and slack_api("chat.update", {"channel": SLACK_CHANNEL, "ts": ai_ts,
                                              "blocks": [{"type": "divider"}] + build_games_thread("오늘 추천 번호 (내 스타일)", ai_games, ai_strategies, start=NUM_GAMES + 1)})
        ok = ok and slack_api("chat.update", {"channel": SLACK_CHANNEL, "ts": update_ts,
                                              "blocks": build_header(counter, history, next_round)})
        print("메시지 수정 완료" if ok else "메시지 수정 실패")
        if not ok:
            sys.exit(1)
        return

    # 같은 회차는 한 번만 보낸다 (예약 실행을 여러 번 걸어 두므로)
    if state.get("last_sent_round") == next_round and os.environ.get("FORCE_SEND") != "1":
        print(f"제{next_round}회 추천은 이미 보냄. 종료.")
        return

    # 추천 번호 생성
    print("\n[빈도 기반 추천]")
    recent_weeks = state.get("recent_picks", [])
    recent = [g for week in recent_weeks for g in week]
    freq_games = generate_recommendations(counter, pair_counter, NUM_GAMES, recent)
    freq_strategies = [get_strategy_name(i) for i in range(NUM_GAMES)]
    for i, nums in enumerate(freq_games):
        print(f"  빈도 {i + 1}: {nums}")

    print("\n[AI 추천]")
    ai_games, ai_strategies = generate_ai_picks(counter, history)
    for i, nums in enumerate(ai_games):
        print(f"  AI {i + 1}: {nums}")

    # 1) 메인 메시지
    header_blocks = build_header(counter, history, next_round)
    ts = slack_post(header_blocks)
    if not ts:
        print("\n메인 메시지 전송 실패. 종료.")
        return
    print(f"\n메인 메시지 전송 (ts={ts})")

    # 2) 빈도 기반 추천 스레드
    freq_blocks = build_games_thread("빈도 기반 추천 (통계 분석)", freq_games, freq_strategies)
    slack_post(freq_blocks, thread_ts=ts)
    print("  스레드: 빈도 기반 추천")

    # 3) AI 추천 스레드
    ai_blocks = build_games_thread("오늘 추천 번호 (내 스타일)", ai_games, ai_strategies, start=NUM_GAMES + 1)
    slack_post([{"type": "divider"}] + ai_blocks, thread_ts=ts)
    print("  스레드: AI 추천")

    # 상태 저장
    state["history"] = history
    state["recent_picks"] = (recent_weeks + [freq_games])[-RECENT_WEEKS:]
    state["last_run"] = now_kst.isoformat()
    state["last_sent_round"] = next_round
    save_state(state)
    print("상태 저장 완료")
    print("완료.")


if __name__ == "__main__":
    main()
