FROM python:3.13-slim

WORKDIR /nba-mcp-server
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nba_server.py .

CMD ["python", "nba_server.py"]
