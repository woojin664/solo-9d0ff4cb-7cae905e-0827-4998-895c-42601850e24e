# 自定义巡检资源 · 双版控制台探针演练（Flask + SQLite）

本地演练项目：模拟 Kubernetes 自定义巡检资源（CR）换主探针期间，**v1 旧控制台**
里还留着没填完的表单这一场景。两版网页共用同一条资源（同一份 SQLite 数据）。

## 要解决的问题

- v1 旧控制台打开时只显示**当时的主探针**地址供编辑；
- v2 新控制台可以增删备用探针、切换主探针、修改任意探针地址；
- 旧表单保存时只改**打开时那台探针**：
  - 它还在（即使已被换成备用探针）→ 正常保存，并明确提示改了哪台、它当前是什么角色；
  - 它的地址在表单打开后被别人改过、它已被删除、或被同名重建 →
    **拒绝写入、退回旧表单提示刷新，当前生效配置保持原样**；
- 可以按当前配置对内置 HTTP 样例发起真实探测，并查看历史结果。

## 启动方式（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000  （根路径自动跳转到 v2 控制台）
```

- 数据落在命名卷 `probe-data`（容器内 `/data/probes.db`），容器重建不丢数据；
- 端口、数据库路径、样例地址、探测超时均可通过 `docker-compose.yml` 的环境变量调整。

无 Docker 时本地直跑：

```bash
pip install -r requirements.txt
python wsgi.py            # 默认 0.0.0.0:8000，SQLite 落在 instance/probes.db
```

## 页面与接口

| 页面 | 说明 |
| --- | --- |
| `/v2/probes` | v2 新控制台：探针列表、改地址、换主、删除、新增备用探针 |
| `/v1/probes` | v1 旧控制台：只渲染打开时的主探针地址编辑表单 |
| `/runs` | 按当前配置发起一轮探测（POST 受理后立即返回）+ 轮次历史与最近一轮结果 |
| `/runs/<id>` | 指定轮次详情：受理时快照、状态与逐探针结果 |
| `/sample/ok` `/sample/status/503` `/sample/error` `/sample/slow` | 内置 HTTP 样例：200 / 503 / 500 / 睡眠 8s（制造超时） |

表单动作均为 POST 后 302 + flash 提示（PRG 模式），刷新页面不会重复提交。

## 关键实现

### 数据模型（`app/db.py`、`app/repository.py`）

- `probe` 表：`name` 唯一，`role` 受 CHECK 约束只能是 `primary` / `standby`，
  带 `created_at`（默认 `strftime('%Y-%m-%d %H:%M:%f')`，**毫秒精度**，
  删除后同一秒内同名重建也能得到不同时间戳）；
- `config_meta.resource_version`：每次写入递增，页面展示“资源版本”，便于感知配置已变更；
- `probe_round` 表：每次受理一轮巡检建一行，记录状态（`running/success/partial/failed`）、
  受理时的资源版本、台数、成功数、起止时间与失败说明；
  部分唯一索引 `ux_probe_round_running ON probe_round(status) WHERE status='running'`
  保证同一实例同时只有一轮在进行中；
- `probe_run` 表：逐探针结果（带 `round_id` 归属到轮次），记录时的探针名、角色、地址、
  结果、状态码、耗时、错误；旧库启动时自动补 `round_id` 列；
- 不变量：任意时刻恰好一台主探针。换主在一个事务里把旧主降为备用、新主升为主；
  主探针禁止删除（先换主再删），因此资源永远有主。

### v1 旧表单的并发安全（核心）

打开 v1 时把三个快照值放进 hidden 字段随表单回传：

```
opened_name        探针名（用户可见的标识）
opened_created_at 打开时刻的 created_at（识别“同名重建”的稳定身份）
opened_url         打开时刻的地址（乐观锁，识别“被别人改过”）
```

服务端 `repository.v1_save()` 在 `BEGIN IMMEDIATE` 事务里按顺序判定：

1. 按名查不到 → `missing`：探针已删除，拒绝，提示刷新；
2. `created_at` 对不上 → `recreated`：同名但不是同一台（删除后重建），拒绝，提示刷新；
3. 当前地址 ≠ 快照地址 → `changed`：打开后被 v2 改过，**不覆盖**，拒绝，提示刷新；
4. 同一台且地址未被他人改动 → 更新地址并回报它**当前的角色**
   （可能已从主探针变成备用探针），提示“改了哪台 + 当前角色”。

所有写操作走 `BEGIN IMMEDIATE` 串行化，配合乐观锁，并发保存时最多一个成功，
其余收到“地址已被其他控制台改动”的刷新提示（见 `tests/concurrency_drill.py`）。

### 探测（`app/prober.py`）

- 点“立即探测”只做**受理**：在一个 `BEGIN IMMEDIATE` 事务里快照当前探针列表
  （名称 / 地址 / 角色 / 资源版本），建一条 `probe_round`（`running`），
  随即 302 回 `/runs`；真正探测在后台线程里用**独立的 app context + SQLite 连接**执行；
- 后台整轮**只按受理时的快照**探测并写历史，期间 v2 改地址 / 换主不影响本轮，
  下一轮才用新配置；
- 每台 GET 一次（2xx 视为成功，默认 4 秒超时，`PROBE_TIMEOUT` 可调）；
  连接失败 / 超时 / 非 2xx 都算失败并保留错误信息；
- 每轮 `status`：`success` / `partial` / `failed`；后台异常时整轮记 `failed`
  并写入可读说明，页面显示失败，值班员可再次发起；
- 同一实例同时只允许一轮 `running`：由 `probe_round` 上的部分唯一索引
  （`WHERE status='running'`）兜底，重复点击只提示“本轮进行中”，**不另建轮次、不写历史**；
- 进程崩溃 / 后台线程卡死留下的 `running` 轮次：启动时一律判 `failed`；
  运行期间超过「单台超时 × 本轮台数 + 15 秒（至少 30 秒）」仍未收尾的也判 `failed`；
- 之所以要移出请求线程：waitress 工作线程有限，若每个 `/runs` 请求在自身线程里
  同步请求同一进程的内置样例，多窗口同时点会互相挤占线程池，连 `/sample/ok` 都会
  读超时（修复前实测 8 次并发点击 24 条结果**全部**误报超时）。

### 目录结构

```
app/
  __init__.py          Flask 工厂、配置、蓝图注册、初始建表
  db.py                SQLite 连接（每请求一个）+ schema
  repository.py        资源业务规则与 v1 乐观锁保存
  prober.py            后台轮次执行、HTTP 探测、异常收敛
  blueprints/
    sample.py          内置 HTTP 样例
    probes_v1.py       v1 旧控制台
    probes_v2.py       v2 新控制台
    probe_run.py       受理轮次、轮次历史与详情页
  templates/           base / v1 / v2 / runs / run_detail / _round_summary
wsgi.py               入口（waitress）+ 首次播种内置初始配置
Dockerfile, docker-compose.yml, requirements.txt
tests/                端到端与并发演练脚本（不打进镜像）
```

## 实测

仓库内四个演练脚本（仅用标准库；前两个自动起停真实 HTTP 服务）：

```bash
python tests/e2e_drill.py         # 7 组场景 41 项断言（含异步轮次）
python tests/concurrency_drill.py # 40 次并发换主 + 8 路并发旧表单保存
python tests/round_drill.py       # 36 项：并发点击 / 途中改配 / 超时 / 异常中止 / kill -9
python tests/round_unit.py        # 进程内回归：并发受理、快照、异常收敛
```

端到端覆盖并已通过的场景：

1. 初始资源 1 主 2 备，v1 页面只出现主探针、表单带 name/created_at/url 快照；
2. **换主后保存旧表单**：v2 把 `probe-backup-a` 升为主、`probe-main` 降为备用后，
   用换主前打开的 v1 表单保存 → 成功，提示“修改的是 probe-main，当前角色【备用探针】”，
   地址落库且角色不被改回；
3. 旧表单打开后地址被 v2 改动 → 保存被拒，提示刷新，库里保留 v2 写入的地址；
4. 打开时的探针被删除 → 保存被拒，提示刷新，其余配置不受影响；
5. **同名重建**：删除 `probe-main` 后用同名新增，`created_at` 变化被识别，
   旧表单保存被拒，重建探针的地址不被覆盖；
6. 异步真实探测：POST 立即 302 回巡检页并提示“已受理”；后台跑完一轮后，
   200 判成功、503 判失败记录状态码、`/sample/slow` 超时判失败并记录错误，
   轮次状态为 `partial`，结果页与轮次详情页可见成功/失败标签；
7. 资源版本号随每次写入递增。

并发演练结果：40 次跨线程换主后仍恰好 1 台主探针；8 路并发旧表单保存
恰好 1 路成功、7 路被乐观锁拒绝，最终地址与唯一成功的提交一致。

巡检轮次演练（`round_drill.py`，真实 HTTP 服务 + 真实 SQLite）：

- **并发点击**：8 个窗口同时 POST `/runs` → 只受理 1 轮（共 3 条历史），
  另外 7 次都收到“本轮巡检进行中”；8 个请求 0.2s 内全部返回；
  其中指向 `/sample/ok` 的主探针稳定判 200，不再出现误报超时；
- **途中改配**：受理后立刻在 v2 把主探针地址从 `/sample/slow` 改成 `/sample/ok`
  并换主 → 本轮仍按受理时的地址（`/sample/slow`，超时失败）与角色（primary）写历史，
  快照版本号等于受理时版本；下一轮才用新地址、新主；
- **慢探针**：`/sample/slow` 在两轮里都按超时报失败并记录 `Timeout` 错误；
- **整轮异常中止**：模拟后台崩溃遗留 `running` → 页面显示该轮“失败”并带说明，
  已完成的结果仍可见；随后可再次发起并成功跑完；
- **真实 kill -9**：探测途中直接杀进程再启动 → 遗留轮次判失败，可再次发起并正常完成。

**修复前基线复现**（同一 8 并发点击脚本、三台探针均指向 `/sample/ok`）：
8 个 POST 串行耗时约 12.8s，写入 24 条结果，**24 条全部误报 ReadTimeout**。
修复后同一脚本：8 次点击 0.19s 全部返回，只建 1 轮 3 条历史，失败 0 条。

> 本沙箱环境没有 Docker daemon，`docker compose up` 未在此处实际执行；
> Dockerfile / Compose 已通过 YAML/配置静态检查（`WEB_THREADS` 等已接线），
> 应用本身用等价的本地 Python 3.11 + waitress 环境完成了全部实测。

## 余项 / 可继续增强

- 未接入真实 K8s CRD，目前用 SQLite 模拟一条资源；接真实集群时把 `repository.py`
  换成 CR 的 apiserver 客户端即可，乐观锁可对应 CR 的 `resourceVersion`；
- 没有鉴权/用户体系，flash 文案用“其他控制台”代指并发修改方；
- 轮次历史固定保留最近 10 轮展示、每轮结果全量展示，未做分页/清理任务；
- 巡检在 Web 进程内的后台线程执行：单实例语义由数据库唯一索引保证；若将来横向扩容成
  多容器/多 worker，需要把“单飞”与执行挪到共享的队列/锁（如 Redis 或 K8s Job），
  当前 `probe_round` 的部分唯一索引已能阻止多进程同时受理，但执行与存活检测仍按单进程设计；
- 表单为传统服务端渲染（无 JS 框架），删除有浏览器确认框，未做 XHR 局部刷新；
- 未实现自动化 UI 测试（如 Selenium/Playwright），交互由端到端 HTTP 脚本覆盖。
