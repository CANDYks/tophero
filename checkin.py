name: Daily Check-in

on:
  schedule:
    - cron: "37 0 * * *" # 台灣時間 08:37（避開整點尖峰）
    - cron: "43 4 * * *" # 台灣時間 12:43（雙保險防漏簽）
  workflow_dispatch:
    inputs:
      codes:
        description: "手動領取禮包碼（多組用逗號隔開，留空則只執行簽到）"
        required: false
        default: ""

jobs:
  checkin:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: pip install requests

      - name: Run check-in script
        env:
          ACCOUNTS: ${{ secrets.ACCOUNTS }}
          PLAYER_ID: ${{ secrets.PLAYER_ID }}
          SERVER_ID: ${{ secrets.SERVER_ID }}
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
          MANUAL_CODES: ${{ github.event.inputs.codes }}
        run: python checkin.py
