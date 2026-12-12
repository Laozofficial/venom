FROM python:3.13-slim
WORKDIR /app
# The released packages from PyPI, exactly what `pip install venom-framework` gives you
RUN pip install --no-cache-dir "venom-framework[pgsql]==0.0.17"
COPY . .
RUN cp .env.docker .env
ENV WEB_CONCURRENCY=4
EXPOSE 8000
CMD ["sh", "-c", "venom migrate --force && venom db:seed --force && venom optimize && exec uvicorn public.index:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY} --no-access-log --log-level warning"]
