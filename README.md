# 档案影印件遮盖工具

档案员上传 PNG 影印件（最长边 ≤ 4096 像素），在网页上拖框遮盖姓名等敏感内容；
多个窗口可同时在同一张图上圈注，圈注保存在 SQLite。核对预览后可下载原尺寸 PNG，
黑块直接写进图片。

## 启动（Docker Compose）

```bash
docker compose up --build
```

打开 http://localhost:8000 。数据（SQLite 库 + 上传原图）持久化在名为
`archive_data` 的卷中。

## 不使用 Docker 的本地运行

```bash
pip install -r requirements.txt
python app.py          # 监听 8000 端口，数据写入 ./data/
```

## 使用流程

1. 首页上传 PNG（仅 PNG，最长边 ≤ 4096，超限拒绝）。
2. 进入圈注页，在图上按住拖动画框；点击已有框可选中并删除。
   页面每 4 秒自动同步，两个窗口可同时圈注、互见对方改动。
3. 撤掉某个框后，仍被其他框盖住的像素继续保持遮黑（渲染按剩余框的并集计算）。
4. 点击「生成预览（核对）」查看服务器渲染的遮盖效果。
5. 点击「下载已核对 PNG」获取原尺寸、黑块已写入的图片。
   - 若预览之后另一窗口保存了改动，下载被拒绝（HTTP 409），页面提示重新预览核对。
   - 下载一旦受理，即按核对时的圈注集合出图；生成期间其他窗口可照常保存，
     不影响本次出图。

## 并发与一致性设计

- 每份文档维护一个圈注版本号，增/删框与版本号 +1 在同一事务提交。
- 预览响应头 `X-Annotations-Version` 记录所核对的版本；下载需携带该版本。
- 下载受理时，版本校验与圈注快照在同一读事务内完成，随后脱离事务渲染，
  因此「受理即定格」，渲染期间不阻塞也不受其他窗口保存的影响。
- SQLite 使用 WAL 模式 + 忙等超时，写操作走 `BEGIN IMMEDIATE`。

## 自测

```bash
python app.py &                       # 或 gunicorn --bind 127.0.0.1:8000 --threads 8 app:app
python3 tests/selftest.py             # 29 项断言，模拟两个窗口并发操作
```

## 目录

- `app.py` — Flask 应用（上传、圈注 API、预览、受版本保护的下载）
- `templates/` — 上传列表页、圈注页
- `tests/selftest.py` — 双窗口自测脚本
- `Dockerfile` / `docker-compose.yml` — 容器化部署
