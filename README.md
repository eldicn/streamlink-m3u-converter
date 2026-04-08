# StreamSync · M3U 订阅生成器

## 安装

```bash
pip install -r requirements.txt
```

## 运行

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

浏览器访问 `http://localhost:8000`

## Docker

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

## 目录结构

```
.
├── main.py          # FastAPI 后端
├── index.html       # 前端页面
├── sub.json         # 订阅源配置（自动创建）
├── requirements.txt
└── output/
    ├── playlist.m3u # 生成的订阅文件
    └── state.json   # 上次生成状态
```

## 订阅地址

生成后，客户端订阅地址为：

```
http://<your-ip>:8000/output/playlist.m3u
```

## sub.json 格式

```json
[
  {
    "id": "ch1",
    "name": "频道名称",
    "url": "https://www.youtube.com/watch?v=xxxxx",
    "logo": "https://example.com/logo.png",
    "group": "直播分组"
  }
]
```