# 离线手册挂载卷（Read-through ZIP Mount）

分发 32 位 `.zip` 离线手册时，不再整包解压：服务把包当作**持久卷上的只读文件系统**
挂载，网页直接浏览、区间预览、下载，换版与卸载即时生效。所有包在上传阶段被完整
校验（逐条目真实解压，绝不落盘解压结果），畸形包、重叠炸弹、解压超限一律拒收且
不占发布号、不影响现有挂载、不拖垮进程。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8080
```

数据落在命名卷 `mountvol-data`（容器内 `/data`），重启后保留。也可直接运行：

```bash
VOLUME_ROOT=/var/lib/mountvol PORT=8080 python3 -I app/server.py
```

生成示例包（含高压缩与畸形炸弹样包）：

```bash
python3 -I tools/make_samples.py samples
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/mnt/<挂载名>` | 上传包；新建挂载或热换版 |
| `DELETE` | `/mnt/<挂载名>` | 卸载 |
| `GET` | `/mnt/<挂载名>/files` | 分页/筛选清单，含发布号与字节统计 |
| `GET` | `/mnt/<挂载名>/file/<路径>` | 下载；支持单段 `Range` |
| `GET` | `/mnt/<挂载名>/preview/<路径>` | 前 256 KiB 文本预览 |
| `GET` | `/api/status` | 各挂载发布号、活跃/唯一包总长、卷总字节 |
| `GET` | `/api/mounts` | 控制台轻量列表（默认不含清单） |
| `GET` | `/healthz` | 存活探针 |

### 清单：`GET /mnt/<name>/files`

大列表不再一次性灌入内存，支持服务端筛选与分页（响应以分块 JSON 流式返回，
`data.files` 保持原结构，分页元信息在同级 `pagination` 字段）：

| 查询参数 | 默认 | 说明 |
| --- | --- | --- |
| `prefix` | 空 | 路径前缀筛选，如 `docs/2026/` |
| `q` | 空 | 路径包含关键字（字节子串） |
| `offset` | `0` | 跳过前 N 条匹配项 |
| `limit` | 空=全部 | 单页条目数，上限 10000 |
| `dirs` | 关 | 置 `1` 时同时返回目录条目 |

`GET /api/mounts` 只返回每个挂载的汇总（发布号、文件/条目数、包长、解压总量、
字节计数），需要旧版完整清单时加 `?expand=files`。网页控制台按挂载点独立筛选、
分页浏览，并展示发布号、挂载统计与卷字节。

### 上传：`POST /mnt/<name>`

请求头：

* `X-Request-Id`（必填，1–128 位安全字符）——请求号。
* `X-Max-Uncompressed`（可选，整数字节）——**整包累计**解压上限，默认
  `536870912`（512 MiB）。
* `Content-Length`（必填）——原始 32 位 `.zip` 包体长度。

成功（HTTP `201` 新建 / `200` 换版或重交）返回发布号与文件清单：

```json
{"ok": true, "data": {"name": "manual", "version": 3, "package_id": "…",
  "package_size": 876, "replayed": false, "created_mount": false,
  "files": [{"name": "handbook/main.md", "dir": false, "method": 8,
             "crc32": 123, "size": 20702, "compressed_size": 1900, "offset": 39}]}}
```

**请求号语义**

* 同号、同内容（同 SHA-256 与同解压上限）重交：**原样返回原发布号与原清单**，
  `replayed: true`，不消耗新号，挂载内容不变。即使该挂载已卸载、包体已被回收，
  仍可凭保留的紧凑索引侧车（`<sha>.idx`）重建原清单。
* 同号、不同内容或不同解压上限：`409 request_conflict`，不消耗新号，挂载不变
  （请求号语义优先于本次解压上限判定）。
* 每成功发布一次，全局发布号 `generation` 加一，并在重启后继续递增。

## 内存与性能模型

* 每个**互异内容**只保留一份紧凑 `PackageIndex`（定宽 `array` 列 + 一份共享
  名称字节块 + 排序索引），多个挂载点仅引用它；条目名查找为二分 O(log n)。
* 挂载汇总与 `/api/mounts` 是 O(挂载数)，与条目数无关；清单按页流式序列化，
  额外内存不随包长或解压量增长，只随当前返回页大小变化。
* 相同内容（内容寻址 SHA-256）再次上传时复用已校验索引，跳过重复解压与建索引。
* 压测 `tests/perf_bench.py` 复现目标场景：8 个各含 40000 个 Deflate 小文件的
  互异包挂成 12 处（4 个各挂两处），完成挂载、每处一次完整 `/files`、
  10 次 `/api/mounts` 与 600 次末段文件 `Range` 读，统计总用时与峰值 RSS。

## 校验规则与拒收

上传体先写临时文件并流式计算 SHA-256，然后：

1. 结构：定位 EOCD（容忍包内出现签名、允许注释），要求中央目录恰好衔接
   EOCD，不允许尾随或夹带的未登记字节；禁止 ZIP64、多卷、加密、数据描述符。
2. 条目：压缩方法仅存储（0）与 Deflate（8）；本地头与中央目录的**名称、标志、
   方法、CRC32、压缩/解压大小**逐项一致。
3. 布局：各本地记录首尾相接，不允许重叠，也不允许留缝。
4. 路径：拒绝绝对路径、`..`、`.`、空组件、反斜杠、`:`（盘符/ADS），拒绝重名及
   “文件与目录同名”“在文件下建子路径”。
5. 数据：对每个条目**真实解压**（常量内存滑窗），校验 CRC32 与真实解压长度，
   并累计受 `X-Max-Uncompressed` 限制。

任一项失败返回 `422`，响应含机器可读 `code`、原因与**字节偏移**，例如：

```json
{"ok": false, "error": {"code": "overlap",
  "message": "entry 'b.txt' overlaps a previous local record", "offset": 39,
  "reason": "package rejected; no publish number was consumed"}}
```

| code | 含义 |
| --- | --- |
| `bad_magic` | 文件头魔数不对，不是 ZIP |
| `eocd_missing` / `truncated` | 截断或缺少 EOCD |
| `forbidden_flags` | 加密位或数据描述符位等被禁用标志 |
| `unsupported_method` | 非 0/8 压缩算法 |
| `unsupported_zip64` / `multi_disk` | ZIP64 或多卷 |
| `name_mismatch` | 本地头与中央目录名称不一致 |
| `header_mismatch` | 本地头与中央目录的标志/方法/CRC32 不一致 |
| `size_mismatch` | 本地/中央大小或声明压缩大小不符 |
| `overlap` / `unregistered_bytes` | 条目重叠 / 存在未登记字节 |
| `path_traversal` / `invalid_name` | 路径越界 / 名称非法 |
| `duplicate_name` | 重名或文件目录冲突 |
| `crc_mismatch` / `length_mismatch` | 实解 CRC32 / 长度与声明不符 |
| `invalid_deflate` | Deflate 数据损坏 |
| `limit_exceeded` | 解压超限（声明值或真实值） |

拒收路径**不写状态、不动发布号、不替换现挂载**；临时文件立即删除，服务继续
正常响应。

## 读取与排空

* 下载按条目流式解压，单段 `Range` 返回 `206` 与 `Content-Range`；越界返回
  `416`（`Content-Range: bytes */<size>`）。`preview` 忽略 Range，只给前
  256 KiB。
* 换版/卸载**即刻**对新请求生效；已开始的慢下载**钉住其旧包**直到读完，之后
  才回收。排空稳定后，卷总字节 ≤ 活跃包总长 × 1.15 + 1 MiB。
* 包体内容寻址（SHA-256），相同内容多挂载共享同一份；未引用且无读者的包在
  提交/卸载后即回收。

## 持久化与崩溃恢复

`state.json` 记录已确认的挂载、请求日志与发布计数，采用“先 fsync 包与索引侧车、
再原子替换状态”的顺序写入。**强停（SIGKILL）重启后只保留已确认状态**，发布号从
已确认的最大值继续递增；临时上传与孤儿包在启动时清扫。卸载回收包体时，若请求日志
仍引用该包，则只保留体积很小的 `.idx` 侧车以支撑同号重交的原清单回放；无任何引用
后侧车一并删除。内存中始终只保留紧凑索引与固定大小缓冲，峰值内存不随包长或解压量
增长。

## 配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `VOLUME_ROOT` | `./volume` | 持久卷根目录 |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | 监听地址 |
| `MAX_UPLOAD_BYTES` | `67108864` | 单次上传体上限 |
| `DEFAULT_MAX_UNCOMPRESSED` | `536870912` | 缺省累计解压上限 |

## 测试

```bash
python3 -I tests/test_zipcheck.py      # 校验器单元测试
python3 -I tests/test_service.py       # 端到端：上传/重交/冲突/换版/Range/排空/崩溃重启/内存上界
python3 -I tests/restart_race.py       # 随机点强停的崩溃一致性
python3 -I tests/test_v2_semantics.py  # 卸载后同号回放、改参 409、侧车 GC 与磁盘上界
python3 -I tests/perf_bench.py         # 8 包×4 万条目×12 挂载的用时/峰值 RSS 压测
./tests/run_all.sh                     # 前四项
```

压测可对任意实现树运行以便对比：

```bash
python3 -I tests/perf_bench.py --app-dir /path/to/other/app
```
