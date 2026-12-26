FROM node:22-bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 ffmpeg chromium fonts-noto-cjk espeak-ng \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --chown=node:node *.py start.sh ./
COPY --chown=node:node web/ ./web/
COPY --chown=node:node skins/ ./skins/
COPY --chown=node:node vendor/ ./vendor/
RUN mkdir -p data projects && chown node:node data projects
USER node
ENV CONSOLE_HOST=0.0.0.0 CHROME_PATH=/usr/bin/chromium CONSOLE_CHROMIUM_NO_SANDBOX=1
EXPOSE 8899
CMD ["./start.sh"]
