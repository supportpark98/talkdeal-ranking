"""수집 결과 검사 + 이상 시 메일 알림.

카카오가 랭킹 구조를 바꾸면 수집이 조용히 망가질 수 있어서, 아래 경우에 메일을 보낸다.
- 수집 프로그램이 오류로 멈춤 (워크플로의 수집 단계가 실패)
- 카테고리 받기 실패, 상품 0개, 또는 평소(최근 수집 중앙값)의 절반도 안 되는 상품 수
- 핵심 값(상품명, 가격, 순위)이 비어 있는 상품이 10% 이상
- 마지막 수집이 24시간 넘게 없음 (매일 따로 실행하는 health.yml에서 검사)

정기 수집이 카카오 연결 실패로만 멈추면 메일을 보류하고, 20분 뒤 백업 수집까지 실패할 때 알린다.
오류 메일에는 다음 수집 시도(백업 포함) 시각을 적는다. 오류를 알린 뒤에는 data/alert_state.json에
'복구 대기' 상태를 남기고, 다음에 실제로 수집을 시도한 실행이 끝나면 정상 복구됐는지 아닌지 메일을 한 번 더 보낸다.

메일 설정 (GitHub 저장소 Settings > Secrets and variables > Actions 의 Secrets):
- MAIL_USERNAME : 보내는 Gmail 주소
- MAIL_PASSWORD : 그 Gmail의 앱 비밀번호 (16자리)
- MAIL_TO       : 받는 주소들 (쉼표로 구분). 저장소가 공개라 주소를 코드에 적지 않고 Secret에 둔다

사용법:
  python scripts/check_health.py collect --report run_report.json --log collect.log --outcome success
  python scripts/check_health.py stale
  python scripts/check_health.py test
"""
import argparse
import json
import os
import smtplib
import ssl
import statistics
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

KST = timezone(timedelta(hours=9))
DATA = "data"
DASHBOARD = "https://talkdeal-ranking.pages.dev/"

FEW_RATIO = 0.5        # 평소 상품 수의 이 비율 미만이면 '급감'
MISSING_RATIO = 0.1    # 핵심 값이 빈 상품이 이 비율 이상이면 이상
STALE_HOURS = 24       # 마지막 수집이 이보다 오래되면 이상
FIELD_NAMES = {"name": "상품명이", "price": "가격이", "rank": "순위가"}
STATE = os.path.join(DATA, "alert_state.json")   # 오류 알림 후 복구 대기 상태 (워크플로가 커밋)
# collect.yml 예약 시각(한국 시간). 시마다 50분 정기 수집, 다음 시 10분 백업 수집.
# 둘 다 실패해 저장을 못 했으면 CATCHUP_UNTIL(그 날 0시 기준 시)까지 20·50분마다 재시도 수집. collect.py와 같은 값
SLOT_HOURS = (9, 16, 18, 23)
CATCHUP_UNTIL = {9: 13, 18: 21, 23: 30}
# 재시도 구간이 없는 슬롯은 백업 20분 뒤(h+1:20) 한 번 더 시도 (collect.yml의 17:20 예약)
EXTRA_TRY = (16,)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def run_url():
    if os.environ.get("GITHUB_RUN_ID"):
        return (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    return None


def usual_count(cat, exclude_t):
    """그 카테고리의 최근 수집(이번 수집 제외) 8번의 상품 수 중앙값. 기록이 3번 미만이면 None."""
    d = os.path.join(DATA, "monthly", cat)
    if not os.path.isdir(d):
        return None
    counts = []
    for name in sorted((n for n in os.listdir(d) if n.endswith(".json")), reverse=True):
        snaps = (read_json(os.path.join(d, name), {}) or {}).get("snaps", [])
        for s in reversed(snaps):
            if s.get("t") != exclude_t:
                counts.append(len(s.get("rows", [])))
            if len(counts) >= 8:
                break
        if len(counts) >= 8:
            break
    return statistics.median(counts) if len(counts) >= 3 else None


def slot_window(day, h):
    start = day + timedelta(hours=h, minutes=40)
    end = start + timedelta(hours=1)
    return start, end, max(end, day + timedelta(hours=CATCHUP_UNTIL.get(h, 0)))


def slot_of(dt):
    """collect.py와 같은 규칙: KST 시각 -> (날짜, 슬롯 시) 또는 None. 각 슬롯은 h:40 ~ 재시도 마감."""
    dt = dt.astimezone(KST)
    for back in (0, 1):
        day = (dt - timedelta(days=back)).replace(hour=0, minute=0, second=0, microsecond=0)
        for h in SLOT_HOURS:
            start, _, until = slot_window(day, h)
            if start <= dt < until:
                return (day.strftime("%Y-%m-%d"), h)
    return None


def run_kind(dt):
    """이 실행이 정기 수집인지 백업 수집인지 재시도 수집인지."""
    slot = slot_of(dt)
    if not slot:
        return "수집"
    day = datetime.strptime(slot[0], "%Y-%m-%d").replace(tzinfo=KST)
    start, end, _ = slot_window(day, slot[1])
    dt = dt.astimezone(KST)
    if dt >= start + timedelta(minutes=40):   # 16시분 17:20 추가 시도, 다른 슬롯은 h+1:50부터
        return "재시도 수집"
    return "백업 수집" if dt >= start + timedelta(minutes=20) else "정기 수집"


def attempts(base):
    """base 날짜(0시)의 슬롯별 예약 시도 [(시각, 종류)]. collect.yml 예약과 맞춘다."""
    out = []
    for h in SLOT_HOURS:
        start, end, until = slot_window(base, h)
        out += [(start + timedelta(minutes=10), "정기 수집"), (start + timedelta(minutes=30), "백업 수집")]
        t = end + timedelta(minutes=10)   # 재시도: 백업 다음 30분 간격 (h+1:50, h+2:20, ...)
        while t < until:
            out.append((t, "재시도 수집"))
            t += timedelta(minutes=30)
        if h in EXTRA_TRY:   # 재시도 구간이 없는 16시분: 백업 뒤 한 번 더 (h+1:20, 정기·백업과 같은 슬롯 창 안)
            out.append((start + timedelta(minutes=40), "재시도 수집"))
    return out


def next_attempt(now, saved):
    """다음 수집 시도 (시각, 종류). 이번 실행이 저장까지 했으면 같은 슬롯의 나머지 시도는
    '이미 저장됨'으로 건너뛰므로 다음 슬롯의 정기 수집이 다음 시도다."""
    now = now.astimezone(KST)
    cur = slot_of(now)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for d in range(-1, 2):   # 새벽 재시도는 전날 23시 슬롯
        for t, kind in attempts(day + timedelta(days=d)):
            if t <= now:
                continue
            if saved and cur and slot_of(t) == cur:
                continue
            return t, kind
    return None, None


def fmt_time(dt, now):
    dt = dt.astimezone(KST)
    return f"{dt:%H:%M}" if dt.date() == now.astimezone(KST).date() else f"{dt:%m월 %d일 %H:%M}"


def check_collect(report_path, log_path, outcome):
    problems = []
    if outcome and outcome != "success":
        tail = ""
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                tail = "".join(f.readlines()[-30:])
        except OSError:
            pass
        what = "시간 초과 등으로 중단됐습니다" if outcome == "cancelled" else "오류로 멈췄습니다"
        problems.append(f"[전체] 수집 프로그램이 {what} (결과: {outcome}).\n"
                        + (f"    마지막 실행 기록:\n" + "\n".join("      " + x for x in tail.splitlines()) if tail else ""))
    report = read_json(report_path) if report_path else None
    if report and report.get("skipped") == "카카오 집계 반영 전":
        # 그 시간의 마지막 시도까지 카카오 집계가 안 바뀌면 이번 시간은 비게 되므로 알린다 (12/10 16시가 이렇게 빔)
        now = datetime.now(KST)
        cur = slot_of(now)
        t, _ = next_attempt(now, False)
        if cur and (not t or slot_of(t) != cur):
            problems.append(f"[전체] 카카오 랭킹 {cur[1]}시 집계가 마지막 수집 시도({now:%H:%M})까지 반영되지 않아 "
                            f"{cur[0][5:].replace('-', '/')} {cur[1]}시 데이터를 저장하지 못했습니다 (카카오 쪽 집계 지연)")
    if report and report.get("saved") and report.get("agg_late"):
        a = str(report["agg_late"])
        cur = slot_of(datetime.fromisoformat(report["t"])) if report.get("t") else None
        if cur:
            problems.append(f"[전체] 카카오 랭킹 {cur[1]}시 집계가 마지막 수집 시도까지 반영되지 않아, "
                            f"{cur[0][5:].replace('-', '/')} {cur[1]}시 칸은 카카오 {a[8:10]}시 집계로 저장했습니다 (카카오 쪽 집계 지연)")
    if not report or not report.get("saved"):
        return problems   # 건너뛴 실행(백업 등)이거나 저장 전에 멈춤 -> 위의 오류 검사만
    for key, c in report.get("categories", {}).items():
        name, count = c.get("name", key), c.get("count", 0)
        if c.get("error"):
            problems.append(f"[{name}] 수집 실패: {c['error']}")
            continue
        if count == 0:
            problems.append(f"[{name}] 상품이 0개입니다 (카카오 응답 형식이 바뀌었을 수 있음)")
            continue
        usual = usual_count(key, report.get("t"))
        if usual and count < usual * FEW_RATIO:
            problems.append(f"[{name}] 상품 수가 평소보다 크게 적습니다: 이번 {count}개, 평소 {usual:g}개")
        for field, n in (c.get("missing") or {}).items():
            if n and n >= count * MISSING_RATIO:
                problems.append(f"[{name}] {FIELD_NAMES.get(field, field + '이')} 빈 상품이 {n}개 / {count}개 "
                                f"(카카오가 항목 이름을 바꿨을 수 있음)")
    return problems


def check_stale():
    idx = read_json(os.path.join(DATA, "index.json"), {}) or {}
    last = idx.get("last")
    if not last:
        return ["[전체] 저장된 수집 기록을 찾을 수 없습니다 (data/index.json)"]
    last_dt = datetime.fromisoformat(last)
    hours = (datetime.now(KST) - last_dt).total_seconds() / 3600
    if hours > STALE_HOURS:
        return [f"[전체] {hours:.0f}시간 동안 새 데이터가 없습니다. 마지막 수집: {last_dt.astimezone(KST):%m월 %d일 %H:%M}"]
    return []


def send(subject, body):
    user, pw, to = (os.environ.get(k, "").strip() for k in ("MAIL_USERNAME", "MAIL_PASSWORD", "MAIL_TO"))
    if not (user and pw and to):
        print("::warning::메일 설정(MAIL_USERNAME, MAIL_PASSWORD, MAIL_TO Secret)이 없어 메일을 보내지 못했습니다")
        print(subject + "\n" + body)
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"톡딜 랭킹 알림 <{user}>"
    msg["To"] = ", ".join(x.strip() for x in to.replace(";", ",").split(",") if x.strip())
    msg.set_content(body)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as s:
        s.login(user, pw.replace(" ", ""))
        s.send_message(msg)
    print(f"메일 발송 완료: {subject}")
    return True


def compose(problems, title, now=None, extra=None):
    now = now or datetime.now(KST)
    lines = [f"{title}", f"확인 시각: {now:%Y-%m-%d %H:%M} (한국 시간)", "", "문제:"]
    lines += [f"- {p}" for p in problems]
    if extra:
        lines += [""] + extra
    lines += ["", f"대시보드: {DASHBOARD}"]
    if run_url():
        lines.append(f"실행 기록: {run_url()}")
    lines += ["", "카테고리 하나만 문제면 나머지 카테고리는 정상 수집되고 있습니다.",
              "같은 문제가 고쳐질 때까지 수집할 때마다 이 메일이 옵니다."]
    return "\n".join(lines)


def next_lines(now, saved):
    t, kind = next_attempt(now, saved)
    if not t:
        return []
    lines = [f"다음 수집 시도: {fmt_time(t, now)} {kind} (한국 시간, 예약 실행은 몇 분 늦게 시작될 수 있음)"]
    if kind == "재시도 수집":
        slot = slot_of(t)
        day = datetime.strptime(slot[0], "%Y-%m-%d").replace(tzinfo=KST)
        until = slot_window(day, slot[1])[2]
        lines.append(f"놓친 {slot[1]}시 수집은 {fmt_time(until, now)}까지 30분마다 다시 시도합니다. "
                     "재시도 중 실패는 메일을 따로 보내지 않고, 성공하면 복구 메일을 보냅니다.")
        return lines
    return lines + ["그 수집이 끝나면 정상 복구됐는지 결과를 메일로 한 번 더 알려드립니다."]


def handle_collect(problems, report, now, started=None):
    """오류 메일 + 복구 대기 상태 관리. 반환: (보낼 메일 제목, 본문) 또는 None. 상태 파일을 갱신한다.
    started: 이 실행이 시작된 시각. 정기·백업 구분은 시작 시각으로 한다 (시간초과로 실패하면 13분쯤 걸려
    23:50 정기 수집이 00:03에 끝나는 식으로 백업 시간대로 넘어가, 백업 실패로 잘못 보고 메일을 보냈음)"""
    kt = started or now
    report = report or {}
    state = read_json(STATE, {}) or {}
    pending = state.get("pending")
    attempted = bool(report.get("saved")) or bool(problems)   # 건너뛴 실행은 복구 판단에 쓰지 않는다
    saved = bool(report.get("saved"))
    cats = sorted({p[1:p.index("]")] for p in problems})

    if problems:
        new_state = {"pending": True, "since": (pending and state.get("since")) or kt.isoformat(timespec="seconds"),
                     "problems": cats, "lastFail": now.isoformat(timespec="seconds")}
        t, kind = next_attempt(now, saved)
        if t:
            new_state["next"] = t.isoformat(timespec="minutes")
        # 정기 수집이 카카오 연결 실패로만 멈췄고 20분 뒤 백업이 있으면 메일은 보류한다.
        # 연결 시간초과는 대부분 백업에서 바로 풀려서, 백업까지 실패했을 때만 알린다
        conn_only = report.get("error") == "카카오 서버 응답 없음"
        if conn_only and kind == "백업 수집" and run_kind(kt) == "정기 수집" and (not pending or state.get("quiet")):
            new_state["quiet"] = True
            write_state(new_state)
            print(f"정기 수집이 카카오 연결 실패. {fmt_time(t, now)} 백업 수집 결과를 보고 알림 (지금은 메일 안 보냄)")
            return None
        write_state(new_state)
        if pending and state.get("quiet"):
            # 보류했던 정기 수집 실패 + 이번 실패를 처음으로 알린다
            since = datetime.fromisoformat(state["since"])
            title = (f"{fmt_time(since, now)} 정기 수집에 이어 {run_kind(kt)}도 실패해 "
                     "아직 이번 시간 데이터를 저장하지 못했습니다.")
            return (f"[톡딜 랭킹] 수집 이상: {', '.join(cats)}",
                    compose(problems, title, now, next_lines(now, saved)))
        # 재시도 수집이 실패할 때마다 메일이 가지 않게, 마지막 재시도(다음이 재시도가 아님)에서만 알린다
        if pending and run_kind(kt) == "재시도 수집" and kind == "재시도 수집":
            print(f"재시도 수집 실패. 다음 재시도 {fmt_time(t, now)} (메일은 보내지 않음)")
            return None
        if pending:
            since = datetime.fromisoformat(state["since"])
            title = f"{fmt_time(since, now)}에 알려드린 수집 오류 뒤 {run_kind(kt)}도 실패해 아직 정상 복구되지 않았습니다."
            return (f"[톡딜 랭킹] 아직 복구 안 됨: {', '.join(cats)}",
                    compose(problems, title, now, next_lines(now, saved)))
        return (f"[톡딜 랭킹] 수집 이상: {', '.join(cats)}",
                compose(problems, "톡딜 랭킹 수집에서 이상이 발견되었습니다.", now, next_lines(now, saved)))

    if pending and attempted and state.get("quiet"):
        # 메일을 보내지 않은 정기 수집 실패가 백업에서 풀림 -> 조용히 정리
        write_state({"pending": False, "resolved": now.isoformat(timespec="seconds"),
                     "lastIssue": state.get("since"), "quiet": True})
        print(f"{run_kind(kt)}에서 정상 저장 (정기 수집 실패는 메일 없이 지나감)")
        return None
    if pending and attempted:
        since = datetime.fromisoformat(state["since"])
        write_state({"pending": False, "resolved": now.isoformat(timespec="seconds"),
                     "lastIssue": state.get("since")})
        n = len(report.get("categories") or {})
        lines = [f"{fmt_time(since, now)}에 알려드린 수집 오류 뒤 {run_kind(kt)}에서 정상적으로 수집·저장되었습니다.",
                 f"확인 시각: {now:%Y-%m-%d %H:%M} (한국 시간)", "",
                 f"- 이전 문제: {', '.join(state.get('problems') or []) or '알 수 없음'}",
                 f"- 이번 수집: 카테고리 {n}개 모두 정상" if n else "- 이번 수집: 정상",
                 "", "따로 조치하실 것은 없습니다.", "", f"대시보드: {DASHBOARD}"]
        if run_url():
            lines.append(f"실행 기록: {run_url()}")
        return "[톡딜 랭킹] 정상 복구: 수집이 다시 정상입니다", "\n".join(lines)
    return None


def write_state(obj):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["collect", "stale", "test"])
    ap.add_argument("--report")
    ap.add_argument("--log")
    ap.add_argument("--outcome")
    ap.add_argument("--started", help="수집 단계 시작 시각 (ISO 형식). 정기·백업 구분에 쓴다")
    args = ap.parse_args()

    if args.mode == "test":
        body = compose(["[테스트] 이 메일은 알림 설정 확인용 테스트입니다. 실제 문제는 없습니다."],
                       "톡딜 랭킹 수집 알림 테스트")
        ok = send("[톡딜 랭킹] 알림 테스트 메일", body)
        sys.exit(0 if ok else 1)

    if args.mode == "collect":
        problems = check_collect(args.report, args.log, args.outcome)
        if problems:
            print("\n".join(problems))
        report = read_json(args.report) if args.report else None
        started = None
        if args.started:
            try:
                started = datetime.fromisoformat(args.started).astimezone(KST)
            except ValueError:
                pass
        mail = handle_collect(problems, report, datetime.now(KST), started)
        if mail:
            send(*mail)
        else:
            print("이상 없음")
        # 수집 단계는 실패해도 실행 전체를 '실패'로 두지 않는다(GitHub 실패 메일 방지, 알림은 위에서 따로 보냄).
        # 카카오 연결 실패가 아닌 오류(코드 오류 등)는 실행을 실패로 끝내서 GitHub 메일도 가게 한다
        if args.outcome and args.outcome not in ("success", "skipped") and (report or {}).get("error") != "카카오 서버 응답 없음":
            sys.exit(f"수집 단계가 카카오 연결 실패가 아닌 이유로 멈춤 (결과: {args.outcome})")
        return

    problems = check_stale()
    if not problems:
        print("이상 없음")
        return
    print("\n".join(problems))
    cats = sorted({p[1:p.index("]")] for p in problems})
    send(f"[톡딜 랭킹] 수집 이상: {', '.join(cats)}", compose(problems, "톡딜 랭킹 수집에서 이상이 발견되었습니다."))


if __name__ == "__main__":
    main()
