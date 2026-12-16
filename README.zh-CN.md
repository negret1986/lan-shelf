# LAN Shelf · 局域网共享架

[English](README.md) · [MIT 许可证](LICENSE)

手机上复制链接，电脑上粘贴截图，另一台设备打开同一页就能收到更新。支持拖入文件、预览图片、下载原件，按文字或文件名搜索历史。界面为简体中文。

![用虚构徒步行程演示文字和文件共享](docs/preview.png)

**只在可信网络中使用。** 服务没有登录和内置 TLS，所有能访问的人都可以读取、上传和永久删除内容。默认只监听本机。请勿把端口映射到公网。

## 第一次启动

在 macOS 或 Linux 上准备 Python 3.12 和支持 FTS5 trigram 的 SQLite。

```sh
git clone https://github.com/negret1986/lan-shelf.git
cd lan-shelf
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export DATA_DIR="$HOME/.lan-shelf/data"
python -m app.volume init
python -m app.server
```

打开两个[本机页面](http://127.0.0.1:8080)，在其中一页点击「发布文字」或「选择文件」，到另一页检查同步和下载。未发布的草稿可能留在浏览器本地。按 Ctrl+C 停止。

只在空目录初始化一次。以后进入项目目录，激活虚拟环境，设置相同的 `DATA_DIR` 并执行 `python -m app.server`。需要跨设备时，启动前将 `LAN_SHARE_BIND_HOST` 设为本机的局域网 IPv4 地址，用防火墙限制访问，再从其他设备打开该地址的 8080 端口。

## 数据与测试

每个目录只运行一个服务。默认单文件上限 10 GiB，总额度 100 GiB。[配置表](README.md#storage-and-operations)列出了可调整的选项。备份时先停止服务，完整复制数据目录，保留隐藏标记文件、数据库和附件。恢复到独立目录后，先用 `DATA_DIR=/path/to/restore python -m app.volume check` 核对。

另备 Node.js 24，在虚拟环境内运行 `python -B tools/check_web.py`。测试使用临时数据目录。提交问题请用虚构材料复现，避免附上私人文件、数据库或含个人信息的日志。
