import os
import re
import urllib.parse
import requests

SITE_ID = 1028526
ACTIVITY_ID = 1113663

PLAYER_ID = os.environ["PLAYER_ID"].strip()
SERVER_ID = os.environ["SERVER_ID"].strip()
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

# 自動匹配 JWT 格式的 Token (eyJ開頭的三段字串)
JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def notify_discord(message: str):
    if not DISCORD_WEBHOOK:
        return
    try:
        requests.post(DISCORD_WEBHOOK, json={"content": message}, timeout=10)
    except Exception as e:
        print(f"Discord 通知發送失敗: {e}")


def extract_token(resp: requests.Response, session: requests.Session) -> str:
    # 1. 掃描所有 Cookie
    for v in session.cookies.values():
        m = JWT_PATTERN.search(urllib.parse.unquote(str(v)))
        if m:
            return m.group(0)

    # 2. 掃描所有 Response Headers (如 Authorization / Set-Cookie)
    for v in resp.headers.values():
        m = JWT_PATTERN.search(urllib.parse.unquote(str(v)))
        if m:
            return m.group(0)

    # 3. 掃描整段回傳內文 (JSON Body)
    m = JWT_PATTERN.search(resp.text)
    if m:
        return m.group(0)

    return ""


def main():
    session = requests.Session()
    session.headers.update(BASE_HEADERS)

    # 1. 使用 UID 登入換取最新 Token
    login_url = "https://store.topheroes.com/api/v2/store/login/player"
    login_payload = {
        "site_id": SITE_ID,
        "player_id": PLAYER_ID,
        "server_id": SERVER_ID,
        "device": "pc",
    }
    login_resp = session.post(login_url, json=login_payload, timeout=15)
    login_resp.raise_for_status()

    token = extract_token(login_resp, session)
    if not token:
        msg = (
            f"❌ 登入失敗，找不到 Token。\n"
            f"Headers: {list(login_resp.headers.keys())}\n"
            f"回應：{login_resp.text}"
        )
        print(msg)
        notify_discord(msg)
        raise SystemExit(1)

    # 2. 帶上 Token 執行每日簽到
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

    result_text = checkin_resp.text
    print(f"HTTP {checkin_resp.status_code} | {result_text}")

    # 3. 發送結果通知
    msg = f"🎮 **王國之歌自動簽到結果**\n帳號：`{PLAYER_ID}` ({SERVER_ID})\n回應：`{result_text[:200]}`"
    notify_discord(msg)


if __name__ == "__main__":
    main()
