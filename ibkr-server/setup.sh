#!/usr/bin/env bash
# One-shot setup for an IBKR bridge on a fresh Ubuntu/Debian VPS (e.g. LightNode).
# Installs Docker, runs IB Gateway (auto-login via IBC) + a small token-protected HTTPS bridge
# that the Telegram bot on Render talks to. Safe to run again: it keeps the existing token.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "شغّل السكربت كـ root (sudo)"; exit 1; }
DIR=/opt/ibkr-bridge
mkdir -p "$DIR/bridge"
cd "$DIR"

echo "=== إعداد سيرفر IBKR لبوت سليمان ==="
if [ -f .env ] && [ -f gateway.env ]; then
  echo "لقيت إعدادات سابقة، بستخدمها (لو تبي تغيرها احذف $DIR/.env و $DIR/gateway.env وشغل السكربت مرة ثانية)."
else
  read -rp "اسم مستخدم IBKR (حساب Paper للتجربة): " IB_USER </dev/tty
  read -rsp "كلمة مرور IBKR: " IB_PASS </dev/tty; echo
  read -rp "الوضع paper أو live [paper]: " IB_MODE </dev/tty
  IB_MODE=${IB_MODE:-paper}
  case "$IB_MODE" in paper|live) ;; *) echo "الوضع لازم paper أو live"; exit 1;; esac
  case "$IB_PASS$IB_USER" in *"'"*) echo "كلمة المرور فيها ' (علامة اقتباس)، غيرها في IBKR وجرب"; exit 1;; esac
  command -v openssl >/dev/null 2>&1 || { apt-get update -qq; apt-get install -y -qq openssl >/dev/null; }
  TOKEN=$(openssl rand -hex 32)
  umask 077
  # Single quotes: Docker Compose reads the values literally (no $ expansion).
  printf "TWS_USERID='%s'\nTWS_PASSWORD='%s'\n" "$IB_USER" "$IB_PASS" > gateway.env
  printf "TRADING_MODE=%s\nBRIDGE_TOKEN=%s\n" "$IB_MODE" "$TOKEN" > .env
  umask 022
fi
chmod 600 .env gateway.env
TRADING_MODE=$(grep '^TRADING_MODE=' .env | cut -d= -f2)
BRIDGE_TOKEN=$(grep '^BRIDGE_TOKEN=' .env | cut -d= -f2)

echo "=== تثبيت Docker ==="
if ! command -v docker >/dev/null 2>&1; then
  apt-get update -qq
  apt-get install -y -qq ca-certificates curl openssl >/dev/null
  curl -fsSL https://get.docker.com | sh >/dev/null
fi
systemctl enable --now docker >/dev/null 2>&1 || true

IP=$(curl -4 -fsS https://api.ipify.org || curl -4 -fsS https://ifconfig.me)
HOST="$(echo "$IP" | tr . -).sslip.io"
if [ "$TRADING_MODE" = "live" ]; then IB_PORT=4003; else IB_PORT=4004; fi

cat > bridge/app.py <<'PY'
"""Token-protected HTTP bridge between the Telegram bot and IB Gateway (ib_async)."""
import asyncio, os, secrets
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from ib_async import IB, LimitOrder, MarketOrder, Stock

TOKEN = os.environ["BRIDGE_TOKEN"]
HOST, PORT = os.environ.get("IB_HOST", "ib-gateway"), int(os.environ["IB_PORT"])
EXCHANGE, CURRENCY = os.environ.get("SA_EXCHANGE", "TADAWUL"), os.environ.get("SA_CURRENCY", "SAR")
ib = IB()
app = FastAPI()
lock = asyncio.Lock()


def auth(authorization):
    if not authorization or not secrets.compare_digest(authorization, f"Bearer {TOKEN}"):
        raise HTTPException(401, "bad token")


async def conn():
    async with lock:
        if not ib.isConnected():
            await ib.connectAsync(HOST, PORT, clientId=7, timeout=20)
            ib.reqMarketDataType(3)  # delayed data if there is no live subscription
    return ib


def contract(symbol):
    return Stock(symbol, EXCHANGE, CURRENCY)


@app.get("/health")
async def health(authorization: str = Header(None)):
    auth(authorization)
    try:
        i = await conn()
        return {"connected": True, "accounts": i.managedAccounts(), "exchange": EXCHANGE}
    except Exception as e:
        return {"connected": False, "error": str(e)[:200]}


@app.get("/account")
async def account(authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    rows = await i.accountSummaryAsync()
    want = {"NetLiquidation", "TotalCashValue", "BuyingPower", "AvailableFunds"}
    return [{"account": r.account, "tag": r.tag, "value": r.value, "currency": r.currency}
            for r in rows if r.tag in want]


@app.get("/positions")
async def positions(authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    return [{"account": p.account, "symbol": p.contract.symbol, "exchange": p.contract.exchange,
             "currency": p.contract.currency, "qty": p.position, "avg_cost": p.avgCost} for p in i.positions()]


@app.get("/quote/{symbol}")
async def quote(symbol: str, authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    c = contract(symbol)
    if not await i.qualifyContractsAsync(c):
        raise HTTPException(404, f"{symbol} not found on {EXCHANGE}")
    t = i.reqMktData(c, "", snapshot=True)
    for _ in range(40):
        await asyncio.sleep(0.25)
        if t.marketPrice() == t.marketPrice() and t.marketPrice() > 0:
            break
    price = t.marketPrice()
    return {"symbol": symbol, "price": price if price == price else None, "close": t.close, "currency": CURRENCY}


class OrderIn(BaseModel):
    symbol: str
    side: str            # BUY / SELL
    qty: float
    limit_price: float | None = None


@app.post("/order")
async def order(o: OrderIn, authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    c = contract(o.symbol)
    if not await i.qualifyContractsAsync(c):
        raise HTTPException(404, f"{o.symbol} not found on {EXCHANGE}")
    side = o.side.upper()
    od = LimitOrder(side, o.qty, o.limit_price) if o.limit_price else MarketOrder(side, o.qty)
    tr = i.placeOrder(c, od)
    await asyncio.sleep(2)
    return {"order_id": tr.order.orderId, "status": tr.orderStatus.status,
            "filled": tr.orderStatus.filled, "avg_price": tr.orderStatus.avgFillPrice}


@app.get("/order/{order_id}")
async def order_status(order_id: int, authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    for tr in i.trades():
        if tr.order.orderId == order_id:
            return {"order_id": order_id, "status": tr.orderStatus.status,
                    "filled": tr.orderStatus.filled, "avg_price": tr.orderStatus.avgFillPrice}
    raise HTTPException(404, "order not found")


@app.delete("/order/{order_id}")
async def cancel(order_id: int, authorization: str = Header(None)):
    auth(authorization)
    i = await conn()
    for tr in i.trades():
        if tr.order.orderId == order_id:
            i.cancelOrder(tr.order)
            return {"order_id": order_id, "cancel": "sent"}
    raise HTTPException(404, "order not found")
PY

cat > Caddyfile <<EOF
${HOST} {
    reverse_proxy bridge:8000
}
EOF

cat > docker-compose.yml <<EOF
services:
  ib-gateway:
    image: ghcr.io/gnzsnz/ib-gateway:stable
    restart: always
    env_file: gateway.env
    environment:
      TRADING_MODE: "${TRADING_MODE}"
      READ_ONLY_API: "no"
      TWOFA_TIMEOUT_ACTION: restart
      RELOGIN_AFTER_TWOFA_TIMEOUT: "yes"
      AUTO_RESTART_TIME: "11:59 PM"
      TIME_ZONE: Asia/Riyadh
  bridge:
    image: python:3.12-slim
    restart: always
    depends_on: [ib-gateway]
    environment:
      IB_PORT: "${IB_PORT}"
      BRIDGE_TOKEN: "${BRIDGE_TOKEN}"
    volumes: ["./bridge:/app:ro"]
    working_dir: /app
    command: sh -c "pip install -q 'ib_async>=1.0,<3' 'fastapi>=0.110,<1' 'uvicorn>=0.29,<1' && uvicorn app:app --host 0.0.0.0 --port 8000"
  caddy:
    image: caddy:2.8.4
    restart: always
    ports: ["80:80", "443:443"]
    volumes: ["./Caddyfile:/etc/caddy/Caddyfile:ro", "caddy_data:/data"]
volumes:
  caddy_data:
EOF

if command -v ufw >/dev/null 2>&1; then
  ufw allow 22/tcp >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
  ufw --force enable >/dev/null || true
fi

echo "=== تشغيل IB Gateway والجسر ==="
docker compose pull -q
docker compose up -d

echo "=== انتظار الاتصال (ممكن ياخذ دقيقتين، ولو حسابك فيه تأكيد دخول وافق من تطبيق IBKR في جوالك) ==="
OK=""
for i in $(seq 1 60); do
  R=$(curl -fsS -H "Authorization: Bearer ${BRIDGE_TOKEN}" "https://${HOST}/health" 2>/dev/null || true)
  if echo "$R" | grep -q '"connected":true'; then OK=1; break; fi
  sleep 5
done

echo
echo "=================================================================="
if [ -n "$OK" ]; then echo "✅ الجسر شغال ومتصل بـ IBKR: $R"; else
  echo "⚠️ الجسر شغال بس IB Gateway لسا ما اتصل. آخر رد: ${R:-لا يوجد}"
  echo "   شوف السجل: docker compose -f $DIR/docker-compose.yml logs --tail 50 ib-gateway"; fi
echo
echo "حط هذي في Render (Environment) للخدمة alpaca-bot:"
echo "IBKR_BRIDGE_URL=https://${HOST}"
echo "IBKR_BRIDGE_TOKEN=${BRIDGE_TOKEN}"
echo "=================================================================="
