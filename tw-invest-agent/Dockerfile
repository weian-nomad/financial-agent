FROM python:3.12-slim
WORKDIR /app
RUN useradd --uid 10001 --create-home appuser && mkdir /data && chown appuser /data
COPY --chown=appuser:appuser src /app/src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 TW_INVEST_DATA_DIR=/data
USER appuser
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2)"
CMD ["python", "-m", "tw_invest", "serve", "--host", "0.0.0.0", "--port", "8765"]
