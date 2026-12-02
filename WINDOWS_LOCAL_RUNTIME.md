# Windows 原生本地运行

根目录 `start.cmd` 统一运行 Python 后端、页面服务、PostgreSQL 和 Neo4j Community。所有组件均为普通用户进程，不使用 Docker、WSL、虚拟机或 Windows 服务，不要求管理员权限。所需系统条件是 Windows x64 与 Python 3.10+。

## 启动、状态与停止

```cmd
start.cmd
status.cmd
stop.cmd
```

双击 `start.cmd` 会在所有健康检查通过后打开工作台。自动化调用可使用：

```cmd
start.cmd --no-browser --no-pause
stop.cmd --no-pause
```

`scripts/setup-windows.cmd` 只准备依赖与空数据库，不启动工作台。旧的 `scripts/start-windows.cmd` / `stop-windows.cmd` 仍指向统一入口。

## 首次准备

首次需要联网下载固定版本的便携包，使用代码中固定的官方 SHA-256 校验后解压：

| 组件 | 固定版本 | 来源 |
|---|---|---|
| PostgreSQL | 16.16 | EDB Windows binaries ZIP |
| Neo4j Community | 5.26.34 LTS | Neo4j Windows ZIP |
| Java | Azul Zulu OpenJDK 21.0.13.1 | Azul Windows x64 ZIP |

依赖仅写入项目 `.venv` 与 `.runtime`。启动器不运行安装程序、不修改注册表或系统环境变量。Java 路径仅注入本项目子进程。

启动顺序：

1. 创建或复用 Python 虚拟环境，补齐固定版本依赖。
2. 首次生成 `.env.local` 和随机本机凭据；已有配置保持不变。
3. 准备 PostgreSQL 数据目录、Neo4j 配置与 Java 停止监听入口，启动两个数据库。
4. 仅为空业务数据库导入仓库种子；按记录应用结构迁移 002、005，不自动导入额外手测数据集。
5. 启动后端；空图库通过原有审核与发布门禁发布本体基线，校验 ABox–TBox 映射。
6. 启动页面服务，健康检查通过后打开浏览器。

已有业务结构、活动版本和图库不会被重新初始化。端口被无关进程占用时启动失败，不接管或结束无关进程。失败时仅清理本轮新启动的项目服务，保留数据和日志。

## 地址

| 服务 | 本机地址 |
|---|---|
| 个人信审工作台 | http://127.0.0.1:8080/credit-review.html |
| 本体建模后台 | http://127.0.0.1:8080 |
| 兼容工作台 | http://127.0.0.1:8080/workbench.html |
| API 文档 | http://127.0.0.1:8000/docs |
| PostgreSQL | 127.0.0.1:5433 |
| Neo4j Bolt | bolt://127.0.0.1:7687 |

所有监听地址均限制为 loopback。Neo4j HTTP/HTTPS 管理端口默认关闭，图谱通过项目页面查看；Bolt 密码认证保持开启。外部模型和业务供应商的启用方式沿用原有安全边界。

## 配置、数据和备份

- `.env.local`：本地配置和私密凭据。Windows 默认 `GRAPH_BACKEND=neo4j`、`MVP_AUTH_MODE=local_session`，匿名旁路关闭。
- `NEO4J_URI`：默认 `bolt://127.0.0.1:7687`；原生启动器只允许本机 Bolt。
- `NEO4J_USER` / `NEO4J_DATABASE`：本地 Community 实例均为 `neo4j`。
- `NEO4J_NAMESPACE`：默认 `credit_ontology`，用于隔离不同图谱的稳定 VID 和关系；有数据后不可随意更改。
- `.runtime/packages`：便携数据库与 Java 程序。
- `.runtime/data/postgres`：PostgreSQL 数据。
- `.runtime/data/neo4j`：Neo4j 数据和事务日志。
- `.runtime/neo4j-conf`：本项目 Neo4j 配置；启动器管理端口、路径与内存参数。
- `.runtime/state.json`：项目进程 PID、创建时间、配置摘要与运行模式，不保存口令。
- `.runtime/logs`：`postgres.log`、`neo4j.log`、`backend.log`、`frontend.log`、`launcher.log` 与 Neo4j 内部日志。

上述运行数据均被 Git 忽略，不提交或推送。备份时先正常执行 `stop.cmd`，再备份 `.env.local` 和 `.runtime/data`；只复制源码不包含数据库数据。

修改配置后先停止再启动。数据库已初始化后，不能只改配置文件中的密码；必须执行相应数据库的正常密码轮换。Neo4j 初始密码仅在启动器新建的空数据目录中通过本机连接设置，已有图库不会自动重置密码。

## 正常关闭

`stop.cmd` 依次关闭页面、后端、Neo4j 和 PostgreSQL。PostgreSQL 使用 `pg_ctl -m fast` 正常停止；Neo4j 通过 Java 文件监听器触发 JVM shutdown hooks，等待事务与存储正常关闭。启动器按 PID 与进程创建时间验证所有权。

数据库关闭超时不会被强制杀死；运行记录与数据保留，应查看日志后再次执行 `stop.cmd`。重复启动会复用健康的项目进程。

## 图数据库兼容

Neo4j 与 Nebula 共用本体发布、映射校验、稳定类型化 VID、关系 rank、分页、搜索和 1–3 hops 遍历的业务逻辑，存储读写由各自适配层实现。现有 Action 与前端接口继续使用。

`GET /api/health` 在 Neo4j 模式返回 `graph_backend=neo4j` 与 `neo4j` 状态；历史字段 `nebulagraph` 暂保留为图存储健康状态别名，兼容旧客户端。

旧 Nebula 适配与 WSL/Compose 部署配置继续保留，默认配置文件仍兼容旧部署；原生启动器新建的 `.env.local` 显式选择 Neo4j。两套存储相互独立，不自动迁移旧 Nebula 数据。需要迁移时应从既有业务数据库和已发布本体重建图谱并校验映射。

## 验证

Windows 回归测试应统一 UTF-8，避免中文错误信息在子进程管道中按 GBK 解码：

```cmd
set PYTHONPATH=backend
set PYTHONUTF8=1
.venv\Scripts\python.exe -m unittest discover -s backend/tests
node frontend/layout.test.js
node frontend/workbench.test.js
node frontend/credit-review.test.js
```

`test_neo4j_integration.py` 是显式启用的真实引擎回归：设置 `NEO4J_TEST_URI`、`NEO4J_TEST_PASSWORD` 后执行。每项使用随机 namespace，并在结束时清理；不修改业务图库。

八 Action 合成验收仍使用 `scripts/action_chain_uat.py`。四个供应商/授权模式须显式设置为 `sandbox` 并重启后再执行；原生启动器不会自动打开沙箱或真实外部服务。详见 `ACTION_CHAIN_UAT_GUIDE.md`。
