# One image for both the API and the worker; docker-compose picks the command.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --system --uid 1001 app
USER app

EXPOSE 8000
# The visitor's address comes from X-Forwarded-For, but only hops on the server's own private networks
# (Caddy, the website container, a proxy on the same machine) are trusted to add it. Addresses a visitor
# puts in the header themselves are ignored, so the activity log and the per-address login limits can't
# be fooled. Override in production.env if the proxy in front sits elsewhere.
ENV FORWARDED_ALLOW_IPS="127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
