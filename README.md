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
| `/runs` | 按当前配置探测一轮（按钮 POST）+ 最近 20 条探测历史 |
| `/sample/ok` `/sample/status/503` `/sample/error` `/sample/slow` | 内置 HTTP 样例：200 / 503 / 500 / 睡眠 8s（制造超时） |

表单动作均为 POST 后 302 + flash 提示（PRG 模式），刷新页面不会重复提交。

## 关键实现

### 数据模型（`app/db.py`、`app/repository.py`）

- `probe` 表：`name` 唯一，`role` 受 CHECK 约束只能是 `primary` / `standby`，
  带 `created_at`（默认 `datetime('now')`，**删除后同名重建会得到新的时间戳**）；
- `config_meta.resource_version`：每次写入递增，页面展示“资源版本”，便于感知配置已变更；
- `probe_run` 表：每轮探测的历史（记录时的探针名、角色、地址、结果、状态码、耗时、错误）；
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

- 每次按**当前**配置逐台 GET（2xx 视为成功，默认 4 秒超时，可用 `PROBE_TIMEOUT` 调）；
- 连接失败 / 超时 / 非 2xx 都算失败并保留错误信息，结果写 `probe_run` 历史；
- 容器内通过 `SAMPLE_BASE_URL=http://localhost:8000` 访问自身的内置样例。

### 目录结构

```
app/
  __init__.py          Flask 工厂、配置、蓝图注册、初始建表
  db.py                SQLite 连接（每请求一个）+ schema
  repository.py        资源业务规则与 v1 乐观锁保存
  prober.py            HTTP 探测与历史落库
  blueprints/
    sample.py          内置 HTTP 样例
    probes_v1.py       v1 旧控制台
    probes_v2.py       v2 新控制台
    probe_run.py       探测执行与结果页
  templates/           base / v1 / v2 / runs 四个模板
wsgi.py               入口（waitress）+ 首次播种内置初始配置
Dockerfile, docker-compose.yml, requirements.txt
tests/                端到端与并发演练脚本（不打进镜像）
```

## 实测

仓库内两个演练脚本（仅用标准库，自动起停真实 HTTP 服务）：

```bash
python tests/e2e_drill.py        # 7 组场景 39 项断言
python tests/concurrency_drill.py # 40 次并发换主 + 8 路并发旧表单保存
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
6. 真实探测：200 判成功、503 判失败记录状态码、`/sample/slow` 超时判失败并记录错误，
   结果页可见成功/失败标签与历史；
7. 资源版本号随每次写入递增。

并发演练结果：40 次跨线程换主后仍恰好 1 台主探针；8 路并发旧表单保存
恰好 1 路成功、7 路被乐观锁拒绝，最终地址与唯一成功的提交一致。

> 本沙箱环境没有 Docker daemon，镜像未在此处实际构建；Dockerfile / Compose
> 已通过配置静态检查，应用本身用等价的本地 Python 环境完成了全部实测。

## 余项 / 可继续增强

- 未接入真实 K8s CRD，目前用 SQLite 模拟一条资源；接真实集群时把 `repository.py`
  换成 CR 的 apiserver 客户端即可，乐观锁可对应 CR 的 `resourceVersion`；
- 没有鉴权/用户体系，flash 文案用“其他控制台”代指并发修改方；
- 探测历史固定保留最近 20 条展示，未做分页/清理任务；
- 表单为传统服务端渲染（无 JS 框架），删除有浏览器确认框，未做 XHR 局部刷新；
- 未实现自动化 UI 测试（如 Selenium/Playwright），交互由端到端 HTTP 脚本覆盖。
