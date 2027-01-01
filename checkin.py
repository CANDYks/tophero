import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.parse
from datetime import date, timedelta

import requests

# 開啟即時輸出，讓 GitHub Actions 立刻顯示進度
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

SITE_ID = 1028526
PROJECT_ID = 1028637
FALLBACK_ACTIVITY_IDS = [1113434]
# 使用者已確認此活動結束；僅排除此已知活動。
ENDED_ACTIVITY_IDS = {1113743}
TYPE2_ACTIVITY_IDS = {1113743}  # 7 天/限時活動簽到（支援正常簽到與補簽）
AUTO_CODES_URL = "https://autopheroes.space/api/public/state"
REDEEM_CACHE_FILE = "redeemed_codes.json"

BATCH_SIZE = 4              # 每批跑幾個帳號（含查清單與補簽，壓在 20 次請求上限內）
BATCH_COOLDOWN_MINUTES = 12  # 批次之間主動休息的分鐘數
COOLDOWN_10017_MINUTES = 11  # 單帳操作頻繁 (10017) 等待分鐘數
COOLDOWN_429_MINUTES = 16    # 遇到 IP 限流 (429) 自動休眠分鐘數
MAX_IP_COOLDOWNS = 8         # 單輪最多因 429 自動休眠幾次
MAX_RUN_SECONDS = 5 * 3600   # 最多跑 5 小時，避免撞到 GitHub 6 小時強殺導致快取沒存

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
GLOBAL_INVALID_KEYWORDS = (
    "過期",
    "过期",
    "expired",
    "不存在",
    "does not exist",
    "無效",
    "无效",
    "invalid",
)


def mask_uid(pid: str) -> str:
    """遮蔽 UID，只保留後四碼保護隱私"""
    return f"****{pid[-4:]}" if len(pid) > 4 else "****"


def cache_key_for(pid: str) -> str:
    """將 UID 雜湊後作為快取鍵，避免快取檔存有原始 UID"""
    return hashlib.sha256(pid.encode("utf-8")).hexdigest()[:16]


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
    """分段等待並印出剩餘時間"""
    remaining = total_minutes
    while remaining > 0:
        chunk = min(step_minutes, remaining)
        time.sleep(chunk * 60)
        remaining -= chunk
        if remaining > 0:
            print(f"   ⏳ 休息中，還剩 {remaining} 分鐘...")


def is_time_nearly_up(start_time: float, extra_seconds: int = 0) -> bool:
    return (time.monotonic() - start_time + extra_seconds) >= MAX_RUN_SECONDS


class RateLimitDeferred(Exception):
    """Stop this batch rather than continuing to send requests after HTTP 429."""


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    max_retries: int = 2,
    base_wait: int = 10,
    allow_long_cooldown: bool = True,
    ip_state: dict[str, int] | None = None,
    start_time: float | None = None,
    **kwargs,
):
    from email.utils import parsedate_to_datetime
    from datetime import datetime, timezone

    resp = session.request(method, url, timeout=15, **kwargs)
    if resp.status_code != 429:
        return resp
    if not allow_long_cooldown or ip_state is None or start_time is None:
        raise RateLimitDeferred("HTTP 429：停止本批，留待下次排程")
    count = ip_state.get("cooldowns", 0)
    wait = COOLDOWN_429_MINUTES * 60 * (2 ** min(count, 3))
    raw = resp.headers.get("Retry-After", "")
    try:
        seconds = int(raw) if raw.isdigit() else (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
        wait = max(wait, seconds)
    except (ValueError, TypeError, OverflowError):
        pass
    if count >= MAX_IP_COOLDOWNS or is_time_nearly_up(start_time, wait + 30):
        raise RateLimitDeferred("HTTP 429：等待超出安全時限，留待下次排程")
    ip_state["cooldowns"] = count + 1
    print(f"⏳ HTTP 429：遵守冷卻時間，等待 {wait / 60:.1f} 分鐘後僅重試一次")
    sleep_with_heartbeat(wait / 60, step_minutes=5)
    resp = session.request(method, url, timeout=15, **kwargs)
    if resp.status_code == 429:
        raise RateLimitDeferred("HTTP 429：冷卻後仍限流，停止本批")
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


def slice_accounts(
    accounts: list[tuple[str, str]], batch_idx: int, total_batches: int
) -> list[tuple[str, str]]:
    """將帳號平均分給對應的批次"""
    if total_batches <= 1:
        return accounts
    n = len(accounts)
    start = (n * (batch_idx - 1)) // total_batches
    end = (n * batch_idx) // total_batches
    return accounts[start:end]


def fetch_gift_codes() -> tuple[list[str], set[str]]:
    """合併手動輸入與 autopheroes.space 最新 10 筆中的 active 禮包碼"""
    manual_codes = [
        c.strip() for c in re.split(r"[\s,，]+", MANUAL_CODES_RAW) if c.strip()
    ]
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
        raw_codes = data.get("codes", [])
        auto_codes = [
            str(item["code"]).strip()
            for item in raw_codes[:10]
            if isinstance(item, dict) and item.get("active") is True and item.get("code")
        ]
        codes.extend(auto_codes)
        print(f"🎁 從 autopheroes.space 抓到 {len(auto_codes)} 組最新有效碼：{auto_codes}")
    except Exception as e:
        print(f"⚠️ 抓取 autopheroes.space 禮包碼失敗：{e}")

    return list(dict.fromkeys(codes)), set(manual_codes)


def fetch_candidate_activity_ids() -> list[int]:
    """從官網首頁 HTML（含 __NUXT_DATA__ 扁平陣列）撈出可能的簽到活動編號"""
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

        raw_ids: list[int] = []

        # 方法一：解析 Nuxt 扁平陣列（__NUXT_DATA__），追蹤 activity_id 指標
        nuxt_match = re.search(
            r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>',
            resp.text,
            re.DOTALL | re.IGNORECASE,
        )
        if nuxt_match:
            try:
                payload = json.loads(nuxt_match.group(1))
                if isinstance(payload, list):
                    for item in payload:
                        if not isinstance(item, dict):
                            continue
                        for key in (
                            "activity_id",
                            "activityId",
                            "sign_in_activity_id",
                            "signInActivityId",
                        ):
                            if key not in item:
                                continue
                            val = item[key]
                            if isinstance(val, int) and 0 <= val < len(payload):
                                target = payload[val]
                                if isinstance(target, int) and 100000 <= target <= 99999999:
                                    raw_ids.append(target)
                                elif (
                                    isinstance(target, str)
                                    and target.isdigit()
                                    and 6 <= len(target) <= 8
                                ):
                                    raw_ids.append(int(target))
                            elif isinstance(val, int) and 100000 <= val <= 99999999:
                                raw_ids.append(val)
            except Exception:
                pass

        # 方法二：比對首頁活動區塊特徵（如 ...jpg",1113434,"#ffffff"）
        for x in re.findall(
            r'\.(?:jpg|jpeg|png|webp)",\s*(\d{6,8})\s*,"#[0-9a-fA-F]{3,8}"', text
        ):
            raw_ids.append(int(x))

        # 方法三：備用比對一般 JSON 鍵值格式
        for x in re.findall(r'"activity_?[iI]d"\s*:\s*"?(\d{6,8})"?', text):
            raw_ids.append(int(x))
        for x in re.findall(r"activity_id=(\d{6,8})", text):
            raw_ids.append(int(x))

        exclude = {SITE_ID, PROJECT_ID, 1002558}
        candidates = [x for x in dict.fromkeys(raw_ids) if x not in exclude]
        print(f"🔎 首頁掃描到候選活動編號：{candidates}")
        return candidates
    except Exception as e:
        print(f"⚠️ 掃描官網首頁失敗：{e}")
        return []


def verify_sign_in_activities(
    session: requests.Session, token: str, candidates: list[int]
) -> list[int]:
    all_candidates = [cid for cid in dict.fromkeys(candidates)
                      if cid not in ENDED_ACTIVITY_IDS and cid not in FALLBACK_ACTIVITY_IDS]

    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }
    valid_ids = []

    for cid in all_candidates:
        url = (
            "https://store.topheroes.com/api/v2/store/sale/biz/sign-in-list"
            f"?page_size=10&site_id={SITE_ID}&page_no=1&activity_id={cid}"
        )
        try:
            resp = request_with_retry(
                session,
                "GET",
                url,
                max_retries=2,
                base_wait=8,
                allow_long_cooldown=False,
                headers=headers,
            )
            if resp.status_code == 429:
                print(f"⚠️ 驗證活動 [{cid}] 時遇到 429 限流，停止額外活動驗證")
                break
            elif resp.ok:
                body = resp.json()
                if body.get("code") == 10000:
                    print(f"⏭️ 活動 [{cid}] 已結束/未開放，本帳號本次略過")
                elif body.get("code") == 1:
                    data = body.get("data")
                    rows = data.get("sign_in_list") if isinstance(data, dict) else None
                    has_items = (isinstance(data, dict) and str(data.get("activity_id")) == str(cid)
                        and isinstance(rows, list) and bool(rows)
                        and all(isinstance(x, dict) and type(x.get("day_no")) is int
                                and type(x.get("is_sign_in")) is bool
                                and type(x.get("is_available_sign_in")) is bool for x in rows))
                    if has_items:
                        valid_ids.append(cid)
        except RateLimitDeferred:
            raise
        except Exception as e:
            print(f"⚠️ 驗證活動 [{cid}] 發生錯誤：{e}")
        time.sleep(0.8)

    merged = list(dict.fromkeys([*FALLBACK_ACTIVITY_IDS, *valid_ids]))
    print(f"✅ 本次執行的簽到活動：{merged}")
    return merged


def login_player(
    session: requests.Session,
    player_id: str,
    server_id: str,
    ip_state: dict[str, int],
    start_time: float,
) -> str:
    login_url = "https://store.topheroes.com/api/v2/store/login/player"
    login_payload = {
        "site_id": SITE_ID,
        "player_id": player_id,
        "server_id": server_id,
        "device": "pc",
    }
    login_resp = request_with_retry(
        session,
        "POST",
        login_url,
        max_retries=2,
        base_wait=12,
        allow_long_cooldown=True,
        ip_state=ip_state,
        start_time=start_time,
        json=login_payload,
    )
    login_resp.raise_for_status()
    token = extract_token(login_resp, session)
    if not token:
        raise RuntimeError(f"登入失敗，找不到 Token：{login_resp.text[:150]}")
    return token


def checkin_type2_activity(
    session: requests.Session,
    headers: dict[str, str],
    act_id: int,
    ip_state: dict[str, int],
    start_time: float,
    allow_makeup: bool = True,
) -> tuple[bool, str]:
    """處理 7 天/限時活動簽到（自動區分正常簽到 type=1 與補簽 type=2）"""
    list_url = (
        "https://store.topheroes.com/api/v2/store/sale/biz/sign-in-list"
        f"?page_size=365&site_id={SITE_ID}&page_no=1&activity_id={act_id}"
    )
    list_resp = request_with_retry(
        session,
        "GET",
        list_url,
        max_retries=2,
        base_wait=10,
        allow_long_cooldown=True,
        ip_state=ip_state,
        start_time=start_time,
        headers=headers,
    )
    try:
        list_data = list_resp.json()
    except Exception:
        return False, f"[{act_id}] ❌讀取清單 HTTP {list_resp.status_code}"

    if list_data.get("code") != 1:
        code = list_data.get("code")
        msg = list_data.get("message") or ""
        if code == 10000:
            return True, f"[{act_id}] ⏭️活動已結束/未開放"
        return False, f"[{act_id}] ⚠️清單 code={code}({msg})"

    data_obj = list_data.get("data") or {}
    sign_in_list = data_obj.get("sign_in_list") or []
    remain_appending = int(data_obj.get("remain_appending_days") or 0)

    # 收集「正常可簽」與「可補簽」的格子
    tasks: list[tuple[int, bool]] = []  # (day_no, is_makeup)
    for item in sign_in_list:
        if item.get("is_sign_in") or item.get("is_expired"):
            continue
        day_no = int(item["day_no"])
        if item.get("is_available_sign_in") is True:
            tasks.append((day_no, False))
        elif allow_makeup and item.get("is_appending") is True and remain_appending > 0:
            tasks.append((day_no, True))
            remain_appending -= 1

    if not tasks:
        if not allow_makeup and any(isinstance(x, dict) and x.get("is_appending") is True for x in sign_in_list):
            return True, f"[{act_id}] ⚠️新活動補簽格式待確認"
        return True, f"[{act_id}] ⏭️已簽到/無可領天數"

    checkin_url = "https://store.topheroes.com/api/v2/store/sale/biz/sign-in/gift/receive"
    sub_results = []
    all_ok = True

    for i, (day_no, is_makeup) in enumerate(tasks):
        if is_makeup:
            appending_date = (date(1970, 1, 1) + timedelta(days=day_no)).isoformat()
            payload = {
                "sign_in_type": 2,
                "site_id": SITE_ID,
                "activity_id": act_id,
                "appending_date": appending_date,
                "day_no": day_no,
            }
            label = f"Day{day_no}(補)"
        else:
            payload = {
                "sign_in_type": 1,
                "site_id": SITE_ID,
                "activity_id": act_id,
                "day_no": day_no,
            }
            label = f"Day{day_no}"

        resp = request_with_retry(
            session,
            "POST",
            checkin_url,
            max_retries=2,
            base_wait=10,
            allow_long_cooldown=True,
            ip_state=ip_state,
            start_time=start_time,
            headers=headers,
            json=payload,
        )
        try:
            data = resp.json()
            code = data.get("code")
            msg = data.get("message") or data.get("data") or ""
            if code == 1:
                sub_results.append(f"{label}✅成功")
            elif code == 10003:
                sub_results.append(f"{label}⏭️已簽到")
            elif code == 10000:
                sub_results.append(f"{label}⏭️活動已結束")
            else:
                all_ok = False
                sub_results.append(f"{label}⚠️code={code}({msg})")
        except Exception:
            all_ok = False
            sub_results.append(f"{label}❌HTTP {resp.status_code}")

        if i < len(tasks) - 1:
            time.sleep(1.5)

    return all_ok, f"[{act_id}] " + ", ".join(sub_results)


def checkin_activities(
    session: requests.Session,
    token: str,
    activity_ids: list[int],
    ip_state: dict[str, int],
    start_time: float,
) -> tuple[bool, str]:
    checkin_url = "https://store.topheroes.com/api/v2/store/sale/biz/sign-in/gift/receive"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    details = []
    all_ok = True

    for i, act_id in enumerate(activity_ids):
        if act_id in TYPE2_ACTIVITY_IDS or act_id not in FALLBACK_ACTIVITY_IDS:
            ok_t2, msg_t2 = checkin_type2_activity(
                session, headers, act_id, ip_state, start_time,
                allow_makeup=act_id in TYPE2_ACTIVITY_IDS
            )
            if not ok_t2:
                all_ok = False
            details.append(msg_t2)
        else:
            payload = {
                "sign_in_type": 1,
                "site_id": SITE_ID,
                "activity_id": act_id,
            }
            resp = request_with_retry(
                session,
                "POST",
                checkin_url,
                max_retries=2,
                base_wait=10,
                allow_long_cooldown=True,
                ip_state=ip_state,
                start_time=start_time,
                headers=headers,
                json=payload,
            )
            try:
                data = resp.json()
                code = data.get("code")
                msg = data.get("message") or data.get("data") or ""
                if code == 1:
                    details.append(f"[{act_id}] ✅成功")
                elif code == 10003:
                    details.append(f"[{act_id}] ⏭️已簽到/略過")
                elif code == 10000:
                    details.append(f"[{act_id}] ⏭️活動已結束/未開放")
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
    ip_state: dict[str, int],
    start_time: float,
) -> str:
    if not gift_codes:
        return ""

    ckey = cache_key_for(player_id)
    done_set = set(cache.get(ckey, []))

    pending = [
        c
        for c in gift_codes
        if c not in global_invalid_codes and ((c in manual_codes) or (c not in done_set))
    ]
    if not pending:
        return " ｜ 🎁無新碼(已全數處理)"

    redeem_url = "https://store.topheroes.com/api/v2/store/redemption/redeem"
    headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }

    parts = []
    max_10017_retries = 2

    for i, code in enumerate(pending):
        if is_time_nearly_up(start_time):
            parts.append("⏱️達安全時限(其餘留待下次補領)")
            break

        payload = {
            "project_id": PROJECT_ID,
            "redemption_code": code,
        }
        result_text = None
        cd_10017_count = 0

        while True:
            try:
                resp = request_with_retry(
                    session,
                    "POST",
                    redeem_url,
                    max_retries=2,
                    base_wait=10,
                    allow_long_cooldown=True,
                    ip_state=ip_state,
                    start_time=start_time,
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
                    done_set.add(code)
                    result_text = f"{code}:✅成功"
                    break
                elif code_val == 80006:
                    done_set.add(code)
                    result_text = f"{code}:⏭️已領過"
                    break
                elif code_val == 10015 or any(
                    k in msg.lower() for k in GLOBAL_INVALID_KEYWORDS
                ):
                    done_set.add(code)
                    global_invalid_codes.add(code)
                    result_text = f"{code}:⏭️無效/過期"
                    print(
                        f"   ℹ️ 禮包碼 {code} 已過期/無效 (code={code_val}, {msg})，後續帳號自動略過"
                    )
                    break
                elif code_val == 10017 or "操作频繁" in msg or "操作頻繁" in msg:
                    if (
                        cd_10017_count < max_10017_retries
                        and not is_time_nearly_up(start_time, COOLDOWN_10017_MINUTES * 60)
                    ):
                        cd_10017_count += 1
                        print(
                            f"   ⏳ [{code}] 觸發操作頻繁 (code=10017)，"
                            f"等待 {COOLDOWN_10017_MINUTES} 分鐘後重試 ({cd_10017_count}/{max_10017_retries})..."
                        )
                        sleep_with_heartbeat(COOLDOWN_10017_MINUTES, step_minutes=5)
                        continue
                    result_text = f"{code}:⏳冷卻逾時(留待下次補領)"
                    break
                else:
                    done_set.add(code)
                    result_text = f"{code}:⏭️code={code_val}({msg})"
                    break
            except RateLimitDeferred:
                cache[ckey] = sorted(done_set)
                raise
            except Exception as e:
                result_text = f"{code}:❌錯誤({e})"
                break

        parts.append(result_text)

        if i < len(pending) - 1:
            time.sleep(random.uniform(6.0, 8.0))

    cache[ckey] = sorted(done_set)
    return " ｜ 🎁 " + ", ".join(parts)


def main():
    start_time = time.monotonic()
    all_accounts = load_accounts()
    if not all_accounts:
        print("❌ 找不到任何帳號設定，請檢查 Secrets 中的 ACCOUNTS 或 PLAYER_ID/SERVER_ID。")
        raise SystemExit(1)

    batch_idx = int(os.environ.get("BATCH_INDEX", "1") or "1")
    total_batches = int(os.environ.get("TOTAL_BATCHES", "1") or "1")
    accounts = slice_accounts(all_accounts, batch_idx, total_batches)
    if total_batches > 1:
        print(f"📦 第 {batch_idx}/{total_batches} 批：本次負責 {len(accounts)}/{len(all_accounts)} 個帳號")
    if not accounts:
        print("ℹ️ 本批次無分配帳號，直接結束。")
        return

    redeem_cache = load_redeem_cache()
    global_invalid_codes: set[str] = set()
    ip_state = {"cooldowns": 0}

    discovery = {}
    try:
        with open("discovery.json", encoding="utf-8") as f:
            discovery = json.load(f)
        if not isinstance(discovery, dict):
            discovery = {}
    except (OSError, ValueError):
        pass
    if isinstance(discovery.get("gift_codes"), list) and discovery["gift_codes"]:
        manual_codes = set(c.strip() for c in re.split(r"[\s,，]+", MANUAL_CODES_RAW) if c.strip())
        gift_codes = list(dict.fromkeys([*sorted(manual_codes), *[c for c in discovery["gift_codes"] if isinstance(c, str)]]))
    else:
        gift_codes, manual_codes = fetch_gift_codes()
    print(f"🚀 開始執行，共 {len(accounts)} 個帳號，本次檢查 {len(gift_codes)} 組禮包碼")

    raw_candidates = discovery.get("candidate_ids")
    candidate_ids = ([x for x in raw_candidates if type(x) is int and 100000 <= x <= 99999999]
                     if isinstance(raw_candidates, list) and raw_candidates else fetch_candidate_activity_ids())
    discovery_status = "瀏覽器掃描完成（不保證完整）" if discovery.get("browser_ok") else "瀏覽器偵測失敗或未執行，使用 HTML 備援"
    print(discovery_status)
    active_ids: list[int] | None = None

    results = []
    stats = dict(completed=0, failed=0, deferred=0, pending=0, signed=0, already=0, makeup=0, redeemed=0)
    issues = []
    seen_activities = set()
    has_error = False

    try:
        for idx, (pid, sid) in enumerate(accounts):
            if is_time_nearly_up(start_time):
                print("⏱️ 已達 5 小時安全存檔時限，先保存進度，其餘帳號留待下次自動接續。")
                stats["pending"] += len(accounts)-idx
                issues.extend(mask_uid(p) + " 未處理" for p, _ in accounts[idx:])
                has_error = True
                break

            masked = mask_uid(pid)
            print(f"▶ [{idx + 1}/{len(accounts)}] 正在處理帳號 `{masked}`...")
            session = requests.Session()
            session.headers.update(BASE_HEADERS)
            try:
                token = login_player(session, pid, sid, ip_state, start_time)
                active_ids = verify_sign_in_activities(session, token, candidate_ids)

                seen_activities.update(active_ids)
                ok, detail = checkin_activities(
                    session, token, active_ids, ip_state, start_time
                )
                redeem_summary = redeem_gift_codes(
                    session,
                    token,
                    pid,
                    gift_codes,
                    manual_codes,
                    redeem_cache,
                    global_invalid_codes,
                    ip_state,
                    start_time,
                )

                stats["makeup"] += detail.count("(補)✅成功")
                stats["signed"] += detail.count("✅成功") - detail.count("(補)✅成功")
                stats["already"] += detail.count("⏭️已簽到")
                stats["redeemed"] += redeem_summary.count(":✅成功")
                ok = ok and not any(x in redeem_summary for x in ("❌", "⏳"))
                stats["completed" if ok else "failed"] += 1
                if not ok: issues.append(masked + " 簽到或兌換異常")
                status = "✅" if ok else "⚠️"
                if not ok:
                    has_error = True
                line = f"{status} 帳號 `{masked}`：{detail}{redeem_summary}"
            except RateLimitDeferred as e:
                has_error = True
                stats["deferred"] += 1
                stats["pending"] += len(accounts)-idx-1
                issues.append(masked + " 限流延期")
                issues.extend(mask_uid(p) + " 未處理" for p, _ in accounts[idx+1:])
                line = f"⏳ 帳號 `{masked}` 限流延期：{e}"
                print(line)
                results.append(line)
                for pending_pid, _ in accounts[idx + 1:]:
                    results.append(f"⏳ 帳號 `{mask_uid(pending_pid)}` 尚未處理，留待下次排程")
                break
            except Exception as e:
                has_error = True
                stats["failed"] += 1
                issues.append(masked + " 執行錯誤")
                line = f"❌ 帳號 `{masked}` 執行錯誤：{e}"

            print(line)
            results.append(line)

            if idx < len(accounts) - 1:
                if (idx + 1) % BATCH_SIZE == 0 and not is_time_nearly_up(
                    start_time, BATCH_COOLDOWN_MINUTES * 60
                ):
                    print(
                        f"☕ 已完成 {idx + 1}/{len(accounts)} 個帳號，"
                        f"主動休息 {BATCH_COOLDOWN_MINUTES} 分鐘避開官網 20 次請求上限..."
                    )
                    sleep_with_heartbeat(BATCH_COOLDOWN_MINUTES, step_minutes=5)
                else:
                    time.sleep(random.uniform(8, 11))
    finally:
        save_redeem_cache(redeem_cache)

    from report import send
    report = dict(stats, batch=batch_idx, expected=len(accounts), issues=issues,
                  activities=sorted(seen_activities), codes=len(gift_codes),
                  seconds=int(time.monotonic()-start_time), cooldowns=ip_state["cooldowns"])
    with open(f"batch-report-{batch_idx}.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False)
    send([report])

    if has_error:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
