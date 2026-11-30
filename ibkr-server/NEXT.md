# IBKR (Saudi) - where we stopped

- `setup.sh`: one-shot VPS setup (IB Gateway + token-protected HTTPS bridge). Dry-run tested with stubs only.
- `oneliner.txt`: the same script as a single paste line (`echo ... | base64 -d | gunzip | sudo bash`).
- Not done yet: running it on the LightNode server, and the bot button «🔗 ربط حساب IBKR - سعودي».

Next step: run the one-liner on LightNode (Ubuntu, 2GB+ RAM, ports 80/443 open), then put
IBKR_BRIDGE_URL and IBKR_BRIDGE_TOKEN in Render. After that: test /health and a quote for 2222
(Aramco) on the bridge, then add the IBKR button under «ربط حساب Alpaca» without touching other buttons.

`tests/e2e_bot_test.py`: end-to-end test of the bot with fake Telegram/Alpaca/Claude
(expects the bot code at /home/user/alpaca-bot and a venv with requirements.txt).
