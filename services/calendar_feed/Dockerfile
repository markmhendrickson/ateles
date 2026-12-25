FROM python:3.13-slim-bookworm
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin feed \
    && mkdir -p /data/feeds && chown -R feed:feed /data
WORKDIR /app
COPY services/__init__.py /app/services/__init__.py
COPY services/calendar_feed /app/services/calendar_feed
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CALENDAR_FEED_DATA_DIR=/data/feeds CALENDAR_FEED_DENY_LIST=/data/deny.json
EXPOSE 8080
CMD ["python", "-m", "services.calendar_feed.bootstrap"]
