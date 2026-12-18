FROM python:3.13-slim

WORKDIR /nba-mcp-server
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nba_server.py roster.py config.py responses.py play_by_play.py .
ENV NBA_MCP_CACHE_DIR=/cache

CMD ["python", "nba_server.py"]
