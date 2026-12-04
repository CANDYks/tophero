import json
import os
import random
import re
import sys
import time
import urllib.parse
import requests

# 開啟即時輸出，讓 GitHub Actions 立刻顯示每一行進度
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

SITE_ID = 1028526
PROJECT_ID = 1028637
FALLBACK_ACTIVITY_IDS = [1113663, 1113434]
AUTO_CODES_URL = "https://autopheroes.space/api/public/state"
REDEEM_CACHE_FILE = "redeemed_codes.json"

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
GLOBAL_INVALID_KEYWORDS = ("過期", "过期", "expired", "不存在", "無效", "无效", "invalid")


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


def load_redeem_cache() -> dict[str, list[str]]:
    if not os.path.exists(REDEEM_CACHE_FILE):
        return {}
    try:
        with open(REDEEM_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        print(f"⚠️ 讀取禮包碼快取失敗，將重新建立：{e}")
    return {}


def save_redeem_cache(cache: dict[str, list[str]]):
    try:
        with open(REDEEM_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 寫入禮包碼快取失敗：{e}")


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
        if resp.status_code != 429:
            return resp
        if attempt == max_retries:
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


def _is_inactive_entry(item: dict) -> bool:
    for key in ("active", "is_active", "isActive", "enabled", "valid", "isValid"):
        if key in item and item[key] in (False, 0, "0", "false", "False"):
            return True
    for key in ("expired", "is_expired", "isExpired", "disabled", "inactive"):
        if key in item and item[key] in (True, 1, "1", "true", "True"):
            return True
    for key in ("status", "state"):
        if key in item:
            status_val = str(item[key]).strip().lower()
            if status_val in {"inactive", "expired", "disabled", "invalid", "ended", "0", "false"}:
                return True
    return False


def _extract_codes_recursive(obj, found: list[str]):
    if isinstance(obj, list):
        for elem in obj:
            _extract_codes_recursive(elem, found)
    elif isinstance(obj, dict):
        if not any(k in obj for k in ("locale", "language", "nativeName")):
            for key in ("code", "gift_code", "giftCode", "redemption_code", "redemptionCode"):
                val = obj.get(key)
                if isinstance(val, str):
                    candidate = val.strip()
                    if CODE_PATTERN.match(candidate) and not _is_inactive_entry(obj):
                        found.append(candidate)
                        break
        for k, v in obj.items():
            if any(w in str(k).lower() for w in ("inactive", "expired", "archived")):
                continue
            if isinstance(v, (dict, list)):
                _extract_codes_recursive(v, found)


def fetch_gift_codes() -> tuple[list[str], set[str]]:
    """回傳 (合併後的禮包碼清單, 手動輸入的禮包碼集合)"""
    manual_codes: list[str] = []
    if MANUAL_CODES_RAW:
        for c in re.split(r"[\s,，]+", MANUAL_CODES_RAW):
            c = c.strip()
            if c:
                manual_codes.append(c)

    codes = list(manual_codes)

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
        auto_unique = list(dict.fromkeys(auto_found))[:20]
        codes.extend(auto_unique)
        if auto_unique:
            print(f"🎁 從 autopheroes.space 抓到 {len(auto_unique)} 組禮包碼：{auto_unique}")
        else:
            print(f"⚠️ 未從 autopheroes.space 解析到禮包碼，回應前 300 字：{resp.text[:300]}")
    except Exception as e:
        print(f"⚠️ 抓取 autopheroes.space 禮包碼失敗：{e}")

    return list(dict.fromkeys(codes)), set(manual_codes)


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
            resp = request_with_retry(
                session, "GET", url, max_retries=2, base_wait=8, headers=headers
            )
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


def redeem_gift_codes(
    session: requests.Session,
    token: str,
    player_id: str,
    gift_codes: list[str],
    manual_codes: set[str],
    cache: dict[str, list[str]],
    global_invalid_codes: set[str],
    verbose: bool = False,
) -> str:
    if not gift_codes:
        return ""

    done_set = set(cache.get(player_id, []))
    # 手動輸入的禮包碼一律強制重試，不受快取限制
    pending = [
        c
        for c in gift_codes
        if (c in manual_codes) or (c not in done_set and c not in global_invalid_codes)
    ]
    if not pending:
        return " ｜ 🎁無新碼(已全數處理)"

    redeem_url = "https://store.topheroes.com/api/v2/store/redemption/redeem"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    succeeded = []
    skipped = 0
    rate_limited = 0
    consecutive_429 = 0

    for i, code in enumerate(pending):
        payload = {
            "project_id": PROJECT_ID,
            "redemption_code": code,
        }
        try:
            resp = request_with_retry(
                session, "POST", redeem_url, max_retries=2, base_wait=10, headers=headers, json=payload
            )
            if verbose or code in manual_codes:
                print(f"   ↳ [{code}] HTTP {resp.status_code} | {resp.text[:200]}")

            if resp.status_code == 429:
                rate_limited += 1
                consecutive_429 += 1
                if consecutive_429 >= 3:
                    remaining = len(pending) - 1 - i
                    rate_limited += remaining
                    print(f"   ⚠️ 連續觸發 429，保留剩餘 {remaining + 1} 組禮包碼待下次自動補領")
                    break
            else:
                consecutive_429 = 0
                data = resp.json()
                code_val = data.get("code")
                msg = str(data.get("message") or data.get("data") or "")
                done_set.add(code)
                if code_val == 1:
                    succeeded.append(code)
                else:
                    skipped += 1
                    if any(k in msg.lower() for k in GLOBAL_INVALID_KEYWORDS):
                        global_invalid_codes.add(code)
                        print(f"   ℹ️ 禮包碼 {code} 已過期/無效({msg})，後續帳號自動略過")
        except Exception as e:
            if verbose or code in manual_codes:
                print(f"   ↳ [{code}] 例外錯誤：{e}")
            skipped += 1

        if i < len(pending) - 1:
            time.sleep(random.uniform(5.5, 7.5))

    cache[player_id] = sorted(done_set)

    extra = f"，限流留待補領 {rate_limited}" if rate_limited else ""
    if succeeded:
        return f" ｜ 🎁領到 {len(succeeded)} 組({', '.join(succeeded)})，略過 {skipped}{extra}"
    return f" ｜ 🎁無新碼可領(略過 {skipped}{extra})"


def main():
    accounts = load_accounts()
    if not accounts:
        print("❌ 找不到任何帳號設定，請檢查 Secrets 中的 ACCOUNTS 或 PLAYER_ID/SERVER_ID。")
        raise SystemExit(1)

    print(f"🚀 開始執行，共 {len(accounts)} 個帳號")
    redeem_cache = load_redeem_cache()
    global_invalid_codes: set[str] = set()

    candidate_ids = fetch_candidate_activity_ids()
    gift_codes, manual_codes = fetch_gift_codes()
    active_ids: list[int] | None = None

    results = []
    has_error = False

    try:
        for idx, (pid, sid) in enumerate(accounts):
            print(f"▶ [{idx + 1}/{len(accounts)}] 正在處理帳號 `{pid}` ({sid})...")
            session = requests.Session()
            session.headers.update(BASE_HEADERS)
            try:
                token = login_player(session, pid, sid)
                if active_ids is None:
                    active_ids = verify_sign_in_activities(session, token, candidate_ids)

                ok, detail = checkin_activities(session, token, active_ids)
                redeem_summary = redeem_gift_codes(
                    session,
                    token,
                    pid,
                    gift_codes,
                    manual_codes,
                    redeem_cache,
                    global_invalid_codes,
                    verbose=(idx == 0),
                )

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
    finally:
        save_redeem_cache(redeem_cache)

    header = f"🎮 **王國之歌自動簽到＆禮包碼結果**（簽到：`{active_ids}`，禮包碼：`{len(gift_codes)}` 組）\n"
    notify_discord(header + "\n".join(results))

    if has_error:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
