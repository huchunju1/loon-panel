FROM python:3.12-alpine
WORKDIR /app
COPY app.py ./
COPY static ./static
VOLUME /app/data
EXPOSE 8899
CMD ["python3", "app.py"]
