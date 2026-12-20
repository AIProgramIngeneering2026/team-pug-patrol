FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core/ core/
COPY service/ service/
USER 10001:10001
EXPOSE 8080
CMD ["python", "-u", "-m", "service", "--host", "0.0.0.0"]
