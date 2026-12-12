FROM python:3.12-alpine
WORKDIR /app
COPY bitunix_terminal.py squeeze.html sqzmodel.py ./
RUN adduser -D app
USER app
ENV BITUNIX_TERMINAL_HOST=0.0.0.0 \
    BITUNIX_TERMINAL_PORT=8765 \
    PYTHONUNBUFFERED=1
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8765/healthz || exit 1
CMD ["python", "bitunix_terminal.py", "--no-browser"]
