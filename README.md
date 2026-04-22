<p align="center">
 <h2 align="center"><em><strong>Streamlink M3U Converter</strong></em></h2>
 <p align="center"><strong>将 streamlink 解析出的地址转换为 M3U 播放列表</strong></p>
</p>

---

## Docker 部署

```bash
docker compose -p streamlink-m3u-converter up -d --build
```

## 配置（可选）

首次启动后编辑 `streamlink.conf`：

修改后重启服务生效：
 
```bash
docker compose -p streamlink-m3u-converter restart
```

## 订阅地址

生成完成后，M3U 订阅地址为：
 
```
http://<your-ip>:8000/output/playlist.m3u
```

---

## 目录结构

```
.
├── main.py
├── index.html
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── data/                   # 运行时数据
    ├── sub.json            # 订阅源（自动创建）
    ├── streamlink.conf     # streamlink 配置（自动创建）
    ├── server.log          # 运行日志
    └── output/
        ├── playlist.m3u    # 生成的订阅文件
        └── state.json      # 上次生成状态
```

## 本地开发

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```