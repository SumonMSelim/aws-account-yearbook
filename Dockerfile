FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --create-home app
COPY --chown=app:app . .
# Bind all interfaces inside the container so a -p mapping can reach it.
# Publish to loopback on the host: docker run -p 127.0.0.1:8000:8000 ...
ENV HOST=0.0.0.0
# ~/.aws is mounted read-only, but boto3 must save a renewed SSO login under HOME.
# The app copies the login files from AWS_FILES to this private HOME before each run.
ENV HOME=/tmp/yearbook AWS_FILES=/home/app/.aws
USER app
EXPOSE 8000
CMD ["python", "app.py"]
