FROM python:3.12-slim

WORKDIR /app
COPY wallet ./wallet

ENV HOST=0.0.0.0 PORT=8000 WALLET_DB=/data/wallet.db
RUN mkdir /data
VOLUME /data
EXPOSE 8000

CMD ["python", "-m", "wallet"]
