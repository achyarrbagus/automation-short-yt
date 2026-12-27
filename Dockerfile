FROM node:22-trixie-slim
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 LEMO_ANGLE=swiftshader IS_SANDBOX=1
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv python3-pip ffmpeg git ca-certificates curl xvfb x11vnc novnc python3-websockify && rm -rf /var/lib/apt/lists/*
RUN npm install --global @openai/codex @anthropic-ai/claude-code
# Devin CLI: the installer links the binary into /root/.local/bin, then starts the interactive `devin setup` sign-in,
# which fails without a terminal. Accounts sign in from the UI instead, so only the installed binary is checked.
RUN (curl -fsSL https://cli.devin.ai/install.sh | bash || true) && /root/.local/bin/devin --version
ENV PATH="/root/.local/bin:${PATH}"
RUN git clone --filter=blob:none --no-checkout --depth 1 https://github.com/lemomo-ai/lemo-opuscar.git /opt/lemo-opuscar && cd /opt/lemo-opuscar && git fetch --depth 1 origin 439b98af08b04400f8fd8a8dd19cd773c0c96532 && git sparse-checkout init --no-cone && git sparse-checkout set --no-cone '/*' '!/styles/*/demo/' '!/styleboard/' '!/docs/readme/' '!/docs/cover.jpg' '!/styles/*/poster.jpg' && git checkout FETCH_HEAD && npm ci && node node_modules/playwright-core/cli.js install --with-deps chromium-headless-shell
WORKDIR /workspace
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/app-venv && /opt/app-venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt -r /opt/lemo-opuscar/requirements.txt && ln -s /opt/app-venv /opt/lemo-opuscar/.venv
ENV PATH="/opt/app-venv/bin:${PATH}"
# Full Chromium for the TikTok browser worker (scripts/tiktok_browser.py), shown on the Xvfb screen.
RUN python -m playwright install --with-deps chromium
RUN npm install --global @opencode/cli@2.5.1
ENTRYPOINT ["python", "scripts/run_daily.py"]
