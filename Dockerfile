# Data Analysis Agent: one container with the web app and an embedded demo PostgreSQL.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# PostgreSQL refuses to run as root, and the app doesn't need it: run as a normal user.
RUN useradd --create-home --uid 1000 app
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=app:app backend ./backend
COPY --chown=app:app deploy/serve.sh ./deploy/serve.sh
RUN chmod +x deploy/serve.sh

USER app
ENV AGENT_MODE=offline EMBEDDED_PGDATA=/home/app/pg PORT=8000
EXPOSE 8000
CMD ["./deploy/serve.sh"]
