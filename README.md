# pi 离线安装镜像（本地服务）

把 <https://pi.dev/install.sh> 需要的**全部依赖**镜像到本目录，并提供本地 HTTP 服务。
目标机器只要访问到这台服务器，就能在没有外网的情况下安装、重装、升级 pi。

镜像内容：

| 来源 | 内容 |
| --- | --- |
| `pi.dev/api/installer/releases` | pi 安装器元数据 `latest`、`package.json`、`package-lock.json` |
| `nodejs.org/dist/latest-v22.x` | Node.js `SHASUMS256.txt` + 各平台 `node-v22.24.0-*.tar.xz` |
| `registry.npmjs.org` | `package-lock.json` 里全部 122 个 npm 包的 tarball |

当前镜像：**pi 1.9.0**、**Node.js v22.24.0**（linux-x64 / linux-arm64 / darwin-x64 / darwin-arm64）、122 个 npm 包，合计约 136 MB。

---

## 目录结构

```
.
├── install.sh            # 改造后的安装脚本（对应上游 pi.dev/install.sh）
├── install.sh.orig       # 上游原版副本，便于 diff 对比
├── mirror/               # 镜像的全部资源（服务根目录）
│   ├── api/installer/releases/{latest,<version>/package*.json}
│   ├── nodejs/dist/latest-v22.x/{SHASUMS256.txt,node-v*.tar.xz}
│   ├── npm/...           # npm tarball
│   ├── MANIFEST.json     # 当前镜像的版本清单
│   └── SYNC_STATUS.json  # 最近一次同步结果
├── mirror_sync.py        # 同步脚本（可单独运行，也被服务调用）
├── fetch-mirror.py       # mirror_sync.py 的等价快捷入口
├── serve.py              # 本地服务（静态镜像 + 定时同步 + 安装引导页）
├── start-server.sh       # 后台启动，日志写入 ./logs
├── stop-server.sh        # 停止后台服务
├── offline-test.sh       # 断网端到端自测（网络命名空间内安装 pi）
└── logs/                 # 运行日志（serve-YYYYMMDD.log、serve.pid）
```

---

## 一、启动服务

### 1. 首次准备镜像（已经准备好可跳过）

```sh
python3 mirror_sync.py                # 从上游同步（已存在的文件会校验后复用）
python3 mirror_sync.py --force        # 强制重新下载全部文件
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--node-platforms "linux-x64 linux-arm64"` | 只镜像指定平台的 Node.js（默认 4 个平台） |
| `--keep-releases 3` | 同步后保留最近几个 pi 版本目录，`0` 表示不清理 |

### 2. 后台启动（推荐）

```sh
./start-server.sh --host 0.0.0.0 --port 8931
```

日志写入 `./logs/serve-YYYYMMDD.log`，进程号写入 `./logs/serve.pid`。

```sh
tail -f logs/serve-$(date +%Y%m%d).log     # 看日志
./stop-server.sh                           # 停止
```

### 3. 前台启动（调试用）

```sh
python3 serve.py --host 0.0.0.0 --port 8931
```

`serve.py` 全部参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--host` | `127.0.0.1` | 监听地址；要让其他机器访问用 `0.0.0.0`（此时日志会打印探测到的本机 IP） |
| `--port` | `8931` | 监听端口 |
| `--public-base` | 自动 | 强制下发给客户端的基地址，例如 `http://mirror.lan:8931` |
| `--sync-at HH:MM` | `01:00` | 每天定时同步的本地时间 |
| `--no-sync` | 关 | 只提供静态服务，不再同步上游 |
| `--sync-now` | 关 | 启动时先同步一次（之后再按 `--sync-at` 每天执行） |
| `--node-platforms` | 4 个平台 | 定时同步时镜像的 Node.js 平台 |
| `--keep-releases` | `3` | 定时同步后保留的 pi 版本目录数量 |

启动后会打印可用地址（绑定 `0.0.0.0` 时会自动探测本机 IP 并填进提示，而不是显示 `0.0.0.0`/`127.0.0.1`），例如：

```
pi offline mirror listening on 0.0.0.0:8931
  install with:  curl -fsSL http://10.200.44.14:8931/install.sh | sh
  local only:    curl -fsSL http://127.0.0.1:8931/install.sh | sh
  upstream sync: daily at 01:00 local time
```

IP 探测顺序：UDP 路由查询（不发包）→ 主机名解析 → 主机名全部 IPv4 地址；都失败时回落到 `127.0.0.1` 并给出提示。若探测到的地址不对（多网卡 / NAT / 容器），用 `--public-base http://<正确地址>:8931` 固定。

浏览器打开 `http://<server>:8931/` 可以看到安装指引、镜像版本、同步状态。

### 4. 每天 01:00 自动同步（服务模式默认开启）

以服务模式启动（即 `serve.py` / `start-server.sh`，未加 `--no-sync`）后，后台线程会在**每天 01:00（服务器本地时区）**自动向上游拉取：

1. 最新的 pi 安装器元数据与 `package-lock.json`；
2. 新增 / 变更的 npm tarball（按 `integrity` 校验）；
3. 最新的 `latest-v22.x` Node.js 校验和与各平台二进制（按 sha256 校验）。

同步特性：

- **不打断正在进行的安装**：所有文件先写临时文件再原子替换，`latest` 指针最后才发布；
- **失败重试**：失败后每隔 15 分钟重试，最多 3 次，仍失败则等待下一个 01:00；
- **失败不影响服务**：继续用上一版本继续提供安装；
- **版本清理**：默认保留最近 3 个 pi 版本目录（`--keep-releases` 可调，`0` 关闭）。

随时查看同步状态：

```sh
curl -s http://127.0.0.1:8931/sync-status
```

```json
{
  "mode": "service",
  "scheduleEnabled": true,
  "scheduleAt": "01:00",
  "nextRun": "2026-12-11T01:00:00",
  "lastAttempt": "2026-12-10T16:11:00+08:00",
  "lastSuccess": "2026-12-10T16:11:02+08:00",
  "ok": true,
  "piVersion": "1.9.0",
  "nodeVersion": "22.24.0",
  "packageCount": 122,
  "error": null
}
```

也可以立即手动同步一次（不影响正在运行的服务，二者会互斥）：

```sh
python3 mirror_sync.py
```

---

## 二、用该服务安装 pi

### 1. 在本机安装

```sh
curl -fsSL http://127.0.0.1:8931/install.sh | sh
```

### 2. 在其他机器安装

把 `<server>` 换成本机可达的 IP / 域名：

```sh
curl -fsSL http://<server>:8931/install.sh | sh
```

不想用管道：

```sh
curl -fsSLO http://<server>:8931/install.sh && sh install.sh
```

如果直接把本目录的 `install.sh` 拷到目标机器运行，默认连 `http://127.0.0.1:8931`，可用环境变量指定：

```sh
PI_MIRROR_BASE=http://<server>:8931 sh ./install.sh
```

### 3. 安装过程

脚本与上游逻辑一致（预检 → 选择动作 → 下载 → `npm ci` → 校验版本 → 激活），只是所有下载都指向本地镜像：

- **Node.js 检查**：要求 Node.js ≥ 22.19.0 且存在 `npm`。
- **缺少 Node.js 时**：脚本会询问是否自动安装，并从镜像下载对应平台的 `node-v22.24.0-*.tar.xz`，装到 `~/.local/share/pi-node`（设置了 `XDG_DATA_HOME` 则为 `$XDG_DATA_HOME/pi-node`）。注意这一步**需要终端（TTY）**才可交互确认；非交互环境请先自备 Node.js ≥ 22.19 + npm，或手动安装镜像里的 Node。
- **安装位置**：托管安装默认落在 `~/.pi/agent/install`，启动器为 `~/.pi/agent/bin/pi`，并链到一个可写的 PATH 目录；可用 `PI_CODING_AGENT_DIR` / `PI_MANAGED_INSTALL_ROOT` 覆盖。
- **npm 依赖**：`package-lock.json` 中的 `resolved` 已被改写成镜像地址，`npm ci` 全程不访问 `registry.npmjs.org`。

安装成功后会提示把 `~/.pi/agent/bin` 加入 PATH：

```sh
export PATH="$HOME/.pi/agent/bin:$PATH"
pi --version      # 1.9.0
pi
```

### 4. 安装日志

默认安装过程是**有意保持安静**的（上游行为），终端只会看到约十几行：

```
Installing Pi...

Downloading managed installer release metadata
Downloading managed installer package.json for Pi 1.9.0
Downloading managed installer package-lock.json for Pi 1.9.0
Installing managed Pi dependencies

added 122 packages in 5s
Verifying managed Pi 1.9.0
Activating managed Pi 1.9.0
Managed Pi install complete

Pi was installed successfully.
```

npm 的逐包明细默认**不会显示**，而且安装成功时会被直接删除：

- 有 TTY：显示转圈动画 + `install complete`，明细写到临时文件，成功即删；
- 无 TTY（`curl ... | sh`）：用 `--loglevel=error` 跑 npm，只剩 `added N packages` 汇总行；
- 只有安装**失败**时，才会把完整日志 `cat` 出来。

要看到 / 保留完整日志，用这两个开关：

| 环境变量 | 作用 |
| --- | --- |
| `PI_INSTALL_VERBOSE=1` | 实时输出完整 `npm --loglevel=verbose` 日志（保存到 `$TMPDIR/pi-install.<pid>.log` 并打印路径） |
| `PI_INSTALL_LOG=<path>` | 同上，并把日志保存到指定路径（相对路径按当前目录解析） |

```sh
# 方式一：直接运行脚本
curl -fsSLO http://<server>:8931/install.sh
PI_INSTALL_VERBOSE=1 sh install.sh              # 实时明细
PI_INSTALL_LOG=./pi-install.log sh install.sh   # 实时明细 + 落盘

# 方式二：管道安装（环境变量要挂到 sh 上）
curl -fsSL http://<server>:8931/install.sh | PI_INSTALL_LOG=./pi-install.log sh
```

末尾会打印 `Full install log saved to /abs/path/pi-install.log`，日志约 28 KB，包含 `npm verbose argv ...`、`npm http fetch` 等条目，可直接用于排查（比如哪个包下载/解压失败）。

> 服务端日志（访问记录、每日同步）在服务器上的 `./logs/serve-YYYYMMDD.log`；上面说的是**客户端**安装过程的日志。

### 5. 升级 pi

1. 服务端同步到新版本（每天 01:00 自动，或手动 `python3 mirror_sync.py`）；
2. 客户端任选其一：
   - 重新执行安装脚本（会识别已有安装并重装 / 升级）：
     ```sh
     curl -fsSL http://<server>:8931/install.sh | sh
     ```
   - 或让 `pi update` 走镜像（pi 支持 `PI_INSTALLER_API_BASE`）：
     ```sh
     PI_INSTALLER_API_BASE=http://<server>:8931/api/installer/releases pi update
     ```

---

## 三、服务提供的地址

| 路径 | 内容 |
| --- | --- |
| `/` | 安装指引页（版本、同步状态） |
| `/install.sh` | 安装脚本（下发时会把 `@@PI_MIRROR_BASE@@` 替换成实际访问地址） |
| `/sync-status` | 同步状态 JSON |
| `/api/installer/releases/latest` | pi 安装器元数据 |
| `/api/installer/releases/<ver>/package.json` | 托管安装的 `package.json` |
| `/api/installer/releases/<ver>/package-lock.json` | 托管安装的 lockfile（`resolved` 指向 `/npm/...`） |
| `/nodejs/dist/latest-v22.x/SHASUMS256.txt` | Node.js 校验和 |
| `/nodejs/dist/latest-v22.x/node-v22.24.0-<platform>.tar.xz` | Node.js 二进制 |
| `/npm/<registry 路径>` | npm tarball，例如 `/npm/@anthropic-ai/sdk/-/sdk-0.129.0.tgz` |

镜像地址会按请求的 `Host` 头动态生成，所以换 IP、换端口、走反向代理都能正常工作；客户端若用 `0.0.0.0` 之类地址访问，会替换成探测到的本机 IP。也可以用 `--public-base` 固定。

---

## 四、离线自测

`offline-test.sh` 会在一个只有 loopback 的网络命名空间里启动服务并完整安装一次 pi，用一个全新的 HOME，不影响本机现有安装：

```sh
./offline-test.sh
```

预期输出结尾：

```
pi binary: /tmp/pi-offline-test-home/.pi/agent/bin/pi
1.9.0
ok: every request was served by the mirror
OFFLINE INSTALL TEST PASSED
```

---

## 五、与上游 `install.sh` 的差异

只改了下述几处，其余（预检、菜单、托管安装布局、启动器、卸载逻辑等）与上游一致：

1. 新增 `PI_MIRROR_BASE`（默认 `http://127.0.0.1:8931`，被服务下发时自动替换为实际地址）；
2. `PI_INSTALLER_API_BASE` 默认指向 `$PI_MIRROR_BASE/api/installer/releases`；
3. `node_dist_base` 指向 `$PI_MIRROR_BASE/nodejs/dist/latest-v22.x`；
4. `detect_node_install_method()` 强制走 `standalone`（apt / apk / Homebrew 需要联网）。想恢复上游行为：`PI_FORCE_STANDALONE_NODE=0`；
5. 服务下发的 `package-lock.json` 里 npm 源全部指向镜像；
6. 新增两个安装日志开关（见「安装日志」）：`PI_INSTALL_VERBOSE`、`PI_INSTALL_LOG`。上游默认在安装成功时丢弃 npm 明细日志，这两个开关让它可实时看到并落盘。

用 `diff install.sh.orig install.sh` 可以查看全部改动。

---

## 六、常见问题

**端口被占用**
`./start-server.sh` 启动失败会在终端打印日志尾部；换端口即可：`./start-server.sh --port 9000`。

**提示 mirror 缺失**
先执行 `python3 mirror_sync.py`，让 `mirror/api/installer/releases/latest` 等文件就位。

**客户端访问不到**
服务默认只监听 `127.0.0.1`，其他机器访问需要 `--host 0.0.0.0`，并放行对应端口防火墙；反向代理场景可用 `--public-base` 指定对外地址。

**安装时报 “No terminal detected; install Node.js …”**
该机器缺少 Node.js ≥ 22.19 / npm，且当前没有 TTY 可交互。请在终端里直接运行安装脚本，或先安装 Node.js（可直接用镜像里 `node-v22.24.0-*.tar.xz`）。

**安装 Node.js 报缺少 xz**
解压 `.tar.xz` 需要 `xz`（`xz-utils`）；离线环境请在客户端预装。

**安装时几乎没有输出 / 想排查安装失败**
默认安装日志很安静（npm 明细在成功时被丢弃）。用 `PI_INSTALL_VERBOSE=1 sh install.sh` 看完整明细，或 `PI_INSTALL_LOG=./pi-install.log` 落盘保存，详见上一章「安装日志」。

**同步失败会不会影响使用**
不会。同步是原子替换，失败时继续用上一版本提供服务，失败原因见 `logs/` 与 `/sync-status`。

**Alpine / musl 平台**
默认没有镜像 musl 版 Node.js，可加平台后重新同步：

```sh
python3 mirror_sync.py --node-platforms "linux-x64-musl linux-arm64"
```

（之后建议用 `--node-platforms "linux-x64-musl ..."` 启动服务，让每日同步保持一致。）