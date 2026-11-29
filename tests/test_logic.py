#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三个不变量，外部看不出来，只能靠这里守：

  T1  200 但 renewal 为空 → 按「探针不可用」返回 None，绝不当成剩余 0 天
  T2  没进续期窗口 → 不 dispatch、不消费补证据次数
  T3  补证据次数封顶 3，到顶后不再 dispatch

直接 import 仓库根目录的真文件，不联网、不起浏览器。
`python tests/test_logic.py` 与 `python -m pytest -q tests` 都能跑。
"""

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 导入前固定环境，避免被本机真实变量影响
os.environ.update({
    "EMAIL": "t@example.com",
    "SERVER_IDS": "aa51a4eb",
    "TG_BOT_TOKEN": "",
    "TG_CHAT_ID": "",
    "GH_TOKEN": "",
    "MIN_HOURS_LEFT": "96",
})

import probe                  # noqa: E402
import liveness               # noqa: E402


class FakeResp:
    def __init__(self, code, text):
        self.status_code = code
        self.text = text

    def json(self):
        return json.loads(self.text)


def test_empty_renewal_is_unavailable():
    """T1：200 + renewal 为空 ≠ 剩余 0 天。"""
    def fake_get(url, **kw):
        return FakeResp(200, json.dumps({"success": True, "server": {"renewal": {}}}))

    original = probe.requests.get
    probe.requests.get = fake_get
    try:
        renewal, reason = probe.read_live("aa51a4eb", tries=1, wait=0, budget=30)
    finally:
        probe.requests.get = original

    assert renewal is None, f"空 renewal 必须返回 None，实际 {renewal!r}"
    assert "renewal 为空" in reason, f"原因要写明空 renewal，实际 {reason!r}"
    return True


def _harness(tmpdir, remaining_s):
    liveness.STATE = os.path.join(tmpdir, "liveness.json")
    liveness.MIN_HOURS_LEFT = 96.0
    liveness.api_alive = lambda tries=5, wait=8: (
        True, "HTTP 200 fake",
        {"expiresAt": "2026-12-05T00:00:00Z", "remainingSeconds": remaining_s},
        ["#1 200"])
    calls = {"dispatch": 0, "tg": 0}

    def fake_gh(method, path, body=None):
        calls["dispatch"] += 1
        return 204, {}

    liveness.gh = fake_gh
    liveness.tg = lambda text: calls.__setitem__("tg", calls["tg"] + 1)
    return calls


def test_out_of_window_does_not_consume():
    """T2：窗口外不 dispatch、不写计数。"""
    tmp = tempfile.mkdtemp()
    calls = _harness(tmp, remaining_s=200 * 3600)   # 200h > 96h
    rc = liveness.main()
    st = json.load(open(liveness.STATE, encoding="utf-8")) if os.path.exists(liveness.STATE) \
        else {"evidence_attempts": 0}
    assert rc == 0, f"窗口外应 exit 0，实际 {rc}"
    assert calls["dispatch"] == 0, f"窗口外不许 dispatch，实际 {calls['dispatch']} 次"
    assert st["evidence_attempts"] == 0, f"窗口外不许消费次数，实际 {st['evidence_attempts']}"
    return True


def test_cap_three_attempts():
    """T3：窗口内最多 3 次，到顶后静默。"""
    tmp = tempfile.mkdtemp()
    calls = _harness(tmp, remaining_s=10 * 3600)    # 10h < 96h
    for _ in range(5):
        liveness.main()
    st = json.load(open(liveness.STATE, encoding="utf-8"))
    assert calls["dispatch"] == liveness.MAX_EVIDENCE_ATTEMPTS, \
        f"dispatch 次数应为上限 {liveness.MAX_EVIDENCE_ATTEMPTS}，实际 {calls['dispatch']}"
    assert st["evidence_attempts"] == liveness.MAX_EVIDENCE_ATTEMPTS, \
        f"计数应停在上限，实际 {st['evidence_attempts']}"
    assert liveness.MAX_EVIDENCE_ATTEMPTS == 3, f"上限必须是 3，实际 {liveness.MAX_EVIDENCE_ATTEMPTS}"
    return True


if __name__ == "__main__":
    tests = [test_empty_renewal_is_unavailable,
             test_out_of_window_does_not_consume,
             test_cap_three_attempts]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {t.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
