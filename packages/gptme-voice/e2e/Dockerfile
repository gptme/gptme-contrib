FROM mcr.microsoft.com/playwright:v1.63.0-noble AS ui
WORKDIR /app/webui
COPY core/webui/package*.json ./
RUN npm ci --no-audit --no-fund
COPY core/webui/ ./
COPY core/media/ /app/media/
RUN ./node_modules/.bin/vite build

FROM mcr.microsoft.com/playwright:v1.63.0-noble
RUN apt-get update -qq && apt-get install -y --no-install-recommends espeak-ng python3-venv procps git && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install uv
ENV PATH="/opt/venv/bin:$PATH" VIRTUAL_ENV=/opt/venv
COPY core/gptme /src/core/gptme
COPY core/pyproject.toml core/README.md core/LICENSE /src/core/
COPY contrib/packages/ /src/packages/
RUN uv pip install --no-sources '/src/core[server]' /src/packages/gptme-body-protocol /src/packages/gptme-rag /src/packages/gptme-voice /src/packages/gptme-sessions /src/packages/gptme-session-adapters playwright==1.63.0 pytest pytest-asyncio
COPY --from=ui /app/webui/dist /opt/ui
COPY test/ /opt/test/
RUN for owner in other-a other-b; do mkdir -p /private/$owner/amber; echo private > /private/$owner/amber/conversation.jsonl; chmod 700 /private/$owner; done
USER pwuser
WORKDIR /tmp
ENTRYPOINT ["python", "-u", "/opt/test/call.py"]
