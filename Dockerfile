FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY hh ./hh

# uid 1000 matches the usual host user, so the bind-mounted auth/ stays writable.
RUN useradd --uid 1000 --create-home app && mkdir /data && chown app /data
USER app

CMD ["python", "-m", "hh", "bot"]
