# Run the encore coding agent in a container, working on a mounted folder.
#
#   mkdir encore-agent && cd encore-agent
#   curl -fsSLO https://YOUR-ENCORE/agent/Dockerfile && curl -fsSLO https://YOUR-ENCORE/agent/encore_agent.py
#   docker build -t encore-agent .                       (from a checkout of encore: docker build -t encore-agent agent/)
#   docker run -d --name encore-agent --restart unless-stopped \
#     -e ENCORE_SERVER=https://YOUR-ENCORE -e ENCORE_PAIR_CODE=ABCD-EFGH \
#     -v encore-agent:/config -v /path/to/your/code:/workspace encore-agent
#
# The pairing code is only used the first time; the token is kept in the /config volume.
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ripgrep curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 agent && mkdir -p /config /workspace && chown agent:agent /config /workspace
COPY --chown=agent:agent encore_agent.py /opt/encore_agent.py
USER agent
ENV ENCORE_AGENT_HOME=/config PYTHONUNBUFFERED=1
WORKDIR /workspace
CMD ["sh", "-c", "if [ ! -f /config/config.json ] && [ -n \"${ENCORE_PAIR_CODE:-}\" ]; then python /opt/encore_agent.py pair --server \"$ENCORE_SERVER\" --code \"$ENCORE_PAIR_CODE\" --name \"${ENCORE_AGENT_NAME:-$(hostname)}\" --root /workspace || exit 1; fi; exec python /opt/encore_agent.py run"]
