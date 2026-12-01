#!/usr/bin/env bash
# Start IBKR's Client Portal Gateway, listening on the port Render gives us.
set -e
PORT="${PORT:-5000}"

# Point the gateway's listen port at $PORT by patching the shipped conf (field name: listenPort).
CONF="$(find /gw -name 'conf.yaml' | head -1)"
if [ -n "$CONF" ]; then
  sed -i "s/listenPort:.*/listenPort: ${PORT}/" "$CONF" || true
fi

# Run the official gateway start script (name differs by package: root.sh / bin/run.sh).
if [ -f /gw/bin/run.sh ]; then
  exec /gw/bin/run.sh "$CONF"
elif [ -f /gw/root/bin/run.sh ]; then
  exec /gw/root/bin/run.sh "$CONF"
else
  # fallback: run the jar directly
  JAR="$(find /gw -name 'clientportal*.jar' -o -name '*.jar' | head -1)"
  exec java -jar "$JAR"
fi
