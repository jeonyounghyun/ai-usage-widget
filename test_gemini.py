"""agy usage --json 해석 확인. 실행: python test_gemini.py"""
from datetime import datetime, timezone
from usage_widget import parse_gemini

NOW = datetime(2026, 12, 30, 5, 52, 23, tzinfo=timezone.utc)     # 주간 창의 4/7 지점


def out(*groups):
    return {"command": {"data": {"groups": [{"name": n, "buckets": b} for n, b in groups]}}}


def week(left):
    return {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": left, "reset_time": "2027-01-02T05:52:23Z"}


u = parse_gemini(out(("Claude and GPT models", [week(0.1)]), ("Gemini Models", [week(0.75)])), NOW)
assert round(u["secondary"]["used_percent"]) == 25 and "primary" not in u      # 남은 75% → 쓴 25%, Claude 묶음은 무시
assert u["_pace"]["secondary"]["willLastToReset"] is True
assert parse_gemini(out(("Gemini Models", [week(0.2)])), NOW)["_pace"]["secondary"]["willLastToReset"] is False
start = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
assert parse_gemini(out(("Gemini Models", [week(0.95)])), start)["_pace"] == {}  # 막 시작한 창은 예측 안 함
for bad in ({}, out(("Gemini Models", [{"id": "gemini-weekly", "window": "weekly"}]))):   # 값이 없으면 0%가 아니라 실패
    try:
        parse_gemini(bad, NOW)
    except RuntimeError:
        continue
    raise AssertionError(bad)
print("ok")
