FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY hh ./hh

# The uid should match the host user that owns the bind-mounted auth/ (set APP_UID in .env).
ARG APP_UID=1000
RUN useradd --uid ${APP_UID} --create-home app && mkdir /data && chown app /data
USER app

CMD ["python", "-m", "hh", "bot"]
