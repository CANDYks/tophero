import os
import re
import time
import urllib.parse
import requests

SITE_ID = 1028526
ACTIVITY_ID = 1113663
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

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


def notify_discord(message: str):
    if not DISCORD_WEBHOOK:
        return
    try:
        requests.post(DISCORD_WEBHOOK, json={"content": message}, timeout=10)
    except Exception as e:
        print(f"Discord 通知發送失敗: {e}")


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


def checkin_one(player_id: str, server_id: str) -> tuple[bool, str]:
    session = requests.Session()
    session.headers.update(BASE_HEADERS)

    login_url = "https://store.topheroes.com/api/v2/store/login/player"
    login_payload = {
        "site_id": SITE_ID,
        "player_id": player_id,
        "server_id": server_id,
        "device": "pc",
    }
    login_resp = session.post(login_url, json=login_payload, timeout=15)
    login_resp.raise_for_status()

    token = extract_token(login_resp, session)
    if not token:
        return False, f"登入失敗，找不到 Token：{login_resp.text[:150]}"

    checkin_url = "https://store.topheroes.com/api/v2/store/sale/biz/sign-in/gift/receive"
    checkin_headers = {
        "authorization": f"Bearer {token}",
        "cookie": f"lang=tw; site-token=Bearer%20{token}",
    }
    checkin_payload = {
        "sign_in_type": 1,
        "site_id": SITE_ID,
        "activity_id": ACTIVITY_ID,
    }
    checkin_resp = session.post(
        checkin_url, headers=checkin_headers, json=checkin_payload, timeout=15
    )
    return checkin_resp.ok, f"HTTP {checkin_resp.status_code} | {checkin_resp.text[:200]}"


def main():
    accounts = load_accounts()
    if not accounts:
        print("❌ 找不到任何帳號設定，請檢查 Secrets 中的 ACCOUNTS 或 PLAYER_ID/SERVER_ID。")
        raise SystemExit(1)

    results = []
    has_error = False

    for idx, (pid, sid) in enumerate(accounts):
        try:
            ok, detail = checkin_one(pid, sid)
            status = "✅" if ok else "❌"
            if not ok:
                has_error = True
            line = f"{status} 帳號 `{pid}` ({sid})：{detail}"
        except Exception as e:
            has_error = True
            line = f"❌ 帳號 `{pid}` ({sid}) 執行錯誤：{e}"

        print(line)
        results.append(line)

        if idx < len(accounts) - 1:
            time.sleep(2)

    notify_discord("🎮 **王國之歌自動簽到結果**\n" + "\n".join(results))

    if has_error:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
