# Rootless 容器卷权限迁移页（FastAPI + PAX 身份换算）

把旧 rootless 宿主机上由 **GNU tar 打出的 PAX 格式 `tar.gz`** 与**两端的
`uid_map` / `gid_map`** 上传到本页面，服务按「旧机外层编号 → 容器内身份 →
新机外层编号」换算归档中普通文件/目录的数字属主、属组，以及 PAX 扩展头
`SCHILY.acl.access` / `SCHILY.acl.default`（访问 ACL 与默认 POSIX ACL）里的
数字用户和组；权限位、内容与其余 PAX 元数据原样保留。转换全程流式分块，
大文件内存有界；整包转换并回读校验通过后才原子替换「最新包」，映射失败会
整体拒绝并指出路径与编号，历史包始终可取。

## 需求对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 迁移页 | `app/main.py` + 单文件中文页面 `app/web/index.html`（原生 JS，无外部依赖） |
| 上传旧机 GNU tar 的 PAX tar.gz + 两端 uid_map/gid_map | `POST /api/jobs`，5 个 multipart 文件字段；地图按 `/proc/<pid>/uid_map` 三列格式解析，支持多区间与 `#` 注释 |
| 归档只含普通文件和目录 | 转换时逐成员校验类型；符号链接/硬链接/设备/FIFO/稀疏文件等返回 `unsupported_member` 并给出路径 |
| 按容器内身份换算数字属主/属组 | `app/maps.py` 两跳桥接：旧 map 反查外层→容器内，新 map 正查容器内→新机外层；同时重写 PAX `uid`/`gid` 覆盖关键字 |
| 换算 PAX 访问/默认 ACL 的数字用户组 | `app/acl.py` 解析 GNU tar 实际产出的换行分隔 ACE（兼容逗号、短标签、命名条目），user ACE 走 uid 链、group ACE 走 gid 链 |
| 保留权限与文件内容 | 仅改身份字段与 ACL 数字；mode/mtime/路径/链接等保留；载荷按 `TarInfo.size` 精确分块复制，测试用 SHA-256 比对 |
| 大文件内存有界 | `gzip` + `tarfile` `r|`/`w|` 流式，1 MiB 复制块；300 MiB 实测峰值 RSS ≈ 30 MiB |
| 整包转好才替换下载文件 | 先写 `jobs/<id>/result.tar.gz.tmp`，转换 + 回读校验成功后 `os.replace` 到 `packages/<id>.tar.gz`，再以同目录硬链接暂存 + `os.replace` 原子换 `packages/latest.tar.gz` |
| 无法映射时指出路径和编号 | `UnmappedIdentity` 结构化错误：`path / field / ace / identity / map / stage`，任务状态 `failed`，页面红框逐条展示 |
| 上份包照常可取 | 每个成功任务的 `<job_id>.tar.gz` 永久保留；失败不触碰 `packages/`；`/download/latest` 与 `/download/jobs/<id>` 均可下载 |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，非 root 用户，健康检查）+ `docker-compose.yml`（命名卷 `migrate-data`，默认 `127.0.0.1:8080:8000`，并注入 `SUBUID_POOL_*` / `SUBGID_POOL_*` 目标主机空闲池配置） |
| 子 UID/GID 自动分配选项 | 迁移页新增「手动上传新机地图 / 自动分配子 UID/GID」切换；自动模式只需上传旧包与旧 uid/gid_map，填写目标账号、宿主 UID/GID、所需子编号数；后端 `app/suballoc.py` 从 Compose 配置的两个空闲池切连续段，生成 `0 <宿主ID> 1` + `1 <段起点> <数量>` 的新机地图 |
| 成功才给整包 + subuid/subgid 配置行 | 转换+回读校验+原子发布成功后才把分配台账置为 `active`，任务结果携带 `subuid_line`/`subgid_line` 与 `/download/jobs/<id>/subuid|subgid` 纯文本下载；页面结果区展示配置行、复制按钮与下载按钮；失败/未成功任务无配置行 |
| 并发不重叠 / 池耗尽指出池 / 失败释放 | 台账 `allocations/allocations.json` + 进程内 `RLock` + `fcntl.flock` 串行化分配；不同账号同类段按首适配切分、两两不重叠；任一池无足够长空闲段返回 `409 subpool_exhausted`，`details.pool` 明确为 `subuid` 或 `subgid` 并附最大空闲段；转换失败（或提交前校验失败）释放本次新增 `reserved` 段，压测脚本验证失败后再申请拿回同一段 |
| 同账号沿用 / 参数冲突 / 重启可查 | 已 `active` 账号同参数再迁直接复用（`reused=true`）；宿主 UID/GID/数量任一变化返回 `409 allocation_conflict` 并给出 existing/requested；`GET /api/allocations` 返回池占用与全部台账记录，页面新增「已生效的子 UID/GID 分配台账」表；重启后 `active` 记录恢复，启动时清理上次进程遗留的 `reserved` 孤儿 |
| 网页可试转样例并下载 | `POST /api/samples?kind=success|reject` 服务端生成与 GNU tar PAX/ACL 同形的样例（含异偏移地图、ACL、长路径、2 MiB 文件）和一个必失败的拒绝样例 |
| 交付前核对、并发/失败试跑、说明与未完成项 | 见下文「测试与实测结果（2026-12-08 新增自动分配）」「未完成项」；新增 `tests/test_suballoc.py`（32 例）、`tests/test_suballoc_api.py`（10 例）与 `scripts/suballoc_drill.py`（36 项 live 检查） |

## 映射语义（重要）

地图文件使用标准格式，每行一个连续区间：

```text
<容器内起始编号> <宿主机外层起始编号> <长度>
0 100000 65536
```

表示容器内 `[0, 65536)` 与宿主机外层 `[100000, 165536)` 一一对应；多行表示
多个区间（如 `0 1000 1` + `1 100000 65535`，模拟宿主普通用户占 1 号、子 uid
段从 100000 开始）。

**默认模式 `id_space=old_outer`** 假设归档里的数字编号是旧机宿主机外层 ID
（即在旧机宿主侧对 rootless 卷 `_data` 目录执行 GNU tar 的常见迁移方式）：

```text
归档 ID(旧外层) --旧 map 反查--> 容器内身份 --新 map 正查--> 新机外层 ID
```

输出包携带的是**新机外层 ID**，在新宿主机上把包还原进新 rootless 卷目录后，
新容器的 uid_map/gid_map 会把它们呈现为原来的容器内身份。样例地图两端偏移
不同（uid 旧 `1000/100000` → 新 `2000/200000`，gid 旧 `1000/100000` → 新
`3000/300000`），可证明换算经过容器内 pivot 而不是简单加固定差值。

如果归档是**在旧容器 / 其 user namespace 内**打包的（编号本身已是容器内
ID），上传表单里把「归档内数字编号所在空间」切到 `inner`：此时只用新机 map
把容器内编号映射到新机外层，旧 map 仍需上传、解析并存档但不参与换算。
API 对应表单字段 `id_space=inner`，CLI 对应 `--id-space inner`。

> 工具只换算**数字**身份；ACL 中的符号用户名/组名（如 `user:alice:r--`）与
> `uname/gname` 原样保留，因为输入中没有两端名称数据库，且需求只要求数字
> 换算。建议还原时使用 `tar --numeric-owner --acls`。

## 子 UID/GID 自动分配（同一台宿主接收多个 rootless 卷）

### 为什么需要它

手工模式要求管理员准备好新机的 `uid_map`/`gid_map`。当**同一台目标宿主机**
要陆续接收多个 rootless 卷、对应多个账号时，每个账号都需要一段互不重叠的
子 UID 与子 GID 号段（即 `/etc/subuid`、`/etc/subgid` 里的条目）。本页新增
**自动分配**模式：服务按管理员在 Compose 中声明的目标主机空闲池，为每个
目标账号切一段连续号段，生成新机地图与配置行，并把分配结果持久化进数据卷，
保证并发与重启后都不串号。

### 池配置（Docker Compose）

`docker-compose.yml` 的 `migration-page.environment` 注入四个变量（括号内为
代码默认值，Compose 中也可用宿主机环境或 `.env` 覆盖）：

```yaml
SUBUID_POOL_START: "${SUBUID_POOL_START:-100000}"   # 空闲子 UID 池起点
SUBUID_POOL_SIZE:  "${SUBUID_POOL_SIZE:-1048576}"   # 池长度（半开区间 [START, START+SIZE)）
SUBGID_POOL_START: "${SUBGID_POOL_START:-200000}"   # 空闲子 GID 池起点
SUBGID_POOL_SIZE:  "${SUBGID_POOL_SIZE:-1048576}"   # 池长度
```

> 池必须声明为目标主机上**当前真正空闲**的范围：上线前对照目标机
> `/etc/subuid`、`/etc/subgid` 已有账号条目与 `uid_map` 占用，把起始/长度
> 改成不与既有段重叠的区间（例如已有 `alice:100000:65536`，可把
> `SUBUID_POOL_START` 设为 `165536` 或另一段）。容器内服务无法读取宿主机的
> `/etc/subuid`，这四个变量就是管理员对目标池的声明；服务只在自己的台账里
> 记录**经本页分配**的段。

调整池后 `docker compose up -d` 重建/重启即可；台账在命名卷
`rootless-volume-migration-data` 中，不受容器重建影响。

### 表单字段与生成的映射

自动模式下表单只要求：旧包 `archive`、旧机 `old_uid_map`/`old_gid_map`（源
映射，两跳桥接仍需要），以及：

| 字段 | 含义 |
| --- | --- |
| `target_account` | 目标宿主机账号名（`/etc/passwd` 用户名，`^[A-Za-z_][A-Za-z0-9._-]{0,31}$`），用作台账键与配置行首列 |
| `target_uid` | 该账号在目标宿主的数字 UID（映射容器内 0） |
| `target_gid` | 该账号主组的数字 GID（映射容器内 0） |
| `sub_id_count` | 所需子编号数（第二个映射区间长度，常见 `65536`；覆盖容器内 `[1, 1+count)`） |

服务为该账号生成的新机地图（uid、gid 同形）：

```text
# 新机 uid_map
0 <target_uid> 1
1 <分配到的 uid 段起点> <sub_id_count>
# 新机 gid_map
0 <target_gid> 1
1 <分配到的 gid 段起点> <sub_id_count>
```

转换仍走同一条桥接链（默认 `old_outer`：归档旧外层 → 旧 map 反查 → 容器内
身份 → 这份生成的新 map 正查 → 目标宿主外层；`id_space=inner` 时只用生成的
新 map）。转换成功后给出的配置行与号段严格一致：

```text
<target_account>:<uid 段起点>:<sub_id_count>   # 追加到 /etc/subuid
<target_account>:<gid 段起点>:<sub_id_count>   # 追加到 /etc/subgid
```

页面结果区与 `GET /download/jobs/<job_id>/subuid`、`/subgid` 提供这两行的
展示/复制/下载；`GET /api/allocations` 与页面底部台账表展示池容量、已用、
最大空闲段和全部账号分配。

### 生命周期与并发规则

1. **分配（`reserved`）**：提交时 `AllocationStore.acquire` 在进程内
   `RLock` 与 `fcntl.flock` 双重临界区中，对 uid、gid 两个池分别做首次适配
   （first-fit）连续段查找；两个池都成功才落一条 `reserved` 记录
   （`allocations/allocations.json` 原子写）。任一池找不到足够长的空闲段，
   立即返回 `409 subpool_exhausted`，`details.pool` 为 `subuid` 或
   `subgid`，消息指出是哪一池、当前最大空闲段与应调整的环境变量；uid 先
   分配但不落盘，gid 失败时无需回滚。
2. **并发**：所有分配经同一把锁串行化，`reserved` 与 `active` 记录的段都
   计入占用，因此 8 个并发账号拿到的同类段严格相邻/不重叠（实测见下文）。
   同一账号已有 `reserved`（上一个任务仍在跑）时返回 `409
   allocation_in_progress`，避免两个任务共用同一段而一个失败释放波及另一个。
3. **成功提交（`active`）**：转换、回读校验、整包原子发布全部成功后，任务
   工作线程调用 `commit` 把记录置为 `active` 并写入任务包元数据与任务
   结果；此时页面才同时出现整包下载与两行配置。
4. **失败释放**：转换/校验/发布前的任何 `MigrationError` 或内部异常，只要
   该票是本次新分配（`newly_allocated=true`）且尚未 commit，工作线程调用
   `release` 删除 `reserved` 记录并原子落盘，两段立即回到空闲池；任务快照
   带 `allocation_event=released`，页面红框内提示号段已释放。提交接口在
   入队前失败（如坏地图、参数非法、池耗尽、冲突）也会立即释放/不留记录。
5. **同账号再迁**：存在 `active` 记录且 `host_uid/host_gid/sub_count`
   完全一致时，`acquire` 直接返回既有段的复用票（`reused=true`，不新增
   占用，`reuse_count` 累加）；即使这次转换失败，也**不会**释放已生效
   映射。任一参数变化返回 `409 allocation_conflict`，`details.mismatches`
   给出每个字段的 existing/requested，页面以冲突框展示。
6. **重启恢复**：台账与任务快照都在命名卷。服务启动时 `AllocationStore`
   清除上次进程遗留的 `reserved` 孤儿（对应任务被 `JobManager` 标记为
   `interrupted`）；`active` 记录原样恢复，页面台账、`/api/allocations`、
   历史任务的配置行下载均可用（已用真实重启验证）。

> 该功能规划的是**号段分配与交付**，不会自动 `sudo` 写目标主机的
> `/etc/subuid`、`/etc/subgid`，也不会在目标机执行 `usermod`/重建容器；
> 请按页面给出的两行更新目标主机配置后，再创建/启动使用该映射的 rootless
> 卷容器（必要时 `systemctl restart user@<账号>.service` 或重新
> `podman system migrate`）。

## 目录结构

```text
/workspace
├── app/
│   ├── main.py          # FastAPI 路由：页面、上传/样例任务、状态、下载、分配台账与配置行
│   ├── config.py        # 数据目录等配置（MIGRATE_DATA_DIR）
│   ├── maps.py          # uid/gid_map 解析、区间校验、两跳桥接、Bridge 策略
│   ├── suballoc.py      # 子 UID/GID 池配置、连续段分配、持久化台账（锁+恢复+配置行/地图生成）
│   ├── acl.py           # PAX SCHILY.acl.access/default 数字 ID 重写
│   ├── converter.py     # 流式 tar.gz(PAX) 转换引擎 + 输出回读校验
│   ├── jobs.py          # 后台线程任务、JSON 快照、原子发布、包历史、分配提交/释放
│   ├── samples.py       # 成功/拒绝样例包与配套地图生成
│   ├── cli.py           # `python -m app.cli convert` 命令行
│   └── web/index.html   # 中文迁移页面（单文件、零外部依赖，含自动分配表单与台账表）
├── tests/               # pytest：地图/ACL/引擎/API/CLI/分配器，共 89 个用例
│   ├── test_suballoc.py       # 池数学/表单/台账生命周期/冲突/耗尽/重启/多线程并发（32 例）
│   └── test_suballoc_api.py   # 自动分配 HTTP 全流程、409、释放再申请、重启可见、inner 组合（10 例）
├── scripts/
│   ├── smoke_e2e.py             # 对运行中的服务做 HTTP 端到端检查（纯标准库）
│   ├── suballoc_drill.py        # 并发分配 + 失败释放再申请 + 池耗尽 + 重启台账演练（36 项检查）
│   ├── gnu_tar_crosscheck.sh    # 用真实 GNU tar + setfacl 做交叉验证
│   └── measure_rss.py           # 大文件转换峰值 RSS/吞吐测量
├── Dockerfile
├── docker-compose.yml   # 含 SUBUID/SUBGID_POOL_* 目标主机空闲池环境变量
├── requirements.txt
├── requirements-dev.txt
└── .dockerignore / .gitignore
```

运行期数据（容器内为命名卷 `/data`）：

```text
$MIGRATE_DATA_DIR/
├── allocations/
│   ├── allocations.json     # 子号段分配台账（账号 -> 宿主UID/GID/数量/两段/status/任务）
│   └── state.lock           # fcntl 跨进程锁文件
├── jobs/<job_id>/input.tar.gz          # 上传/生成的归档
├── jobs/<job_id>/maps/<label>.map      # 四份地图留档（自动模式只有两份旧地图）
├── jobs/<job_id>/result.tar.gz.tmp     # 进行中的输出（从不提供下载）
├── jobs/<job_id>/job.json              # 任务快照（重启后可恢复终态列表）
└── packages/
    ├── <job_id>.tar.gz                # 每个成功任务的不可变整包
    ├── <job_id>.json                  # 元数据（统计、地图、下载文件名、allocation 配置行）
    ├── latest.tar.gz                  # 当前最新包（原子替换，硬链接发布）
    └── latest.json                    # latest 指针
```

## 快速开始

### 方式一：Docker Compose（推荐，交付目标方式）

```bash
cd /workspace
docker compose up --build -d
# 浏览器打开 http://127.0.0.1:8080
# 停止：docker compose down        （加 -v 会删除数据卷与已发布包）
```

- 端口默认只绑定本机回环 `127.0.0.1:8080`；可用 `MIGRATION_PORT=9090 docker compose up -d`
  改宿主端口。
- 数据保存在命名卷 `rootless-volume-migration-data`（容器内 `/data`），容器以
  非 root 用户 `app(uid 10001)` 运行，镜像内置 `/api/health` 健康检查。
- **自动分配号段前**，按目标主机 `/etc/subuid`、`/etc/subgid` 的空闲范围修改
  `docker-compose.yml` 里的 `SUBUID_POOL_START/SIZE`、`SUBGID_POOL_START/SIZE`
  （或用同名宿主机环境变量/`.env` 覆盖），再 `docker compose up --build -d`。
  页面底部「已生效的子 UID/GID 分配台账」会显示两个池的范围、已用与最大
  空闲段。
- 页面上点「生成成功样例并试转」即可看到进度、结果与下载；点「生成拒绝样例」
  可看到 `data/acl-bad.conf` 中编号 `999999` 无法映射的结构化报错。
- 多账号并发分配与失败释放的现场演练（需先起服务，纯标准库）：

  ```bash
  # 用小池起一个演练服务（8 账号 ×2048 段，池 20000 足够）
  MIGRATE_DATA_DIR=/tmp/suballoc-drill-data \
  SUBUID_POOL_START=100000 SUBUID_POOL_SIZE=20000 \
  SUBGID_POOL_START=300000 SUBGID_POOL_SIZE=20000 \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port 18082
  # 另一个终端：
  python3 scripts/suballoc_drill.py --base http://127.0.0.1:18082
  # 重启服务（同一 MIGRATE_DATA_DIR）后验证台账：
  python3 scripts/suballoc_drill.py --base http://127.0.0.1:18082 --persist-check
  ```

### 方式二：本地 Python 运行

```bash
python3 -m pip install -r requirements.txt
PYTHONPATH=. python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 打开 http://127.0.0.1:8000
```

### 命令行（不经过网页）

```bash
python3 -m app.cli convert \
  --archive old-volume.tar.gz \
  --old-uid-map old_uid.map --old-gid-map old_gid.map \
  --new-uid-map new_uid.map --new-gid-map new_gid.map \
  --output new-volume.tar.gz --json
# 成功 exit 0；存在无法映射身份时 exit 2，stderr 输出结构化错误，半成品输出自动删除
# 归档本身已是容器内编号时加 --id-space inner
```

### 下载后还原到新宿主机卷

```bash
VOL_DIR="$HOME/.local/share/containers/storage/volumes/myapp-data/_data"
sudo tar --numeric-owner --acls --xattrs -xzf rootless-volume-migrated.tar.gz -C "$VOL_DIR"
# 或在 rootless 运行时的 user namespace 内：
# podman unshare tar --numeric-owner --acls -xzf rootless-volume-migrated.tar.gz -C "$VOL_DIR"
```

## HTTP API 摘要

| 方法与路径 | 说明 |
| --- | --- |
| `GET /` | 迁移页面 |
| `GET /api/health` | 健康检查与数据目录 |
| `GET /api/map-format` | 地图格式说明与内置样例地图 |
| `POST /api/jobs` | multipart 上传：`archive` + 旧机 `old_uid_map/old_gid_map`（必填）；手动模式另需 `new_uid_map/new_gid_map`，自动模式传 `new_map_mode=auto` + `target_account/target_uid/target_gid/sub_id_count`；可选 `id_space=old_outer|inner`；返回 `job_id` 与（自动模式）分配预览 |
| `POST /api/samples?kind=success\|reject` | 服务端生成样例并建任务 |
| `GET /api/jobs` / `GET /api/jobs/{id}` | 任务列表 / 状态与结构化错误（快照含 `allocation` 预览与 `allocation_event`） |
| `GET /api/packages` | 已发布包历史与 `latest_job_id` |
| `GET /api/allocations` | 两个子号池配置/占用概览 + 持久化分配台账（含 `subuid_line`/`subgid_line` 与生成的地图文本） |
| `GET /download/latest` | 下载当前最新整包（固定下载名 `rootless-volume-migrated.tar.gz`） |
| `GET /download/jobs/{job_id}` | 下载指定历史任务包（下载名 `<来源名>.remapped.tar.gz`） |
| `GET /download/jobs/{job_id}/subuid` | 成功自动分配任务的 `/etc/subuid` 配置行（`text/plain`，附件名 `subuid`）；无分配的任务 404 |
| `GET /download/jobs/{job_id}/subgid` | 同上，`/etc/subgid` 配置行（附件名 `subgid`） |

任务状态：`queued → running → succeeded | failed`。失败响应/任务错误体：

```json
{
  "code": "unmapped_identity",
  "message": "身份编号 999999 无法通过 old_uid_map（旧机外层编号 -> 容器内身份）换算，归档路径: data/acl-bad.conf，位置: SCHILY.acl.access.user:999999:r--",
  "details": [{
    "path": "data/acl-bad.conf",
    "field": "SCHILY.acl.access",
    "ace": "user:999999:r--",
    "identity": 999999,
    "map": "old_uid_map",
    "stage": "旧机外层编号 -> 容器内身份"
  }]
}
```

## 实现要点

1. **流式 PAX 重写**：输入 `gzip.GzipFile` + `tarfile.open(mode="r|")`，输出
   `gzip.GzipFile(mtime=0)` + `tarfile.open(mode="w|", format=PAX_FORMAT,
   copybufsize=1MiB)`；普通文件用 `extractfile()` 句柄直接交给 `addfile()`，
   按 `TarInfo.size` 精确复制。只改写身份字段，PAX 中的 `path/mtime/atime/
   ctime/SCHILY.xattr.*` 等记录随 `pax_headers` 原样保留。
2. **PAX uid/gid 一致性**：PAX 扩展头里的 `uid/gid` 关键字在解包时优先于
   ustar 头，因此除了改 `TarInfo.uid/gid`，还同步重写 `pax_headers["uid"]/
   ["gid"]`；超大编号（超出 ustar 8 位八进制）仍由 PAX 承载，测试覆盖
   300 万/400 万级 ID。
3. **ACL 文法**：以真实 GNU tar 1.34 产物为基准（ACE 以 `\n` 分隔且带尾换行，
   形如 `user:100001:r--`），同时兼容逗号分隔、`u/g` 短标签与无 ID 基条
   目；分隔符风格与尾分隔保持不变。
4. **原子发布**：转换在临时文件完成后，先整包回读（`verify_archive` 遍历全部
   成员并流式读完载荷），再 `os.replace` 发布任务包、写元数据、硬链接暂存后
   `os.replace` 切换 `latest.tar.gz`；失败只删 tmp，不动 `packages/`。
5. **任务与持久化**：`ThreadPoolExecutor(max_workers=2)` 后台执行，进度按压缩
   字节与分块回调更新；任务快照落 `jobs/<id>/job.json`，重启后终态任务与包
   历史仍可查询（中断的运行中任务标记为 `interrupted`）。
6. **安全与边界**：下载的 `job_id` 严格匹配 32 位十六进制并校验解析路径在
   `packages/` 内；上传先做 gzip 魔数与地图格式校验（400）；页面无任何外部
   脚本/CDN 引用。
7. **子号段分配台账（`app/suballoc.py`）**：纯函数段数学（首适配、区间合并、
   最大空闲 gap）与 FastAPI/tar 解耦；`AllocationStore` 以
   `allocations/allocations.json` 原子 JSON 落账，`threading.RLock` +
   `fcntl.flock(state.lock)` 双锁保证同进程线程与潜在多进程下的分配串行；
   记录状态机 `reserved → active`，失败 `release` 删除，重启清理孤儿
   `reserved`；账号参数指纹冲突返回 409，池耗尽错误携带 `pool`
   （`subuid`/`subgid`）与诊断细节。生成的地图固定两区间形状，复用既有
   `IdMap/MapSet/build_bridge` 链路，转换引擎无需任何改动。

## 测试与实测结果

### 2026-12-08 子 UID/GID 自动分配（本次新增功能）

测试环境：Linux 7.0 沙箱、Python 3.11.2（`uv` 建 `/tmp/migrate-venv`，
安装 `requirements.txt` + pytest 9.2.0 + httpx 0.29.0）、Node v22.23.4
（仅用于 `node --check`）；本沙箱**仍无 docker/podman 与 setfacl**。

- **全量 pytest**：`MIGRATE_DATA_DIR=/tmp/rootless-migration-pytest-data
  PYTHONPATH=/workspace python -m pytest tests -q` → **89 passed**
  （原 47 例全部保持通过；新增 `tests/test_suballoc.py` 32 例、
  `tests/test_suballoc_api.py` 10 例）。新增覆盖：首适配/区间合并/越界裁剪、
  表单与账号名校验、分配-提交-复用-冲突-进行中拒绝、uid/gid 池耗尽分别命名、
  失败释放后同段再申请、active 重启恢复、reserved 孤儿重启清理、
  **24 线程并发分配 24 账号段互不重叠且在池内**、16 线程 ×5 轮
  reserve/release/commit 一致性、自动模式 HTTP 全流程并断言换算后的
  `uid=5000/段起点` 等编号、subuid/subgid 下载内容、重启后配置行仍可取、
  手动模式四地图必填的向后兼容。
- **Live 并发+失败演练**：用小池
  （`SUBUID_POOL=[100000,120000)`、`SUBGID_POOL=[300000,320000)`）启动
  `uvicorn app.main:app`（与 Docker CMD 同一入口），运行
  `python3 scripts/suballoc_drill.py --base http://127.0.0.1:18082`
  → **36/36 drill checks passed**。实测 8 个并发 POST 在 0.38 s 内全部
  受理，8 个成功任务的 uid 段为连续无重叠的
  `[100000,102048) … [114336,116384)`（每段 2048），gid 段同理从
  `[300000,302048)` 起；acct-0 输出包回读断言目录/`owner-zero.txt`
  uid=5000（容器内 0 → 账号宿主 UID）、`sub-one.txt` uid=100000
  （容器内 1 → 段起点）；每个任务的 `/subuid`、`/subgid` 下载与台账行
  逐字节一致。失败阶段 `drill-fail`（坏包 uid 999999）任务
  `failed/unmapped_identity` 且 `allocation_event=released`，台账清空该
  账号、池用量回到 16384；同账号同参数用好包再申请，拿回**同一段**
  `drill-fail:116384:1024` / `drill-fail:316384:1024`，池用量
  16384 → 17408（恰增 1024）。超限请求（count=1_000_000）返回
  `409 subpool_exhausted`，明确指出 `pool=subuid`、最大空闲段 2592 并
  给出 `SUBUID_POOL_SIZE` 调整提示，且不留台账记录。
- **真实重启持久化**：kill 演练服务后用同一 `MIGRATE_DATA_DIR` 与池环境
  重新启动 uvicorn，运行 `suballoc_drill.py --persist-check` →
  **5/5 passed**：9 个 `active` 分配全部恢复、`drill-fail` 的
  `/download/jobs/<last_job>/subuid` 仍返回
  `drill-fail:116384:1024\n`，任务历史恢复 9 个 succeeded。磁盘台账
  `allocations/allocations.json` 实测含 9 条记录、状态全为 `active`。
- **GID 池单独耗尽的 live 验证**：另起服务配置
  `SUBUID_POOL=[100000,1100000)`、`SUBGID_POOL=[400000,400100)`，
  curl 提交 `sub_id_count=200` → `HTTP 409`，响应
  `code=subpool_exhausted`、`details[0].pool="subgid"`、
  `largest_free_gap=100`，消息为「子 GID 池（/etc/subgid）…扩大
  SUBGID_POOL_SIZE」。
- **同账号复用/冲突 live 验证**：同服务先成功分配 `gidtest:100000:50` /
  `gidtest:400000:50`；同参数再提交返回预览 `newly_allocated=false`
  （复用同段）；把 `target_uid` 改为 1001 → `HTTP 409
  allocation_conflict`，`mismatches.host_uid={existing:1000,requested:1001}`
  并回带已有两行配置。
- **向后兼容冒烟**：全新数据目录启动服务后运行
  `python3 scripts/smoke_e2e.py --base http://127.0.0.1:18081`
  → **20/20 checks passed**（未带 `--real-*` GNU 夹具参数；带真实
  GNU tar 夹具时该脚本为 25 项），覆盖页面、成功样例全部编号断言、
  拒绝样例 999999 定位、拒绝前后 latest SHA-256 一致、历史指针。
- **静态核对**：`python -m compileall app tests scripts` 通过；页面内联
  JS 抽取后 `node --check` 通过；脚本中 46 个 `$("id")` 引用与页面
  `id=` 全部对得上、无外部 URL；`docker-compose.yml` 经 PyYAML 解析通过，
  四个池变量齐全；新增/修改 Python 文件均通过 pytest 导入与 TestClient
  全流程。

### 2026-12-07 基线（原交付，代码转换引擎本次未改动）

测试环境：Linux 7.0（容器内）、Python 3.11.2、GNU tar 1.34（带 libacl）、
8 CPU / 16 GiB；FastAPI 0.165.2、Starlette 1.10、pytest 9.2、httpx 0.29。

- **单元/集成测试**：`PYTHONPATH=/tmp/pylibs:/workspace python3 -m pytest tests -q`
  → **47 passed**。覆盖地图解析/多区间/重叠与畸形拒绝、桥接数学（含样例地图
  异偏移）、真实形态 ACL 字符串、逗号/短标签/命名条目、PAX 大 ID 关键字、
  内容 SHA-256、12 MiB 流式文件、属主/ACL 无法映射的路径+编号定位、符号链接
  拒绝、非 gzip/截断包、API 成功全流程、**拒绝后 latest 字节不变且旧任务包
  仍可下载**、二次成功替换后两份历史包都可取、两个样例任务、`inner` 模式、
  坏地图/坏 `id_space`/404、CLI 成功与拒绝退出码。
- **HTTP 端到端冒烟**：用 `uvicorn app.main:app`（与 Docker CMD 同一入口）
  起服务后运行 `python3 scripts/smoke_e2e.py --base http://127.0.0.1:18081
  --real-archive ... --real-map-* ...` → **25/25 checks passed**，包含页面、
  成功样例全部编号断言、拒绝样例 `999999 @ data/acl-bad.conf @
  SCHILY.acl.access`、拒绝前后 `/download/latest` SHA-256 一致、历史指针、
  以及**真实 GNU tar ACL 包经 multipart 上传**后的换算断言。
- **真实 GNU tar 交叉验证**：`PATH` 中加入本地 `setfacl` 后执行
  `WORKDIR=/tmp/gnu-crosscheck-final bash scripts/gnu_tar_crosscheck.sh`
  → **GNU TAR CROSS-CHECK PASSED**。用 `setfacl` 造数字 ACL，`tar
  --format=pax --acls --numeric-owner` 打包，CLI 转换，再用 `tar --acls
  --numeric-owner` 解包、`getfacl -p` 核对，实际输出：
  `user:200001:r--`、`group:300002:r-x`、`default:user:200003:rwx`、
  `default:group:300004:r-x`，文件内容 `cmp` 一致。
- **大文件内存有界**：300 MiB 确定性载荷（GNU tar PAX gzip，压缩后约 1 MiB）
  经 `scripts/measure_rss.py`（1 MiB 块，交付代码复测）转换：耗时 **3.58 s**、
  吞吐 **83.8 MiB/s**、进程峰值 RSS **29.7 MiB**（含解释器基线）、304 次进度
  回调；输出成员 `uid=2000 gid=3000 mode=0o600 size=314572800`，输出载荷
  SHA-256 与原文件完全一致。
- **重启持久化**：在同一 `MIGRATE_DATA_DIR` 重启 uvicorn 后，`/api/jobs`
  恢复 3 个任务（2 成功 1 拒绝），`/api/packages` 列出 2 个包且
  `latest.json` 指针恢复，`/download/latest` 仍返回 200。
- **静态校验**：`docker-compose.yml` 经 YAML 解析通过；`python -m compileall
  app tests scripts` 通过；页面内联 JS 经 `node --check` 通过；页面无外部
  URL 引用。

## 未完成项 / 限制（如实说明）

1. **本沙箱没有容器运行时**（无 `docker`/`podman`/`dockerd`，也无 sudo，
   且本次环境重置后连 `setfacl/getfacl` 也没有），因此**没有实际执行
   `docker compose build/up`**，也未能在本次重跑真实 GNU tar+setfacl
   交叉脚本（转换/ACL 代码本次未改动，88 个 pytest 含 ACL 文法与转换
   断言）。已做的替代验证是：compose YAML 解析与四个池变量核对、
   Dockerfile 指令与上下文路径核对，以及用 Dockerfile 中完全相同的
   `uvicorn app.main:app --host 0.0.0.0 --port 8000` 入口在本机起服务，
   跑通原 20 项 smoke、新增 36 项分配演练与重启持久化。目标宿主机上
   `docker compose up --build` 应可直接构建（依赖均有 cp311 manylinux
   wheel，镜像内置 HEALTHCHECK；新增代码全部为标准库 + 既有依赖），
   但镜像构建本身留待有 Docker 的环境确认。
2. 页面未做浏览器截图/真实点击自动化；前端通过 `node --check`、46 个
   DOM id 引用交叉核对、无外部 URL 检查，以及后端 HTTP 演练中对页面
   关键标记与全部新接口的实际请求间接验证；建议在有浏览器的环境点一遍
   模式切换、复制与下载按钮。
3. 服务无登录鉴权与 TLS；compose 默认只绑定 `127.0.0.1`，如需跨机访问请放在
   反向代理/内网之后并自行加鉴权。自动分配接口同样暴露在该页面下，
   多用户/不可信网络部署时尤其需要加访问控制。
4. 按需求只支持普通文件与目录；特殊成员会被明确拒绝而非尝试转换。
5. 不换算 ACL/`uname` 中的符号名称（只处理数字身份）；不处理 xattr/SELinux
   上下文（PAX 中的 `SCHILY.xattr.*` 等记录原样透传）。
6. 任务在进程内线程执行：服务重启后，运行中任务不会续跑（会在列表中标记为
   `interrupted`）；其 `reserved` 号段由台账启动恢复逻辑释放，已发布的包与
   元数据、`active` 分配、历史下载不受影响。Compose 默认单副本单 worker；
   若将来横向扩多副本共享同一数据卷，`fcntl.flock` 只串行化本宿主机文件锁
   语义内的进程，跨主机网络卷需另选集中式锁。
7. 未对上传大小设硬上限（上传内容由 Starlette 临时文件/作业目录落盘，转换
   内存有界）；超大归档需要数据盘同时容纳输入与输出（输出为另一份 gzip，
   发布时同文件系统 `rename`，不额外占整包空间）。
8. **子号池范围靠管理员声明**：容器内服务不读取目标宿主机真实的
   `/etc/subuid`、`/etc/subgid`，`SUBUID_POOL_*`/`SUBGID_POOL_*` 必须由
   部署者按目标机实际空闲范围填写；台账只保证「经本页分配的段」彼此不重叠，
   不识别池外或池内未经本页登记的历史占用。页面与 README 已反复提示。
9. 工具只生成并交付 `/etc/subuid`、`/etc/subgid` 配置行与生成的地图内容，
   **不会自动写目标主机文件、不创建账号、不重启 rootless 运行时**；配置
   落地与容器重建由管理员按页面说明执行。分配数量 `sub_id_count` 若大于
   归档实际用到的容器内编号，转换仍会成功（号段按申请长度预留）；若归档
   含超出 `[1,1+count)` 的容器内编号，转换会以 `unmapped_identity`
   失败并按规则释放本次新段，此时应加大数量重新提交。
10. 分配台账目前以单个 JSON 文件 + 锁维护，面向「同一台宿主机、一个迁移
    服务、账号量级数十至数百」的场景；未做分配记录的删除/回收 UI（如需
    作废某账号分配，可停服后编辑 `allocations/allocations.json` 或删除
    该文件并重启，页面会回到空台账）。
