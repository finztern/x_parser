FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y \
    curl ca-certificates python3 python3-pip \
    --no-install-recommends \
    && pip3 install pyyaml --break-system-packages \
    && rm -rf /var/lib/apt/lists/*

# Скачать mihomo
ARG MIHOMO_VERSION=v1.19.20
RUN ARCH=$(uname -m) && \
    if [ "$ARCH" = "aarch64" ]; then \
        FILE="mihomo-linux-arm64-${MIHOMO_VERSION}.gz"; \
    else \
        FILE="mihomo-linux-amd64-compatible-${MIHOMO_VERSION}.gz"; \
    fi && \
    curl -fsSL \
        "https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/${FILE}" \
        -o /tmp/mihomo.gz && \
    gunzip /tmp/mihomo.gz && \
    mv /tmp/mihomo /usr/local/bin/mihomo && \
    chmod +x /usr/local/bin/mihomo

RUN mkdir -p /vpn

COPY entrypoint.sh /entrypoint.sh
COPY gen_config.py /usr/local/bin/gen_config.py
RUN chmod +x /entrypoint.sh /usr/local/bin/gen_config.py

EXPOSE 7890 7891 9090

ENTRYPOINT ["/entrypoint.sh"]
