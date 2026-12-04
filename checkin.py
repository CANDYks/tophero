import os
import random
import re
import sys
import time
import urllib.parse
import requests

# 開啟即時輸出，讓 GitHub Actions 立刻顯示進度
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

SITE_ID = 1028526
PROJECT_ID = 1028637
FALLBACK_ACTIVITY_IDS = [1113663, 1113434]
COOLDOWN_MINUTES = 15  # 遇到 code=10017 時等待的分鐘數

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
MANUAL_CODES_RAW = os.environ.get("MANUAL_CODES", "").strip()

BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json",
    "origin": "https://store.topheroes.com",
    "referer": "https://store.topheroes.com/tw",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/157.0.0.0 Safari/537.36"
    ),
}

JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def mask_uid(pid: str) -> str:
    """遮蔽 UID，只保留後四碼保護隱私"""
    return f"****{pid[-4:]}" if len(pid) > 4 else "****"


def notify_discord(message: str):
    if not DISCORD_WEBHOOK:
        return
    chunk_size = 1800
    for i in range(0, len(message), chunk_size):
        try:
            requests.post(
                DISCORD_WEBHOOK,
                json={"content": message[i : i + chunk_size]},
                timeout=10,
            )
        except Exception as e:
            print(f"Discord 通知發送失敗: {e}")


def sleep_with_heartbeat(total_minutes: int, step_minutes: int = 5):
    """分段等待並印出剩餘時間，避免畫面久沒動靜"""
    remaining = total_minutes
    while remaining > 0:
        chunk = min(step_minutes, remaining)
        time.sleep(chunk * 60)
        remaining -= chunk
        if remaining > 0:
            print(f"   ⏳ 冷卻中，還剩 {remaining} 分鐘...")


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    max_retries: int = 3,
    base_wait: int = 12,
    **kwargs,
):
    for attempt in range(1, max_retries + 1):
        resp = session.request(method, url, timeout=15, **kwargs)
        if resp.status_code != 429 or attempt == max_retries:
            return resp
        retry_after = resp.headers.get("Retry-After")
        wait_sec = (
            min(int(retry_after), 30)
            if (retry_after and retry_after.isdigit())
            else base_wait * attempt
        )
        print(f"⏳ 觸發頻率限制 (429)，等待 {wait_sec} 秒後重試 ({attempt}/{max_retries - 1})...")
        time.sleep(wait_sec)
    return resp


def extract_token(resp: requests.Response, session: requests.Session) -> str:
    for v in session.cookies.values():
        m = JWT_PATTERN.search(urllib.parse.unquote(str(v)))
        if m:
            return m.group(0)
    for v in resp.headers.values():
        m = JWT_PATTERN.search(urllib.parse.unquote(str(v)))
        if m:
            return m.group(0)
    m = JWT_PATTERN.search(resp.text)
    return m.group(0) if m else ""


def load_accounts() -> list[tuple[str, str]]:
    accounts = []
    raw_accounts = os.environ.get("ACCOUNTS", "").strip()
    if raw_accounts:
        for line in re.split(r"[\n,]+", raw_accounts):
            line = line.strip()
            if ":" in line:
                pid, sid = line.split(":", 1)
                if pid.strip() and sid.strip():
                    accounts.append((pid.strip(), sid.strip()))
    else:
        pid = os.environ.get("PLAYER_ID", "").strip()
        sid = os.environ.get("SERVER_ID", "").strip()
        if pid and sid:
            accounts.append((pid, sid))
    return accounts


def parse_manual_codes() -> list[str]:
    if not MANUAL_CODES_RAW:
        return []
    codes = [c.strip() for c in re.split(r"[\s,，]+", MANUAL_CODES_RAW) if c.strip()]
    return list(dict.fromkeys(codes))


def fetch_candidate_activity_ids() -> list[int]:
    """從官網首頁 HTML 撈出可能的簽到活動編號"""
    try:
        resp = requests.get(
            "https://store.topheroes.com/tw",
            headers={
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "accept-language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                "cookie": "lang=tw",
                "user-agent": BASE_HEADERS["user-agent"],
            },
            timeout=15,
        )
        resp.raise_for_status()
        text = resp.text.replace('\\"', '"')

        raw_ids: list[str] = []
        for m in re.finditer(r"(?:sign[-_]?in|signIn|簽到)", text, re.IGNORECASE):
            snippet = text[max(0, m.start() - 250) : m.end() + 250]
            raw_ids.extend(re.findall(r'"(?:activity_)?id"\s*:\s*"?(\d{5,9})"?', snippet))

        raw_ids.extend(re.findall(r'"activity_?[iI]d"\s*:\s*"?(\d{5,9})"?', text))
        raw_ids.extend(re.findall(r"activity_id=(\d{5,9})", text))

        exclude = {SITE_ID, PROJECT_ID, 1002558}
        candidates = [int(x) for x in dict.fromkeys(raw_ids) if int(x) not in exclude][:12]
        return candidates
    except Exception as e:
        print(f"⚠️ 掃描官網首頁失敗：{e}")
        return []


def verify_sign_in_activities(
    session: requests.Session, token: str, candidates: list[int]
) -> list[int]:
    if not candidates:
        return FALLBACK_ACTIVITY_IDS

    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }
    valid_ids = []

    for cid in candidates:
        url = (
            "https://store.topheroes.com/api/v2/store/sale/biz/sign-in-list"
            f"?page_size=10&site_id={SITE_ID}&page_no=1&activity_id={cid}"
        )
        try:
            resp = request_with_retry(
                session, "GET", url, max_retries=2, base_wait=8, headers=headers
            )
            if resp.ok:
                body = resp.json()
                if body.get("code") == 1:
                    data = body.get("data")
                    has_items = (isinstance(data, list) and len(data) > 0) or (
                        isinstance(data, dict)
                        and any(isinstance(v, list) and len(v) > 0 for v in data.values())
                    )
                    if has_items:
                        valid_ids.append(cid)
        except Exception:
            pass
        time.sleep(0.8)

    if valid_ids:
        print(f"✅ 自動確認當期有效簽到活動：{valid_ids}")
        return valid_ids

    return FALLBACK_ACTIVITY_IDS


def login_player(session: requests.Session, player_id: str, server_id: str) -> str:
    login_url = "https://store.topheroes.com/api/v2/store/login/player"
    login_payload = {
        "site_id": SITE_ID,
        "player_id": player_id,
        "server_id": server_id,
        "device": "pc",
    }
    login_resp = request_with_retry(
        session, "POST", login_url, max_retries=3, base_wait=12, json=login_payload
    )
    login_resp.raise_for_status()
    token = extract_token(login_resp, session)
    if not token:
        raise RuntimeError(f"登入失敗，找不到 Token：{login_resp.text[:150]}")
    return token


def checkin_activities(
    session: requests.Session, token: str, activity_ids: list[int]
) -> tuple[bool, str]:
    checkin_url = "https://store.topheroes.com/api/v2/store/sale/biz/sign-in/gift/receive"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    details = []
    all_ok = True

    for i, act_id in enumerate(activity_ids):
        payload = {
            "sign_in_type": 1,
            "site_id": SITE_ID,
            "activity_id": act_id,
        }
        resp = request_with_retry(
            session, "POST", checkin_url, max_retries=3, base_wait=10, headers=headers, json=payload
        )
        try:
            data = resp.json()
            code = data.get("code")
            msg = data.get("message") or data.get("data") or ""
            if code == 1:
                details.append(f"[{act_id}] ✅成功")
            elif code == 10003:
                details.append(f"[{act_id}] ⏭️已簽到/略過")
            else:
                all_ok = False
                details.append(f"[{act_id}] ⚠️code={code}({msg})")
        except Exception:
            all_ok = False
            details.append(f"[{act_id}] ❌HTTP {resp.status_code}")

        if i < len(activity_ids) - 1:
            time.sleep(1.5)

    return all_ok, " ｜ ".join(details)


def redeem_manual_codes(
    session: requests.Session, token: str, gift_codes: list[str]
) -> str:
    if not gift_codes:
        return ""

    redeem_url = "https://store.topheroes.com/api/v2/store/redemption/redeem"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    parts = []
    max_cooldown_retries = 2  # 單一禮包碼遇到 10017 最多等 15 分鐘重試 2 次

    for i, code in enumerate(gift_codes):
        payload = {
            "project_id": PROJECT_ID,
            "redemption_code": code,
        }
        result_text = None

        for cd_attempt in range(max_cooldown_retries + 1):
            try:
                resp = request_with_retry(
                    session,
                    "POST",
                    redeem_url,
                    max_retries=3,
                    base_wait=10,
                    headers=headers,
                    json=payload,
                )
                if resp.status_code == 429:
                    result_text = f"{code}:⏳限流(429)"
                    break

                data = resp.json()
                code_val = data.get("code")
                msg = str(data.get("message") or data.get("msg") or "")

                if code_val == 1:
                    result_text = f"{code}:✅成功"
                    break
                elif code_val == 80006:
                    result_text = f"{code}:⏭️已領過"
                    break
                elif code_val == 10017 or "操作频繁" in msg or "操作頻繁" in msg:
                    if cd_attempt < max_cooldown_retries:
                        print(
                            f"   ⏳ [{code}] 觸發操作頻繁 (code=10017)，"
                            f"等待 {COOLDOWN_MINUTES} 分鐘後重試 ({cd_attempt + 1}/{max_cooldown_retries})..."
                        )
                        sleep_with_heartbeat(COOLDOWN_MINUTES)
                        continue
                    result_text = f"{code}:⏳冷卻逾時(10017)"
                    break
                else:
                    result_text = f"{code}:⏭️code={code_val}({msg})"
                    break
            except Exception as e:
                result_text = f"{code}:❌錯誤({e})"
                break

        parts.append(result_text)

        if i < len(gift_codes) - 1:
            time.sleep(random.uniform(5.5, 7.5))

    return " ｜ 🎁 " + ", ".join(parts)


def main():
    accounts = load_accounts()
    if not accounts:
        print("❌ 找不到任何帳號設定，請檢查 Secrets 中的 ACCOUNTS 或 PLAYER_ID/SERVER_ID。")
        raise SystemExit(1)

    gift_codes = parse_manual_codes()
    print(
        f"🚀 開始執行，共 {len(accounts)} 個帳號"
        + (f"，手動禮包碼：{gift_codes}" if gift_codes else "（純簽到）")
    )

    candidate_ids = fetch_candidate_activity_ids()
    active_ids: list[int] | None = None

    results = []
    has_error = False

    for idx, (pid, sid) in enumerate(accounts):
        masked = mask_uid(pid)
        print(f"▶ [{idx + 1}/{len(accounts)}] 正在處理帳號 `{masked}`...")
        session = requests.Session()
        session.headers.update(BASE_HEADERS)
        try:
            token = login_player(session, pid, sid)
            if active_ids is None:
                active_ids = verify_sign_in_activities(session, token, candidate_ids)

            ok, detail = checkin_activities(session, token, active_ids)
            redeem_summary = redeem_manual_codes(session, token, gift_codes)

            status = "✅" if ok else "⚠️"
            if not ok:
                has_error = True
            line = f"{status} 帳號 `{masked}`：{detail}{redeem_summary}"
        except Exception as e:
            has_error = True
            line = f"❌ 帳號 `{masked}` 執行錯誤：{e}"

        print(line)
        results.append(line)

        if idx < len(accounts) - 1:
            time.sleep(random.uniform(8, 11))

    header = f"🎮 **王國之歌自動簽到結果**（簽到：`{active_ids}`）\n"
    notify_discord(header + "\n".join(results))

    if has_error:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
