#!/usr/bin/env bash
# Start one IBKR Client Portal Gateway, listening on 5000 inside the container.
set -e
PORT="${GW_LISTEN_PORT:-5000}"

# Patch the shipped conf to listen on $PORT (field name: listenPort).
CONF="$(find /gw -name 'conf.yaml' | head -1)"
if [ -n "$CONF" ]; then
  sed -i "s/listenPort:.*/listenPort: ${PORT}/" "$CONF" || true
fi

# Run the official gateway start script (name differs by package: root / bin/run.sh).
if [ -f /gw/bin/run.sh ]; then
  exec /gw/bin/run.sh "$CONF"
elif [ -f /gw/root/bin/run.sh ]; then
  exec /gw/root/bin/run.sh "$CONF"
else
  JAR="$(find /gw -name 'clientportal*.jar' -o -name '*.jar' | head -1)"
  exec java -jar "$JAR"
fi
