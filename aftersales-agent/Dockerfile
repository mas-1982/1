FROM python:3.12-slim
WORKDIR /app
# 国内服务器可改为：--build-arg PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/
ARG PIP_INDEX=https://pypi.org/simple
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt -i ${PIP_INDEX}
COPY . .
ENV DATA_DIR=/data
VOLUME ["/data"]
EXPOSE 8000
CMD ["sh", "deploy/start-demo.sh"]
