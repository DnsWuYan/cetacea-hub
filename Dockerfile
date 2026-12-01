# 单文件 Flask 应用，镜像不需要构建步骤
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=5001 \
    TZ=Asia/Shanghai

WORKDIR /app

# 依赖单独一层，改代码不用重装
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY hub_app.py ./
COPY templates/ ./templates/
COPY static/ ./static/

# 运行时数据挂出去，别写进镜像层
VOLUME ["/app/uploads", "/app/notes", "/app/.parts"]
EXPOSE 5001

# 用 waitress 起（requirements 里已经装了）
CMD ["python", "hub_app.py"]
