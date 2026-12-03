import os
import random
import re
import time
import urllib.parse
import requests

SITE_ID = 1028526
PROJECT_ID = 1028637
FALLBACK_ACTIVITY_IDS = [1113663, 1113434]
AUTO_CODES_URL = "https://autopheroes.space/api/public/state"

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
CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,32}$")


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


def request_with_retry(
    session: requests.Session, method: str, url: str, max_retries: int = 4, **kwargs
):
    for attempt in range(1, max_retries + 1):
        resp = session.request(method, url, timeout=15, **kwargs)
        if resp.status_code != 429:
            return resp
        retry_after = resp.headers.get("Retry-After")
        wait_sec = (
            int(retry_after)
            if (retry_after and retry_after.isdigit())
            else 15 * attempt
        )
        print(f"⏳ 觸發頻率限制 (429)，等待 {wait_sec} 秒後進行第 {attempt} 次重試...")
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


def _is_inactive_entry(item: dict) -> bool:
    for key in ("active", "is_active", "isActive", "enabled", "valid", "isValid"):
        if key in item and item[key] is False:
            return True
    for key in ("expired", "is_expired", "isExpired", "disabled"):
        if key in item and item[key] is True:
            return True
    if "status" in item:
        status_val = str(item["status"]).strip().lower()
        if status_val in {"inactive", "expired", "disabled", "invalid", "0", "false"}:
            return True
    return False


def _extract_codes_recursive(obj, found: list[str]):
    if isinstance(obj, list):
        for elem in obj:
            _extract_codes_recursive(elem, found)
    elif isinstance(obj, dict):
        # 略過語系選單物件，避免誤抓語系代碼
        if not any(k in obj for k in ("locale", "language", "nativeName")):
            for key in ("code", "gift_code", "giftCode", "redemption_code", "redemptionCode"):
                val = obj.get(key)
                if isinstance(val, str):
                    candidate = val.strip()
                    if CODE_PATTERN.match(candidate) and not _is_inactive_entry(obj):
                        found.append(candidate)
                        break
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _extract_codes_recursive(v, found)


def fetch_gift_codes() -> list[str]:
    """合併手動輸入與 autopheroes.space 的有效禮包碼"""
    codes: list[str] = []

    if MANUAL_CODES_RAW:
        for c in re.split(r"[\s,，]+", MANUAL_CODES_RAW):
            c = c.strip()
            if c:
                codes.append(c)

    try:
        resp = requests.get(
            AUTO_CODES_URL,
            headers={
                "accept": "application/json, */*",
                "user-agent": BASE_HEADERS["user-agent"],
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        auto_found: list[str] = []
        _extract_codes_recursive(data, auto_found)
        codes.extend(auto_found)
        if auto_found:
            print(f"🎁 從 autopheroes.space 抓到 {len(auto_found)} 組有效禮包碼：{list(dict.fromkeys(auto_found))}")
        else:
            print(f"⚠️ 未從 autopheroes.space 解析到禮包碼，回應前 300 字：{resp.text[:300]}")
    except Exception as e:
        print(f"⚠️ 抓取 autopheroes.space 禮包碼失敗：{e}")

    # 去重並保留順序
    return list(dict.fromkeys(codes))


def fetch_candidate_activity_ids() -> list[int]:
    """從官網首頁 HTML 撈出所有可能的活動編號"""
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
        raw_ids.extend(re.findall(r'"activity_?[iI]d"\s*:\s*"?(\d{5,9})"?', text))
        raw_ids.extend(re.findall(r"activity_id=(\d{5,9})", text))

        for m in re.finditer(r"(?:sign[-_]?in|signIn|簽到)", text, re.IGNORECASE):
            snippet = text[max(0, m.start() - 250) : m.end() + 250]
            raw_ids.extend(re.findall(r'"(?:activity_)?id"\s*:\s*"?(\d{5,9})"?', snippet))

        exclude = {SITE_ID, PROJECT_ID, 1002558}
        candidates = [int(x) for x in dict.fromkeys(raw_ids) if int(x) not in exclude]
        print(f"🔎 首頁掃描到候選活動編號：{candidates}")
        return candidates
    except Exception as e:
        print(f"⚠️ 掃描官網首頁失敗：{e}")
        return []


def verify_sign_in_activities(
    session: requests.Session, token: str, candidates: list[int]
) -> list[int]:
    """透過 sign-in-list 驗證哪些編號是有效的簽到活動"""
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
            resp = request_with_retry(session, "GET", url, headers=headers)
            if resp.ok:
                body = resp.json()
                if body.get("code") == 1:
                    data = body.get("data")
                    has_items = False
                    if isinstance(data, list) and len(data) > 0:
                        has_items = True
                    elif isinstance(data, dict):
                        has_items = any(
                            isinstance(v, list) and len(v) > 0 for v in data.values()
                        )
                    if has_items:
                        valid_ids.append(cid)
        except Exception:
            pass
        time.sleep(0.8)

    if valid_ids:
        print(f"✅ 自動確認當期有效簽到活動：{valid_ids}")
        return valid_ids

    print(f"⚠️ 未驗證出新簽到活動，改用備援編號：{FALLBACK_ACTIVITY_IDS}")
    return FALLBACK_ACTIVITY_IDS


def login_player(session: requests.Session, player_id: str, server_id: str) -> str:
    login_url = "https://store.topheroes.com/api/v2/store/login/player"
    login_payload = {
        "site_id": SITE_ID,
        "player_id": player_id,
        "server_id": server_id,
        "device": "pc",
    }
    login_resp = request_with_retry(session, "POST", login_url, json=login_payload)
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
        resp = request_with_retry(session, "POST", checkin_url, headers=headers, json=payload)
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


def redeem_gift_codes(
    session: requests.Session, token: str, gift_codes: list[str]
) -> str:
    if not gift_codes:
        return ""

    redeem_url = "https://store.topheroes.com/api/v2/store/redemption/redeem"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    succeeded = []
    skipped = 0

    for i, code in enumerate(gift_codes):
        payload = {
            "project_id": PROJECT_ID,
            "redemption_code": code,
        }
        try:
            resp = request_with_retry(session, "POST", redeem_url, headers=headers, json=payload)
            data = resp.json()
            if data.get("code") == 1:
                succeeded.append(code)
            else:
                skipped += 1
        except Exception:
            skipped += 1

        if i < len(gift_codes) - 1:
            time.sleep(random.uniform(1.5, 2.5))

    if succeeded:
        return f" ｜ 🎁領到 {len(succeeded)} 組({', '.join(succeeded)})，略過 {skipped}"
    return f" ｜ 🎁無新碼可領(略過 {skipped})"


def main():
    accounts = load_accounts()
    if not accounts:
        print("❌ 找不到任何帳號設定，請檢查 Secrets 中的 ACCOUNTS 或 PLAYER_ID/SERVER_ID。")
        raise SystemExit(1)

    candidate_ids = fetch_candidate_activity_ids()
    gift_codes = fetch_gift_codes()
    active_ids: list[int] | None = None

    results = []
    has_error = False

    for idx, (pid, sid) in enumerate(accounts):
        session = requests.Session()
        session.headers.update(BASE_HEADERS)
        try:
            token = login_player(session, pid, sid)
            if active_ids is None:
                active_ids = verify_sign_in_activities(session, token, candidate_ids)

            ok, detail = checkin_activities(session, token, active_ids)
            redeem_summary = redeem_gift_codes(session, token, gift_codes)

            status = "✅" if ok else "⚠️"
            if not ok:
                has_error = True
            line = f"{status} 帳號 `{pid}` ({sid})：{detail}{redeem_summary}"
        except Exception as e:
            has_error = True
            line = f"❌ 帳號 `{pid}` ({sid}) 執行錯誤：{e}"

        print(line)
        results.append(line)

        if idx < len(accounts) - 1:
            time.sleep(random.uniform(8, 11))

    header = f"🎮 **王國之歌自動簽到＆禮包碼結果**（簽到：`{active_ids}`，禮包碼：`{len(gift_codes)}` 組）\n"
    notify_discord(header + "\n".join(results))

    if has_error:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
