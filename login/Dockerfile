# Контекст сборки — КОРЕНЬ проекта (нужен vpn/gen_config.py):
#   docker build -f login/Dockerfile -t twitter-login .
FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb x11vnc novnc websockify openbox \
        curl ca-certificates tzdata procps \
        fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

# Playwright (+ patchright как запасной движок) и настоящий Google Chrome
RUN pip install --no-cache-dir playwright==1.63.0 patchright==1.63.0 pyyaml
RUN if [ "$(uname -m)" = "x86_64" ]; then \
        playwright install --with-deps chrome; \
    else \
        playwright install --with-deps chromium; \
    fi \
    && rm -rf /var/lib/apt/lists/*

# mihomo — та же версия, что в vpn/Dockerfile
ARG MIHOMO_VERSION=v1.19.20
RUN ARCH=$(uname -m) && \
    if [ "$ARCH" = "aarch64" ]; then FILE="mihomo-linux-arm64-${MIHOMO_VERSION}.gz"; \
    else FILE="mihomo-linux-amd64-compatible-${MIHOMO_VERSION}.gz"; fi && \
    curl -fsSL "https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/${FILE}" -o /tmp/mihomo.gz && \
    gunzip /tmp/mihomo.gz && mv /tmp/mihomo /usr/local/bin/mihomo && chmod +x /usr/local/bin/mihomo

# xdotool — реальные события мыши для скролла (отдельный слой, чтобы не пересобирать Chrome)
RUN apt-get update && apt-get install -y --no-install-recommends xdotool \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /vpn /opt/login /app/cookies /app/profiles
COPY vpn/gen_config.py /usr/local/bin/gen_config.py
COPY login/ /opt/login/
# те же правила выбора ноды аккаунта, что у parser/runner.py (режим хаба)
COPY parser/runner.py /opt/login/runner_helpers.py
RUN chmod +x /usr/local/bin/gen_config.py /opt/login/login.py

WORKDIR /opt/login
EXPOSE 6080
ENTRYPOINT ["python3", "-u", "/opt/login/login.py"]
