FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py style.html ./
USER nobody
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "app.py"]
