# IBKR Client Portal Gateway (CPAPI) — the OFFICIAL IBKR software, run by each user on their own host.
# The user signs in themselves at IBKR's hosted login page; this container only holds IBKR's gateway.
#
# NOTE: confirm the official download URL from IBKR's docs (it may change):
#   https://www.interactivebrokers.com/en/trading/ib-api.php  (Client Portal API -> download)
# Build arg lets you override it without editing the file.
FROM eclipse-temurin:21-jre

ARG CPAPI_URL="https://download2.interactivebrokers.com/portal/clientportal.gw.zip"

RUN apt-get update && apt-get install -y --no-install-recommends curl unzip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /gw
RUN curl -fsSL "$CPAPI_URL" -o cp.zip && unzip -q cp.zip && rm cp.zip

# Render provides $PORT; the gateway config listens on 5000 by default. We proxy $PORT -> 5000 is not
# needed because we set the listen port via the conf template at start.
COPY start.sh /gw/start.sh
RUN chmod +x /gw/start.sh

EXPOSE 5000
CMD ["/gw/start.sh"]
